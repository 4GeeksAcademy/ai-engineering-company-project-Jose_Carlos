"""Tests de la evaluación técnica del modelo de ventas (hito 23, CONTEXT-13).

    uv run pytest tests/pipelines/test_sales_forecast_evaluation.py

Qué se comprueba:

* La validación cruzada temporal preserva el orden cronológico en cada fold: ningún índice de un
  fold posterior aparece antes que uno de un fold anterior, y dentro de cada fold todo el
  entrenamiento es anterior a la validación.
* Hay al menos 5 folds y todos viven dentro del train 2016-2023 (el test 2024-2025 no se toca).
* Un orden barajado o folds que se solapan se rechazan.
* No hay fuga de features de lag/rolling entre folds: cambiar los meses de validación (y todo lo
  posterior) no altera ni las features de entrenamiento del fold ni su predicción.
"""

import numpy as np
import pandas as pd
import pytest

from scripts import evaluate_sales_forecast as ev
from scripts import sales_forecast as sf


@pytest.fixture(scope="module")
def train() -> pd.DataFrame:
    return sf.split_train_test(sf.load_sales(sf.DEFAULT_DATA))[0]


@pytest.fixture(scope="module")
def folds(train):
    return ev.temporal_folds(train)


# --- Orden cronológico de los folds ---------------------------------------------------------

def test_cv_has_at_least_five_folds_inside_the_training_years(train, folds):
    assert len(folds) >= 5
    assert all(va[-1] < len(train) for _, va in folds)
    assert train["month"].iloc[folds[-1][1][-1]] == pd.Timestamp("2023-12-01")


def test_each_fold_preserves_chronological_order(train, folds):
    months = train["month"]
    for tr, va in folds:
        assert np.all(np.diff(tr) == 1) and np.all(np.diff(va) == 1)       # sin huecos ni desorden
        assert months.iloc[tr].is_monotonic_increasing
        assert months.iloc[va].is_monotonic_increasing
        assert tr.max() < va.min()                                          # entrenar antes, validar después
        assert months.iloc[tr].max() < months.iloc[va].min()


def test_no_index_of_a_later_fold_appears_before_an_earlier_fold(folds):
    for (_, va_prev), (_, va_next) in zip(folds, folds[1:]):
        assert va_next.min() > va_prev.max()
        assert set(va_prev).isdisjoint(va_next)


def test_training_window_expands_and_contains_previous_validation(folds):
    for (tr_prev, va_prev), (tr_next, _) in zip(folds, folds[1:]):
        assert tr_next[0] == 0
        assert set(tr_prev) | set(va_prev) == set(tr_next)


def test_validation_folds_are_whole_calendar_years(train, folds):
    for _, va in folds:
        val_months = train["month"].iloc[va]
        assert len(va) == 12
        assert list(val_months.dt.month) == list(range(1, 13))
        assert val_months.dt.year.nunique() == 1


def test_shuffled_months_are_rejected(train, folds):
    shuffled = train["month"].sample(frac=1, random_state=0).reset_index(drop=True)
    with pytest.raises(ValueError, match="ordenados"):
        ev.assert_chronological(folds, shuffled)


def test_shuffled_fold_indices_are_rejected(train, folds):
    tr, va = folds[2]
    rng = np.random.default_rng(0)
    with pytest.raises(ValueError, match="consecutivos"):
        ev.assert_chronological([(rng.permutation(tr), va)], train["month"])


def test_overlapping_or_backwards_folds_are_rejected(train, folds):
    with pytest.raises(ValueError, match="posterior"):
        ev.assert_chronological([folds[3], folds[1]], train["month"])
    tr, va = folds[2]
    with pytest.raises(ValueError, match="justo después"):
        ev.assert_chronological([(tr, va + 1)], train["month"])


# --- Sin fuga de features entre folds -------------------------------------------------------

def test_fold_features_match_full_series_features(train, folds):
    ev.verify_no_feature_leak(train, folds)          # lanza si alguna feature mira hacia delante


def test_changing_the_validation_year_does_not_change_the_fold(train, folds):
    """Multiplicar por 10 los meses de validación y posteriores no altera features ni predicción."""
    tr, va = folds[2]
    tampered = train.copy()
    tampered.loc[va[0]:, "revenue_eur"] *= 10

    original_frame = sf.build_feature_frame(train.iloc[tr])
    tampered_frame = sf.build_feature_frame(tampered.iloc[tr])
    pd.testing.assert_frame_equal(original_frame, tampered_frame)

    model = sf.make_models(n_estimators_rf=20)["random_forest"]
    original = ev.fit_and_score(model, train.iloc[tr], train.iloc[va])
    altered = ev.fit_and_score(model, tampered.iloc[tr], tampered.iloc[va])
    assert original["train"] == pytest.approx(altered["train"], rel=1e-9)
    # El error de validación sí cambia, porque cambiaron los valores reales con los que se compara.
    # Que la predicción en sí no cambia lo comprueba el test siguiente.
    assert altered["val"]["mae_eur"] > 5 * original["val"]["mae_eur"]


def test_validation_forecast_ignores_actual_validation_values(train, folds):
    tr, va = folds[3]
    model = sf.make_models(n_estimators_rf=20)["random_forest"]
    fitted = model.fit(*(lambda f: (f[sf.FEATURE_COLUMNS], f[sf.TARGET]))(sf.build_feature_frame(train.iloc[tr])))
    horizon = pd.DatetimeIndex(train["month"].iloc[va])
    tampered = train.copy()
    tampered.loc[va[0]:, "revenue_eur"] = 1.0
    np.testing.assert_allclose(sf.recursive_forecast(fitted, train.iloc[tr], horizon),
                               sf.recursive_forecast(fitted, tampered.iloc[tr], horizon), rtol=1e-12)


# --- Métricas -------------------------------------------------------------------------------

def test_summary_reports_mean_and_standard_deviation():
    rows = pd.DataFrame({"val_rmse_pct": [3.0, 4.0, 5.0]})
    assert ev.summarize(rows, ["val_rmse_pct"]) == {"val_rmse_pct": {"mean": 4.0, "std": 1.0}}


def test_errors_compute_mae_and_rmse():
    errors = ev._errors(np.array([100.0, 100.0]), np.array([90.0, 130.0]))
    assert errors["mae_eur"] == pytest.approx(20.0)
    assert errors["rmse_eur"] == pytest.approx(np.sqrt((10 ** 2 + 30 ** 2) / 2))
    assert errors["rmse_pct"] == pytest.approx(errors["rmse_eur"])     # ingreso medio = 100


def test_noise_floor_is_close_to_the_briefing_monthly_fluctuation(train):
    """CONTEXT-13 §4: los meses fluctúan ±5% → ruido de ~2-3% de desviación típica."""
    floor = ev.noise_floor(train)
    assert 2.0 < floor["rmse_pct"] < 3.5
