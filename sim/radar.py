"""Vista de RADAR (observacion cruda) sobre el motor de un dia de SOPTRALOC.

QUE ES: un observador puro de la simulacion. Produce la senal que un radar GPS real
daria (posicion, velocidad, rumbo, encendido, geocerca) para TODA la flota, con
cadencia de fijos heterogenea por camion. No decide, no puntua, no tiene criterios:
la unica logica permitida es GEOMETRIA + TIEMPO + MUESTREO.

BLINDAJE ANTI-DETERMINISMO (regla de Seba): si algo de este modulo parece decidir
(*si/entonces* de operacion, features con nombre de criterio, puntajes), esta mal.

REGLA DE ORO — el radar NUNCA contradice al motor: las duraciones de cada fase ya
estan comprometidas por `engine` (TruthModel + eventos). El radar construye un
perfil de velocidad sobre las celdas de `route_cells` del campo (mu de `query` x
latente de supersegmento del MISMO KeyedRNG/clave que usa TruthModel, como shock
multiplicativo lognormal) y lo REESCALA para que la integral de tiempo sobre la
distancia total sea EXACTAMENTE la duracion D que el motor decidio. El reescalado
se declara aqui y en el informe: es la unica manera de que la vista de radar sea
coherente con la llegada que el motor ya decidio.

Interpretacion declarada del perfil (spec §3.2): `latente_supersegmento` devuelve
un z normal; se aplica como `mu * exp(z)` (shock lognormal, mismo patron que los
jitters de TruthModel). El reescalado posterior hace que la eleccion exacta de la
parametrizacion no cambie el total: solo reparte D sobre la ruta.

Supuestos declarados de geometria (ninguno es criterio de decision):
* Las celdas dentro de un `segment_seq` se recorren en el ORDEN ALMACENADO de
  `campo.routes` (campo.py ordena por (h3, dir) dentro del segmento).
* Cada celda aporta su CENTRO h3 como vertice de la polilinea, anclado a la
  distancia acumulada MEDIA de su tramo; el ancla de un nodo es el centro de la
  primera/ultima celda de sus rutas (aproximacion del recinto).
* Fase "deadhead" fantasma del no-show (el camion nunca partio): el radar la
  EXCLUYE y muestra el camion quieto en su ubicacion.
* Las paradas por falla/atasco viven DENTRO de D: el reescalado las difumina a lo
  largo del tramo (el radar no conoce los sub-intervalos de reparacion).
* Pares SIN enlace en route_cells: interpolacion en linea recta entre anclas de
  nodo, con `origen_dato = "interp"` explicito.
* Con `SOPTRALOC_POLILINEAS` apuntando a un JSON del campo privado, los VERTICES de un tramo
  con pasada observada salen de la **traza real** (`origen_dato = "traza"`). Cambia solo la
  FORMA del camino: las distancias y el perfil de velocidad quedan intactos, así que las
  llegadas no se mueven. Ver `sim/polilineas.py`.
* Con `SOPTRALOC_SITIOS` apuntando al pool medido, un camión quieto se dibuja en el SITIO de
  estacionamiento que el GPS registró para esa parada (dentro del predio), no encima del ancla.
  El desplazamiento es FIJO durante la parada porque el aparato real también está congelado
  (p50 0,0 m / p90 0,0 m medido entre fixes quietos del mismo predio). Ver `sim/sitios.py`.
* El nodo HUB se publica con seudónimo `BASE-<hash>`, no `CD-<hash>`: es el predio donde la flota
  duerme, y llamarlo "CD" metía la quietud del patio en el canasto de entrega. Se conserva el hash
  del seudónimo, así que la identidad del nodo se puede seguir antes y después del cambio.

Coordenadas de nodos: primero anclas derivadas del campo (centros de celda,
requiere h3), luego el parametro `coords` (pseudo -> (lat, lng)), luego el CSV de
`SOPTRALOC_RADAR_COORDS` (columnas destino_pseudo|pseudo, lat, lng; fuera del
repo publico). Nunca se inventan coordenadas: si un nodo no tiene fuente, falla
cerrado con la lista de nodos.
"""

from __future__ import annotations

import bisect
import csv
import math
import os
import random
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from . import anon_bridge
from .micro_paradas import avance_reescalado, cargar_desde_entorno
from .polilineas import Polilineas, cargar_polilineas
from .sitios import cargar_desde_entorno as cargar_sitios
from .sitios import etiqueta_geocerca
from .velocidades import CampoVelocidades, cargar_desde_entorno as cargar_velocidades

__all__ = ["PuntoRadar", "Observacion", "RadarDelDia", "ENV_RADAR_COORDS"]

ENV_RADAR_COORDS = "SOPTRALOC_RADAR_COORDS"

FASES_MOVIMIENTO = ("deadhead", "carry", "retorno")
FASES_QUIETAS = ("dwell_P", "espera", "dwell_D", "dwell_R")
ESTADOS_ACTIVOS = ("pendiente", "asignado", "en_curso")

# handlers de evento del motor que se graban DESPUES de ejecutarse (post-estado).
_EVENTOS_GRABADOS = (
    "_h_fin", "_h_falla", "_h_huelga", "_h_noshow", "_h_llegada", "_kick", "_h_asignar", "_h_tick",
)

_EPS = 1e-9

# Ventana del rumbo, en SEGUNDOS a cada lado del instante observado. FIJA por diseño.
#
# POR QUE 15 s: el rumbo con que se compara es el `azimuth` que reporta el receptor GPS real, y ese
# se emite a la cadencia del aparato. Medida esa cadencia en `muestra_real_despachada`: mediana 13 s,
# p75 15 s. Usar la misma ventana es la comparacion manzana-con-manzana, y es la unica razon por la
# que se elige el valor (nada de ajustar la ventana a la metrica que conviene).
#
# LO QUE MIDIO LA ESCALERA (`reportes/origen_radar_m5.md`, muestra rumbo_fix, poblacion tramo +
# movimiento, n_sim 22.862 vs n_real 144.177): peor sector contra el real con ventana de
# +-15 s = 20,95 pp | +-30 s = 21,91 | +-60 s = 23,30 | +-120 s = 25,06. Abrir la ventana EMPEORA:
# el sim va casi recto por la traza real y una ventana ancha barre los giros. Mi derivacion inicial
# ("abarcar mas de una celda") estaba mal y la escalera la refuto; se deja constancia.
# Con rumbo por segmento instantaneo (como estaba) la mediana de diferencia contra el desplazamiento
# efectivo era 43,9 grados, con 20,25 % de los puntos casi opuestos.
#
# Se publica en el meta de muestreo como `rumbo_ventana_s`.
_RUMBO_VENTANA_S = 15.0
_R_TIERRA_KM = 6371.0088
_VEL_MIN, _VEL_MAX = 5.0, 125.0  # km/h (recorte fisico del campo)

# --- CADENCIA DE FIJOS: distribucion MEDIDA, no supuesta ----------------------------------
# Cuantiles del hueco entre fijos GPS medidos sobre 18.968 huecos de las trazas derivadas
# (adsb_v6/trazas: dias 2026-03-19 y 2026-12-19; medido el 2026-12-20). Mediana real 12 s,
# p90 15 s, cola hasta 303 s; el 94,8 % de los huecos dura <= 16 s. Un paso global de 60 s
# (como tenia este modulo antes) NO existe en la realidad medida: inflaba la edad del ultimo
# fijo y con eso la sensacion de flota "quieta".
# MUESTRA PROVISORIA (3 vehiculos, 2 dias): se recalibra cuando cierre el bajado completo.
_CADENCIA_CUANTILES_S: Tuple[Tuple[float, float], ...] = (
    (0.00, 1.0), (0.05, 1.0), (0.10, 1.0), (0.25, 4.0), (0.50, 12.0),
    (0.75, 15.0), (0.90, 15.0), (0.95, 41.0), (0.99, 300.0), (1.00, 303.0),
)
_CADENCIA_SUELO_S = 1.0
CADENCIA_PASO_S = 15  # grilla de observacion = modo de la cadencia medida (p90 = 15 s)


def _cadencia_cuantil(u: float) -> float:
    """Cuantil empirico (interpolar entre puntos medidos) del hueco entre fijos, en segundos."""
    pts = _CADENCIA_CUANTILES_S
    for (q0, g0), (q1, g1) in zip(pts, pts[1:]):
        if u <= q1:
            w = 0.0 if q1 == q0 else (u - q0) / (q1 - q0)
            return max(_CADENCIA_SUELO_S, g0 + w * (g1 - g0))
    return pts[-1][1]


def _grilla_de_fijos(camion_id: str, t_max_min: float) -> List[float]:
    """Instantes (minutos) en que un camion emite un fijo, segun la distribucion MEDIDA.

    Determinista por camion: la semilla se deriva del id y NO toca el RNG del motor, porque
    el observador no puede alterar el mundo que observa. Es muestreo, no decision: aca no hay
    ningun si/entonces de operacion.
    """
    rnd = random.Random(f"cadencia|{camion_id}")
    sal: List[float] = [0.0]
    t = 0.0
    while t < t_max_min:
        t += _cadencia_cuantil(rnd.random()) / 60.0
        if t <= t_max_min:
            sal.append(t)
    return sal


# ---------------------------------------------------------------------------------------
# Contrato de datos
# ---------------------------------------------------------------------------------------
@dataclass(frozen=True)
class PuntoRadar:
    camion: str                      # id local del simulador (T01..)
    t: float                         # minutos desde 00:00 del dia simulado (instante del FIJO)
    lat: float
    lng: float
    velocidad_kmh: float
    rumbo: float                     # grados 0-360; 0 si velocidad == 0
    encendido: bool                  # False en fases quietas
    geocerca: Optional[str]          # seudonimo CD-... del nodo si esta quieto en el, else None
    origen_dato: str                 # "campo" | "interp" (procedencia de la posicion)


@dataclass(frozen=True)
class Observacion:
    t: float
    puntos: Tuple[PuntoRadar, ...]   # TODA la flota, sin excepciones
    promesas: Tuple[Tuple[str, float, Tuple[float, float]], ...]  # (servicio, tiempo_restante, ventana)


# ---------------------------------------------------------------------------------------
# Geometria pura
# ---------------------------------------------------------------------------------------
def _bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Rumbo inicial en grados [0, 360). Misma formula de campo_v1_work/01_build_routes.py."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * _R_TIERRA_KM * math.asin(min(1.0, math.sqrt(a)))


def _centro_de_celda(celda: str) -> Optional[Tuple[float, float]]:
    """(lat, lng) del centro h3; None si h3 no esta instalado o la celda es invalida."""
    try:
        import h3  # dependencia del venv de ML; el de Django no la trae
    except ImportError:
        return None
    try:
        lat, lng = h3.cell_to_latlng(celda)
    except Exception:  # noqa: BLE001 - celda no-h3 del gym sintetico
        return None
    return float(lat), float(lng)


class _Geometria:
    """Polilinea + perfil de velocidad REESCALADO de una fase de movimiento.

    Tiempo y distancia por celda: la celda i ocupa [cum_t[i-1], cum_t[i]) minutos
    y [inicio[i], inicio[i]+largo[i]) metros; velocidad observada constante por
    celda (v_i / k). La posicion se interpola linealmente entre los centros de
    celda anclados a su distancia acumulada media.
    """

    __slots__ = ("origen_dato", "anclas", "dist_anclas", "inicio", "largo", "vel", "cum_t", "t_total",
                 "dist_total_m", "enlace")

    def __init__(self, origen_dato: str, anclas: Sequence[Tuple[float, float]], dist_anclas: Sequence[float],
                 inicio: Sequence[float], largo: Sequence[float], vel: Sequence[float],
                 enlace: bool = True):
        self.origen_dato = origen_dato
        # `enlace`: el tramo tuvo geometria de route_cells. Va aparte de `origen_dato` porque un
        # tramo puede tener enlace Y ademas polilinea observada ("traza"); si se midiera por
        # origen_dato, esos tramos contarian como si no tuvieran ruta.
        self.enlace = enlace
        self.anclas: Tuple[Tuple[float, float], ...] = tuple(anclas)
        self.dist_anclas: Tuple[float, ...] = tuple(dist_anclas)
        self.inicio: Tuple[float, ...] = tuple(inicio)
        self.largo: Tuple[float, ...] = tuple(largo)
        self.vel: Tuple[float, ...] = tuple(vel)
        cum: List[float] = []
        acc = 0.0
        for l_i, v_i in zip(self.largo, self.vel):
            m_por_min = v_i * 1000.0 / 60.0  # km/h -> m/min
            # `m_por_min == 0` pasa en un tramo de velocidad 0 o de longitud 0 (dos nodos que caen en
            # la misma ancla). Suma tiempo CERO en vez de reventar: medido con el mundo GPS, una
            # pierna asi dava ZeroDivisionError y mataba la corrida entera.
            acc += l_i / m_por_min if m_por_min > _EPS else 0.0
            cum.append(acc)
        self.cum_t: Tuple[float, ...] = tuple(cum)
        self.t_total = acc
        self.dist_total_m = sum(self.largo)

    def _posicion(self, tau: float) -> Tuple[float, float, float]:
        """(lat, lng, velocidad_kmh) a `tau` minutos del inicio de la fase. Sin rumbo (no recursa)."""
        if tau <= 0.0:
            tau = 0.0
        elif tau > self.t_total:
            tau = self.t_total
        i = bisect.bisect_right(self.cum_t, tau)
        if i >= len(self.inicio):
            i = len(self.inicio) - 1
        t0 = self.cum_t[i - 1] if i > 0 else 0.0
        frac = (tau - t0) / max(self.cum_t[i] - t0, _EPS) if self.cum_t[i] > t0 else 1.0
        frac = min(1.0, max(0.0, frac))
        d = self.inicio[i] + self.largo[i] * frac
        lat, lng = self._interp(d)
        return lat, lng, self.vel[i]

    def pos(self, tau: float) -> Tuple[float, float, float, float]:
        """(lat, lng, velocidad_kmh, rumbo) a `tau` minutos del inicio de la fase."""
        lat, lng, v = self._posicion(tau)
        return lat, lng, v, self._rumbo(tau)

    def _interp(self, d: float) -> Tuple[float, float]:
        if d <= self.dist_anclas[0]:
            return self.anclas[0]
        if d >= self.dist_anclas[-1]:
            return self.anclas[-1]
        j = bisect.bisect_right(self.dist_anclas, d) - 1
        a = self.anclas[j]
        b = self.anclas[j + 1]
        span = self.dist_anclas[j + 1] - self.dist_anclas[j]
        if span <= 0.0:
            return a
        f = (d - self.dist_anclas[j]) / span
        return (a[0] * (1.0 - f) + b[0] * f, a[1] * (1.0 - f) + b[1] * f)

    def _rumbo(self, tau: float) -> float:
        """Tangente de la TRAYECTORIA sobre una ventana de `_RUMBO_VENTANA_S` segundos.

        ANTES era el demer entre el centro de celda `j` y el siguiente vertice distinto, o sea la
        direccion INSTANTANEA del segmento que se cruza. En una malla hexagonal el avance recto se
        hace en zig-zag de celdas, y ese vector puede apuntar a cualquier lado respecto de hacia
        donde va el camion. Medido contra el GPS real (`reportes/origen_radar_m5.md`): mediana de
        diferencia 43,9 grados, con 20,25 % de los puntos con geometria real casi opuestos a su
        desplazamiento efectivo. El estado que consume la politica tenia que decir la verdad.

        Los dos puntos de muestreo salen de `_posicion`, o sea **siguen las celdas de la ruta** (con
        su velocidad por celda), no una recta entre origen y destino. Si en la ventana no hay
        desplazamiento neto (parada, tramo degenerado) el rumbo no esta definido: se devuelve 0.0,
        como antes, en vez de inventar uno.
        """
        dt = _RUMBO_VENTANA_S / 60.0
        lat_a, lng_a, _va = self._posicion(tau - dt)
        lat_b, lng_b, _vb = self._posicion(tau + dt)
        if (lat_a, lng_a) == (lat_b, lng_b):
            return 0.0
        return _bearing(lat_a, lng_a, lat_b, lng_b)


class _Intervalo:
    """Fase de movimiento grabada del motor: [t0, t1], duracion D = t1 - t0."""

    __slots__ = ("camion_idx", "camion", "fase", "origen", "destino", "t0", "t1", "geo", "micro")

    def __init__(self, camion_idx: int, camion: str, fase: str, origen: str, destino: str, t0: float, t1: float):
        self.camion_idx = camion_idx
        self.camion = camion
        self.fase = fase
        self.origen = origen
        self.destino = destino
        self.t0 = t0
        self.t1 = t1
        self.geo: Optional[_Geometria] = None
        self.micro: Optional[Tuple[Tuple[float, float], ...]] = None

    @property
    def duracion(self) -> float:
        return self.t1 - self.t0


def _leer_coords_csv(ruta: str | os.PathLike) -> Dict[str, Tuple[float, float]]:
    """CSV pseudonimo -> (lat, lng). Columnas destino_pseudo|pseudo y lat/lng."""
    path = Path(ruta).expanduser().resolve()
    if anon_bridge.dentro_del_repo(path):
        raise RuntimeError(f"{ENV_RADAR_COORDS} no puede apuntar dentro del repo publico")
    out: Dict[str, Tuple[float, float]] = {}
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            pseudo = row.get("destino_pseudo") or row.get("pseudo") or row.get("seudonimo")
            if not pseudo:
                continue
            try:
                out[str(pseudo).strip()] = (float(row["lat"]), float(row["lng"]))
            except (KeyError, TypeError, ValueError):
                continue
    if not out:
        raise ValueError(f"CSV de coordenadas sin filas validas: {path}")
    return out


# ---------------------------------------------------------------------------------------
# Radar
# ---------------------------------------------------------------------------------------
class RadarDelDia:
    """Observador de radar de UN dia. Se construye ANTES de `engine.run()`.

    Cadencia: si no se pasa `cadencia_por_camion` para un camion, su rejilla de fijos sale de
    la distribucion MEDIDA del GPS real (`_grilla_de_fijos`). Solo los que si se pasan van a
    rejilla uniforme (lo usan los tests para pedir una cadencia exacta).

    Uso:
        radar = RadarDelDia(engine)                      # cadencia medida por camion
        radar = RadarDelDia(engine, cadencia_por_camion={"T01": 15, "T02": 300})
        engine.run()
        for obs in radar.tick_desde(0.0):
            ...
        radar.en(600.0)        # observacion puntual
        radar.cobertura()      # estadisticas enlace/interp (GATE R-0)
    """

    def __init__(self, engine, cadencia_por_camion: Optional[Dict[str, int]] = None,
                 paso_s: int = CADENCIA_PASO_S,
                 coords: Optional[Dict[str, Tuple[float, float]]] = None,
                 celdas_od: Optional[Dict[str, Sequence[Tuple[float, float]]]] = None,
                 paradas_gps: Optional[Dict[str, Tuple[float, float]]] = None):
        if getattr(engine, "_corrido", False):
            raise RuntimeError("RadarDelDia debe construirse ANTES de engine.run() (graba los eventos en vivo)")
        self._engine = engine
        self._mundo = engine.m
        self._rng = engine.m.rng
        self._topo = engine.m.topo
        self._campo = getattr(engine.m.truth, "campo", None)
        self._cfg = engine.cfg
        self._paso = float(paso_s) / 60.0
        if self._paso <= 0.0:
            raise ValueError("paso_s debe ser positivo")
        self._ids: Tuple[str, ...] = tuple(c.id for c in engine.camiones)
        self._cadencia: Dict[str, float] = {}
        self._grilla: Dict[str, List[float]] = {}
        expl = cadencia_por_camion or {}
        t_max = float(self._cfg.t_max)
        for cid in self._ids:
            if cid in expl:
                seg = int(expl[cid])
                if seg <= 0:
                    raise ValueError(f"cadencia invalida para {cid}: {seg} s")
                self._cadencia[cid] = seg / 60.0
            else:
                self._cadencia[cid] = float(paso_s) / 60.0  # respaldo declarado p/ diagnostico
                self._grilla[cid] = _grilla_de_fijos(cid, t_max)
        desconocidos = set(cadencia_por_camion or {}) - set(self._ids)
        if desconocidos:
            raise ValueError(f"cadencia para camiones inexistentes: {sorted(desconocidos)}")
        self._coords_param = dict(coords) if coords else None
        # MUNDO GPS (OPCION A, dictamen 9 de Safari): si llegan celdas materializadas por par y
        # direccion, el radar dibuja SOLO por ahi. Con este modo activo NO existe el fallback a
        # recta entre anclas ni a ancla sintetica: sin camino medido la corrida es invalida.
        self._celdas_od: Optional[Dict[str, Tuple[Tuple[float, float], ...]]] = None
        # POSICIONES OBSERVADAS de la parada, por seudonimo de geocerca (mundo GPS). Si el mundo las
        # trae, son el estado quieto del camion: lo que el GPS fijo, no un punto calculado.
        self._paradas_gps: Dict[str, Tuple[float, float]] = {
            str(k): (float(v[0]), float(v[1])) for k, v in (paradas_gps or {}).items()
            if v is not None and len(v) == 2}
        if celdas_od:
            # Claves admitidas: tupla (origen, destino) —la forma de `cargar_celdas_aristas`— o cadena
            # "origen>destino". Se normaliza a cadena para que la busqueda del tramo sea unica.
            normalizadas: Dict[str, Tuple[Tuple[float, float], ...]] = {}
            for k, v in celdas_od.items():
                if not v:
                    continue
                clave = k if isinstance(k, str) else f"{k[0]}>{k[1]}"
                normalizadas[clave] = tuple((float(p[0]), float(p[1])) for p in v)
            self._celdas_od = normalizadas or None
        self._coords_csv_cache: Optional[Dict[str, Tuple[float, float]]] = None
        self._coords_sint_cache: Optional[Dict[str, Tuple[float, float]]] = None
        self._aviso_sintetico = False
        self._anclas_campo: Optional[Dict[str, Tuple[float, float]]] = None
        self._anclas_mundo_cache: Optional[Dict[str, Tuple[float, float]]] = None
        # Micro-paradas dentro del tramo: OFF si no hay tabla apuntada (mundo idéntico a antes).
        self._micro = cargar_desde_entorno()
        # BANDA 1-30 materializada en POSICION (r22, decision #49): el mismo instrumento que el costo
        # de la pieza 6 (timemodel.banda_tramite vía micro_paradas.banda_rachas). Antes las ~lam
        # rachas/dia eran solo MINUTOS: el observador jamas las dibujaba como pausa y el gate r0 las
        # contaba 0 ("el generador no produce la banda que cree producir").
        self._banda_tf = None
        self._banda_min_min = 1.0
        if os.environ.get("SOPTRALOC_BANDA_PARADAS", "") == "on":
            from .timemodel import cargar_banda_1_30
            _bc = cargar_banda_1_30()
            self._banda_tf = _bc["tramo_fuera_predio"]
            self._banda_min_min = float(_bc["banda"]["min_min"])
        self._velocidades: Optional[CampoVelocidades] = cargar_velocidades()
        # Polilíneas observadas: OFF si no hay JSON apuntado (mundo idéntico a antes).
        self._polilineas: Optional[Polilineas] = cargar_polilineas()
        # Sitio de estacionamiento dentro del predio: OFF sin `SOPTRALOC_SITIOS`. Es capa de
        # OBSERVACIÓN (posición de un camión quieto, velocidad 0): no mueve ninguna llegada.
        self._sitios = cargar_sitios()
        self._sitio_cache: Dict[Tuple[str, str, int], Optional[Tuple[float, float]]] = {}
        self._micro_resumen: Dict[str, List[float]] = {}
        self._micro_vistos: set = set()

        self._historia: List[Tuple[float, tuple, tuple]] = []
        self._fantasmas: set = set()  # (camion_idx, fase_inicio) de deadheads de no-show
        self._intervalos: List[_Intervalo] = []
        self._geo_cache: Dict[Tuple, _Geometria] = {}
        # Trazos preguntados y SIN camino materializado. Cache aparte para no mezclar `False` con
        # objetos `_Geometria` en el diccionario de geometrías.
        self._geo_sin_camino: set = set()
        self._t_historia: List[float] = []
        self._finalizado = False

        self._originales: Dict[str, object] = {}
        self._instalar_grabadores()
        self._grabar()  # estado inicial (t = 0, camiones en el patio)

    # ---------------------------------------------------------------- grabado de eventos
    def _instalar_grabadores(self) -> None:
        eng = self._engine

        def envolver(nombre: str):
            original = getattr(eng, nombre)

            def grabador(*args, _original=original, **kw):
                out = _original(*args, **kw)
                self._grabar()
                return out

            setattr(eng, nombre, grabador)
            self._originales[nombre] = original

        for nombre in _EVENTOS_GRABADOS:
            envolver(nombre)

        # deadhead fantasma del no-show: el camion NUNCA partio; se excluye del movimiento.
        original_ini = eng._iniciar

        def iniciar(c, s, _original=original_ini):
            _original(c, s)
            if s.ev is not None and s.ev.get("no_llega") and c.fase == "deadhead" and c.fase_inicio is not None:
                self._fantasmas.add((c.idx, c.fase_inicio))

        setattr(eng, "_iniciar", iniciar)
        self._originales["_iniciar"] = original_ini

    def _grabar(self) -> None:
        eng = self._engine
        cams = tuple(
            (c.fase, c.fase_inicio, c.fase_origen, c.fase_destino, c.loc, c.bloqueado)
            for c in eng.camiones
        )
        servs = tuple((s.estado, s.camion, s.ventana, s.conocido) for s in eng.servicios)
        previo = self._historia[-1] if self._historia else None
        if previo is not None and previo[1] == cams and previo[2] == servs:
            return  # nada cambio: no se duplica estado
        self._historia.append((eng.t, cams, servs))

    def desmontar(self) -> None:
        """Restituye los metodos originales del engine (higiene de tests)."""
        for nombre in list(self._originales):
            try:
                delattr(self._engine, nombre)
            except AttributeError:
                pass
        self._originales.clear()

    # ---------------------------------------------------------------- finalizacion
    def _finalizar(self) -> None:
        if self._finalizado:
            return
        self._finalizado = True
        self._t_historia = [e[0] for e in self._historia]
        previo: Dict[int, tuple] = {}
        for t, cams, _servs in self._historia:
            for i, cam in enumerate(cams):
                key = cam[:4]  # (fase, fase_inicio, fase_origen, fase_destino)
                if previo.get(i) == key:
                    continue
                prev = previo.get(i)
                if prev is not None and prev[0] in FASES_MOVIMIENTO and (i, prev[1]) not in self._fantasmas:
                    self._intervalos.append(
                        _Intervalo(i, self._ids[i], prev[0], prev[2], prev[3], prev[1], t)
                    )
                previo[i] = key
        t_final = self._historia[-1][0] if self._historia else 0.0
        for i, prev in previo.items():
            if prev[0] in FASES_MOVIMIENTO and (i, prev[1]) not in self._fantasmas:
                self._intervalos.append(_Intervalo(i, self._ids[i], prev[0], prev[2], prev[3], prev[1], t_final))

    def _estado(self, t: float) -> Tuple[tuple, tuple]:
        idx = bisect.bisect_right(self._t_historia, t + _EPS) - 1
        if idx < 0:
            idx = 0
        _t, cams, servs = self._historia[idx]
        return cams, servs

    def _intervalo_de(self, camion_idx: int, t: float) -> Optional[_Intervalo]:
        """Intervalo activo del camion en t; si el dia se corto en plena fase, el ULTIMO
        empezado (la posicion queda congelada donde el motor dejo de simular)."""
        contenedor: Optional[_Intervalo] = None
        ultimo: Optional[_Intervalo] = None
        for iv in self._intervalos:
            if iv.camion_idx != camion_idx or iv.t0 - _EPS > t:
                continue
            if iv.t1 + _EPS >= t and (contenedor is None or iv.t0 > contenedor.t0):
                contenedor = iv
            if ultimo is None or (iv.t0, iv.t1) > (ultimo.t0, ultimo.t1):
                ultimo = iv
        return contenedor if contenedor is not None else ultimo

    # ---------------------------------------------------------------- coordenadas
    def _anclas_del_campo(self) -> Dict[str, Tuple[float, float]]:
        if self._anclas_campo is not None:
            return self._anclas_campo
        anclas: Dict[str, Tuple[float, float]] = {}
        if self._campo is not None:
            for (origen, destino), rid in sorted(self._campo._pair_to_route.items()):
                segs = self._campo.routes.get(rid) or ()
                if not segs or not segs[0].cells or not segs[-1].cells:
                    continue
                if origen not in anclas:
                    c = _centro_de_celda(segs[0].cells[0][0])
                    if c is not None:
                        anclas[origen] = c
                if destino not in anclas:
                    c = _centro_de_celda(segs[-1].cells[-1][0])
                    if c is not None:
                        anclas[destino] = c
        self._anclas_campo = anclas
        return anclas

    def _coords_csv(self) -> Dict[str, Tuple[float, float]]:
        """Coordenadas desde el CSV parametrico.

        OJO: el atributo de cache se llama `_coords_csv_cache`, NO `_coords_csv`: asignar
        `self._coords_csv = None` en `__init__` tapaba este metodo y el radar reventaba con
        `'NoneType' object is not callable` en cuanto un nodo no tenia ancla de campo (el camino
        del 70 % de las fases reales). Queda test cubierto en test_radar.py.
        """
        if self._coords_csv_cache is None:
            ruta = os.environ.get(ENV_RADAR_COORDS, "").strip()
            self._coords_csv_cache = _leer_coords_csv(ruta) if ruta else {}
        return self._coords_csv_cache

    def _coords_de_nodo(self, nodo: str) -> Tuple[Tuple[float, float], str]:
        """Posicion de un nodo. PRECEDENCIA: ancla verificada antes que ancla de campo.

        Por que el orden es este (medido 20-12, `reportes/anclas_fuera_del_predio.md`):
        `_anclas_del_campo()` toma el centro de la primera/ultima celda H3 de la ruta, y esa celda
        suele ser una celda de CALLE (por donde entra el camion), no el predio. Usarla como
        posicion del nodo hacia que el sim **estacionara la flota en la calle**: 10 de 11 nodos
        quietos caian fuera de toda geocerca y el 99,7 % de la quietud simulada era CALLE (real:
        6,1 %). La ancla del CSV parametrico (`SOPTRALOC_RADAR_COORDS`) es la verificada por
        geocerca, asi que manda ella y el campo queda como respaldo para nodos sin ancla.
        Medido con el orden invertido: 11/11 nodos dentro de predio y CALLE 0,0 %.
        """
        pseudo = self._topo.nodos[nodo].pseudo
        if self._celdas_od:
            # MODO MUNDO GPS — escalera de anclaje del decreto 10 (enmendado en el dictamen 12: sin
            # centroide en el codigo), con procedencia por tramo:
            #   1. POSICION OBSERVADA DE LA PARADA (fixes quietos de ESA geocerca, mediana del mundo).
            #      Es el estado quieto real; la identidad del lugar sigue siendo el id de geocerca.
            #   2. CSV parametrico verificado por geocerca (vocabulario del mundo sintetico; en el
            #      mundo GPS normalmente no pega: por eso el peldano 1 existe).
            #   3. PORTON EFECTIVO: mediana de los extremos de las cadenas observadas, o sea donde la
            #      flota CRUZA la frontera (calle). Sirve para topologia y rumbo; medir quietud ahi
            #      da fuera del predio, y por eso va despues de la parada observada.
            #   4. NINGUNA: HUECO DE ANCLA DECLARADO (RuntimeError). Sin centroide y sin grilla.
            c = self._paradas_gps.get(pseudo)
            if c is not None:
                return c, "gps_parada"
            c = self._coords_csv().get(pseudo)
            if c is not None:
                return c, "gps_parada"
            c = self._anclas_del_mundo().get(pseudo)
            if c is not None:
                return c, "gps_porton"
            raise RuntimeError(
                f"modo mundo GPS: sin ancla para el nodo {nodo} ({pseudo}). No hay fix de parada ni "
                "cadena observada que lo ancle; el respaldo SINTETICO y el centroide estan prohibidos "
                "en este modo (decreto 10): hueco de ancla declarado = el servicio no entra al mundo."
            )
        if self._coords_param is not None:
            c = self._coords_param.get(pseudo)
            if c is not None:
                return c, "interp"
        c = self._coords_csv().get(pseudo)
        if c is not None:
            return c, "interp"
        c = self._anclas_del_campo().get(pseudo)
        if c is not None:
            return c, "campo"
        if self._celdas_od:
            # Modo mundo GPS: publicar una posicion inventada falsearia el ESTADO que observa la
            # politica (y el rumbo que se mide). Aca no se advierte: se rechaza la corrida.
            raise RuntimeError(
                f"modo mundo GPS: sin ancla verificada para el nodo {nodo} ({pseudo}). El respaldo "
                "SINTETICO esta prohibido en este modo (dictamen 9, condicion b): o el nodo tiene "
                "ancla del mundo observado, o el servicio no existe."
            )
        # Ultima salida: geometria SINTETICA declarada. El radar no puede dejar de emitir porque
        # falte una ancla (eso dejaba al dia sin observaciones y al gate sin muestra). Lo que si
        # hace obligatorio es DECLARARLO: cada punto sale con origen_dato="sintetico" y el gate R-0
        # imprime la cobertura, asi que un mapa inventado se ve en el informe, no se esconde.
        c = self._coords_sinteticas().get(pseudo)
        if c is not None:
            if not self._aviso_sintetico:
                self._aviso_sintetico = True
                print(f"AVISO radar: sin ancla de campo para {pseudo}: geometria SINTETICA "
                      "(origen_dato='sintetico'). Los puntos de esos nodos no miden geometria real.",
                      file=sys.stderr)
            return c, "sintetico"
        raise RuntimeError(f"radar sin coordenadas para el nodo {nodo} ({pseudo}); "
                           f"falta ancla de campo, parametro coords o {ENV_RADAR_COORDS}")

    def _anclas_del_mundo(self) -> Dict[str, Tuple[float, float]]:
        """Ancla de cada nodo derivada de las CADENAS OBSERVADAS de ese predio (no del poligono).

        Regla: la posicion del nodo es la mediana de los EXTREMOS de las cadenas que salen de el (y,
        si no salen cadenas, de las que llegan). Un extremo de cadena es el punto de la calle donde
        el camion ya estaba midiendo al entrar/salir del predio, o sea el porton efectivo — que es
        justamente lo que el deliberante de anclaje recomendo sobre el centroide del poligono. No es
        una posicion del predio: es donde la flota cruza. Queda declarado como aproximacion a la
        capa `sitios` (posicion observada por parada), que es el paso siguiente.
        """
        if self._anclas_mundo_cache is not None:
            return self._anclas_mundo_cache
        salen: Dict[str, List[Tuple[float, float]]] = {}
        llegan: Dict[str, List[Tuple[float, float]]] = {}
        for clave, pts in (self._celdas_od or {}).items():
            if ">" not in clave or len(pts) < 2:
                continue
            origen, destino = clave.split(">", 1)
            salen.setdefault(origen, []).append(pts[0])
            llegan.setdefault(destino, []).append(pts[-1])

        def _mediana(pts: List[Tuple[float, float]]) -> Tuple[float, float]:
            la = sorted(p[0] for p in pts)
            ln = sorted(p[1] for p in pts)
            m = len(la) // 2
            lat = la[m] if len(la) % 2 else 0.5 * (la[m - 1] + la[m])
            lng = ln[m] if len(ln) % 2 else 0.5 * (ln[m - 1] + ln[m])
            return (round(lat, 6), round(lng, 6))

        anclas: Dict[str, Tuple[float, float]] = {}
        for pseudo in set(salen) | set(llegan):
            anclas[pseudo] = _mediana(salen.get(pseudo) or llegan.get(pseudo) or [])
        self._anclas_mundo_cache = anclas
        return anclas

    def _coords_sinteticas(self) -> Dict[str, Tuple[float, float]]:
        """Grilla determinista pseudo -> (lat, lng), la MISMA formula de la grilla de los tests.

        Clave por INDICE DE NODO ORDENADO: misma topologia => mismas coordenadas en cada corrida. No
        es un mapa: es un respaldo para que el mundo siga rodando cuando falta una ancla.
        """
        if self._coords_sint_cache is None:
            coords: Dict[str, Tuple[float, float]] = {}
            for k, nodo in enumerate(sorted(self._topo.nodos)):
                coords[self._topo.nodos[nodo].pseudo] = (-33.0 - 0.05 * k, -70.6 + 0.017 * k)
            self._coords_sint_cache = coords
        return self._coords_sint_cache

    # ---------------------------------------------------------------- geometria de fases
    def _geometria(self, iv: _Intervalo) -> _Geometria:
        if iv.geo is not None:
            return iv.geo
        if self._celdas_od:
            geo = self._geometria_mundo_gps(iv)
            if geo is None:
                # Sin celdas materializadas la pierna NO existe en el dia: HUECO DECLARADO
                # (sano juicio Flaco 23-12, orden Safari "resuelvan") en vez de abortar la corrida
                # entera por un solo servicio no dibujable. El camion queda anclado al nodo de origen,
                # 0 km inventados, y la duracion comprometida intacta (los trazos que SI se dibujan
                # siguen siendo todos con traza observada: el sello de "traza > 0" no se toca).
                geo = self._geometria_interp(iv, max(iv.duracion, _EPS))
                geo.origen_dato = "hueco_declarado"
                return geo
            iv.geo = geo
            return geo
        t0 = iv.t0
        dur = max(iv.duracion, _EPS)
        # P2 (r20, decision Safari 23-12): el puente par->nodos con la curva OBSERVADA manda antes
        # que la malla vieja de route_cells ("las 4 claves traen rutas que medían otra cosa": su
        # espina de 224 celdas / 107 km no era el tramo medido del par).
        geo = self._geometria_traza(iv, dur)
        if geo is not None:
            iv.geo = geo
            return geo
        rid = None
        if self._campo is not None:
            rid = self._campo.route_key(self._topo.nodos[iv.origen].pseudo, self._topo.nodos[iv.destino].pseudo)
        geo = self._geometria_de_ruta(rid, t0, dur, iv) if rid else None
        if geo is None:
            geo = self._geometria_interp(iv, dur)
        iv.geo = geo
        return geo

    def _geometria_mundo_gps(self, iv: _Intervalo) -> Optional[_Geometria]:
        """Traza del mundo GPS: los centros de las celdas que la flota piso, en orden, SIN inventar.

        La geometria es observada (celdas de `celdas_aristas_v1.parquet`, enlazadas por identidad
        auditada y por direccion). La velocidad por tramo es UNIFORME y sale de la duracion
        comprometida D y de los metros medidos: no se le pone un campo de velocidades encima porque
        el campo esta construido sobre el vocabulario de celdas del puente, no sobre esta malla
        (dictamen D3 de Safari: una variable a la vez).`origen_dato = "gps_traza"` para que el gate
        R-0 lo cuente como geometria observada y no como `campo` ni como `interp`.
        """
        po = self._topo.nodos[iv.origen].pseudo
        pdst = self._topo.nodos[iv.destino].pseudo
        if po == pdst:
            # El dia pidio un tramo de un nodo sobre si mismo (el camion sigue en el mismo predio).
            # No hay desplazamiento que dibujar, entonces no hay geometria que inventar: se publica
            # el punto quieto con velocidad y rumbo cero. No es un fallback: es un tramo de cero
            # metros, y por eso lleva `origen_dato` propio y no cuenta como geometria observada.
            geo = self._geometria_interp(iv, max(iv.duracion, _EPS))
            geo.origen_dato = "sin_desplazamiento"
            return geo
        clave = ("gps", po, pdst, iv.duracion)
        if clave in self._geo_sin_camino:
            return None
        pts = self._celdas_od.get(f"{po}>{pdst}") or ()
        if len(pts) < 2:
            self._geo_sin_camino.add(clave)
            return None
        cum: List[float] = [0.0]
        for (la, lb), (ma, mb) in zip(pts[:-1], pts[1:]):
            cum.append(cum[-1] + 1000.0 * _haversine_km(la, lb, ma, mb))
        dist_total = cum[-1]
        if dist_total <= _EPS:
            self._geo_sin_camino.add(clave)
            return None
        dur = max(iv.duracion, _EPS)
        v_kmh = (dist_total / 1000.0) / (dur / 60.0)
        inicio = cum[:-1]
        largo = [cum[i + 1] - cum[i] for i in range(len(pts) - 1)]
        geo = _Geometria("gps_traza", pts, cum, inicio, largo, [v_kmh] * len(largo), enlace=True)
        self._geo_cache[clave] = geo
        return geo

    def _geometria_de_ruta(self, rid: str, t0: float, dur: float,
                           iv: Optional[_Intervalo] = None) -> Optional[_Geometria]:
        """Perfil sobre celdas de route_cells, REESCALADO a la duracion comprometida D."""
        clave = ("ruta", rid, t0, dur)
        cache = self._geo_cache.get(clave)
        if cache is not None:
            return cache
        segs = self._campo.routes.get(rid)
        celdas = []
        if segs:
            for seg in segs:
                for celda, direccion, metros in seg.cells:
                    if metros > 0.0:
                        celdas.append((celda, direccion, metros, seg.supersegment_id))
        if not celdas:
            return None
        centros = [_centro_de_celda(c[0]) for c in celdas]
        if any(c is None for c in centros):
            return None  # sin h3 no hay geometria decodificable: cae a interp
        slot, dow_ef = self._campo.latent_key_slot(t0, self._mundo.dow)
        vel: List[float] = []
        for celda, direccion, _metros, ss in celdas:
            mu, _sigma = self._campo.query(celda, direccion, slot, dow_ef)
            z = self._campo.latente_supersegmento(ss, slot, dow_ef, self._rng)
            if self._velocidades is not None:
                # DATOS DEL MUNDO: velocidad real medida en ESA celda. La clave del sorteo lleva la
                # ruta, no el camion, porque la geometria esta cacheada por ruta+instante: dos camiones
                # que van por la misma ruta en el mismo slot comparten el sorteo (determinista).
                vel.append(min(_VEL_MAX, max(_VEL_MIN, self._velocidades.velocidad(
                    self._rng, (rid, celda, slot, dow_ef), celda))))
            else:
                vel.append(min(_VEL_MAX, max(_VEL_MIN, mu * math.exp(z))))
        t_raw = sum(0.06 * metros / v for (_c, _d, metros, _s), v in zip(celdas, vel))
        if t_raw <= 0.0:
            return None
        k = dur / t_raw  # reescalado: la integral de tiempo queda EXACTAMENTE en D
        inicio, largo, vel_obs = [], [], []
        acc = 0.0
        for ( _celda, _direccion, metros, _ss), v in zip(celdas, vel):
            inicio.append(acc)
            largo.append(metros)
            vel_obs.append(min(_VEL_MAX * 1000.0, max(_VEL_MIN / 1000.0, v / k)))
            acc += metros
        anclas, dist_anclas = [], []
        for i, centro in enumerate(centros):
            anclas.append(centro)
            dist_anclas.append(inicio[i] + largo[i] / 2.0)
        anclas.append(centros[-1])
        dist_anclas.append(acc)
        origen_dato = "campo"
        if self._polilineas is not None and iv is not None:
            # Solo se cambian los VERTICES: `inicio`, `largo` y `vel_obs` quedan intactos, así que
            # la integral de tiempo (y por lo tanto la llegada) es la misma de siempre. La polilínea
            # se remuestrea por fraccion de su propio largo porque su longitud medida puede
            # diferir de los metros de la malla.
            fracs = [(inicio[i] + largo[i] / 2.0) / acc for i in range(len(celdas))] + [1.0]
            obs = self._polilineas.vertices(
                self._topo.nodos[iv.origen].pseudo, self._topo.nodos[iv.destino].pseudo, fracs)
            if obs and len(obs) == len(anclas):
                anclas = obs
                origen_dato = "traza"
        geo = _Geometria(origen_dato, anclas, dist_anclas, inicio, largo, vel_obs)
        self._geo_cache[clave] = geo
        return geo

    def _geometria_traza(self, iv: _Intervalo, dur: float) -> Optional[_Geometria]:
        """Curva OBSERVADA del puente par->nodos (31_polilineas_a_nodos + SOPTRALOC_POLILINEAS).

        P2 de la r20 (decision Safari 23-12): la geometria es SOLO la polilinea medida — km reales
        por haversine sobre la traza, nunca recta —, `origen_dato="traza"`, `enlace=True`. La
        velocidad por segmento sale del campo de velocidades de la celda h3 del punto medio (con su
        cadena de fallbacks de capa) REESCALADA por k para integrar exactamente D: misma convencion
        del modo mundo-GPS (dictamen D3: una variable a la vez; la llegada del libro no se mueve).
        Sin polilinea observada del par devuelve None y la cadena sigue (malla vieja -> hueco).
        """
        if self._polilineas is None:
            return None
        po = self._topo.nodos[iv.origen].pseudo
        pdst = self._topo.nodos[iv.destino].pseudo
        if po == pdst:
            return None
        pts = self._polilineas.camino(po, pdst)
        if pts is None or len(pts) < 2:
            return None
        clave = ("traza", po, pdst, iv.duracion)
        cache = self._geo_cache.get(clave)
        if cache is not None:
            return cache
        cum: List[float] = [0.0]
        for (la, lb), (ma, mb) in zip(pts[:-1], pts[1:]):
            cum.append(cum[-1] + 1000.0 * _haversine_km(la, lb, ma, mb))
        inicio = cum[:-1]
        largo = [cum[i + 1] - cum[i] for i in range(len(pts) - 1)]
        dist_total = cum[-1]
        if dist_total <= _EPS:
            return None
        dur = max(dur, _EPS)
        vel_m: List[float] = []
        import h3  # dependencia del venv de ML (igual que _centro_de_celda)
        for i in range(len(pts) - 1):
            la_m = (pts[i][0] + pts[i + 1][0]) / 2.0
            ln_m = (pts[i][1] + pts[i + 1][1]) / 2.0
            v = 15.0  # respaldo declarado: sin campo de velocidades, tramo urbano moderado
            if self._velocidades is not None:
                try:
                    celda = h3.latlng_to_cell(la_m, ln_m, 8)
                except Exception:  # noqa: BLE001 - sin h3 valida no hay celda que cotizar
                    celda = ""
                if celda:
                    v = self._velocidades.velocidad(self._rng, ("traza", po, pdst, i), celda)
            vel_m.append(min(_VEL_MAX, max(_VEL_MIN, float(v))))
        t_raw = sum(0.06 * m / v for m, v in zip(largo, vel_m))
        if t_raw <= 0.0:
            return None
        k = dur / t_raw  # reescalado: la integral de tiempo queda EXACTAMENTE en D (contrato de llegada)
        vel_obs = [min(_VEL_MAX * 1000.0, max(_VEL_MIN / 1000.0, v / k)) for v in vel_m]
        geo = _Geometria("traza", pts, cum, inicio, largo, vel_obs, enlace=True)
        self._geo_cache[clave] = geo
        return geo

    def _geometria_interp(self, iv: _Intervalo, dur: float) -> _Geometria:
        # REGLA M5/M4 (Flaco->Safari 22-12-2026, aplicada 23-12 con sano juicio): la recta entre
        # anclas es geometria inventada y causa dominante del desvio de M5 (interp aporta 85-100 %
        # del error del peor sector; ver m5_interp_vs_campo.md y origen_radar_m5.md). "La pierna no
        # existe en el dia": cuando el mundo TRAE malla (campo o celdas_od) un par sin enlace NO se
        # dibuja recta, entra como HUECO DECLARADO: camion anclado al nodo de origen, 0 km
        # inventados, 0 km/h (tramo degenerado de rumbo 0, tolerado por _Geometria), y la cuenta de
        # tiempos del libro intacta (la llegada respeta la duracion comprometida). La recta solo
        # queda como render de SPEC para mundos totalmente SIN datos (los 6 tests obligatorios de la
        # spec de tracking corren "sin campo" y la spec exige trazado continuo). Opt-in de
        # exploracion / mundo viejo: SOPTRALOC_RECTA_OK=1.
        if (self._campo is not None or self._celdas_od) and os.environ.get("SOPTRALOC_RECTA_OK", "") != "1":
            clave_h = ("hueco", iv.origen, iv.destino, iv.duracion)
            hueco = self._geo_cache.get(clave_h)
            if hueco is not None:
                return hueco
            (lat_a, lng_a), _oa = self._coords_de_nodo(iv.origen)
            hueco = _Geometria("hueco_declarado", [(lat_a, lng_a), (lat_a, lng_a)],
                               [0.0, 0.0], [0.0], [0.0], [0.0], enlace=False)
            self._geo_cache[clave_h] = hueco
            return hueco
        clave = ("interp", iv.origen, iv.destino, dur)
        cache = self._geo_cache.get(clave)
        if cache is not None:
            return cache
        (lat_a, lng_a), _oa = self._coords_de_nodo(iv.origen)
        (lat_b, lng_b), _ob = self._coords_de_nodo(iv.destino)
        dist_m = _haversine_km(lat_a, lng_a, lat_b, lng_b) * 1000.0
        vel = (dist_m / 1000.0) / (dur / 60.0) if dur > 0.0 else 0.0
        geo = _Geometria("interp", [(lat_a, lng_a), (lat_b, lng_b)], [0.0, max(dist_m, _EPS)],
                         [0.0], [max(dist_m, _EPS)], [vel], enlace=False)
        self._geo_cache[clave] = geo
        return geo

    # ---------------------------------------------------------------- micro-paradas
    def _perfil_micro(self, iv: _Intervalo, geo: _Geometria) -> Optional[Tuple[Tuple[float, float], ...]]:
        """Perfil de micro-paradas del intervalo, o `None` si la feature esta apagada.

        Se deriva una vez por intervalo y se guarda en el propio intervalo. El resumen por camion se
        cuenta con un conjunto de vistos, no con el cache: el entorno de decision (`_RadarVivo`)
        reconstruye los intervalos en cada consulta y volveria a contar lo mismo.
        """
        if self._micro is None:
            return None
        clave = (iv.camion, iv.t0, iv.origen, iv.destino)
        if iv.micro is None:
            iv.micro = self._micro.perfil(self._rng, clave, iv.duracion, geo.dist_total_m,
                                          banda_tf=self._banda_tf,
                                          banda_min_min=self._banda_min_min)
        if iv.micro and clave not in self._micro_vistos:
            self._micro_vistos.add(clave)
            r = self._micro_resumen.setdefault(iv.camion, [0.0, 0.0])
            r[0] += len(iv.micro)
            r[1] += sum(f - i for i, f in iv.micro)
        return iv.micro or None

    def resumen_micro_paradas(self) -> Dict[str, Dict[str, float]]:
        """Paradas y minutos parados **por camion** de la corrida observada.

        Existe para la condicion de evaluador: cada corrida reporta n por camion, no solo el pool.
        Vacio si la feature esta apagada.
        """
        return {c: {"n_paradas": int(v[0]), "min_parados": round(v[1], 2)}
                for c, v in sorted(self._micro_resumen.items())}

    def resumen_velocidades(self) -> Dict[str, object]:
        """Cobertura del campo de velocidades real en la corrida observada.

        Devuelve cuantas veces el perfil de un tramo salio de la celda medida y cuantas del respaldo
        global. Va en el informe porque **una celda sin dato no es dato**: si el respaldo manda, hay
        que verlo, no esconderlo. Vacio si la feature esta apagada.
        """
        if self._velocidades is None:
            return {}
        tot = self._velocidades.golpes_celda + self._velocidades.golpes_global
        capas = self._velocidades.golpes_tier
        nombres = {1: "medicion_directa", 2: "heredada_padre", 3: "vecinos"}
        por_capa = {nombres.get(k, f"capa_{k}"): v for k, v in sorted(capas.items())}
        if self._velocidades.golpes_global:
            por_capa["respaldo_global"] = self._velocidades.golpes_global
        # "fraccion_con_dato_real" se mantiene por compatibilidad con el informe, pero NO es
        # fraccion de medicion directa: incluye herencias del padre y vecinos. La de arriba es la
        # que hay que leer para saber cuanto es dato y cuanto es derivacion.
        return {
            "fuente": os.path.basename(self._velocidades.fuente),
            "celdas_disponibles": len(self._velocidades.celdas),
            "consultas_celda": self._velocidades.golpes_celda,
            "consultas_respaldo_global": self._velocidades.golpes_global,
            "fraccion_con_dato_real": round(self._velocidades.golpes_celda / tot, 4) if tot else 0.0,
            "cobertura_por_capa": por_capa,
            "fraccion_medicion_directa": round(capas.get(1, 0) / tot, 4) if tot else 0.0,
        }

    # ---------------------------------------------------------------- puntos
    def _punto(self, camion_idx: int, t: float, feed: bool = True) -> Optional[PuntoRadar]:
        cams, _servs = self._estado(t)
        fase, fase_inicio, fase_origen, fase_destino, loc, _bloqueado = cams[camion_idx]
        iv = None
        if fase in FASES_MOVIMIENTO and (camion_idx, fase_inicio) not in self._fantasmas:
            iv = self._intervalo_de(camion_idx, t)
        if iv is not None:
            geo = self._geometria(iv)
            if feed and geo.origen_dato == "hueco_declarado":
                # P1 (r20, decision Safari 23-12, feed-gap v2): la pierna sin datos NO existe en el
                # dia, asi que tampoco en la cinta del observador. Una caida real de señal GPS no
                # genera ticks: un dato inexistente no se materializa ni siquiera quieto en el
                # origen (r19 lo habia hecho y eso inflaba las estancias: M4 323 min vs 0,8 real).
                # `punto_en` (introspeccion) responde con el ultimo fix conocido via feed=False.
                return None
            tau = min(max(t - iv.t0, 0.0), iv.duracion)
            parado = False
            perfil = self._perfil_micro(iv, geo)
            if perfil:
                # reescalado: la parada congela la posicion pero el tramo termina en el destino en el
                # minuto prometido (ver micro_paradas.avance_reescalado).
                tau, parado = avance_reescalado(tau, perfil, iv.duracion)
            lat, lng, vel, rumbo = geo.pos(tau)
            if parado:
                vel = 0.0
            return PuntoRadar(self._ids[camion_idx], t, lat, lng, vel, rumbo, True, None, geo.origen_dato)
        # quieto: en el nodo de la fase quieta, o en su ultima ubicacion conocida
        nodo = fase_origen if fase in FASES_QUIETAS else loc
        (lat, lng), origen_dato = self._coords_de_nodo(nodo)
        nodo_obj = self._topo.nodos[nodo]
        pseudo = nodo_obj.pseudo
        if self._sitios is not None:
            # `fase_inicio` viene None en el estado inicial (el camion todavia no tuvo fase). Se le
            # da clave -1, que es un sitio mas del pool: sigue siendo congelado y determinista.
            clave = (self._ids[camion_idx], pseudo,
                     -1 if fase_inicio is None else int(round(float(fase_inicio))))
            if clave not in self._sitio_cache:
                self._sitio_cache[clave] = self._sitios.ofset(*clave)
            ofset = self._sitio_cache[clave]
            if ofset is not None:
                lat, lng = self._sitios.desplazar(lat, lng, ofset)
        return PuntoRadar(self._ids[camion_idx], t, lat, lng, 0.0, 0.0, False,
                          etiqueta_geocerca(nodo_obj), origen_dato)

    def punto_en(self, camion_id: str, t: float) -> PuntoRadar:
        """Punto EXACTO de un camion en t (sin cadencia; util para verificar el reescalado)."""
        self._finalizar()
        if camion_id not in self._cadencia:
            raise KeyError(f"camion desconocido: {camion_id}")
        return self._punto(self._ids.index(camion_id), float(t), feed=False)

    # ---------------------------------------------------------------- observaciones
    def _refrescar(self) -> None:
        """Re-indexa la historia sin CERRAR el dia (para mirar el radar a mitad de corrida).

        OJO: el radar graba al TERMINAR cada handler del motor y el entorno de decision esta
        estacionado DENTRO de un handler (`assign`/`repivot`). Sin `registrar()`, la foto del paso
        seria la del evento anterior y las promesas saldrian vacias en el primer punto de decision
        (aunque haya 24 pendientes). Registrar solo deduplica y lee: no toca el mundo.
        """
        self._grabar()
        self._t_historia = [e[0] for e in self._historia]

    def instantaneo(self, t_min: float) -> Observacion:
        """Snapshot de toda la flota en t_min DURANTE la corrida (no cierra el dia).

        Lo necesita el entorno de decision: pregunta en cada punto de decision, con el motor
        todavia corriendo. `en()` en cambio es para despues de `run()` (ahí si cierra).
        """
        self._refrescar()
        return self._observacion_en(float(t_min))

    def en(self, t_min: float) -> Observacion:
        """Snapshot de TODA la flota en t_min. Cada camion reporta su ULTIMO FIJO propio."""
        self._finalizar()
        return self._observacion_en(float(t_min))

    def _observacion_en(self, t: float) -> Observacion:
        puntos = []
        for i, cid in enumerate(self._ids):
            grilla = self._grilla.get(cid)
            if grilla is not None:
                j = bisect.bisect_right(grilla, t + _EPS) - 1
                t_fijo = grilla[j] if j >= 0 else 0.0
            else:
                cad = self._cadencia[cid]
                n_fijo = int(t / cad + _EPS)
                t_fijo = min(max(n_fijo * cad, 0.0), max(t, 0.0))
            p = self._punto(i, t_fijo)
            if p is not None:  # feed-gap P1: tramo no dibujable = sin tick (senal caida)
                puntos.append(p)
        return Observacion(t=t, puntos=tuple(puntos), promesas=self._promesas(t))

    def tick_desde(self, t0: float) -> Iterator[Observacion]:
        """Itera observaciones cada `paso` minutos desde t0 hasta t_max del dia."""
        t = float(t0)
        t_max = self._cfg.t_max
        while t <= t_max + _EPS:
            yield self.en(t)
            t += self._paso

    def _promesas(self, t: float) -> Tuple[Tuple[str, float, Tuple[float, float]], ...]:
        _cams, servs = self._estado(t)
        out = []
        for j, (estado, _camion, ventana, conocido) in enumerate(servs):
            if not conocido or estado not in ESTADOS_ACTIVOS:
                continue
            w = (float(ventana[0]), float(ventana[1]))
            if w[1] <= 0.0:
                continue  # retornos hijos: sin ventana de promesa
            out.append((self._servicio_id(j), w[0] - t, w))
        out.sort(key=lambda p: p[0])
        return tuple(out)

    def _servicio_id(self, j: int) -> str:
        return self._engine.servicios[j].id

    # ---------------------------------------------------------------- diagnostico (GATE R-0)
    def cobertura(self) -> Dict[str, object]:
        """Estadisticas de procedencia de las fases de movimiento del dia (sin PII)."""
        self._finalizar()
        detalle = []
        n_campo = n_traza = n_interp = n_sin_h3 = n_hueco = 0
        pares: Dict[Tuple[str, str], str] = {}
        for iv in self._intervalos:
            geo = self._geometria(iv)
            if geo.enlace:
                # puede venir de la malla ("campo") o de la traza observada ("traza"); ambos tienen
                # enlace en route_cells, y esa es la cuenta que compara con el puente (b).
                if geo.origen_dato in ("traza", "gps_traza"):
                    n_traza += 1
                else:
                    n_campo += 1
            elif geo.origen_dato == "hueco_declarado":
                n_hueco += 1
            else:
                n_interp += 1
                rid = self._campo.route_key(
                    self._topo.nodos[iv.origen].pseudo, self._topo.nodos[iv.destino].pseudo
                ) if self._campo is not None else None
                if rid and self._campo.routes.get(rid):
                    n_sin_h3 += 1
            par = (iv.origen, iv.destino)
            pares.setdefault(par, geo.origen_dato)
            detalle.append({
                "camion": iv.camion, "fase": iv.fase, "origen": iv.origen, "destino": iv.destino,
                "t0": round(iv.t0, 6), "t1": round(iv.t1, 6), "dur_min": round(iv.duracion, 6),
                "origen_dato": geo.origen_dato, "n_celdas": len(geo.largo),
                "distancia_m": round(geo.dist_total_m, 3),
                "vel_media_kmh": round(sum(geo.vel) / len(geo.vel), 4) if geo.vel else 0.0,
            })
        return {
            "n_intervalos_movimiento": len(self._intervalos),
            "n_campo": n_campo,
            "n_traza": n_traza,
            "n_interp": n_interp,
            "n_interp_sin_h3": n_sin_h3,
            "n_hueco_declarado": n_hueco,
            "pares_unicos": len(pares),
            "pares_con_enlace": sum(1 for v in pares.values() if v in ("campo", "traza", "gps_traza")),
            "pares_interp": sum(1 for v in pares.values() if v not in ("campo", "traza", "gps_traza")),
            "polilineas": self._polilineas.resumen() if self._polilineas is not None else {},
            "sitios": self._sitios.resumen() if self._sitios is not None else {},
            "detalle": detalle,
        }
