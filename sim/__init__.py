"""SOPTRALOC sim: simulador de UN DIA como evaluador (entorno) de politicas enchufables.

Python puro (sin Django, sin DB). El simulador es el ENTORNO: genera dias (servicios con
ventana horaria, roster de camiones pseudonimizado, tiempos estocasticos muestreados de los
datos GPS reales, eventos aleatorios) y MIDE a cualquier politica que se le enchufe via los
Protocol de `sim.interfaces` (TimePredictor, Policy).

Mapa rapido:
  sim.engine       simulacion por eventos discretos (heapq) de un dia
  sim.interfaces   Protocol TimePredictor / Policy + vistas de estado (solo lectura)
  sim.predictors   TablaMedianasPredictor (baseline), LightGBMPredictor (enchufable)
  sim.randomization perturbacion opcional del predictor, indexada por rollout
  sim.policies     GreedyBaselinePolicy (baseline a vencer), PlanNominalPolicy (referencia)
  sim.detector     detector de desviacion + guardrails duros (cooldown, re_pivotes, EXPO)
  sim.scenarios    generacion de un dia por rollout y escenarios estratificados
  sim.eval_runner  N rollouts estratificados + IC95 bootstrap (CLI)
  sim.data         carga de datos reales SIEMPRE via apps/core/anon.py (sim.anon_bridge)
"""

__version__ = "0.1.0"
