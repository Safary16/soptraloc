# Arquitectura técnica V4

## Objetivo

Construir una planificación autónoma, auditable y evaluable sin convertir heurísticas de asignación en restricciones ocultas. El sistema separa datos, operación y decisiones; las decisiones automáticas se prueban primero en simulación y después en modo de observación.

## Tres capas

### 1. Ingesta y pseudonimización

- Validación de estructura y contenido antes de persistir una planilla.
- Normalización de servicios de uno o dos tramos, tipo de movimiento, fechas y ventanas.
- Pseudonimización determinista de identificadores y datos personales mediante HMAC-SHA256.
- Una única clave canónica, obtenida de una variable de entorno o de un archivo privado fuera del repositorio.
- Fallo cerrado si la clave no está disponible: ningún componente genera una clave propia ni utiliza valores predecibles.
- Los mapas inversos se guardan fuera del repositorio, con permisos restringidos y nunca en la base operativa ni en reportes públicos.
- La importación histórica no dispara asignación automática ni incorpora observaciones sintéticas al aprendizaje real.

### 2. Núcleo operativo

- Django mantiene el estado persistente de servicios, recursos y programaciones.
- `Programacion` distingue importación, exportación y retorno de vacío, admite un segundo conductor por tramo y registra el motivo del último pivote.
- Los tiempos producidos por simulación se marcan explícitamente para excluirlos del aprendizaje con operación real.
- Las políticas reciben vistas inmutables del estado observable. No acceden a duraciones futuras, planes de referencia ni semillas.
- Los guardrails se ejecutan fuera de las políticas: tipo de movimiento inmutable, retorno automático, umbrales de confianza, enfriamiento, número máximo de pivotes, anti-loop y límites de ventana por destino anónimo.
- La intervención humana queda disponible como respaldo operativo; una recuperación posterior a una ausencia no se contabiliza como pivote.

### 3. Decisión, aprendizaje y evaluación

- `sim.interfaces` define los contratos enchufables `Policy` y `TimePredictor`.
- `sim.engine` ejecuta un día por eventos discretos con fases de conducción, permanencia, entrega y retorno.
- `sim.planning` proyecta colas y estima llegada, incertidumbre y probabilidad de cumplimiento.
- `sim.detector` detecta desviaciones y aplica las restricciones duras antes de cualquier cambio.
- Los predictores pueden usar tablas estadísticas o modelos entrenados; el mecanismo de carga declara cuando utiliza respaldo.
- La evaluación compara políticas con las mismas semillas y mundos, evitando favorecer una política por azar experimental.

## Gimnasio único

El punto de entrada es `python -m sim.eval_runner`; no existe un segundo gimnasio dentro de los servicios web.

Componentes:

- `sim.scenarios`: genera un mundo por rollout a partir de plantillas anonimizadas o datos sintéticos.
- `sim.timemodel`: separa el modelo nominal del predictor de la verdad estocástica del entorno.
- `sim.config`: concentra supuestos, umbrales, eventos y escenarios auditables.
- `sim.randomization`: incorpora perturbación opcional del predictor, indexada por el número global de rollout y sin estado aleatorio implícito.
- `sim.metrics`: calcula cumplimiento, atrasos, automatización, pivotes, calibración, intervalos de confianza y comparaciones pareadas.
- `sim.eval_runner`: ejecuta rollouts secuenciales o paralelos con resultados deterministas.

Los cuatro estratos se distribuyen como **40 % normal, 30 % moderado, 20 % extremo y 10 % cisne negro**. Una evaluación de 1.000 rollouts produce respectivamente 400, 300, 200 y 100 ejecuciones.

La randomización de la verdad del entorno está activa en el mundo simulado. La perturbación adicional del predictor es opcional mediante `--randomize-predictor` y sirve para estresar una política ante errores de especificación; no sustituye al aprendizaje ni altera datos de entrada.

## Restricciones de ventana

- Las ventanas iniciales se construyen alrededor de una secuencia nominal factible.
- Exportación no se reprograma ni se reasigna; sus desvíos se registran como fallos de cumplimiento.
- El retorno de vacío lo crea y ejecuta automáticamente el motor y nunca es pivotable.
- Una reprogramación no puede adelantar el inicio, superar el desplazamiento máximo ni exceder un límite configurado para un destino anónimo.
- Las reglas se validan en el motor incluso cuando una política adversarial propone cambios inválidos.

## Salidas y privacidad

- Los reportes contienen métricas agregadas e identificadores locales; no incluyen valores crudos de entrada.
- La salida se escribe fuera del repositorio por defecto.
- Los datos planos, mapas inversos, credenciales, cachés y artefactos de prueba no se versionan.
- Las pruebas usan claves de test definidas por entorno, mapas temporales y fixtures sintéticos. Las pruebas opcionales con datos privados conservan el mismo aislamiento.
- El flujo anti-fuga revisa nombres sensibles, archivos de datos, credenciales, semillas sintéticas y valores crudos antes de cada commit.

## Roadmap

1. **Base verificable:** mantener migraciones, importador y pruebas del simulador reproducibles.
2. **Predictores entrenados:** evaluar modelos con separación temporal y métricas de calibración; documentar cualquier respaldo estadístico.
3. **Políticas candidatas:** superar el baseline greedy en mundos pareados y analizar resultados por estrato, no solo el promedio global.
4. **Modo sombra:** emitir recomendaciones sin aplicar cambios y medir oportunidades, bloqueos y estabilidad.
5. **Activación acotada:** habilitar acciones con umbrales explícitos, trazabilidad del motivo y respaldo humano.
6. **Operación continua:** monitorear deriva, calibración, cumplimiento y carga de trabajo antes de ampliar la autonomía.
