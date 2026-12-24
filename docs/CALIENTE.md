# Día real anónimo en caliente (opt-in)

## Regla de seguridad

**planillas del mes intocables; réplicas anónimas solo para entrenamiento; escribir solo en soptraloc**.

El comando no importa clientes HTTP de Drive/Drivetech ni escribe/editar/borra fuentes externas. Lee `dias/FECHA.json` de una réplica dataset_v3 anonimizada y escribe exclusivamente en la DB configurada para soptraloc. La prueba `apps.core.test_fuentes_externas_solo_lectura` fija esa regla mediante AST y casos de mutación. No se copian archivos al repo y no se crean pesos ni promociones de modelos.

## Comportamiento apagado (default)

`SOPTRALOC_CALIENTE` no existe en la configuración entregada y el código sólo lo habilita con el valor exacto `on` (sin distinguir mayúsculas). Sin ese valor:

- `python manage.py trabajar_dia_real` devuelve `activo=false, escrituras=0`;
- no lee dataset, no consulta la DB y no valida siquiera las opciones de fecha;
- el comportamiento del resto del TMS es el actual.

Producción/Render no fue modificado. Quitar la variable o ponerla en `off` desactiva el worker sin migración ni rollback de schema.

## Un ciclo manual, política greedy

Requisitos: réplica con el archivo del día e historia anónima de días anteriores, y roster propio (`Driver.activo=True`, `presente=True`). La ingesta nunca habilita conductores provenientes de la fuente.

```bash
SOPTRALOC_CALIENTE=on \
SOPTRALOC_INGEST_DATASET_V3=/ruta/privada/dataset_v3 \
SOPTRALOC_CEREBRO_POLICY=greedy \
python manage.py trabajar_dia_real --fecha 2026-12-24
```

Sin `--fecha`, toma el día del reloj local. `--ahora ISO-8601` existe para pruebas controladas y corte causal. La activación completa equivale a dos acciones: configurar el entorno y ejecutar el comando. **Activar la variable sola no instala un scheduler ni ejecuta nada.** Flaco-main debe hacer ambas cuando Seba lo autorice; esta rama no agrega cron, systemd, automations ni procesos residentes.

## Un ciclo manual, CerebroPolicy existente

```bash
SOPTRALOC_CALIENTE=on \
SOPTRALOC_INGEST_DATASET_V3=/ruta/privada/dataset_v3 \
SOPTRALOC_CEREBRO_DEMO=on \
SOPTRALOC_CEREBRO_POLICY=cerebro \
SOPTRALOC_CEREBRO_PESOS=/ruta/privada/modelos/pesos.json \
python manage.py trabajar_dia_real --fecha 2026-12-24
```

`CEREBRO_POLICY=cerebro` nunca cae silenciosamente a greedy: exige el flag DEMO y pesos válidos externos. Si DEMO=on y no se define POLICY, Cerebro queda seleccionado por defecto; para conservar greedy con DEMO=on hay que declarar `POLICY=greedy`.

## Qué escribe y cómo se lee

1. Ingesta real anónima separada de simulación: `driver=None` para que la política decida; la asignación humana sólo queda como referencia en metadatos. Los conductores fuente son inactivos/no presentes/excluidos del ML.
2. Corte causal: no persiste recorridos/estadías ni hitos posteriores a `--ahora` (no ve futuro). La ruta previa `entorno='simulacion'` mantiene el replay completo y sus guardas originales.
3. Greedy aplica vía `AssignmentService`; Cerebro aplica el conductor elegido mediante el mismo método transaccional `Programacion.asignar_conductor`.
4. `Programacion.prediccion_ml["caliente"]` conserva entorno, política, elegido, alternativas, motivo y guardas. Ese JSON ya sale por el serializador de programaciones. `RegistroOperacion` guarda la misma entrada bajo `score_por_dimension["caliente"]` para la bitácora legible.
5. Re-pivote: Detector + GuardRails, revalidados dentro de la transacción. EXPO no se mueve, cooldown 15 min, máximo 2 y congelado 45 min. La fuente no trae hora de salida, por lo que se declara `salida_proxy=cita-60min`; dentro de `cita-105min` queda congelado. El costo de cambio de 20 min queda declarado en el folio. No se reprograman ventanas en caliente.

## Límites honestos

- Un proceso = un ciclo. La réplica debe actualizarse por el flujo externo ya autorizado; este frente no descarga ni sincroniza Drivetech ni planillas del mes.
- Una política greedy puede pedir revisión humana; eso queda en bitácora y no se fuerza una asignación insegura.
- El modelo actual del TMS no representa una cola futura por conductor: si la política propone más de una asignación incompatible, la transición existente la rechaza y el motivo queda registrado. Los re-pivotes no exceden las guardas.
- El predictor usa medianas/cuantiles de días anteriores (viaje/estadía por destino con respaldo global). Sin historia anterior falla antes de importar. No hay reentrenamiento ni promoción automática en esta rama.
- Las decisiones se aplican por servicio, cada una con su transacción y folio; no existe una transacción única para todo el día. Un retry no vuelve a importar el mismo servicio y una reasignación sólo se cuenta si fue persistida.
- Este cambio no prueba producción ni activa un día real; las pruebas usan réplicas sintéticas temporales. No se creó `es_simulacion=True` ni se alteró su valor en ningún modelo.

## Verificación acotada

```bash
python manage.py test \
  apps.core.test_caliente \
  apps.core.test_ingest_dia \
  apps.core.test_fuentes_externas_solo_lectura
```

Desactivación inmediata: `SOPTRALOC_CALIENTE=off` (o retirar la variable). No hay cambios de base de datos que revertir.
