# `scripts` folder

This folder contains **helper scripts** for the monorepo: development automation, maintenance utilities, repetitive tasks (setup, lint, migrations, data generation, etc.), and internal tooling.

- **Main purpose**: group support tools that do not belong to a specific app, agent, or pipeline but make the team’s work easier.
- **Recommendation**: document each script (what it does, parameters, requirements, usage examples) and keep them reproducible (and safe) across environments.

## Scripts

Run them from the repository root.

- `nightly_export.py` — nightly telemetry job (milestone 21, ticket #DEV-53; `uv run python scripts/nightly_export.py`). For the previous UTC day (or `TARGET_DATE=YYYY-MM-DD`) it exports `telemetry_events` to `data/raw/telemetry_YYYY-MM-DD.csv` if the file does not exist yet (a backup; the pipeline does not read it), launches `data/pipelines/pipeline.py` as a subprocess and records the run in `job_runs` (`services/job_runner`). If another run is `processing` or the day is already `completed`, it exits without doing anything. The `nightly-export` container in `docker-compose.yml` triggers it every day at 02:30 UTC. Details in [hito_21.md](../hito_21.md).
- `sales_forecast.py` — monthly sales forecasting model (milestone 23, CONTEXT-13; `uv run python scripts/sales_forecast.py`). Reads `data/raw/trackflow_sales.csv`, trains on the first 8 years and tests on the last 2, compares Random Forest and XGBoost on the same features, forecasts the 24 test months recursively with a 90% band and writes `metrics.json`, `forecast_test.csv` and `forecast_test.png` to `data/eval/sales_forecast/`. Results and rationale in the [README](../README.md#modelo-de-predicción-de-ventas-hito-23).

> _Spanish version: [README.es.md](./README.es.md)._
- `evaluate_sales_forecast.py` — technical evaluation of the sales model (milestone 23; `uv run python scripts/evaluate_sales_forecast.py`). Training set only (2016-2023): 5-fold temporal cross-validation (expanding window, one calendar year per fold) with checks for chronological order and lag/rolling feature leakage, MAE and RMSE as mean ± std, learning curve (`data/eval/sales_forecast_learning_curve.png`), regularization check and the corrective-action experiment. Diagnosis in [data/eval/evaluation_report.md](../data/eval/evaluation_report.md).
