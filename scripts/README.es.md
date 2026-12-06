# Carpeta `scripts`

Esta carpeta contiene **scripts auxiliares** del monorepo: automatizaciones de desarrollo, utilidades de mantenimiento, tareas repetitivas (setup, lint, migraciones, generación de datos, etc.) y tooling interno.

- **Propósito principal**: agrupar herramientas de soporte que no pertenecen a una app/agente/pipeline específico, pero facilitan el trabajo del equipo.
- **Recomendación**: documenta cada script (qué hace, parámetros, requisitos, ejemplos de uso) y procura que sean reproducibles (y seguros) en distintos entornos.

## Scripts

Se ejecutan desde la raíz del repositorio.

- `analyze.py` — analizador del CSV de incidencias (`uv run python scripts/analyze.py`). Sus reglas de validación están en `packages/shared/incident_validation.py`.
- `seed_incidents.py` — carga el histórico `csv/incidents-trackflow.csv` en el gestor de incidencias (`uv run python scripts/seed_incidents.py`). Valida cada fila con las reglas del analizador, la transforma al modelo del gestor (`packages/shared/incident_model.py`), informa en consola de las filas inválidas sin insertarlas y no duplica registros si se ejecuta varias veces. Con `--no-embeddings` no calcula los embeddings en ese momento (la API los calcula en la primera búsqueda).
- `nightly_export.py` — job nocturno de telemetría (hito 21, ticket #DEV-53; `uv run python scripts/nightly_export.py`). Para el día anterior en UTC (o `TARGET_DATE=YYYY-MM-DD`): exporta `telemetry_events` a `data/raw/telemetry_YYYY-MM-DD.csv` si no existe (backup; el pipeline no lo lee), lanza `data/pipelines/pipeline.py` como subproceso y registra la ejecución en `job_runs` (`services/job_runner`). Si otra ejecución está en `processing` o el día ya está `completed`, termina sin hacer nada. Lo dispara el contenedor `nightly-export` de `docker-compose.yml` cada día a las 02:30 UTC. Detalles en [hito_21.md](../hito_21.md).
- `sales_forecast.py` — modelo de predicción de ventas mensuales (hito 23, CONTEXT-13; `uv run python scripts/sales_forecast.py`). Lee `data/raw/trackflow_sales.csv`, entrena con los 8 primeros años y comprueba con los 2 últimos, compara Random Forest y XGBoost con las mismas features, predice los 24 meses de prueba de forma recursiva con una banda del 90% y escribe `metrics.json`, `forecast_test.csv` y `forecast_test.png` en `data/eval/sales_forecast/`. Resultados y justificación en el [README](../README.md#modelo-de-predicción-de-ventas-hito-23).
- `evaluate_sales_forecast.py` — evaluación técnica del modelo de ventas (hito 23; `uv run python scripts/evaluate_sales_forecast.py`). Solo con el train (2016-2023): validación cruzada temporal de 5 folds (ventana creciente, un año natural por fold) que verifica el orden cronológico y la ausencia de fuga de features de lag/rolling, MAE y RMSE como media ± desviación estándar, curva de aprendizaje (`data/eval/sales_forecast_learning_curve.png`), prueba de regularización y el experimento de la acción correctiva. Diagnóstico en [data/eval/evaluation_report.md](../data/eval/evaluation_report.md).
