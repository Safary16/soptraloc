"""Delta-simulacion vectorizada de las colas afectadas por una decision.

El punto de retorno del predictor y su desviacion se interpretan como media y
desviacion en minutos. Cada pierna se muestrea como lognormal por inversion de
CDF (matching de momentos), con las mismas uniformes para todos los candidatos.
El predictor se evalua en la trayectoria nominal P50; las F trayectorias solo
propagan arrays de numpy, sin volver a llamar al predictor dentro del bucle.

Es una aproximacion de corto horizonte, no un segundo motor de eventos. El modo
opcional de riesgo muestrea eventos a tasas base y un factor de dia comun, sin
consultar el estrato ni la verdad del rollout. La parte en curso se resume por
su tiempo libre y varianza proyectados; su costo se omite porque es comun a los
candidatos. Despues del horizonte se cobra el atraso P50 terminal de la cola
restante.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from math import log, sqrt
from time import perf_counter
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
from scipy.special import ndtri

from sim.config import EVENTOS_BASE
from sim.interfaces import Asignacion, Cambio, Estado, ServicioView
from sim.planning import estado_libre, features, pred_dist


_RIESGO_DIA = "evento|dia"
_RIESGO_EVENTOS = (
    "no_llega", "falla", "falla_leg", "reparacion",
    "atasco", "atasco_leg", "atasco_extra",
)


@dataclass(frozen=True)
class Accion:
    """Candidato completo de una llamada assign o repivot."""

    nombre: str = "base"
    asignaciones: Tuple[Asignacion, ...] = ()
    cambios: Tuple[Cambio, ...] = ()

    @property
    def n_reasignaciones(self) -> int:
        return sum(ch.tipo == "reasignar" for ch in self.cambios)


@dataclass(frozen=True)
class Pierna:
    clave: str
    media: float
    sigma: float


@dataclass(frozen=True)
class Paso:
    servicio_id: str
    ready: float
    ventana_abre: float
    ventana_cierra_original: float
    inicio_nominal: float
    eta_nominal: float
    previas: Tuple[Pierna, ...]
    posteriores: Tuple[Pierna, ...]


@dataclass(frozen=True)
class Cadena:
    disponible: Pierna
    ubicacion: str
    pasos: Tuple[Paso, ...]
    atraso_terminal: float
    tardios_terminal: int = 0


@dataclass(frozen=True)
class Uniformes:
    """Columnas CRN indexadas por clave estable (no por orden de candidato)."""

    claves: Tuple[str, ...]
    valores: np.ndarray

    def __post_init__(self) -> None:
        v = np.asarray(self.valores, dtype=float)
        if v.ndim != 2 or v.shape[1] != len(self.claves):
            raise ValueError("uniformes debe tener forma (F, numero_de_claves)")
        if len(set(self.claves)) != len(self.claves):
            raise ValueError("claves CRN repetidas")
        if not np.all(np.isfinite(v)):
            raise ValueError("uniformes no finitos")
        object.__setattr__(self, "valores", v)

    @property
    def n_futuros(self) -> int:
        return int(self.valores.shape[0])

    def columna(self, clave: str) -> np.ndarray:
        try:
            j = self.claves.index(clave)
        except ValueError as exc:
            raise ValueError(f"falta clave CRN: {clave}") from exc
        return self.valores[:, j]


@dataclass(frozen=True)
class ResultadoDelta:
    """Costos por candidato y futuro; menos es mejor. No incluye costo de cambio."""

    costos: np.ndarray
    uniformes: Uniformes
    camiones_simulados: Tuple[str, ...]
    segundos: float
    fuera_ventana: Optional[np.ndarray] = None

    @property
    def medias(self) -> np.ndarray:
        return self.costos.mean(axis=1)


@dataclass(frozen=True)
class MejoraPareada:
    delta: float
    se: float
    adopta: bool


def evaluar_mejora(
    base: Sequence[float],
    alternativa: Sequence[float],
    *,
    costo_base: float = 0.0,
    costo_alternativa: float = 0.0,
    z: float = 2.0,
) -> MejoraPareada:
    """Delta = costo(base)-costo(alternativa); adopta solo si Delta > z*SE."""

    b = np.asarray(base, dtype=float)
    a = np.asarray(alternativa, dtype=float)
    if b.ndim != 1 or a.shape != b.shape or b.size < 2:
        raise ValueError("se requieren dos vectores pareados de igual largo >= 2")
    diferencias = (b + float(costo_base)) - (a + float(costo_alternativa))
    delta = float(diferencias.mean())
    se = float(diferencias.std(ddof=1) / sqrt(b.size))
    return MejoraPareada(delta=delta, se=se, adopta=bool(delta > z * se and delta > 0.0))


def _dist(estado: Estado, camion, servicio: ServicioView, leg: str, t: float,
          *, origen=None, destino=None, nodo=None) -> Tuple[float, float]:
    f = features(
        leg, t, origen=origen, destino=destino, nodo=nodo,
        servicio_id=servicio.id, tipo_mov=servicio.tipo_mov,
        conductor=camion.conductor, patente=camion.patente, dow=estado.dow,
    )
    mu, sd = pred_dist(estado, f)
    return max(0.0, float(mu)), max(0.0, float(sd))


def _inserta(colas: Dict[str, List[ServicioView]], servicio: ServicioView,
             camion_id: str, posicion: Optional[int]) -> None:
    for cola in colas.values():
        cola[:] = [q for q in cola if q.id != servicio.id]
    if camion_id not in colas:
        raise ValueError(f"camion no simulable: {camion_id}")
    cola = colas[camion_id]
    pos = len(cola) if posicion is None else max(0, min(int(posicion), len(cola)))
    cola.insert(pos, servicio)


def _plan(estado: Estado, accion: Accion) -> Tuple[Dict[str, List[ServicioView]], Dict[str, ServicioView]]:
    colas = {c.id: [estado.servicio(sid) for sid in c.cola]
             for c in estado.camiones if c.estado != "ausente"}
    servicios = {s.id: s for s in estado.servicios}
    for a in accion.asignaciones:
        s = servicios[a.servicio_id]
        _inserta(colas, s, a.camion_id, a.posicion)
    for ch in accion.cambios:
        s = servicios[ch.servicio_id]
        if s.tipo_mov == "expo":
            raise ValueError("EXPO es inmutable en repivot")
        if ch.tipo == "reasignar":
            if ch.camion_id is None:
                raise ValueError("reasignacion sin camion")
            _inserta(colas, s, ch.camion_id, ch.posicion)
        elif ch.tipo == "reprogramar":
            if ch.nueva_ventana is None:
                raise ValueError("reprogramacion sin ventana")
            nuevo = replace(s, ventana=tuple(map(float, ch.nueva_ventana)))
            servicios[s.id] = nuevo
            for cid, cola in colas.items():
                colas[cid] = [nuevo if q.id == s.id else q for q in cola]
        else:
            raise ValueError(f"cambio desconocido: {ch.tipo}")
    return colas, servicios


def _firma(colas: Mapping[str, Sequence[ServicioView]], cid: str) -> Tuple:
    return tuple((q.id, q.ventana) for q in colas.get(cid, ()))


def _tocadas_accion(estado: Estado, accion: Accion) -> set:
    """Camiones cuyas colas cambia esta accion, sin simular el resto de la flota."""

    salida = {a.camion_id for a in accion.asignaciones}
    for ch in accion.cambios:
        s = estado.servicio(ch.servicio_id)
        if s.camion is not None:
            salida.add(s.camion)
        if ch.tipo == "reasignar" and ch.camion_id is not None:
            salida.add(ch.camion_id)
    return salida


def _compilar_cadena(estado: Estado, camion_id: str,
                     cola: Sequence[ServicioView], horizonte: float) -> Cadena:
    camion = estado.camion(camion_id)
    t_libre, ubicacion, varianza = estado_libre(estado, camion)
    disponible = Pierna(f"camion|{camion_id}|libre", max(0.0, t_libre - estado.ahora), sqrt(max(0.0, varianza)))
    t = t_libre
    loc = ubicacion
    pasos: List[Paso] = []
    terminal = 0.0
    tardios_terminal = 0
    for s in cola:
        inicio = max(t, s.ready_t, estado.ahora)
        tt = inicio
        previas: List[Pierna] = []
        if loc != s.origen:
            mu, sd = _dist(estado, camion, s, "deadhead", tt, origen=loc, destino=s.origen)
            previas.append(Pierna(f"servicio|{s.id}|deadhead", mu, sd))
            tt += mu
        mu, sd = _dist(estado, camion, s, "dwell_P", tt, nodo=s.origen)
        previas.append(Pierna(f"servicio|{s.id}|dwell_P", mu, sd))
        tt += mu
        mu, sd = _dist(estado, camion, s, "carry", tt, origen=s.origen, destino=s.destino)
        previas.append(Pierna(f"servicio|{s.id}|carry", mu, sd))
        tt += mu
        eta = tt
        tt = max(tt, s.ventana[0])
        posteriores: List[Pierna] = []
        for leg, a, b, nodo in (
            ("dwell_D", None, None, s.destino),
            ("retorno", s.destino, s.retorno, None),
            ("dwell_R", None, None, s.retorno),
        ):
            mu, sd = _dist(estado, camion, s, leg, tt, origen=a, destino=b, nodo=nodo)
            posteriores.append(Pierna(f"servicio|{s.id}|{leg}", mu, sd))
            tt += mu
        paso = Paso(s.id, s.ready_t, s.ventana[0], s.ventana_original[1], inicio, eta,
                    tuple(previas), tuple(posteriores))
        if inicio < estado.ahora + horizonte:
            pasos.append(paso)
        else:
            terminal += max(0.0, eta - s.ventana_original[1])
            tardios_terminal += int(eta > s.ventana_original[1])
        t, loc = tt, s.retorno
    return Cadena(disponible, ubicacion, tuple(pasos), terminal, tardios_terminal)


def _muestra(pierna: Pierna, uniformes: np.ndarray) -> np.ndarray:
    """Inversion de CDF lognormal; sigma cero conserva el punto de retorno."""

    media, sigma = pierna.media, pierna.sigma
    if media <= 0.0:
        return np.zeros_like(uniformes, dtype=float)
    if sigma <= 1e-12:
        return np.full_like(uniformes, media, dtype=float)
    var_log = log(1.0 + (sigma / media) ** 2)
    mu_log = log(media) - 0.5 * var_log
    u = np.clip(uniformes, 1e-12, 1.0 - 1e-12)
    return np.exp(mu_log + sqrt(var_log) * ndtri(u))


def _factor_dia(uniformes: np.ndarray, sigma_log: float) -> np.ndarray:
    """Lognormal de media uno, compartida por todas las cadenas de un futuro."""

    if sigma_log <= 0.0:
        return np.ones_like(uniformes, dtype=float)
    u = np.clip(uniformes, 1e-12, 1.0 - 1e-12)
    return np.exp(-0.5 * sigma_log ** 2 + sigma_log * ndtri(u))


def _clave_evento(servicio_id: str, evento: str) -> str:
    return f"evento|{servicio_id}|{evento}"


def _columna(banco: Uniformes, indices: Mapping[str, int], clave: str) -> np.ndarray:
    return banco.valores[:, indices[clave]]


def _extras_evento(paso: Paso, leg: str, banco: Uniformes,
                   indices: Mapping[str, int]) -> np.ndarray:
    """Retardos marginales de falla y atasco para una pierna observada.

    La pierna del evento se sortea antes de saber si una ubicacion coincide con
    el origen, igual que en el motor: si no existe esa pierna, el extra no se
    aplica. Las tasas son las base, nunca las efectivas del escenario.
    """

    def u(evento: str) -> np.ndarray:
        return _columna(banco, indices, _clave_evento(paso.servicio_id, evento))

    extra = np.zeros(banco.n_futuros, dtype=float)
    if leg in ("deadhead", "carry"):
        elegida_falla = np.where(u("falla_leg") < 0.5, "deadhead", "carry")
        falla = (u("falla") < EVENTOS_BASE["camion_falla"]) & (elegida_falla == leg)
        extra += falla * (60.0 + 120.0 * u("reparacion"))
    if leg in ("deadhead", "carry", "retorno"):
        piernas = ("deadhead", "carry", "retorno")
        indice = np.minimum(2, (3.0 * u("atasco_leg")).astype(int))
        elegida_atasco = np.asarray(piernas, dtype=object)[indice]
        atasco = (u("atasco") < EVENTOS_BASE["atasco"]) & (elegida_atasco == leg)
        magnitud = np.maximum(
            5.0, _muestra(Pierna("atasco_extra", 25.0, 15.0), u("atasco_extra")),
        )
        extra += atasco * magnitud
    return extra


def _simula_cadena(cadena: Cadena, ahora: float, banco: Uniformes,
                   indices: Mapping[str, int], penalizacion_ventana: float,
                   riesgo_base: bool = False, sigma_dia: float = 0.10) -> Tuple[np.ndarray, np.ndarray]:
    f = banco.n_futuros
    dia = (
        _factor_dia(_columna(banco, indices, _RIESGO_DIA), sigma_dia)
        if riesgo_base else None
    )

    def duracion(pierna: Pierna) -> np.ndarray:
        muestra = _muestra(pierna, _columna(banco, indices, pierna.clave))
        return muestra if dia is None else muestra * dia

    t = ahora + duracion(cadena.disponible)
    costo = np.full(f, cadena.atraso_terminal, dtype=float)
    fuera = np.full(f, float(cadena.tardios_terminal), dtype=float)
    for paso in cadena.pasos:
        t = np.maximum(t, max(ahora, paso.ready))
        if riesgo_base:
            no_llega = _columna(
                banco, indices, _clave_evento(paso.servicio_id, "no_llega"),
            ) < EVENTOS_BASE["no_llega"]
            # Aproximacion marginal: deteccion del no-show, sin simular el reemplazo.
            t = t + 15.0 * no_llega
        for pierna in paso.previas:
            t = t + duracion(pierna)
            if riesgo_base:
                leg = pierna.clave.rsplit("|", 1)[-1]
                t = t + _extras_evento(paso, leg, banco, indices)
        eta = t.copy()
        atraso = np.maximum(0.0, eta - paso.ventana_cierra_original)
        tarde = atraso > 0.0
        costo += atraso
        fuera += tarde
        if penalizacion_ventana:
            costo += penalizacion_ventana * tarde
        t = np.maximum(eta, paso.ventana_abre)
        for pierna in paso.posteriores:
            t = t + duracion(pierna)
            if riesgo_base:
                leg = pierna.clave.rsplit("|", 1)[-1]
                t = t + _extras_evento(paso, leg, banco, indices)
    return costo, fuera


class DeltaSimulator:
    """Evalua uno o varios candidatos sobre la MISMA union de cadenas afectadas."""

    def __init__(self, *, horizonte_min: float = 90.0, penalizacion_ventana_min: float = 0.0,
                 seed: int = 20261219, riesgo_base: bool = False, sigma_dia: float = 0.10):
        if not 60.0 <= horizonte_min <= 120.0:
            raise ValueError("horizonte_min debe estar entre 60 y 120")
        if penalizacion_ventana_min < 0.0:
            raise ValueError("penalizacion_ventana_min no negativa")
        if sigma_dia < 0.0:
            raise ValueError("sigma_dia no negativa")
        self.horizonte_min = float(horizonte_min)
        self.penalizacion_ventana_min = float(penalizacion_ventana_min)
        self.seed = int(seed)
        self.riesgo_base = bool(riesgo_base)
        self.sigma_dia = float(sigma_dia)

    def _banco(self, claves: Sequence[str], f: int, seed: int,
               uniformes) -> Uniformes:
        claves = tuple(sorted(claves))
        if isinstance(uniformes, Uniformes):
            if uniformes.n_futuros != f:
                raise ValueError("F no coincide con el banco CRN")
            faltan = set(claves) - set(uniformes.claves)
            if faltan:
                raise ValueError(f"banco CRN incompleto: {len(faltan)} claves")
            return uniformes
        if uniformes is None:
            valores = np.random.default_rng(seed).random((f, len(claves)))
        else:
            crudo = np.asarray(uniformes, dtype=float)
            if crudo.ndim != 2 or crudo.shape[0] != f or crudo.shape[1] < len(claves):
                raise ValueError("array CRN debe tener F filas y al menos una columna por clave")
            valores = crudo[:, :len(claves)]
        return Uniformes(claves, valores)

    def evaluar(self, estado: Estado, acciones: Sequence[Accion], *, f: int = 300,
                seed: Optional[int] = None, uniformes=None) -> ResultadoDelta:
        """Devuelve matriz (candidatos, F); un candidato solamente tambien es valido."""

        inicio_reloj = perf_counter()
        if not acciones:
            raise ValueError("se requiere al menos un candidato")
        if f < 2:
            raise ValueError("F debe ser >= 2 para estimar SE")
        planes = [_plan(estado, a) for a in acciones]
        base = planes[0][0]
        tocadas = set()
        if len(acciones) == 1:
            tocadas = _tocadas_accion(estado, acciones[0])
        else:
            for colas, _servicios in planes[1:]:
                for cid in base.keys() | colas.keys():
                    if _firma(base, cid) != _firma(colas, cid):
                        tocadas.add(cid)
            if not tocadas:
                tocadas = _tocadas_accion(estado, acciones[0])

        cache: Dict[Tuple[str, Tuple], Cadena] = {}
        compiladas: List[Dict[str, Cadena]] = []
        claves = set()
        if self.riesgo_base:
            claves.add(_RIESGO_DIA)
        for colas, _servicios in planes:
            actual: Dict[str, Cadena] = {}
            for cid in sorted(tocadas):
                firma = _firma(colas, cid)
                key = (cid, firma)
                cadena = cache.get(key)
                if cadena is None:
                    if cid not in colas:
                        continue
                    cadena = _compilar_cadena(estado, cid, colas[cid], self.horizonte_min)
                    cache[key] = cadena
                actual[cid] = cadena
                claves.add(cadena.disponible.clave)
                for paso in cadena.pasos:
                    claves.update(p.clave for p in paso.previas + paso.posteriores)
                    if self.riesgo_base:
                        claves.update(
                            _clave_evento(paso.servicio_id, evento) for evento in _RIESGO_EVENTOS
                        )
            compiladas.append(actual)

        f = int(f)
        banco = self._banco(tuple(claves), f, self.seed if seed is None else seed, uniformes)
        indices = {clave: j for j, clave in enumerate(banco.claves)}
        costos = np.zeros((len(acciones), f), dtype=float)
        fuera_ventana = np.zeros((len(acciones), f), dtype=float)
        for i, cadenas in enumerate(compiladas):
            for cadena in cadenas.values():
                costo, fuera = _simula_cadena(
                    cadena, estado.ahora, banco, indices, self.penalizacion_ventana_min,
                    self.riesgo_base, self.sigma_dia,
                )
                costos[i] += costo
                fuera_ventana[i] += fuera
        return ResultadoDelta(
            costos, banco, tuple(sorted(tocadas)), perf_counter() - inicio_reloj,
            fuera_ventana=fuera_ventana,
        )

    def simular(self, estado: Estado, accion: Accion, *, f: int = 300,
                seed: Optional[int] = None, uniformes=None) -> np.ndarray:
        """API de una accion: vector de F costos de futuro."""

        return self.evaluar(estado, (accion,), f=f, seed=seed, uniformes=uniformes).costos[0]
