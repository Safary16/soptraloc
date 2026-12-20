"""Modelo de dominio del planificador SOPTRALOC (capa 1 'motor', frente F3).

Solo datos y tipos: sin ortools, sin I/O. Unidades: minutos desde 00:00 (igual que
sim/config.py, p. ej. 270 = 04:30). Los tiempos de viaje/permanencia NO viven aqui:
los provee un TimeModel (predictor P50/P90, normalmente LightGBM de apps/ml via
sim.interfaces.TimePredictor) en tiempo de resolucion.

Design notes (19-12, frente F3):
- Un servicio tiene 1 o 2 tramos. Con 2 tramos, el tramo 2 empieza despues de que
  termina el tramo 1 + transbordo, y puede ser otro camion.
- EXPO = ventana dura (nunca atraso) y nunca se reasigna voluntariamente (autopivot).
- `PlanResult.estado` sigue el guard de estado: sin OPTIMAL/FEASIBLE no hay valores.
Safary16
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, Optional, Tuple

# ---------------------------------------------------------------------------------------
# Entidades planificables
# ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Tramo:
    """Un tramo de un servicio: mover el contenedor de `origen` a `destino`."""

    id: str
    origen: str  # nodo de partida (P en tramo 1; CD en tramo 2 tipico)
    destino: str  # nodo de llegada (CD / cliente / R para el vacio)


@dataclass(frozen=True)
class Servicio:
    id: str
    tipo: str  # 'imp' | 'expo' | 'retorno_vacio'
    ventana_ini: float  # llegada al destino: apertura de ventana
    ventana_fin: float  # llegada al destino: cierre de ventana
    tramos: Tuple[Tramo, ...]  # 1 o 2 tramos
    ready: float = 0.0  # liberacion: no puede partir antes
    entrega_tramo: int = -1  # indice del tramo donde se entrega (ventana aplica ahi);
    # -1 = el ultimo. En imp con retorno de vacio (carry + retorno), la entrega es el
    # tramo 0 y el retorno viene despues sin ventana.

    def __post_init__(self) -> None:
        if self.entrega_tramo == -1:
            object.__setattr__(self, "entrega_tramo", len(self.tramos) - 1)

    @property
    def es_expo(self) -> bool:
        return self.tipo == "expo"


@dataclass(frozen=True)
class Camion:
    id: str
    disponible_desde: float  # minuto en que esta disponible (hoy)
    posicion: str  # nodo donde esta (para km/tiempo de acercamiento)
    conductor: str = ""


# ---------------------------------------------------------------------------------------
# Modelo de tiempos (protocol: que inyecte el predictor real de apps/ml / sim)
# ---------------------------------------------------------------------------------------


class TimeModel:
    """Duracion P50/P90 de un tramo, del transbordo y distancia entre nodos.

    Duck typing: el planificador solo llama a estos 3 metodos. El adaptador de
    sim.interfaces (policy.py) implementa esto sobre TimePredictor/UncertainTimePredictor.
    """

    def tramo(self, tramo: Tramo, camion: Camion, hora: float) -> Tuple[float, float]:
        """(p50, p90) minutos de conducir/operar el tramo con ese camion."""
        raise NotImplementedError

    def transbordo(self, servicio: Optional[Servicio] = None) -> Tuple[float, float]:
        """(p50, p90) minutos de transbordo entre tramo 1 y tramo 2 del servicio.

        Con `servicio` el adaptador puede ubicar la permanencia en el nodo correcto
        (p. ej. dwell_D en el destino de la entrega); los modelos sinteticos lo ignoran.
        """
        raise NotImplementedError

    def distancia(self, a: Optional[str], b: str) -> float:
        """Kilometros entre nodos (a=None: posicion del camion)."""
        raise NotImplementedError


# ---------------------------------------------------------------------------------------
# Resultados
# ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AsignacionTramo:
    servicio_id: str
    tramo_idx: int
    camion_id: str
    inicio: float  # minuto de inicio
    fin: float  # inicio + dur50
    dur50: float
    dur90: float


@dataclass(frozen=True)
class PlanResult:
    estado: str  # 'OPTIMAL' | 'FEASIBLE' | 'INFEASIBLE' | 'UNKNOWN' | ...
    objetivo: Optional[float]  # None si no hay solucion
    cota: Optional[float]
    segundos: float
    variables_bool: int
    asignaciones: Tuple[AsignacionTramo, ...] = ()  # vacia si el guard no permite leer
    no_asignados: Tuple[str, ...] = ()  # ids de servicios sin asignar
    atraso50_total: float = 0.0  # suma de late50 (P50)
    atraso90_total: float = 0.0  # suma de late90 (P90, termino de riesgo)
    con_atraso: int = 0  # servicios con late50 > 0
    km_vacio_total: float = 0.0
    reasignaciones: int = 0  # solo lo llena autopivot

    @property
    def factible(self) -> bool:
        return self.estado in ("OPTIMAL", "FEASIBLE")

    def asignacion_de(self, servicio_id: str, tramo_idx: int = 0) -> Optional[AsignacionTramo]:
        for a in self.asignaciones:
            if a.servicio_id == servicio_id and a.tramo_idx == tramo_idx:
                return a
        return None

    def camion_de(self, servicio_id: str) -> Optional[str]:
        a = self.asignacion_de(servicio_id, 0)
        return a.camion_id if a else None


# ---------------------------------------------------------------------------------------
# Estado operativo (snapshot que usa autopivot) y semantica de cambios
# ---------------------------------------------------------------------------------------


class EstadoServicio(Enum):
    PROGRAMADO = "programado"  # en el plan, aun no asignado a un camion fisico
    ASIGNADO = "asignado"  # tiene camion, no ha salido
    EN_RUTA = "en_ruta"  # salio; queda congelado
    ENTREGADO = "entregado"  # hecho; fuera del horizonte de replanificacion


@dataclass(frozen=True)
class Snapshot:
    """Lo que autopivot necesita saber del mundo en `ahora`."""

    ahora: float
    estado_servicio: Dict[str, EstadoServicio] = field(default_factory=dict)
    inicio_real: Dict[str, float] = field(default_factory=dict)  # en_ruta/entregado
    salida_programada: Dict[str, float] = field(default_factory=dict)  # inicio previsto
    camion: Dict[str, Optional[str]] = field(default_factory=dict)  # camion actual
    re_pivotes: Dict[str, int] = field(default_factory=dict)
    ultimo_pivote: Dict[str, float] = field(default_factory=dict)
    camiones_fuera: Tuple[str, ...] = ()  # caidos / ausentes hoy


@dataclass(frozen=True)
class CambioPlan:
    """Entrada auditable del diff de un re-pivote."""

    servicio_id: str
    tipo: str  # 'asignar' | 'reasignar' | 'mantener' | 'congelar' | 'no_asignado' | 'expo_inmutable'
    camion_antes: Optional[str]
    camion_despues: Optional[str]
    motivo: str