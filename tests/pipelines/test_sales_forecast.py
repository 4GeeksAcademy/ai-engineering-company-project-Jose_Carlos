"""Tests del modelo de predicción de ventas (hito 23, CONTEXT-13): split 8/2 años y ausencia de fuga.

    uv run pytest tests/pipelines/test_sales_forecast.py

Qué se comprueba:

* El split respeta la proporción 8/2 años (96 / 24 meses, 80% / 20%) y es por fecha.
* No hay fuga entre conjuntos: ningún mes está en los dos, todo el train es anterior a todo el
  test y juntos cubren la serie entera.
* No hay fuga dentro del pipeline: las features del mes t no cambian si se alteran t o los
  meses futuros, la tabla de entrenamiento solo contiene meses de train, y la predicción del
  test es idéntica aunque los valores reales del test se cambien por completo.
"""

import numpy as np
import pandas as pd
import pytest

from scripts import sales_forecast as sf


@pytest.fixture(scope="module")
def sales() -> pd.DataFrame:
    return sf.load_sales(sf.DEFAULT_DATA)


@pytest.fixture(scope="module")
def split(sales):
    return sf.split_train_test(sales)


def synthetic_sales(start: str = "2010-01-01", years: int = 10, seed: int = 0) -> pd.DataFrame:
    """Serie mensual con tendencia y estacionalidad, con las mismas columnas que el CSV real."""
    rng = np.random.default_rng(seed)
    months = pd.date_range(start, periods=12 * years, freq="MS")
    trend = 1_000_000 * 1.06 ** (np.arange(len(months)) / 12)
    season = np.where(months.month.isin([11, 12]), 1.3, np.where(months.month == 2, 0.87, 1.0))
    revenue = trend * season * rng.normal(1, 0.02, len(months))
    shipments = (revenue / 14).round().astype(int)
    return pd.DataFrame({
        "month": months,
        "revenue_eur": revenue,
        "shipments_processed": shipments,
        "avg_revenue_per_shipment_eur": revenue / shipments,
        "market": "consolidated",
    })


# --- Split 8/2 -------------------------------------------------------------------------------

def test_dataset_covers_ten_full_years(sales):
    assert len(sales) == 120
    assert sales["month"].min() == sf.EXPECTED_START
    assert sales["month"].max() == sf.EXPECTED_END


def test_split_respects_8_2_year_proportion(split):
    train, test = split
    assert (len(train), len(test)) == (96, 24)
    assert len(train) / (len(train) + len(test)) == pytest.approx(0.8)
    assert train["month"].dt.year.nunique() == 8
    assert test["month"].dt.year.nunique() == 2


def test_split_boundaries_are_by_date(split):
    train, test = split
    assert (train["month"].min(), train["month"].max()) == (pd.Timestamp("2016-01-01"), pd.Timestamp("2023-12-01"))
    assert (test["month"].min(), test["month"].max()) == (pd.Timestamp("2024-01-01"), pd.Timestamp("2025-12-01"))


def test_split_uses_the_most_recent_years_for_test_even_if_input_is_shuffled(sales):
    shuffled = sales.sample(frac=1, random_state=1).reset_index(drop=True)
    train, test = sf.split_train_test(sf.validate_sales(shuffled.sort_values("month").reset_index(drop=True)))
    assert test["month"].min() > train["month"].max()


@pytest.mark.parametrize("start, years", [("2010-01-01", 10), ("2005-07-01", 10), ("2012-01-01", 12)])
def test_split_keeps_first_8_years_for_any_series(start, years):
    train, test = sf.split_train_test(synthetic_sales(start, years))
    assert len(train) == 8 * 12
    assert len(test) == (years - 8) * 12
    assert train["month"].max() < test["month"].min()


def test_split_fails_without_test_years():
    with pytest.raises(ValueError, match="vacío"):
        sf.split_train_test(synthetic_sales(years=8))


# --- Sin fuga entre train y test -------------------------------------------------------------

def test_train_and_test_share_no_month(split):
    train, test = split
    assert set(train["month"]).isdisjoint(set(test["month"]))


def test_every_train_month_precedes_every_test_month(split):
    train, test = split
    assert train["month"].max() < test["month"].min()


def test_train_and_test_together_are_the_whole_series(sales, split):
    train, test = split
    rejoined = pd.concat([train, test], ignore_index=True)
    pd.testing.assert_frame_equal(rejoined, sales)


def test_training_table_only_contains_train_months(split):
    train, test = split
    frame = sf.build_feature_frame(train)
    assert frame["month_date"].max() < test["month"].min()
    assert list(sf.FEATURE_COLUMNS) == [c for c in frame.columns if c in sf.FEATURE_COLUMNS]


def test_features_never_use_same_or_future_months(sales):
    """Cambiar el mes t y todos los posteriores no altera las features de t."""
    months = pd.DatetimeIndex(sales["month"])
    revenue = sales["revenue_eur"].to_numpy(dtype=float)
    for t in (sf.first_feature_index(months), 60, 96, 119):
        tampered = revenue.copy()
        tampered[t:] *= 10
        original = sf._features_at(revenue, months, t)
        altered = sf._features_at(tampered, months, t)
        for name in sf.FEATURE_COLUMNS:
            np.testing.assert_array_equal(original[name], altered[name], err_msg=f"{name} en t={t}")


def test_contemporaneous_shipments_are_not_features():
    """revenue ≈ envíos x ingreso medio del mismo mes: usarlos sería darle la respuesta al modelo."""
    assert "shipments_processed" not in sf.FEATURE_COLUMNS
    assert "avg_revenue_per_shipment_eur" not in sf.FEATURE_COLUMNS


@pytest.mark.parametrize("name", ["random_forest", "xgboost"])
def test_test_actuals_do_not_influence_the_forecast(split, name):
    """Si se reemplazan los valores reales del test, la predicción y la banda no cambian."""
    train, test = split
    model = sf.make_models(n_estimators_rf=20, n_estimators_xgb=20)[name]
    baseline = sf.evaluate_model(name, model, train, test)

    tampered = test.copy()
    tampered["revenue_eur"] = tampered["revenue_eur"][::-1].to_numpy() * 3
    model = sf.make_models(n_estimators_rf=20, n_estimators_xgb=20)[name]
    altered = sf.evaluate_model(name, model, train, tampered)

    # Tolerancia mínima: RF con n_jobs=-1 suma los árboles en paralelo y el orden de la suma en coma
    # flotante varía (~1e-16 relativo). Una fuga movería la predicción miles de euros (test x3).
    for got, expected in ((altered.point, baseline.point), (altered.lower, baseline.lower),
                          (altered.upper, baseline.upper)):
        np.testing.assert_allclose(got, expected, rtol=1e-9)


def test_cross_validation_residuals_come_only_from_train(split):
    train, _ = split
    frame = sf.build_feature_frame(train)
    residuals = sf.out_of_fold_residuals(sf.make_models(n_estimators_rf=20)["random_forest"], frame)
    assert len(residuals) == 4 * 12 <= len(frame)


# --- Limpieza y métricas -----------------------------------------------------------------------

def test_missing_month_is_rejected(sales):
    with pytest.raises(ValueError, match="faltan meses"):
        sf.validate_sales(sales.drop(index=50).reset_index(drop=True))


def test_non_positive_revenue_is_rejected(sales):
    broken = sales.copy()
    broken.loc[10, "revenue_eur"] = -1
    with pytest.raises(ValueError, match="positivo"):
        sf.validate_sales(broken)


def test_psi_is_zero_for_identical_distributions_and_large_for_shifted_ones():
    rng = np.random.default_rng(0)
    base = rng.normal(0, 1, 500)
    assert sf.psi(base, base) == pytest.approx(0, abs=1e-9)
    assert sf.psi(base, base + 3) > 0.25


def test_gini_is_one_for_perfect_ranking_and_negative_for_inverted():
    actual = np.array([5.0, 1.0, 3.0, 2.0, 4.0])
    assert sf.normalized_gini(actual, actual) == pytest.approx(1)
    assert sf.normalized_gini(actual, -actual) < 0
