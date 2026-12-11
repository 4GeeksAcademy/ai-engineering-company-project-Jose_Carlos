"""Evaluación técnica del modelo de predicción de ventas (hito 23, CONTEXT-13).

    uv run python scripts/evaluate_sales_forecast.py

Responde a las tres preguntas del tech lead con datos SOLO de entrenamiento (2016-01 … 2023-12):

1. ¿Underfitting, overfitting o bien ajustado?  -> curva de aprendizaje + validación cruzada.
2. ¿Qué tan estable es si cambia la porción de datos de entrenamiento?  -> media ± desviación
   estándar de 5 folds temporales y la propia curva de aprendizaje.
3. ¿Qué acción correctiva concreta?  -> dos experimentos que separan las causas posibles:
   más regularización (¿es varianza del modelo?) y un ancla suavizada para el objetivo
   (¿es ruido que el objetivo arrastra del año anterior?).

El conjunto de prueba 2024-2025 NO se toca aquí: si las decisiones de esta evaluación se tomaran
mirando el test, el test dejaría de ser una medida honesta.

Cómo se evita la fuga entre folds
---------------------------------
* `TimeSeriesSplit` sobre los meses ORDENADOS del train, ventana creciente, folds de 12 meses
  (un año natural completo: cada fold contiene un Black Friday y un febrero, así que los errores
  de los folds son comparables entre sí). No se baraja nunca; `assert_chronological` lo
  comprueba en cada ejecución y no solo en los tests.
* Las features de cada fold se construyen SOLO con la porción de entrenamiento de ese fold
  (`sf.build_feature_frame(history)`), nunca sobre la serie completa antes de dividir.
* El fold de validación se predice de forma RECURSIVA desde el último mes de entrenamiento:
  sus lags y medias rodantes salen de las predicciones, no de los valores reales del fold.
  Ningún valor real de validación entra en ninguna feature.
* `verify_no_feature_leak` lo demuestra en cada ejecución: las features de entrenamiento de cada
  fold son idénticas a las que se obtendrían de la serie completa. Si alguna feature mirase hacia
  delante, las filas junto al límite del fold cambiarían.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.base import RegressorMixin, clone
from sklearn.ensemble import RandomForestRegressor
from sklearn.model_selection import TimeSeriesSplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts import sales_forecast as sf  # noqa: E402

DEFAULT_OUT = sf.REPO_ROOT / "data" / "eval"
N_SPLITS = 5
VAL_MONTHS = 12                     # un año natural por fold
LC_FIRST_ORIGIN = 36                # 3 años de historia: el mínimo para tener 12 filas con features
LC_STEP = 6                         # un punto de la curva cada 6 meses de historia
MODEL_LABELS = {"random_forest": "Random Forest", "xgboost": "XGBoost"}


# ---------------------------------------------------------------------------
# 1. Folds temporales
# ---------------------------------------------------------------------------

def temporal_folds(train: pd.DataFrame, n_splits: int = N_SPLITS, val_months: int = VAL_MONTHS
                   ) -> list[tuple[np.ndarray, np.ndarray]]:
    """Ventana creciente: el fold k entrena con todo lo anterior a su año de validación.

    Con el train 2016-2023 (96 meses) y 5 folds de 12 meses, los años de validación son
    2019, 2020, 2021, 2022 y 2023, y la historia de entrenamiento crece de 36 a 84 meses.
    """
    folds = list(TimeSeriesSplit(n_splits=n_splits, test_size=val_months).split(train))
    assert_chronological(folds, train["month"])
    return folds


def assert_chronological(folds: list[tuple[np.ndarray, np.ndarray]], months: pd.Series) -> None:
    """Falla si algún fold mezcla, baraja o solapa el orden temporal."""
    months = pd.Series(months).reset_index(drop=True)
    if not months.is_monotonic_increasing or months.duplicated().any():
        raise ValueError("los meses deben estar ordenados y sin duplicados antes de dividir")
    previous_val_end = -1
    for k, (tr, va) in enumerate(folds):
        for name, idx in (("train", tr), ("validación", va)):
            if not np.array_equal(idx, np.arange(idx[0], idx[-1] + 1)):
                raise ValueError(f"fold {k}: los índices de {name} no son consecutivos y crecientes")
        if tr[0] != 0:
            raise ValueError(f"fold {k}: la ventana de entrenamiento no empieza en el primer mes")
        if tr[-1] + 1 != va[0]:
            raise ValueError(f"fold {k}: la validación no empieza justo después del entrenamiento")
        if va[0] <= previous_val_end:
            raise ValueError(f"fold {k}: su validación no es posterior a la del fold anterior")
        if months[tr].max() >= months[va].min():
            raise ValueError(f"fold {k}: hay meses de entrenamiento posteriores a la validación")
        previous_val_end = va[-1]


def verify_no_feature_leak(train: pd.DataFrame, folds: list[tuple[np.ndarray, np.ndarray]]) -> None:
    """Las features construidas solo con la historia del fold == las construidas con toda la serie.

    Si una feature usara meses posteriores (p. ej. una media rodante centrada), las filas cercanas
    al límite del fold verían datos de validación al calcularse sobre la serie completa y no
    coincidirían.
    """
    full = sf.build_feature_frame(train).set_index("month_date")
    for k, (tr, va) in enumerate(folds):
        fold_frame = sf.build_feature_frame(train.iloc[tr]).set_index("month_date")
        if fold_frame.index.max() >= train["month"].iloc[va[0]]:
            raise ValueError(f"fold {k}: la tabla de entrenamiento contiene meses de validación")
        pd.testing.assert_frame_equal(fold_frame, full.loc[fold_frame.index],
                                      obj=f"features del fold {k}")


# ---------------------------------------------------------------------------
# 2. Ajuste y métricas de un fold
# ---------------------------------------------------------------------------

def _errors(actual: np.ndarray, predicted: np.ndarray) -> dict[str, float]:
    err = actual - predicted
    mean = float(np.mean(actual))
    mae, rmse = float(np.mean(np.abs(err))), float(np.sqrt(np.mean(err ** 2)))
    return {"mae_eur": mae, "rmse_eur": rmse, "mae_pct": 100 * mae / mean, "rmse_pct": 100 * rmse / mean}


def fit_and_score(model: RegressorMixin, history: pd.DataFrame, val: pd.DataFrame) -> dict:
    """Entrena con `history` y mide el error dentro de muestra y en los 12 meses siguientes.

    * train: predicción dentro de muestra de las filas con features (un paso, lags reales).
    * val: predicción RECURSIVA de los meses de `val` desde el final de `history`, como en el
      test 2024-2025 y como se usaría en producción.
    * Descomposición del error de validación (en log): el sesgo de NIVEL (la media del error del
      año, es decir, haber fallado el crecimiento anual) y la FORMA (lo que queda: error mes a mes).
    """
    frame = sf.build_feature_frame(history)
    X, y = frame[sf.FEATURE_COLUMNS], frame[sf.TARGET].to_numpy()
    fitted = clone(model).fit(X, y)

    revenue = history["revenue_eur"].to_numpy(dtype=float)
    actual_train = revenue[-len(frame):]
    pred_train = revenue[-len(frame) - 12:-12] * np.exp(fitted.predict(X))

    actual_val = val["revenue_eur"].to_numpy(dtype=float)
    pred_val = sf.recursive_forecast(fitted, history, pd.DatetimeIndex(val["month"]))[0]
    log_err = np.log(actual_val / pred_val)

    return {
        "history_months": len(history),
        "train_rows": len(frame),
        "val_year": int(val["month"].dt.year.iloc[0]),
        "val_start": f"{val['month'].iloc[0]:%Y-%m}",
        "train": _errors(actual_train, pred_train),
        "val": _errors(actual_val, pred_val),
        "val_level_bias_pct": 100 * float(log_err.mean()),
        "val_shape_rms_pct": 100 * float(np.sqrt(np.mean((log_err - log_err.mean()) ** 2))),
    }


def _flatten(result: dict) -> dict:
    row = {k: v for k, v in result.items() if not isinstance(v, dict)}
    for split in ("train", "val"):
        row.update({f"{split}_{k}": v for k, v in result[split].items()})
    return row


def summarize(rows: pd.DataFrame, columns: list[str]) -> dict[str, dict[str, float]]:
    """Media ± desviación estándar entre folds (ddof=1: es una muestra de folds posibles)."""
    return {c: {"mean": float(rows[c].mean()), "std": float(rows[c].std(ddof=1))} for c in columns}


SUMMARY_COLUMNS = ["train_mae_eur", "train_rmse_eur", "val_mae_eur", "val_rmse_eur",
                   "train_mae_pct", "train_rmse_pct", "val_mae_pct", "val_rmse_pct"]


def cross_validate(model: RegressorMixin, train: pd.DataFrame,
                   folds: list[tuple[np.ndarray, np.ndarray]]) -> pd.DataFrame:
    return pd.DataFrame([_flatten(fit_and_score(model, train.iloc[tr], train.iloc[va])) for tr, va in folds])


def learning_curve(model: RegressorMixin, train: pd.DataFrame) -> pd.DataFrame:
    """Error de train y de validación a medida que crece la historia de entrenamiento.

    Origen cada 6 meses (36, 42, …, 84 meses de historia) y validación en los 12 meses
    siguientes, predichos de forma recursiva. Es la misma mecánica que los folds, con más
    puntos, para ver la forma de la curva.

    Los errores se leen en % del ingreso medio del periodo: en euros, cada punto valida un año
    más reciente con ~6% más de ingreso, y la curva mezclaría "más datos" con "negocio más grande".
    """
    rows = []
    for origin in range(LC_FIRST_ORIGIN, len(train) - VAL_MONTHS + 1, LC_STEP):
        rows.append(_flatten(fit_and_score(model, train.iloc[:origin], train.iloc[origin:origin + VAL_MONTHS])))
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# 3. Referencias para el diagnóstico
# ---------------------------------------------------------------------------

def noise_floor(train: pd.DataFrame) -> dict[str, float]:
    """Error irreducible aproximado: lo que queda tras quitar el nivel de cada año y el perfil
    estacional medio (regresión de log(revenue) con un efecto por año y otro por mes).

    El CONTEXT-13 describe ese ruido: los meses fluctúan ±5% alrededor de la tendencia. Ningún
    modelo que no memorice puede bajar de aquí de forma sostenida; un error de TRAIN muy por
    debajo es señal de que está aprendiendo ruido.
    """
    log_r = np.log(train["revenue_eur"].to_numpy(dtype=float))
    years = pd.get_dummies(train["month"].dt.year, dtype=float).to_numpy()
    months = pd.get_dummies(train["month"].dt.month, dtype=float).to_numpy()[:, 1:]
    design = np.column_stack([years, months])
    coef, *_ = np.linalg.lstsq(design, log_r, rcond=None)
    resid = log_r - design @ coef
    dof = len(log_r) - design.shape[1]
    return {"rmse_pct": 100 * float(np.sqrt(np.sum(resid ** 2) / dof)),
            "mae_pct": 100 * float(np.mean(np.abs(resid)) * np.sqrt(len(log_r) / dof))}


def regularization_check(train: pd.DataFrame, folds, leaves=(3, 8, 15)) -> pd.DataFrame:
    """¿Es el error de validación varianza del modelo? Si lo fuera, regularizar más lo bajaría."""
    rows = []
    for leaf in leaves:
        rf = RandomForestRegressor(n_estimators=500, min_samples_leaf=leaf, max_features=0.5,
                                   random_state=sf.SEED, n_jobs=-1)
        cv = cross_validate(rf, train, folds)
        rows.append({"min_samples_leaf": leaf,
                     **{f"{c}_mean": cv[c].mean() for c in ("train_rmse_pct", "val_rmse_pct")},
                     "val_rmse_pct_std": cv["val_rmse_pct"].std(ddof=1),
                     "val_rmse_pct_by_fold": cv["val_rmse_pct"].round(2).tolist()})
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# 4. Experimento de la acción correctiva: ancla suavizada
# ---------------------------------------------------------------------------
#
# El modelo actual predice g_t = log(r_t) - log(r_{t-12}) y reconstruye r_t = r_{t-12} · exp(g).
# Si cada mes es  r_t = nivel_año · estacional_mes · (1 + ε_t), con ε el ruido mensual (σ ≈ 2,9%),
# entonces g_t = crecimiento + ε_t − ε_{t-12}: el objetivo lleva DOS ruidos, el de este mes y el
# del mismo mes del año anterior. El segundo es conocido en el momento de predecir, pero el
# modelo tiene que "deshacerlo" a partir de `seasonal_index_lag_12` con solo 60 filas, y solo lo
# consigue a medias. Al reconstruir desde r_{t-12}, el ruido de aquel mes pasa entero a la
# predicción.
#
# Ancla suavizada: r_t = B_t · exp(h_t), con B_t = media del año natural anterior × índice
# estacional medio del mes (media de todos los años completos anteriores). B_t promedia 12 meses
# (y varios años para la estacionalidad), así que casi no lleva ruido, y h_t ≈ crecimiento + ε_t.

SMOOTHED_FEATURES = ["month", "is_peak_season", "is_february", "prev_year_growth", "yoy_roll_mean_12"]


def _smoothed_features_at(revenue: np.ndarray, months: pd.DatetimeIndex, t: int) -> tuple[dict, np.ndarray]:
    """Features y ancla B_t del mes t con meses estrictamente anteriores (serie que empieza en enero)."""
    r = np.atleast_2d(revenue)[:, :t]
    m = months[t]
    year_start = t - (m.month - 1)
    complete = r[:, :year_start].reshape(r.shape[0], year_start // 12, 12)
    year_means = complete.mean(axis=2)
    seasonal = (complete / year_means[:, :, None]).mean(axis=1)[:, m.month - 1]
    g = np.log(r[:, 12:]) - np.log(r[:, :-12])
    n = r.shape[0]
    feats = {
        "month": np.full(n, m.month),
        "is_peak_season": np.full(n, int(m.month in (11, 12))),
        "is_february": np.full(n, int(m.month == 2)),
        "prev_year_growth": np.log(year_means[:, -1] / year_means[:, -2]),
        "yoy_roll_mean_12": g[:, -12:].mean(axis=1),
    }
    return feats, year_means[:, -1] * seasonal


def smoothed_anchor_score(model: RegressorMixin, history: pd.DataFrame, val: pd.DataFrame) -> dict:
    if history["month"].iloc[0].month != 1:
        raise ValueError("el ancla suavizada necesita que la serie empiece en enero")
    months = pd.DatetimeIndex(history["month"])
    revenue = history["revenue_eur"].to_numpy(dtype=float)
    first = sf.first_feature_index(months)                    # mismos 2 años de arranque que el modelo actual
    rows, target, anchor = [], [], []
    for t in range(first, len(history)):
        feats, base = _smoothed_features_at(revenue, months, t)
        rows.append({k: float(v[0]) for k, v in feats.items()})
        target.append(np.log(revenue[t] / base[0]))
        anchor.append(base[0])
    X = pd.DataFrame(rows)[SMOOTHED_FEATURES]
    fitted = clone(model).fit(X, np.array(target))
    pred_train = np.array(anchor) * np.exp(fitted.predict(X))

    horizon = pd.DatetimeIndex(val["month"])
    all_months = months.append(horizon)
    path = np.empty((1, len(all_months)))
    path[0, :len(history)] = revenue
    for step in range(len(horizon)):
        t = len(history) + step
        feats, base = _smoothed_features_at(path, all_months, t)
        path[:, t] = base * np.exp(fitted.predict(pd.DataFrame(feats)[SMOOTHED_FEATURES]))
    pred_val = path[0, len(history):]
    return {"val_year": int(val["month"].dt.year.iloc[0]), "train_rows": len(X),
            "train": _errors(revenue[first:], pred_train),
            "val": _errors(val["revenue_eur"].to_numpy(dtype=float), pred_val)}


def corrective_action_check(train: pd.DataFrame, folds) -> pd.DataFrame:
    rf = sf.make_models()["random_forest"]
    return pd.DataFrame([_flatten(smoothed_anchor_score(rf, train.iloc[tr], train.iloc[va])) for tr, va in folds])


# ---------------------------------------------------------------------------
# 5. Gráfica de la curva de aprendizaje
# ---------------------------------------------------------------------------

def plot_learning_curves(curves: dict[str, pd.DataFrame], floor: dict, path: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    ink, ink_2, grid = "#191919", "#666666", "#e6e6e6"
    c_train, c_val = "#257de0", "#f47230"            # slots 1-2 de la paleta validada (validate_palette.js)

    fig, axes = plt.subplots(1, len(curves), figsize=(12, 4.8), sharey=True)
    for ax, (name, lc) in zip(np.atleast_1d(axes), curves.items()):
        x = lc["train_rows"]
        ax.axhline(floor["rmse_pct"], color=ink_2, lw=1, ls="--")
        ax.text(x.iloc[-1], floor["rmse_pct"], f"ruido irreducible ≈ {floor['rmse_pct']:.1f}%",
                ha="right", va="bottom", fontsize=9, color=ink_2)
        for col, color, label in (("train_rmse_pct", c_train, "Entrenamiento"),
                                  ("val_rmse_pct", c_val, "Validación (12 meses, recursiva)")):
            ax.plot(x, lc[col], color=color, lw=2, marker="o", ms=8, mec="white", mew=2, label=label)
            ax.annotate(f"{lc[col].iloc[-1]:.1f}%", (x.iloc[-1], lc[col].iloc[-1]), xytext=(8, 0),
                        textcoords="offset points", va="center", fontsize=9, color=ink)
        ax.set_title(MODEL_LABELS[name], loc="left", fontsize=11, color=ink)
        ax.set_xlabel("Filas de entrenamiento (meses con features; historia = filas + 24 meses)",
                      fontsize=9, color=ink_2)
        ax.set_xticks(x)
        ax.grid(axis="y", color=grid, lw=0.8)
        ax.set_axisbelow(True)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        ax.spines["left"].set_color(grid)
        ax.spines["bottom"].set_color(ink_2)
        ax.tick_params(colors=ink_2, labelsize=9)
        ax.set_xlim(x.iloc[0] - 3, x.iloc[-1] + 8)
    axes[0].set_ylabel("RMSE (% del ingreso mensual medio)", fontsize=9, color=ink_2)
    axes[0].set_ylim(bottom=0)
    axes[0].legend(loc="upper right", frameon=False, fontsize=9, labelcolor=ink)
    fig.suptitle("TrackFlow — curva de aprendizaje del modelo de ventas (solo train 2016-2023)",
                 x=0.01, ha="left", fontsize=13, color=ink)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=150, facecolor="white")
    plt.close(fig)


# ---------------------------------------------------------------------------
# 6. Orquestación
# ---------------------------------------------------------------------------

def run(data: Path = sf.DEFAULT_DATA, out: Path = DEFAULT_OUT) -> dict:
    train, _test = sf.split_train_test(sf.load_sales(data))      # el test no se usa en este script
    folds = temporal_folds(train)
    verify_no_feature_leak(train, folds)
    print("Folds (entrenamiento → validación), orden cronológico y sin fuga de features verificados:")
    for tr, va in folds:
        print(f"  {train['month'].iloc[tr[0]]:%Y-%m}…{train['month'].iloc[tr[-1]]:%Y-%m} "
              f"→ {train['month'].iloc[va[0]]:%Y-%m}…{train['month'].iloc[va[-1]]:%Y-%m}")

    models = sf.make_models()
    cv = {name: cross_validate(model, train, folds) for name, model in models.items()}
    curves = {name: learning_curve(model, train) for name, model in models.items()}
    floor = noise_floor(train)
    reg = regularization_check(train, folds)
    fix = corrective_action_check(train, folds)

    report = {
        "train_period": [f"{train['month'].min():%Y-%m}", f"{train['month'].max():%Y-%m}", len(train)],
        "folds": [{"train": [f"{train['month'].iloc[tr[0]]:%Y-%m}", f"{train['month'].iloc[tr[-1]]:%Y-%m}"],
                   "validation": [f"{train['month'].iloc[va[0]]:%Y-%m}", f"{train['month'].iloc[va[-1]]:%Y-%m}"]}
                  for tr, va in folds],
        "noise_floor": floor,
        "cross_validation": {
            name: {"all_folds": summarize(df, SUMMARY_COLUMNS),
                   "folds_2020_2023": summarize(df.iloc[1:], SUMMARY_COLUMNS),
                   "by_fold": df.round(4).to_dict(orient="records")}
            for name, df in cv.items()
        },
        "regularization_check_random_forest": reg.round(4).to_dict(orient="records"),
        "corrective_action_smoothed_anchor": {
            "all_folds": summarize(fix, SUMMARY_COLUMNS),
            "folds_2020_2023": summarize(fix.iloc[1:], SUMMARY_COLUMNS),
            "by_fold": fix.round(4).to_dict(orient="records"),
        },
    }

    detail = out / "sales_forecast"
    detail.mkdir(parents=True, exist_ok=True)
    pd.concat([df.assign(model=name) for name, df in cv.items()]).round(4).to_csv(detail / "cv_folds.csv", index=False)
    pd.concat([df.assign(model=name) for name, df in curves.items()]).round(4).to_csv(
        detail / "learning_curve.csv", index=False)
    (detail / "evaluation_metrics.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    plot_learning_curves(curves, floor, out / "sales_forecast_learning_curve.png")

    cols = ["val_year", "train_rows", "train_mae_pct", "train_rmse_pct", "val_mae_pct", "val_rmse_pct",
            "val_level_bias_pct", "val_shape_rms_pct"]
    for name, df in cv.items():
        print(f"\n{MODEL_LABELS[name]} — validación cruzada temporal")
        print(df[cols].round(2).to_string(index=False))
        s = report["cross_validation"][name]["all_folds"]
        print("  media ± std (5 folds): " + ", ".join(
            f"{c} {s[c]['mean']:,.2f} ± {s[c]['std']:,.2f}" for c in SUMMARY_COLUMNS))
    print(f"\nRuido irreducible: RMSE ≈ {floor['rmse_pct']:.2f}%, MAE ≈ {floor['mae_pct']:.2f}%")
    print("\nRegularización (Random Forest):\n" + reg.round(2).to_string(index=False))
    print("\nAncla suavizada (Random Forest):\n" + fix[["val_year", "train_rows", "train_rmse_pct", "val_mae_pct",
                                                         "val_rmse_pct"]].round(2).to_string(index=False))
    print(f"\nSalidas en {detail} y {out / 'sales_forecast_learning_curve.png'}")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", type=Path, default=sf.DEFAULT_DATA)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")       # la consola de Windows (cp1252) no imprime → ni ≈
    run(args.data, args.out)


if __name__ == "__main__":
    main()
