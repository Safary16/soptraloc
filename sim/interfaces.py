"""Interfaces enchufables del simulador (typing.Protocol) y vistas de estado de SOLO LECTURA.

Enchufar algo nuevo = implementar uno de estos dos Protocol (duck typing, sin heredar):

    class TimePredictor(Protocol):
        def predict(self, features: Mapping[str, Any]) -> float: ...        # minutos

    class Policy(Protocol):
        def assign(self, estado: Estado) -> Sequence[Asignacion]: ...
        def repivot(self, estado: Estado, alertas: Sequence[Alerta]) -> Sequence[Cambio]: ...

Higiene de informacion (el simulador es el UNICO evaluador): el `Estado` que recibe una politica
solo trae lo OBSERVABLE a la hora `estado.ahora` -- posicion, fase en curso y cuanto lleva en
ella, colas, ventanas, contadores. NUNCA duraciones futuras ya muestreadas, ni el plan humano, ni
las semillas. Las vistas son dataclasses inmutables (tuplas): la politica no puede mutar el motor.

Las restricciones DURAS (EXPO inmutable, cooldown, max re_pivotes, anti A->B->A, umbrales de
confianza) las impone el motor (`sim.detector.GuardRails`), no la politica: una politica
adversarial o mal calibrada no puede violarlas; solo se contabiliza el intento bloqueado.

Esquema de `features` (dict) que recibe `TimePredictor.predict` -- un tramo o una permanencia:

    leg        'deadhead' | 'dwell_P' | 'carry' | 'dwell_D' | 'retorno' | 'dwell_R'
    origen     id de nodo de partida (tramos) / None (permanencias)
    destino    id de nodo de llegada (tramos) / None
    nodo       id de nodo donde se permanece (permanencias) / None
    tipo_nodo  'hub' | 'terminal' | 'cd'  (del destino o del nodo)
    tipo_mov   'imp' | 'expo' | 'retorno_vacio'
    servicio_id id local observable del servicio (S001, ...), util para randomization por rollout
    hora       hora del dia (0-24, float) del INICIO del tramo; franja: str; dow: 0-6
    conductor  pseudonimo DRV-...; patente: pseudonimo PT-...
    peso       None (la fuente no lo trae)
    elapsed    minutos ya transcurridos en este tramo (0.0 si no empezo)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Protocol, Sequence, Tuple, runtime_checkable

from .config import SimConfig

Features = Mapping[str, Any]

LEGS_CONDUCCION = ("deadhead", "carry", "retorno")
LEGS_PERMANENCIA = ("dwell_P", "dwell_D", "dwell_R")


# ---------------------------------------------------------------------------------------
# Protocols enchufables
# ---------------------------------------------------------------------------------------
@runtime_checkable
class TimePredictor(Protocol):
    def predict(self, features: Features) -> float:
        """Minutos esperados del tramo/permanencia descrito por `features`."""
        ...


@runtime_checkable
class UncertainTimePredictor(TimePredictor, Protocol):
    """Extension OPCIONAL: media y desviacion en una sola llamada (la usa el planificador)."""

    def predict_dist(self, features: Features) -> Tuple[float, float]: ...


# ---------------------------------------------------------------------------------------
# Vistas de estado (solo lectura)
# ---------------------------------------------------------------------------------------
@dataclass(frozen=True)
class CamionView:
    id: str  # id local del simulador: T01, T02, ...
    conductor: str  # pseudonimo
    patente: str  # pseudonimo
    ubicacion: str  # nodo actual (si va en un tramo: nodo de partida del tramo)
    estado: str  # 'libre' | 'en_servicio' | 'ausente'
    en_falla: bool
    falla_desde: Optional[float]
    servicio_actual: Optional[str]
    fase: Optional[str]  # deadhead|dwell_P|carry|espera|dwell_D|retorno|dwell_R
    fase_inicio: Optional[float]
    fase_origen: Optional[str]
    fase_destino: Optional[str]
    cola: Tuple[str, ...]  # servicios asignados que aun NO empiezan, en orden
    n_servicios: int  # servicios (imp/expo) ya completados hoy


@dataclass(frozen=True)
class ServicioView:
    id: str
    contenedor: str  # pseudonimo
    tipo_mov: str  # 'imp' | 'expo' | 'retorno_vacio'
    origen: str  # nodo de retiro (P)
    destino: str  # nodo de entrega (D)
    retorno: str  # nodo donde se devuelve el vacio (R)
    creado_t: float
    ready_t: float  # liberacion: no puede partir antes
    ventana: Tuple[float, float]  # ventana EFECTIVA de llegada al destino
    ventana_original: Tuple[float, float]
    estado: str  # 'pendiente' | 'asignado' | 'en_curso'
    camion: Optional[str]
    re_pivotes: int
    ultimo_pivote_t: Optional[float]
    camiones_previos: Tuple[str, ...]
    reprogramado: bool
    pendiente_desde: Optional[float]
    llegada_cd: Optional[float]


@dataclass(frozen=True)
class Estado:
    ahora: float
    dow: int
    camiones: Tuple[CamionView, ...]
    servicios: Tuple[ServicioView, ...]  # activos: pendiente | asignado | en_curso (no entregados)
    cfg: SimConfig
    predictor: TimePredictor
    _idx_camion: Dict[str, CamionView] = field(default_factory=dict, repr=False, compare=False)
    _idx_servicio: Dict[str, ServicioView] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        self._idx_camion.update({c.id: c for c in self.camiones})
        self._idx_servicio.update({s.id: s for s in self.servicios})

    def camion(self, camion_id: str) -> CamionView:
        return self._idx_camion[camion_id]

    def servicio(self, servicio_id: str) -> ServicioView:
        return self._idx_servicio[servicio_id]

    def pendientes(self) -> Tuple[ServicioView, ...]:
        return tuple(s for s in self.servicios if s.estado == "pendiente")

    def disponibles(self) -> Tuple[CamionView, ...]:
        """Camiones que pueden recibir trabajo (no ausentes)."""
        return tuple(c for c in self.camiones if c.estado != "ausente")


# ---------------------------------------------------------------------------------------
# Mensajes politica <-> motor
# ---------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Asignacion:
    servicio_id: str
    camion_id: str
    confianza: float  # P(llegar en ventana) segun la politica, en [0, 1]
    eta_cd_min: Optional[float] = None  # ETA predicha de llegada al CD (mide el error de ETA)
    posicion: Optional[int] = None  # indice en la cola del camion; None = al final
    motivo: str = ""


@dataclass(frozen=True)
class Alerta:
    """Desviacion detectada: la ETA predicha ya no cierra con la ventana del servicio."""

    servicio_id: str
    camion_id: Optional[str]
    eta_cd_min: float
    ventana_fin: float
    delta_min: float  # eta - ventana_fin (positivo = tarde)
    p_ok: float  # P(llegar en ventana) con el plan actual
    sigma_min: float  # desviacion (min) de la ETA segun el predictor
    severidad: str  # 'media' | 'alta' (p_ok < conf_pivot o delta > 60 min)
    pivotable: bool  # el motor lo permitiria hoy (estado, EXPO, cooldown, tope)
    bloqueo: Optional[str]  # razon si no es pivotable
    re_pivotes: int
    motivo: str = ""


@dataclass(frozen=True)
class Cambio:
    servicio_id: str
    tipo: str  # 'reasignar' | 'reprogramar'
    confianza: float  # P(llegar en ventana) con el cambio propuesto
    camion_id: Optional[str] = None  # reasignar: camion nuevo
    nueva_ventana: Optional[Tuple[float, float]] = None  # reprogramar (solo imp)
    posicion: Optional[int] = None
    motivo: str = ""


@runtime_checkable
class Policy(Protocol):
    def assign(self, estado: Estado) -> Sequence[Asignacion]:
        """Asigna servicios 'pendiente' a camiones. Solo se aplican las de confianza >= conf_asignar."""
        ...

    def repivot(self, estado: Estado, alertas: Sequence[Alerta]) -> Sequence[Cambio]:
        """Propone cambios para servicios en desviacion. El motor aplica (o solo registra en shadow)."""
        ...
