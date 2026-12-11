# Reporte técnico — evaluación del modelo de predicción de ventas (hito 23)

**Modelo evaluado:** Random Forest de [scripts/sales_forecast.py](../../scripts/sales_forecast.py), que
predice `revenue_eur` (fila `consolidated` de `data/raw/trackflow_sales.csv`) para los próximos
12-24 meses. Se incluye XGBoost como comparación.
**Especificación:** CONTEXT-13 (briefing de TrackFlow).
**Evaluación:** [scripts/evaluate_sales_forecast.py](../../scripts/evaluate_sales_forecast.py),
solo con el set de entrenamiento 2016-01 … 2023-12. El test 2024-2025 no se usa para nada de lo que
se decide aquí.

```sh
uv run python scripts/evaluate_sales_forecast.py
uv run pytest tests/pipelines/test_sales_forecast_evaluation.py
```

---

## Respuesta corta a las tres preguntas

| Pregunta | Respuesta |
|---|---|
| ¿Underfitting, overfitting o bien ajustado? | **Random Forest: bien ajustado.** Su error de entrenamiento (2,3-2,7%) está justo por debajo del ruido irreducible del dato (≈2,9%), y la validación converge y se estabiliza en ~3,5%. Regularizarlo más empeora la validación, así que no sobreajusta. **XGBoost: overfitting** (entrena al 0,6-1,6%, muy por debajo del ruido, y valida con mucha dispersión). |
| ¿Qué tan estable es? | RMSE de validación **4,66 ± 1,79%** en los 5 folds. Sin el primer fold, que tiene solo 3 años de historia: **3,91 ± 0,65%** (2020-2023). Es estable a partir de ~5 años de historia (36 filas con features) e inestable por debajo, porque no ha visto todavía la alternancia de crecimiento 3%/9% del negocio. |
| ¿Acción correctiva concreta? | **Cambiar el ancla del objetivo:** dejar de reconstruir la predicción desde el mismo mes del año anterior (`r_{t-12}`) y usar la *media del año anterior × el índice estacional medio del mes*. El ancla actual mete en cada predicción el ruido de un solo mes de hace un año, y es el error que queda entre la validación y el ruido irreducible. En la validación cruzada baja el RMSE de **3,91 ± 0,65% a 3,24 ± 0,33%** y la brecha train-validación de 1,4 a 0,5 puntos. |

---

## 1. Diseño de la validación cruzada temporal

### 1.1 Folds

`TimeSeriesSplit(n_splits=5, test_size=12)` sobre los 96 meses del train, ordenados. La ventana
de entrenamiento crece en cada fold y la validación es siempre el año natural siguiente:

| Fold | Entrenamiento (historia) | Filas con features* | Validación |
|---|---|---|---|
| 1 | 2016-01 … 2018-12 (36 meses) | 12 | 2019 |
| 2 | 2016-01 … 2019-12 (48 meses) | 24 | 2020 |
| 3 | 2016-01 … 2020-12 (60 meses) | 36 | 2021 |
| 4 | 2016-01 … 2021-12 (72 meses) | 48 | 2022 |
| 5 | 2016-01 … 2022-12 (84 meses) | 60 | 2023 |

\* Los dos primeros años de cada historia no generan filas de entrenamiento. Sirven para calcular
el crecimiento interanual y `prev_year_growth`, que necesita dos años naturales completos.

**Por qué folds de 12 meses.** Cada fold contiene un Black Friday/Navidad (+25-35%) y un febrero
(−10-15%), así que los errores de los folds se pueden comparar entre sí. Con folds de 6 meses, un
fold de noviembre-diciembre y otro de marzo-agosto medirían cosas distintas.

**Por qué validar con predicción recursiva.** Desde el último mes de entrenamiento, el modelo
predice los 12 meses siguientes usando sus propias predicciones como historia, igual que en el
test 2024-2025 y que cuando Thomas pida «los próximos meses». Además, comprobé que la predicción a
un paso (con los lags reales) da casi el mismo error (por ejemplo, 2023: 3,78% a un paso frente a
3,52% recursivo). La brecha que se analiza abajo no viene del horizonte.

### 1.2 El orden cronológico se verifica explícitamente

`assert_chronological` se ejecuta en cada corrida del script, no solo en los tests, y falla si:
los meses no están ordenados o se repiten; los índices de algún fold no son consecutivos y
crecientes; la validación no empieza justo después del entrenamiento; la validación de un fold no
es posterior a la del fold anterior; o algún mes de entrenamiento es posterior a uno de
validación. No se usa `shuffle` en ningún punto.

El test [tests/pipelines/test_sales_forecast_evaluation.py](../../tests/pipelines/test_sales_forecast_evaluation.py)
comprueba que **ningún índice de un fold posterior aparece antes que uno de un fold anterior**, y
también que se rechazan un orden barajado, unos índices permutados y unos folds invertidos o
solapados.

### 1.3 Sin fuga de features de lag/rolling entre folds

El riesgo que señala el checklist es real en este modelo: si `yoy_roll_mean_12` o
`seasonal_index_lag_12` se calculasen una vez sobre la serie completa y después se dividiera, las
filas de validación tendrían lags con valores reales del propio fold de validación. Las tres
barreras:

1. **Las features de cada fold se construyen solo con la historia de ese fold**
   (`build_feature_frame(train.iloc[tr])`), nunca con la serie completa.
2. **Las features de validación salen de las predicciones**, no de los valores reales: la
   predicción recursiva parte del último mes de entrenamiento. Ningún `revenue_eur` real de la
   validación entra en ninguna feature.
3. **Cada feature del mes t usa solo meses anteriores a t** (`r[:, :t]` en `_features_at`).

`verify_no_feature_leak` lo comprueba en cada corrida: las features de entrenamiento de cada fold
son idénticas a las que saldrían de la serie completa. Si alguna feature mirase hacia delante (por
ejemplo, una media rodante centrada), las filas pegadas al límite del fold cambiarían. Los tests
añaden dos comprobaciones: multiplicar por 10 el año de validación y todo lo posterior no cambia
las features ni las métricas de entrenamiento del fold, y sustituir los valores reales de
validación por 1 € no cambia ni un céntimo la predicción.

---

## 2. Resultados de la validación cruzada (MAE y RMSE)

### 2.1 Random Forest, por fold

| Validación | Filas | MAE train | RMSE train | MAE validación | RMSE validación | RMSE val. (% ingreso medio) |
|---|---|---|---|---|---|---|
| 2019 | 12 | 10 957 € | 13 418 € | 63 172 € | 73 458 € | 7,69% |
| 2020 | 24 | 19 758 € | 24 324 € | 39 302 € | 47 429 € | 4,83% |
| 2021 | 36 | 20 357 € | 24 755 € | 29 103 € | 35 725 € | 3,37% |
| 2022 | 48 | 19 063 € | 23 326 € | 35 378 € | 42 617 € | 3,91% |
| 2023 | 60 | 18 435 € | 22 915 € | 36 790 € | 42 328 € | 3,52% |

### 2.2 Media ± desviación estándar entre folds

Desviación estándar muestral (ddof=1). Los porcentajes son sobre el ingreso mensual medio de cada
fold: el negocio crece ~6% al año (de 955 k€/mes en 2019 a 1,20 M€/mes en 2023), y en euros los
folds recientes parecerían peores solo por ser más grandes.

| | MAE train | RMSE train | MAE validación | RMSE validación |
|---|---|---|---|---|
| **Random Forest, 5 folds** | 17 714 ± 3 846 € (1,88 ± 0,38%) | 21 748 ± 4 715 € (2,31 ± 0,46%) | 40 749 ± 13 087 € (3,93 ± 1,57%) | **48 311 ± 14 661 € (4,66 ± 1,79%)** |
| Random Forest, folds 2020-2023 | 19 403 ± 834 € (2,04 ± 0,15%) | 23 830 ± 854 € (2,51 ± 0,17%) | 35 143 ± 4 342 € (3,26 ± 0,53%) | **42 025 ± 4 807 € (3,91 ± 0,65%)** |
| XGBoost, 5 folds | 8 082 ± 3 127 € (0,85 ± 0,30%) | 10 706 ± 3 947 € (1,13 ± 0,37%) | 51 696 ± 17 590 € (5,00 ± 2,03%) | 59 961 ± 20 031 € (5,81 ± 2,34%) |
| XGBoost, folds 2020-2023 | 9 160 ± 2 302 € (0,96 ± 0,21%) | 12 042 ± 2 977 € (1,26 ± 0,27%) | 48 292 ± 18 311 € (4,54 ± 2,02%) | 55 873 ± 20 581 € (5,26 ± 2,30%) |

La cifra oficial es la de los 5 folds. La de 2020-2023 se da aparte porque el fold de 2019 tiene
una causa propia y conocida (§4.2), y mezclarlo esconde lo estable que es el modelo con historia
suficiente.

**Consistencia con el test.** El RMSE del Random Forest en el test 2024-2025, calculado en el
hito sin mirar nada de esta evaluación, es 3,83%: cae dentro de 3,91 ± 0,65%. La validación
cruzada predice bien lo que pasa con datos nuevos.

---

## 3. Curva de aprendizaje

![Curva de aprendizaje](sales_forecast_learning_curve.png)

`data/eval/sales_forecast_learning_curve.png`. Los valores están en
[sales_forecast/learning_curve.csv](sales_forecast/learning_curve.csv). Cada punto entrena con la
historia disponible hasta un origen (cada 6 meses, de 36 a 84 meses de historia) y valida con los
12 meses siguientes, predichos de forma recursiva. La línea discontinua es el **ruido irreducible**
estimado (≈2,85% de RMSE): lo que queda en `log(revenue_eur)` al quitar el nivel de cada año y el
perfil estacional medio. Corresponde a la fluctuación de ±5% que describe el CONTEXT-13 §4.

| Filas de entrenamiento | 12 | 18 | 24 | 30 | 36 | 42 | 48 | 54 | 60 |
|---|---|---|---|---|---|---|---|---|---|
| RF, RMSE train | 1,54% | 2,54% | 2,66% | 2,74% | 2,64% | 2,51% | 2,41% | 2,36% | 2,31% |
| RF, RMSE validación | 7,69% | 5,12% | 4,83% | 3,73% | 3,37% | 3,99% | 3,91% | 3,46% | 3,52% |
| XGB, RMSE train | 0,61% | 1,07% | 0,93% | 1,06% | 1,20% | 1,29% | 1,33% | 1,40% | 1,57% |
| XGB, RMSE validación | 7,99% | 4,20% | 8,37% | 3,67% | 3,37% | 4,62% | 5,62% | 3,70% | 3,67% |

### Cómo se lee

**Random Forest.**
- **El error de entrenamiento** empieza muy bajo con 12 filas (1,5%: con tan pocas filas, memoriza),
  sube enseguida a ~2,5-2,7% y se queda ahí, **justo por debajo del ruido irreducible**. Un modelo
  que memorizase seguiría muy por debajo del ruido. Uno con underfitting quedaría muy por encima.
- **El error de validación** cae de 7,7% a ~3,4-4,0% hasta las 30-36 filas y desde ahí **se
  estabiliza** (3,37 → 3,99 → 3,91 → 3,46 → 3,52%). Seguir añadiendo años ya no lo baja de forma
  apreciable.
- **La brecha final** es de ~1,2 puntos (2,3% frente a 3,5%) y no se cierra con más datos. La
  validación queda ~0,7 puntos por encima del ruido irreducible. Ese resto no se explica por
  capacidad (§4.1): es el ruido que arrastra el diseño del objetivo (§6).

**Es la forma de un modelo bien ajustado:** las dos curvas convergen cerca del ruido
irreducible, con una brecha pequeña y estable. No es underfitting, porque el error de
entrenamiento ya está en el suelo del ruido y no se puede bajar sin memorizar. Tampoco es
overfitting, porque el error de entrenamiento no está muy por debajo del ruido y la validación no
sigue bajando al añadir datos (con overfitting, más datos cerrarían una brecha grande).

**XGBoost.** El error de entrenamiento está entre 0,6% y 1,6%, **entre 2 y 5 veces por debajo del
ruido irreducible**: está aprendiendo el ruido de cada mes concreto. Su validación salta
de 3,4% a 8,4% según qué años vea. Es la forma del overfitting: brecha grande y validación inestable.

---

## 4. Diagnóstico

### 4.1 Random Forest: bien ajustado. La evidencia

| Prueba | Resultado | Qué descarta |
|---|---|---|
| Error de entrenamiento frente al ruido irreducible | 2,31-2,51% frente a ≈2,85% | Underfitting (entrenamiento muy por encima del ruido) y memorización (muy por debajo) |
| Curva de validación | Se estabiliza en ~3,5% desde 30-36 filas | Overfitting que se arreglaría con más datos |
| **Más regularización** (`min_samples_leaf` 3 → 8 → 15) | RMSE de validación 4,66 → 5,08 → 5,50% (y el de entrenamiento sube 2,31 → 3,49 → 4,16%) | **Overfitting:** si el error fuese varianza del modelo, regularizar lo bajaría. Lo sube en los 5 folds. Recortar capacidad lleva al underfitting |
| Más capacidad (XGBoost, boosting) | Validación 5,81 ± 2,34%, peor y más inestable | Underfitting: un modelo más flexible no generaliza mejor, se pasa al otro lado |
| Descomposición del error de validación (2020-2023) | Sesgo del nivel anual entre −1,8% y +1,1%; error de forma mensual de 3,3-3,5% | El error que queda no es de tendencia (el modelo acierta el crecimiento del año): es mes a mes |
| Test 2024-2025 (calculado aparte) | RMSE 3,83%, dentro de 3,91 ± 0,65% | Que la validación cruzada sea optimista |

### 4.2 Estabilidad: depende de cuánta historia hay

- **Con 5 años o más de historia (36 o más filas con features), es estable:** 3,91 ± 0,65% de RMSE,
  con un coeficiente de variación del 17% entre folds. Los cuatro folds de 2020-2023 están entre
  3,37% y 4,83%.
- **Con 3 años de historia (fold 2019, 12 filas), falla:** 7,69%. La causa es concreta. Esas 12
  filas son de un solo año (2018, que creció un 1,8%), así que el modelo nunca vio la **alternancia
  de crecimiento** del CONTEXT-13 §4 (años de ~9% seguidos de años de ~3%). Predijo para 2019 un
  crecimiento del 2,5% y 2019 creció un 9,4%: un sesgo de nivel del +6,5% en los 12 meses. No es
  ruido: le falta una fase completa del ciclo.
- **XGBoost es inestable incluso con historia:** 5,26 ± 2,30% en 2020-2023, con un fold de 3,37% y
  otro de 8,37%, que confirma el overfitting.

Para TrackFlow, que tiene 8 años de train, el modelo de producción está en la zona estable. Pero
deja una regla de uso: **no reentrenar ni usar el modelo con menos de ~5 años de historia
mensual** (por ejemplo, para un mercado nuevo por separado), porque necesita al menos un año
«alto» y uno «bajo» en sus filas de entrenamiento.

---

## 5. Métricas: MAE frente a RMSE

| | Random Forest (folds 2020-2023) | Qué mide |
|---|---|---|
| MAE validación | 35 143 ± 4 342 € (3,26%) | El error medio de un mes, en euros. Todos los errores pesan igual |
| RMSE validación | 42 025 ± 4 807 € (3,91%) | La raíz del error cuadrático medio. Un error doble pesa cuatro veces |

El RMSE es mayor que el MAE (relación 1,20) porque los errores no son todos iguales: hay meses con
fallos de más de 100 k€ (por ejemplo, marzo de 2019, +118 k€, y noviembre de 2019, +107 k€).

### Métrica principal: RMSE

**El RMSE refleja mejor el coste de negocio de los errores de TrackFlow**, por tres razones del
briefing:

1. **El coste del error no es lineal.** TrackFlow factura por volumen de envíos, y Ana (Almacén)
   y Carlos (Carriers) dimensionan personal y capacidad de transporte con la previsión. Un desvío
   de 20-30 k€ (unos 1 500-2 000 envíos a ~15 €/envío) lo absorbe el margen operativo habitual.
   Uno de 100 k€ (unos 7 000 envíos) obliga a horas extra, a carriers *spot* con tarifa premium o
   deja pedidos sin salir. Eso pasa sobre todo en noviembre-diciembre, cuando el volumen ya está
   un 25-35% por encima de la media y no queda holgura. Un error doble cuesta más del doble, que es
   justo lo que mide el RMSE. El MAE trataría diez errores de 10 k€ igual que uno de 100 k€, y para
   el almacén no son lo mismo.
2. **Lo que el CEO quiere evitar son los errores grandes.** El briefing pide distinguir «un mes de
   temporada baja normal (por ejemplo, febrero)» de «una caída atípica que amerite investigación».
   Un error pequeño no confunde nada. Uno grande hace que un febrero normal parezca una caída (falsa
   alarma) o esconde una caída real. El RMSE castiga exactamente esos errores grandes.
3. **Es la misma familia que pide el briefing.** El CONTEXT-13 §3 pide el MSE en EUR² y como
   porcentaje del ingreso mensual medio «para que Thomas y Ana puedan interpretarlo directamente».
   El RMSE es la raíz del MSE: penaliza igual, pero vuelve a euros. Se reporta en € y en % del
   ingreso medio, como pide el briefing.

**El MAE se sigue reportando** como métrica de comunicación: «en un mes típico nos desviamos unos
35 000 €» es una frase que Thomas entiende sin explicación. Pero para comparar modelos y decidir
la acción correctiva se usa el RMSE.

---

## 6. Acción correctiva: cambiar el ancla del objetivo

### 6.1 El problema, con la causa raíz

El modelo no predice euros: predice el crecimiento interanual `g_t = log(r_t) − log(r_{t−12})` y
reconstruye `r̂_t = r_{t−12} · exp(ĝ_t)`. Si cada mes es `r_t = nivel del año × estacional del mes ×
(1 + ε_t)`, con ε el ruido mensual (σ ≈ 2,85%), entonces:

```
g_t = crecimiento anual + ε_t − ε_{t−12}
```

**El objetivo lleva dos ruidos: el de este mes y el del mismo mes del año anterior.** El primero es
irreducible. El segundo ya se conoce al predecir, pero el modelo tiene que «deshacerlo» a partir de
`seasonal_index_lag_12` con solo 60 filas, y lo consigue solo a medias. Es la segunda feature más
importante del Random Forest (25% de la importancia), precisamente porque intenta corregir ese
ruido. Lo que no corrige pasa entero a la predicción, porque la reconstrucción parte de `r_{t−12}`,
un único mes con su propio ±5%.

Los números encajan con esta explicación:

- Si el modelo ignorase `ε_{t−12}`, el error mensual sería ≈ √2 × 2,85% ≈ 4,0%. Si lo corrigiese
  del todo, ≈ 2,85%. El error de forma medido en validación (3,3-3,5%) está entre los dos.
- El sesgo de nivel anual es pequeño (−1,8% a +1,1%): el modelo acierta el crecimiento del año. El
  error está en la forma mes a mes.
- Ni la regularización (§4.1) ni más datos lo arreglan: la curva de validación ya está estable, y
  cada año nuevo trae su propio `ε_{t−12}`.

### 6.2 La acción

En `scripts/sales_forecast.py`, sustituir el ancla `r_{t−12}` por un **ancla suavizada**:

```
B_t = (ingreso medio del año natural anterior) × (índice estacional medio del mes m,
       promediado sobre todos los años completos anteriores)
objetivo: h_t = log(r_t / B_t)          reconstrucción: r̂_t = B_t · exp(ĥ_t)
```

`B_t` promedia 12 meses para el nivel y varios años para la estacionalidad, así que casi no lleva
ruido: el objetivo pasa a ser `crecimiento + ε_t`, con un solo ruido. El modelo ya no tiene que
deshacer el ruido del año anterior, y las features se reducen a las que explican el crecimiento y
el calendario: `month`, `is_peak_season`, `is_february`, `prev_year_growth`, `yoy_roll_mean_12`.
Sigue siendo causal: `B_t` solo usa años naturales completos anteriores a t, y en la recursión los
toma de las predicciones.

### 6.3 Evidencia (solo validación cruzada, mismos folds y mismo Random Forest)

Implementado como experimento en `smoothed_anchor_score` (`scripts/evaluate_sales_forecast.py`):

| Fold | RMSE train actual → ancla suavizada | RMSE validación actual → ancla suavizada |
|---|---|---|
| 2019 | 1,54% → 2,40% | 7,69% → 7,20% |
| 2020 | 2,66% → 3,01% | 4,83% → **2,90%** |
| 2021 | 2,64% → 2,78% | 3,37% → 3,65% |
| 2022 | 2,41% → 2,71% | 3,91% → **3,06%** |
| 2023 | 2,31% → 2,60% | 3,52% → **3,35%** |
| **2020-2023, media ± std** | 2,51 ± 0,17% → 2,78 ± 0,17% | **3,91 ± 0,65% → 3,24 ± 0,33%** |
| En euros (2020-2023) | | RMSE 42 025 ± 4 807 € → 35 192 ± 5 374 €; MAE 35 143 € → 29 961 € |

- **El RMSE de validación baja un 17%** y queda a solo 0,4 puntos del ruido irreducible.
- **La desviación entre folds se reduce a la mitad** (0,65 → 0,33): el modelo es más estable.
- **La brecha train-validación pasa de 1,4 a 0,5 puntos.** El error de entrenamiento sube a 2,6-3,0%,
  justo en el ruido irreducible: el modelo deja de ajustar ruido que no puede generalizar, que es
  lo que se espera si el diagnóstico es correcto.
- El fold de 2021 empeora un poco (3,37 → 3,65%) y el de 2019 sigue alto (7,20%): el ancla no
  resuelve la falta de historia del §4.2, que es otro problema y tiene otra regla.

### 6.4 Por qué no las acciones genéricas

| Acción genérica | Por qué no en este caso |
|---|---|
| «Agregar más datos» | La curva de validación está estable desde 36 filas. Cada año nuevo trae su propio ruido en `r_{t−12}`, así que con 20 años el error de forma seguiría en ~3,4% |
| «Aumentar la complejidad» | Probado: XGBoost entrena por debajo del ruido y valida peor (5,81 ± 2,34%) |
| «Regularizar más» | Probado: `min_samples_leaf` 8 y 15 empeoran la validación en los 5 folds |
| «Ajustar hiperparámetros» | El error no es de capacidad, y con 60 filas ajustarlos con validación cruzada sobreajustaría la propia selección |

### 6.5 Cómo adoptarla sin contaminar el test

1. Cambiar el objetivo y la reconstrucción en `scripts/sales_forecast.py` (`build_feature_frame`,
   `recursive_forecast`, `FEATURE_COLUMNS`), y recalcular la banda de variabilidad con los nuevos
   residuos fuera de muestra.
2. Volver a pasar esta evaluación y confirmar el RMSE de los folds 2020-2023 (≈3,2%).
3. Solo entonces, evaluar **una vez** en el test 2024-2025 y reportar el resultado, sea cual sea.
   Si se iterase el diseño mirando el test, el 3,83% actual dejaría de ser comparable.

Este hito no aplica el cambio: el modelo de `sales_forecast.py` y sus resultados del README siguen
siendo los del Random Forest original. Es una propuesta respaldada por el experimento, pendiente de
aprobación.

---

## 7. Limitaciones

- **Pocos folds y cortos.** Cinco años de validación y 12 meses por fold: la desviación estándar
  entre folds es en sí misma una estimación con mucho ruido (cada fold es un año distinto del ciclo
  3%/9%).
- **Ruido irreducible estimado** con una regresión de efectos de año y mes sobre el propio train.
  Es una aproximación (asume estacionalidad fija), coherente con el ±5% del CONTEXT-13 §4.
- **Dataset sintético** (`random_state=42`) con patrones limpios. Con datos reales podría haber
  rupturas (un cliente grande que entra o sale) que ni la validación cruzada ni el PSI de estas
  variables detectan de antemano.
- **No se puede medir la mezcla Los Ángeles / Zaragoza** (60/40 de referencia): el dataset solo
  trae la fila `consolidated`.

## 8. Archivos

| Archivo | Contenido |
|---|---|
| [scripts/evaluate_sales_forecast.py](../../scripts/evaluate_sales_forecast.py) | Folds temporales, verificación de orden y de fuga, métricas, curva, experimentos |
| [tests/pipelines/test_sales_forecast_evaluation.py](../../tests/pipelines/test_sales_forecast_evaluation.py) | 14 tests: orden cronológico de los folds, sin fuga entre folds, métricas |
| [sales_forecast_learning_curve.png](sales_forecast_learning_curve.png) | Curva de aprendizaje |
| [sales_forecast/cv_folds.csv](sales_forecast/cv_folds.csv) | MAE y RMSE (€ y %) por fold y modelo |
| [sales_forecast/learning_curve.csv](sales_forecast/learning_curve.csv) | Datos de la curva (vista de tabla de la gráfica) |
| [sales_forecast/evaluation_metrics.json](sales_forecast/evaluation_metrics.json) | Todo lo anterior, más la regularización y el ancla suavizada |
