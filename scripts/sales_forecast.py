"""Modelo de predicción de ventas mensuales de TrackFlow (hito 23, CONTEXT-13).

    uv run python scripts/sales_forecast.py
    uv run python scripts/sales_forecast.py --data data/raw/trackflow_sales.csv --out data/eval/sales_forecast

Qué hace, en orden:

1. Carga `data/raw/trackflow_sales.csv`, se queda con la fila `consolidated` y valida las
   restricciones de negocio (revenue positivo, sin meses faltantes ni duplicados).
2. Divide por fecha: los primeros 8 años (2016-01 … 2023-12, 96 meses) para entrenar y los
   2 más recientes (2024-01 … 2025-12, 24 meses) para comprobar. Nada de 2024-2025 entra
   en el entrenamiento, ni en las features ni en la estimación de la banda de variabilidad.
3. Entrena Random Forest y después XGBoost con el MISMO split y las MISMAS features
   (`FEATURE_COLUMNS`), para que la comparación sea justa.
4. Predice los 24 meses de prueba de forma RECURSIVA: desde dic-2023 el modelo solo ve sus
   propias predicciones como historia, igual que cuando Finanzas pida "los próximos 2 años".
5. Calcula MSE (EUR² y como % del ingreso medio), MAPE, R², Gini normalizado y PSI.
6. Dibuja la predicción con su banda de variabilidad del 90% frente a los datos reales.

Decisiones de modelado (por qué así):

* Objetivo = crecimiento interanual en log, `g_t = log(r_t) - log(r_{t-12})`, no los euros.
  Los árboles (RF y XGBoost) NO extrapolan: su predicción está acotada por los valores vistos
  en entrenamiento. Con un crecimiento de ~6% anual, el revenue de 2024-2025 está por encima
  de casi todo el histórico y un árbol que predijera euros se quedaría "plano" en el máximo
  de 2023. El crecimiento interanual sí es estacionario (oscila entre ~3% y ~9%), y además
  la estacionalidad (Black Friday, febrero) se cancela casi entera al comparar con el mismo
  mes del año anterior. Después se reconstruye `r_t = r_{t-12} * exp(g_t)`.
* `shipments_processed` y `avg_revenue_per_shipment_eur` NO son features: el revenue es casi
  exactamente su producto y no se conocen antes de que acabe el mes. Usarlos sería fuga de
  datos (el modelo "acertaría" porque le damos la respuesta). Solo se usan para el PSI.
* La banda de variabilidad se calcula igual para los dos modelos (ver `simulate_paths`):
  residuos fuera de muestra de una validación cruzada temporal SOLO sobre train, remuestreados
  por bloques de 12 meses y propagados por la recursión con Monte Carlo. Los residuos dentro
  de muestra no sirven: el Random Forest casi memoriza el train y daría una banda irrealmente
  estrecha.
* Los hiperparámetros son fijos y conservadores (árboles poco profundos, hojas con varias
  muestras). No se ajustan mirando el test: eso sería otra forma de fuga.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.base import RegressorMixin, clone
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import mean_absolute_error, mean_absolute_percentage_error, mean_squared_error, r2_score
from sklearn.model_selection import TimeSeriesSplit
from xgboost import XGBRegressor

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA = REPO_ROOT / "data" / "raw" / "trackflow_sales.csv"
DEFAULT_OUT = REPO_ROOT / "data" / "eval" / "sales_forecast"

TRAIN_YEARS = 8
TEST_YEARS = 2
EXPECTED_START = pd.Timestamp("2016-01-01")
EXPECTED_END = pd.Timestamp("2025-12-01")
SEED = 42
BAND = (5, 95)          # percentiles de la banda: intervalo del 90%
N_SIMULATIONS = 500

# Mismas columnas para los dos modelos. Todas se calculan solo con meses ANTERIORES a t.
FEATURE_COLUMNS = [
    "month",                 # calendario: 1-12
    "is_peak_season",        # nov-dic (Black Friday + Navidad)
    "is_february",           # valle post-temporada
    "yoy_lag_1",             # g_{t-1}: crecimiento interanual del mes anterior
    "yoy_lag_2",             # g_{t-2}
    "yoy_lag_3",             # g_{t-3}
    "yoy_roll_mean_3",       # media rodante de g en t-1..t-3
    "yoy_roll_mean_12",      # media rodante de g en t-1..t-12
    "yoy_roll_std_12",       # volatilidad rodante de g en t-1..t-12
    "prev_year_growth",      # crecimiento del último año natural cerrado (capta la alternancia 3%/9%)
    "seasonal_index_lag_12", # cuánto se desvió el mismo mes del año pasado de su media anual
]
TARGET = "yoy_log_growth"


# ---------------------------------------------------------------------------
# 1. Carga y limpieza
# ---------------------------------------------------------------------------

def load_sales(path: Path | str = DEFAULT_DATA) -> pd.DataFrame:
    """Lee el CSV, se queda con `consolidated` y valida las restricciones del CONTEXT-13 §5."""
    df = pd.read_csv(path)
    df = df[df["market"].str.strip().str.lower() == "consolidated"].copy()
    df["month"] = pd.to_datetime(df["month"], format="%Y-%m-%d")
    return validate_sales(df.sort_values("month").reset_index(drop=True))


def validate_sales(df: pd.DataFrame) -> pd.DataFrame:
    """Falla en voz alta si los datos no cumplen las reglas de negocio, en vez de entrenar con basura."""
    if df["revenue_eur"].isna().any():
        raise ValueError("revenue_eur tiene valores nulos")
    if (df["revenue_eur"] <= 0).any():
        raise ValueError("revenue_eur debe ser positivo en todos los meses")
    if df["month"].duplicated().any():
        raise ValueError("hay meses duplicados en la fila consolidated")
    if (df["month"].dt.day != 1).any():
        raise ValueError("month debe ser el primer día del mes (YYYY-MM-01)")
    expected = pd.date_range(df["month"].min(), df["month"].max(), freq="MS")
    missing = expected.difference(df["month"])
    if len(missing):
        raise ValueError(f"faltan meses: {[m.strftime('%Y-%m') for m in missing]}")
    return df


# ---------------------------------------------------------------------------
# 2. Split temporal 8 años / 2 años
# ---------------------------------------------------------------------------

def split_train_test(df: pd.DataFrame, train_years: int = TRAIN_YEARS) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Primeros `train_years` años para entrenar, el resto para comprobar. Corte por FECHA, sin barajar.

    Con 10 años: train = 2016-01 … 2023-12 (96 meses), test = 2024-01 … 2025-12 (24 meses).
    Un split aleatorio (train_test_split con shuffle) sería fuga: el modelo vería meses de 2025
    al entrenar y se evaluaría con meses de 2018 que quedan "en medio".
    """
    cutoff = df["month"].min() + pd.DateOffset(years=train_years)
    train = df[df["month"] < cutoff].copy()
    test = df[df["month"] >= cutoff].copy()
    if train.empty or test.empty:
        raise ValueError("el split dejó un conjunto vacío: hacen falta más de train_years años de datos")
    return train.reset_index(drop=True), test.reset_index(drop=True)


# ---------------------------------------------------------------------------
# 3. Features causales
# ---------------------------------------------------------------------------

def _features_at(revenue: np.ndarray, months: pd.DatetimeIndex, t: int) -> dict[str, np.ndarray]:
    """Features del mes `t` usando SOLO revenue[..., :t] (meses estrictamente anteriores).

    `revenue` puede ser 1-D (una serie) o 2-D (n_trayectorias x meses): así la misma función
    sirve para entrenar con la historia real y para la simulación recursiva vectorizada.
    El índice t nunca se lee: es lo que garantiza que no hay fuga desde el propio mes ni el futuro.
    """
    r = np.atleast_2d(revenue)[:, :t]                       # corte duro: nada de t en adelante
    log_r = np.log(r)
    g = log_r[:, 12:] - log_r[:, :-12]                      # g[:, j] = crecimiento interanual del mes j+12
    m = months[t]
    year_start = t - (m.month - 1)                          # índice de enero del año de t
    prev_year = r[:, year_start - 12:year_start]
    prev_prev_year = r[:, year_start - 24:year_start - 12]
    same_month_last_year = r[:, t - 12]
    trailing_year_ending_then = r[:, t - 23:t - 11]         # 12 meses que terminan en t-12
    return {
        "month": np.full(r.shape[0], m.month),
        "is_peak_season": np.full(r.shape[0], int(m.month in (11, 12))),
        "is_february": np.full(r.shape[0], int(m.month == 2)),
        "yoy_lag_1": g[:, -1],
        "yoy_lag_2": g[:, -2],
        "yoy_lag_3": g[:, -3],
        "yoy_roll_mean_3": g[:, -3:].mean(axis=1),
        "yoy_roll_mean_12": g[:, -12:].mean(axis=1),
        "yoy_roll_std_12": g[:, -12:].std(axis=1),
        "prev_year_growth": np.log(prev_year.mean(axis=1) / prev_prev_year.mean(axis=1)),
        "seasonal_index_lag_12": same_month_last_year / trailing_year_ending_then.mean(axis=1),
    }


def first_feature_index(months: pd.DatetimeIndex) -> int:
    """Primer mes con historia suficiente: hacen falta dos años naturales completos antes (prev_year_growth)."""
    first_january = next(i for i, m in enumerate(months) if m.month == 1)
    return first_january + 24


def build_feature_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Tabla de entrenamiento (features + objetivo) con la historia real. Los primeros 24 meses se pierden."""
    months = pd.DatetimeIndex(df["month"])
    revenue = df["revenue_eur"].to_numpy(dtype=float)
    rows = []
    for t in range(first_feature_index(months), len(df)):
        feats = {k: float(v[0]) for k, v in _features_at(revenue, months, t).items()}
        feats["month_date"] = months[t]
        feats[TARGET] = np.log(revenue[t]) - np.log(revenue[t - 12])
        rows.append(feats)
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# 4. Modelos — mismas features, mismo split
# ---------------------------------------------------------------------------

def make_models(n_estimators_rf: int = 500, n_estimators_xgb: int = 300) -> dict[str, RegressorMixin]:
    """Random Forest (scikit-learn) y XGBoost (vía su API compatible con scikit-learn).

    Random Forest: promedia árboles profundos entrenados en muestras bootstrap. Cada árbol
    tiene mucha varianza; el promedio la reduce. Con ~70 filas de entrenamiento es robusto,
    casi no necesita ajuste y le cuesta mucho sobreajustar de forma catastrófica.

    XGBoost: suma árboles poco profundos, cada uno corrige el error de los anteriores
    (boosting). Suele ganar con muchos datos y relaciones sutiles, pero con pocas filas
    es más sensible a hiperparámetros y puede sobreajustar si no se regulariza. Por eso
    profundidad 2, learning rate bajo, submuestreo y regularización L2.
    """
    return {
        "random_forest": RandomForestRegressor(
            n_estimators=n_estimators_rf,
            min_samples_leaf=3,
            max_features=0.5,
            random_state=SEED,
            n_jobs=-1,
        ),
        "xgboost": XGBRegressor(
            n_estimators=n_estimators_xgb,
            max_depth=2,
            learning_rate=0.03,
            subsample=0.8,
            colsample_bytree=0.8,
            reg_lambda=5.0,
            min_child_weight=3,
            random_state=SEED,
            n_jobs=1,
        ),
    }


def out_of_fold_residuals(model: RegressorMixin, frame: pd.DataFrame, n_splits: int = 4) -> np.ndarray:
    """Residuos (real - predicho, en escala de g) de validación cruzada TEMPORAL dentro del train.

    Cada pliegue entrena con los años anteriores y predice el año siguiente (test_size=12),
    así que todos los residuos son de meses que ese modelo no vio. Devuelve la serie en orden
    temporal (n_splits * 12 valores) para remuestrear por bloques.
    """
    X, y = frame[FEATURE_COLUMNS], frame[TARGET].to_numpy()
    residuals = []
    for tr, va in TimeSeriesSplit(n_splits=n_splits, test_size=12).split(X):
        fold = clone(model).fit(X.iloc[tr], y[tr])
        residuals.append(y[va] - fold.predict(X.iloc[va]))
    return np.concatenate(residuals)


# ---------------------------------------------------------------------------
# 5. Predicción recursiva + banda de variabilidad
# ---------------------------------------------------------------------------

def recursive_forecast(
    model: RegressorMixin,
    history: pd.DataFrame,
    horizon_months: pd.DatetimeIndex,
    noise: np.ndarray | None = None,
) -> np.ndarray:
    """Predice `horizon_months` uno a uno alimentando la recursión con sus propias predicciones.

    `history` es SOLO el train. Los valores reales del test no se leen nunca. `noise`
    (n_trayectorias x horizonte, en escala de g) se suma a cada paso para simular
    escenarios; sin ruido es la predicción puntual. Devuelve (n_trayectorias x horizonte) en EUR.
    """
    n_paths = 1 if noise is None else noise.shape[0]
    months = pd.DatetimeIndex(history["month"]).append(horizon_months)
    n_hist = len(history)
    revenue = np.empty((n_paths, len(months)))
    revenue[:, :n_hist] = history["revenue_eur"].to_numpy(dtype=float)
    for step in range(len(horizon_months)):
        t = n_hist + step
        X = pd.DataFrame(_features_at(revenue, months, t))[FEATURE_COLUMNS]
        g_hat = model.predict(X)
        if noise is not None:
            g_hat = g_hat + noise[:, step]
        revenue[:, t] = revenue[:, t - 12] * np.exp(g_hat)
    return revenue[:, n_hist:]


def simulate_paths(
    model: RegressorMixin,
    history: pd.DataFrame,
    horizon_months: pd.DatetimeIndex,
    residuals: np.ndarray,
    n_simulations: int = N_SIMULATIONS,
    block: int = 12,
    seed: int = SEED,
) -> np.ndarray:
    """Escenarios Monte Carlo: bootstrap por bloques de los residuos fuera de muestra.

    Por qué bloques de 12 meses: el crecimiento real es común a todo un año (si el modelo se
    equivoca en el crecimiento de 2025, se equivoca en los 12 meses en la misma dirección).
    Remuestrear residuos sueltos fingiría que esos errores se cancelan y daría una banda
    demasiado estrecha. Los errores se acumulan solos al pasar por la recursión.
    """
    rng = np.random.default_rng(seed)
    horizon = len(horizon_months)
    n_blocks = int(np.ceil(horizon / block))
    starts = rng.integers(0, len(residuals) - block + 1, size=(n_simulations, n_blocks))
    noise = np.stack([np.concatenate([residuals[s:s + block] for s in row])[:horizon] for row in starts])
    return recursive_forecast(model, history, horizon_months, noise=noise)


# ---------------------------------------------------------------------------
# 6. Métricas
# ---------------------------------------------------------------------------

def normalized_gini(actual: np.ndarray, predicted: np.ndarray) -> float:
    """Gini normalizado para regresión: ¿ordena el modelo los meses igual que la realidad?

    1 = ordena los meses de mayor a menor ingreso exactamente como ocurrió; 0 = como ordenar
    al azar. No mira cuánto se equivoca en euros, solo si distingue meses altos de bajos.
    """
    def gini(a, p):
        order = np.lexsort((np.arange(len(a)), -np.asarray(p)))
        a_sorted = np.asarray(a, dtype=float)[order]
        cum = np.cumsum(a_sorted) / a_sorted.sum()
        return cum.sum() / len(a) - (len(a) + 1) / (2 * len(a))
    return float(gini(actual, predicted) / gini(actual, actual))


def psi(expected: np.ndarray, actual: np.ndarray, n_bins: int = 5, eps: float = 1e-4) -> float:
    """Population Stability Index entre una distribución de referencia y otra.

    Cortes por cuantiles de `expected`. Con solo 24 meses de prueba se usan 5 tramos (≈5 meses
    por tramo); con 10 tramos cada uno tendría 2-3 meses y el índice sería puro ruido.
    Lectura habitual: < 0.10 estable, 0.10-0.25 cambio moderado, > 0.25 cambio significativo.
    """
    edges = np.quantile(expected, np.linspace(0, 1, n_bins + 1))
    edges[0], edges[-1] = -np.inf, np.inf
    e = np.histogram(expected, edges)[0] / len(expected) + eps
    a = np.histogram(actual, edges)[0] / len(actual) + eps
    return float(np.sum((a - e) * np.log(a / e)))


def forecast_metrics(actual: np.ndarray, predicted: np.ndarray, lower: np.ndarray, upper: np.ndarray) -> dict:
    mse = mean_squared_error(actual, predicted)
    rmse = float(np.sqrt(mse))
    mean_revenue = float(np.mean(actual))
    return {
        "mse_eur2": float(mse),
        "rmse_eur": rmse,
        "rmse_pct_of_mean_revenue": 100 * rmse / mean_revenue,
        "mae_eur": float(mean_absolute_error(actual, predicted)),
        "mape_pct": 100 * float(mean_absolute_percentage_error(actual, predicted)),
        "r2": float(r2_score(actual, predicted)),
        "gini_normalized": normalized_gini(actual, predicted),
        "psi_prediction_vs_actual": psi(actual, predicted),
        "band_coverage_pct": 100 * float(np.mean((actual >= lower) & (actual <= upper))),
        "mean_band_width_pct": 100 * float(np.mean((upper - lower) / predicted)),
        "total_24m_error_pct": 100 * float((predicted.sum() - actual.sum()) / actual.sum()),
    }


def seasonal_index(df: pd.DataFrame) -> np.ndarray:
    """Revenue de cada mes / media de su año natural: la estacionalidad sin la tendencia."""
    year_mean = df.groupby(df["month"].dt.year)["revenue_eur"].transform("mean")
    return (df["revenue_eur"] / year_mean).to_numpy()


def drift_report(train: pd.DataFrame, test: pd.DataFrame) -> dict:
    """PSI train (2016-2023) vs test (2024-2025) por variable.

    El revenue y los envíos en bruto darán PSI alto POR DISEÑO: con un 6% de crecimiento
    anual, 2024-2025 cae casi entero en el tramo superior del histórico. Eso no es una
    anomalía, es la tendencia. Las versiones sin tendencia (índice estacional y crecimiento
    interanual) son las que dicen si el comportamiento del negocio cambió.
    """
    full = pd.concat([train, test], ignore_index=True)
    yoy = np.log(full["revenue_eur"]).diff(12).to_numpy()
    n_train = len(train)
    s_idx = seasonal_index(full)
    return {
        "revenue_eur": psi(train["revenue_eur"], test["revenue_eur"]),
        "shipments_processed": psi(train["shipments_processed"], test["shipments_processed"]),
        "avg_revenue_per_shipment_eur": psi(train["avg_revenue_per_shipment_eur"], test["avg_revenue_per_shipment_eur"]),
        "seasonal_index (sin tendencia)": psi(s_idx[:n_train], s_idx[n_train:]),
        "yoy_log_growth (sin tendencia)": psi(yoy[12:n_train], yoy[n_train:]),
    }


# ---------------------------------------------------------------------------
# 7. Orquestación y visualización
# ---------------------------------------------------------------------------

@dataclass
class ModelResult:
    name: str
    point: np.ndarray
    lower: np.ndarray
    upper: np.ndarray
    metrics: dict
    in_sample_mape_pct: float
    cv_mape_pct: float


def evaluate_model(name: str, model: RegressorMixin, train: pd.DataFrame, test: pd.DataFrame) -> ModelResult:
    frame = build_feature_frame(train)                       # SOLO train: el test no existe aquí
    X, y = frame[FEATURE_COLUMNS], frame[TARGET].to_numpy()
    residuals = out_of_fold_residuals(model, frame)
    model.fit(X, y)

    horizon = pd.DatetimeIndex(test["month"])
    point = recursive_forecast(model, train, horizon)[0]
    paths = simulate_paths(model, train, horizon, residuals)
    lower, upper = np.percentile(paths, BAND, axis=0)

    # Error dentro de muestra vs fuera de muestra: si el primero es mucho menor, el modelo memoriza.
    train_rev = train["revenue_eur"].to_numpy()[-len(frame):]
    lag12 = train["revenue_eur"].to_numpy()[-len(frame) - 12:-12]
    in_sample = 100 * mean_absolute_percentage_error(train_rev, lag12 * np.exp(model.predict(X)))
    # residuo r = log(real) - log(pred)  =>  |real - pred| / real = |1 - exp(-r)|
    cv_mape = 100 * float(np.mean(np.abs(1 - np.exp(-residuals))))

    actual = test["revenue_eur"].to_numpy()
    return ModelResult(name, point, lower, upper, forecast_metrics(actual, point, lower, upper),
                       float(in_sample), cv_mape)


def seasonal_naive_forecast(train: pd.DataFrame, horizon: int) -> np.ndarray:
    """Referencia mínima: mismo mes del año anterior x crecimiento medio del train. Recursiva también.

    Si un modelo de ML no mejora esto, no aporta nada que Finanzas no pueda hacer en una hoja de cálculo.
    """
    rev = train["revenue_eur"].to_numpy(dtype=float)
    drift = float(np.mean(np.log(rev[12:]) - np.log(rev[:-12])))
    series = list(rev)
    for _ in range(horizon):
        series.append(series[-12] * np.exp(drift))
    return np.array(series[len(rev):])


def plot_forecast(train: pd.DataFrame, test: pd.DataFrame, results: list[ModelResult], path: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter

    ink, ink_2, grid = "#191919", "#666666", "#e6e6e6"
    colors = {"random_forest": "#257de0", "xgboost": "#f47230"}     # slots 1-2 de la paleta validada
    labels = {"random_forest": "Random Forest", "xgboost": "XGBoost"}

    context = train.tail(24)
    fig, axes = plt.subplots(len(results), 1, figsize=(11, 4.2 * len(results)), sharex=True, sharey=True)
    for ax, res in zip(np.atleast_1d(axes), results):
        c = colors[res.name]
        ax.fill_between(test["month"], res.lower / 1e6, res.upper / 1e6, color=c, alpha=0.18, lw=0,
                        label=f"Banda {BAND[1] - BAND[0]}% (escenarios Monte Carlo)")
        ax.plot(context["month"], context["revenue_eur"] / 1e6, color=ink_2, lw=1.5, label="Real (entrenamiento)")
        ax.plot(test["month"], test["revenue_eur"] / 1e6, color=ink, lw=2, marker="o", ms=4, label="Real (prueba)")
        ax.plot(test["month"], res.point / 1e6, color=c, lw=2, label=f"Predicción {labels[res.name]}")
        ax.axvline(test["month"].iloc[0], color=ink_2, lw=1, ls="--")
        ax.text(test["month"].iloc[0], 0.98, "  inicio de la prueba: el modelo no ve estos meses",
                transform=ax.get_xaxis_transform(), va="top", fontsize=9, color=ink_2)
        m = res.metrics
        ax.set_title(f"{labels[res.name]} — MAPE {m['mape_pct']:.1f}% · "
                     f"meses reales dentro de la banda: {m['band_coverage_pct']:.0f}%",
                     loc="left", fontsize=11, color=ink)
        ax.grid(axis="y", color=grid, lw=0.8)
        ax.set_axisbelow(True)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        ax.spines["left"].set_color(grid)
        ax.spines["bottom"].set_color(ink_2)
        ax.tick_params(colors=ink_2, labelsize=9)
        ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:.1f} M€"))
        ax.legend(loc="upper left", bbox_to_anchor=(0, 0.92), frameon=False, fontsize=9, labelcolor=ink)
    fig.suptitle("TrackFlow — ingresos mensuales consolidados: predicción recursiva 2024-2025 vs real",
                 x=0.01, ha="left", fontsize=13, color=ink)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=150, facecolor="white")
    plt.close(fig)


def run(data: Path = DEFAULT_DATA, out: Path = DEFAULT_OUT) -> dict:
    df = load_sales(data)
    train, test = split_train_test(df)
    print(f"Train: {train['month'].min():%Y-%m} a {train['month'].max():%Y-%m} ({len(train)} meses)")
    print(f"Test:  {test['month'].min():%Y-%m} a {test['month'].max():%Y-%m} ({len(test)} meses)")

    results = [evaluate_model(name, model, train, test) for name, model in make_models().items()]
    actual = test["revenue_eur"].to_numpy()
    naive = seasonal_naive_forecast(train, len(test))
    naive_metrics = {
        "mse_eur2": float(mean_squared_error(actual, naive)),
        "rmse_pct_of_mean_revenue": 100 * float(np.sqrt(mean_squared_error(actual, naive)) / actual.mean()),
        "mape_pct": 100 * float(mean_absolute_percentage_error(actual, naive)),
        "r2": float(r2_score(actual, naive)),
        "gini_normalized": normalized_gini(actual, naive),
    }

    report = {
        "split": {"train": [f"{train['month'].min():%Y-%m}", f"{train['month'].max():%Y-%m}", len(train)],
                  "test": [f"{test['month'].min():%Y-%m}", f"{test['month'].max():%Y-%m}", len(test)]},
        "mean_monthly_revenue_test_eur": float(actual.mean()),
        "models": {r.name: {**r.metrics, "in_sample_mape_pct": r.in_sample_mape_pct, "cv_mape_pct": r.cv_mape_pct}
                   for r in results},
        "seasonal_naive_baseline": naive_metrics,
        "psi_train_vs_test": drift_report(train, test),
    }

    out.mkdir(parents=True, exist_ok=True)
    forecast = pd.DataFrame({"month": test["month"].dt.strftime("%Y-%m"), "actual_eur": actual,
                             "seasonal_naive_eur": naive})
    for r in results:
        forecast[f"{r.name}_pred_eur"] = r.point
        forecast[f"{r.name}_p{BAND[0]}_eur"] = r.lower
        forecast[f"{r.name}_p{BAND[1]}_eur"] = r.upper
    forecast.round(2).to_csv(out / "forecast_test.csv", index=False)
    (out / "metrics.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    plot_forecast(train, test, results, out / "forecast_test.png")

    print(json.dumps(report, indent=2, ensure_ascii=False))
    print(f"\nSalidas en {out}")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    run(args.data, args.out)


if __name__ == "__main__":
    main()
