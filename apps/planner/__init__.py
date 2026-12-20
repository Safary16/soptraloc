"""apps.planner: motor de decision SOPTRALOC (capa 1, frente F3).

modulos:
  model.py     - dataclasses del dominio (Servicio, Camion, PlanResult, Snapshot...)
  autoplan.py  - CP-SAT predict-then-optimize (asignacion por tramo, EXPO duro, P50/P90)
  autopivot.py - re-planificacion por eventos (congelado, costo de cambio, diff auditable)
  policy.py    - adaptador a sim.interfaces.Policy (gimnasio)
  sintetico.py - datos sinteticos para tests y benchmarks (cero datos reales)
Safary16 2026-12-19
"""

from .autoplan import ParametrosPlanner, planificar, resolver
from .autopivot import ParametrosPivote, repivotar
from .model import (
    AsignacionTramo,
    Camion,
    CambioPlan,
    EstadoServicio,
    PlanResult,
    Servicio,
    Snapshot,
    TimeModel,
    Tramo,
)

__all__ = [
    "AsignacionTramo", "Camion", "CambioPlan", "EstadoServicio", "ParametrosPivote",
    "ParametrosPlanner", "PlanResult", "Servicio", "Snapshot", "TimeModel", "Tramo",
    "planificar", "repivotar", "resolver",
]

__version__ = "0.1.0"