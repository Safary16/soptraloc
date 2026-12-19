"""Tipos del "mundo" de un rollout: lo que el generador (scenarios) entrega al motor (engine).

Solo ids locales del simulador (T01.., S001..) y pseudonimos: ningun valor crudo identificable.
`plan` (asignacion nominal con que se fabricaron las ventanas) NO es visible para las politicas
via `Estado`; solo la usa `PlanNominalPolicy` como referencia y los tests de sanidad.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Tuple

from .config import SimConfig
from .data import Topologia
from .rng import KeyedRNG
from .timemodel import TruthModel


@dataclass(frozen=True)
class CamionSpec:
    id: str  # T01, T02, ...
    patente: str  # pseudonimo PT-...
    conductor: str  # pseudonimo DRV-...
    factor: float  # variabilidad estable del conductor (lognormal de media 1)
    ubicacion0: str = "HUB"


@dataclass(frozen=True)
class ServicioSpec:
    id: str  # S001, S002, ...
    contenedor: str  # pseudonimo CNT-...
    tipo_mov: str  # 'imp' | 'expo'
    origen: str  # nodo de retiro (P)
    destino: str  # nodo de entrega (D)
    retorno: str  # nodo del retorno de vacio (R)
    creado_t: float
    ready_t: float
    ventana: Tuple[float, float]


@dataclass(frozen=True)
class Shock:
    tipo: str  # 'huelga' | 'corte_ruta'
    t_ini: float
    t_fin: float
    magnitud: float = 0.0  # corte_ruta: +fraccion de tiempo de conduccion
    camiones: Tuple[str, ...] = ()  # huelga: camiones que dejan de tomar servicios


@dataclass
class Mundo:
    seed: int
    estrato: str
    dow: int
    cfg: SimConfig
    topo: Topologia
    camiones: List[CamionSpec]
    servicios: List[ServicioSpec]
    plan: Dict[str, str]  # servicio_id -> camion_id (plan nominal; oculto a las politicas)
    shocks: List[Shock]
    probs: Dict[str, float]  # probabilidades efectivas de eventos de este rollout
    sev_atasco: float
    rng: KeyedRNG
    truth: TruthModel
    info: Dict[str, float] = field(default_factory=dict)  # metadatos del rollout (sin PII)
