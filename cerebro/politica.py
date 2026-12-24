"""Politica APRENDIDA de despacho: el cerebro v1 de SOPTRALOC.

QUE DECIDE
* `assign`: a que camion va cada servicio pendiente y en que lugar de su cola.
* `repivot`: si un servicio ya asignado (y alertado por el detector del mundo) se queda donde esta
  o se mueve a otro camion.

COMO DECIDE (sin reglas escritas por nadie)
1. El MUNDO define lo posible. Candidato = (servicio, camion, CUALQUIER posicion en la cola) que el
   motor aceptaria: confianza >= `conf_asignar` (assign) o `conf_pivot` (repivot), camion presente,
   sin volver a un camion del que ya se saco el servicio. Es la mascara de limites del mundo, no un
   criterio. Ademas, lo que esta misma llamada ya le prometio al motor sigue cumpliendo su umbral al
   cerrarla, y la confianza que se reporta es la FINAL (honesta). Las colas tentativas emulan al
   motor, que arranca en el acto la cabeza lista de un camion libre (`_Tentativo`).
2. Cada candidato se describe con el ESTADO observado y la CREENCIA del predictor calibrado que el
   motor entrega a cualquier politica (ETA, sigma y P(en ventana) del `Estado`), incluidas la
   probabilidad de llegar a la HORA PROGRAMADA (la cita) y la perdida esperada por atraso medida
   desde esa hora bajo la regla del CD (1 h tarde = rechazado, `cfg.umbral_rechazo_min`). Ver
   `ENTRADAS`. v2.1 (Seba 23-12 09:39): el atraso se mide desde la hora programada, no desde un
   cierre de ventana; la cita es el inicio de la ventana ORIGINAL.
3. Una red chica (MLP `ENTRADAS` -> 16 tanh -> 1, con salto lineal) le pone un PUNTAJE a cada
   candidato y se elige el mayor. La funcion de puntaje no tiene ni una rama si-entonces (guarda AST
   en `sim/tests/test_cerebro.py`). Sus pesos salen de jugar dias completos en el simulador con la
   recompensa de la mision que fijo Seba (23-12): servicios que llegan al CD a su hora programada,
   menos la perdida por atraso desde esa hora (cada minuto tarde resta, y 1 h tarde = servicio
   rechazado = un servicio perdido) (`cerebro.entrenar`).

QUE NO HACE
* No espera: si un servicio tiene camion aceptable, se asigna en la misma llamada (limite declarado de
  v1; el operador de respaldo toma lo que nadie acepta a los 30 min).
* No lee el futuro: solo `Estado` (lo observable a `estado.ahora`).
* No reprograma ventanas: la mision se mide contra la ventana original y reprogramar no la cumple.
* No aplica limites del mundo: EXPO, cooldown, tope de re-pivotes, A->B->A y confianza minima los
  impone el motor (`sim.detector.GuardRails`) igual que para cualquier otra politica.
* Sin pesos, revienta. Nunca cae en silencio a otra politica.

ENCHUFE: `python -m sim.eval_runner --policy cerebro.politica:CerebroPolicy` con
`SOPTRALOC_CEREBRO_PESOS=/ruta/fuera/del/repo/pesos.json`.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from sim.interfaces import Alerta, Asignacion, Cambio, CamionView, Estado, ServicioView
from sim.planning import Proy, _leg, cola_de, estado_libre, p_ok

from . import VERSION

ENV_PESOS = "SOPTRALOC_CEREBRO_PESOS"
# SELLO DEL MÓDULO: DEMOSTRACIÓN (decisión #58, PR #115 — condiciones de Safari 23-12): feature-flag
# de salida única + cero despacho operativo (nadie lo enchufa al despacho real: solo
# `sim.eval_runner --policy cerebro.politica:CerebroPolicy` lo construye desde fuera) + sello
# DEMOSTRACIÓN. Sin  `SOPTRALOC_CEREBRO_DEMO=on` manual, esta política NO ARRANCA jamas: la
# instancia que no traiga el flag explícito muere en el constructor. `cerebro.entrenar` se auto-abre
# el flag: es instrumento interno del módulo DEMOSTRACIÓN. Si Seba veta (parte 08:45), el merge del
# PR #115 se revierte limpio (`git revert -m 1 <merge>`): feat/cerebro-v1 queda intacta.
SELLO_MODULO = "DEMOSTRACION"
ENV_DEMO = "SOPTRALOC_CEREBRO_DEMO"
ESQUEMA_PESOS = "soptraloc.cerebro/v2.1"

#: Entradas de la red, en orden. Las 24 primeras describen al candidato (servicio, camion, posicion)
#: en el instante; las 5 ultimas lo ubican respecto de los demas candidatos del mismo instante.
#: v2 (23-12): + `perdida`, `d_cola_perdida`, `ganancia_origen_perdida` (regla del CD de Seba).
#: v2.1 (23-12): la perdida se mide desde la CITA (hora programada) y se agregan `p_cita`,
#: `d_cola_cita`, `ganancia_origen_cita`.
ENTRADAS: Tuple[str, ...] = (
    "p_ok",             # P(llegar en ventana) del servicio con este camion en esta posicion (creencia)
    "holgura_h",        # (fin de ventana - ETA al CD) en horas, recortada
    "z",                # holgura / sigma de la ETA
    "sigma_h",          # incertidumbre de la ETA (horas)
    "espera_inicio_h",  # cuanto falta para que el camion empiece el servicio (horas)
    "temprano_h",       # cuanto llegaria antes de que abra la ventana (horas)
    "ocupa_h",          # cuanto tiempo de camion consume el servicio, retorno incluido (horas)
    "d_cola",           # cambio en las llegadas en ventana ESPERADAS del resto de la cola del camion
    "ganancia_origen",  # repivot: cambio esperado en la cola del camion que se deja (0 si no aplica)
    "largo_cola",       # servicios que el camion ya tiene en cola
    "al_final",         # 1 si el servicio queda al final de la cola
    "es_expo",          # tipo de movimiento (EXPO no se puede mover despues)
    "es_actual",        # repivot: 1 si es quedarse en el camion actual
    "re_pivotes",       # cuantas veces ya se movio el servicio (tope 2)
    "falla_c",          # el camion reporta falla
    "hora_sin",         # hora del dia (circular)
    "hora_cos",
    "libres",           # fraccion de la flota disponible que esta libre
    "perdida",          # perdida esperada por atraso DESDE LA CITA, en servicios (1 h tarde = rechazado = 1)
    "d_cola_perdida",   # cambio en la perdida esperada por atraso del RESTO de la cola del camion
    "ganancia_origen_perdida",  # repivot: baja esperada de la perdida por atraso en la cola que se deja
    "p_cita",           # P(llegar al CD a la hora programada) del servicio con este camion y posicion
    "d_cola_cita",      # cambio en las llegadas a la hora ESPERADAS del resto de la cola del camion
    "ganancia_origen_cita",  # repivot: cambio esperado de llegadas a la hora en la cola que se deja
    "rango_p",          # 0 = este camion es el de mayor P(en ventana) para el servicio, 1 = el peor
    "brecha_mejor",     # P(en ventana) del mejor camion - la de este
    "unicidad_s",       # P(mejor) - P(segundo mejor): cuan irreemplazable es el mejor camion
    "demanda_c",        # fraccion de los servicios en juego cuyo mejor camion es este
    "presion",          # servicios por hacer / camiones disponibles
)
N_ENTRADAS = len(ENTRADAS)
N_ESTATICAS = 24
N_OCULTA = 16
_I = {nombre: k for k, nombre in enumerate(ENTRADAS)}


def n_parametros() -> int:
    return N_OCULTA * N_ENTRADAS + N_OCULTA + N_OCULTA + N_ENTRADAS + 1


def desempacar(theta: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, float]:
    """theta plano -> (W, b, v, w, c). Layout fijo: W(16xE) | b(16) | v(16) | w(E) | c."""
    t = np.asarray(theta, dtype=float)
    a = N_OCULTA * N_ENTRADAS
    W = t[:a].reshape(N_OCULTA, N_ENTRADAS)
    b = t[a : a + N_OCULTA]
    v = t[a + N_OCULTA : a + 2 * N_OCULTA]
    w = t[a + 2 * N_OCULTA : a + 2 * N_OCULTA + N_ENTRADAS]
    c = float(t[-1])
    return W, b, v, w, c


def puntuar(X: np.ndarray, theta: np.ndarray) -> np.ndarray:
    """Puntaje de cada fila de `X` (candidatos x ENTRADAS). Sin ramas: es la red y nada mas."""
    W, b, v, w, c = desempacar(theta)
    return X @ w + np.tanh(X @ W.T + b) @ v + c


def prior(semilla: int = 20261223) -> np.ndarray:
    """Punto de partida del entrenamiento: seguir a la creencia del predictor.

    Puntaje inicial = VALOR ESPERADO del folio que suma el candidato al sistema (v2.1, anclado en la
    hora programada):
    * llegadas a la hora esperadas: la del servicio (`p_cita`) + el cambio en el resto de la cola de
      destino (`d_cola_cita`) + el cambio en la cola que deja (`ganancia_origen_cita`, solo repivot);
    * menos la perdida esperada por atraso desde la cita (1 h tarde = rechazado): la del servicio
      (`perdida`) + el cambio en el resto de la cola de destino (`d_cola_perdida`) - la baja en la
      cola que deja (`ganancia_origen_perdida`).
    `p_ok` (P(llegar antes del cierre de la ventana simulada)) queda como entrada y como mascara de
    confianza del motor, con peso 0 en el punto de partida.
    Es la mision escrita en terminos de la creencia, no una regla de negocio. La capa oculta arranca
    con pesos chicos al azar (semilla fija) y salida 0, para que el entrenamiento la use desde la
    primera generacion.

    No es una politica de produccion: es la linea base contra la que se mide lo APRENDIDO.
    """
    rng = np.random.default_rng(semilla)
    W = rng.normal(0.0, 0.5 / math.sqrt(N_ENTRADAS), size=(N_OCULTA, N_ENTRADAS))
    b = np.zeros(N_OCULTA)
    v = np.zeros(N_OCULTA)
    w = np.zeros(N_ENTRADAS)
    w[_I["p_cita"]] = 1.0
    w[_I["d_cola_cita"]] = 1.0
    w[_I["ganancia_origen_cita"]] = 1.0
    w[_I["perdida"]] = -1.0
    w[_I["d_cola_perdida"]] = -1.0
    w[_I["ganancia_origen_perdida"]] = 1.0
    return np.concatenate([W.ravel(), b, v, w, [0.0]])


def huella(theta: np.ndarray) -> str:
    """sha256[:16] de los pesos redondeados a 9 decimales (estable entre maquinas)."""
    txt = ",".join(f"{x:.9f}" for x in np.asarray(theta, dtype=float).ravel())
    return hashlib.sha256(txt.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------------------
# Pesos en disco (SIEMPRE fuera del repo: son artefacto de entrenamiento)
# ---------------------------------------------------------------------------------------
def guardar_pesos(ruta: Path, theta: np.ndarray, origen: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    theta = np.asarray(theta, dtype=float)
    if theta.shape != (n_parametros(),):
        raise ValueError(f"theta con forma {theta.shape}, se esperaba ({n_parametros()},)")
    doc = {
        "esquema": ESQUEMA_PESOS,
        "version": VERSION,
        "entradas": list(ENTRADAS),
        "n_oculta": N_OCULTA,
        "theta": [float(x) for x in theta],
        "sha16": huella(theta),
        "origen": origen or {},
    }
    ruta = Path(ruta)
    ruta.parent.mkdir(parents=True, exist_ok=True)
    tmp = ruta.with_suffix(ruta.suffix + ".parcial")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1))
    os.chmod(tmp, 0o600)
    tmp.replace(ruta)
    return doc


def cargar_pesos(ruta: Path) -> np.ndarray:
    doc = json.loads(Path(ruta).read_text())
    if doc.get("esquema") != ESQUEMA_PESOS:
        raise ValueError(f"pesos con esquema {doc.get('esquema')!r}, se esperaba {ESQUEMA_PESOS!r}")
    if tuple(doc.get("entradas", ())) != ENTRADAS or int(doc.get("n_oculta", -1)) != N_OCULTA:
        raise ValueError("pesos de otra arquitectura (entradas u oculta distintas): reentrenar")
    theta = np.asarray(doc["theta"], dtype=float)
    if theta.shape != (n_parametros(),) or not np.all(np.isfinite(theta)):
        raise ValueError("pesos corruptos (forma o valores no finitos)")
    if doc.get("sha16") and doc["sha16"] != huella(theta):
        raise ValueError("pesos alterados: la huella no coincide")
    return theta


# ---------------------------------------------------------------------------------------
# Proyeccion (identica a sim.planning.proyectar_cola, con el estado libre del camion ya calculado)
# ---------------------------------------------------------------------------------------
def _proyectar_desde(estado: Estado, camion: CamionView, libre: Tuple[float, str, float],
                     cola: Sequence[ServicioView]) -> List[Proy]:
    """Mismo calculo que `proyectar_cola`; solo evita recalcular `estado_libre` por candidato.

    Un test exige igualdad exacta con `sim.planning.proyectar_cola`: si el planificador cambia,
    este espejo falla en CI en vez de divergir en silencio.
    """
    t, loc, var = libre
    out: List[Proy] = []
    for s in cola:
        t0 = max(t, s.ready_t, estado.ahora)
        tt, v = t0, var
        if loc != s.origen:
            mu, sd = _leg(estado, camion, s, "deadhead", tt, a=loc, b=s.origen)
            tt += mu
            v += sd * sd
        mu, sd = _leg(estado, camion, s, "dwell_P", tt, nodo=s.origen)
        tt += mu
        v += sd * sd
        mu, sd = _leg(estado, camion, s, "carry", tt, a=s.origen, b=s.destino)
        tt += mu
        v += sd * sd
        eta, sig = tt, math.sqrt(v)
        pr = p_ok(eta, sig, s.ventana[1])
        tt = max(tt, s.ventana[0])
        mu, sd = _leg(estado, camion, s, "dwell_D", tt, nodo=s.destino)
        tt += mu
        v += sd * sd
        mu, sd = _leg(estado, camion, s, "retorno", tt, a=s.destino, b=s.retorno)
        tt += mu
        v += sd * sd
        mu, sd = _leg(estado, camion, s, "dwell_R", tt, nodo=s.retorno)
        tt += mu
        v += sd * sd
        out.append(Proy(s.id, t0, eta, sig, pr, tt, math.sqrt(v)))
        t, loc, var = tt, s.retorno, v
    return out


def _suma_p(proy: Sequence[Proy]) -> float:
    return float(sum(p.p_ok for p in proy))


# ---------------------------------------------------------------------------------------
# Codificacion del candidato (aritmetica pura: ni un si-entonces)
# ---------------------------------------------------------------------------------------
def _recorte(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(x)))


_RAIZ2 = math.sqrt(2.0)
_RAIZ2PI = math.sqrt(2.0 * math.pi)


def _exceso_esperado(eta: float, sigma: float, x: float) -> float:
    """E[(T - x)+] con T ~ Normal(eta, sigma) = sigma*phi(d) + (eta - x)*(1 - Phi(d)), d = (x - eta)/sigma."""
    s = max(float(sigma), 1e-6)
    d = (float(x) - float(eta)) / s
    return s * math.exp(-0.5 * d * d) / _RAIZ2PI + (float(eta) - float(x)) * 0.5 * math.erfc(d / _RAIZ2)


def _perdida(eta: float, sigma: float, fin: float, umbral: float) -> float:
    """Perdida esperada por atraso, en servicios: E[min((T - fin)+, umbral)] / umbral, en [0, 1].

    Es la regla del CD (Seba 23-12: 1 h tarde = rechazado) escrita en terminos de la creencia
    (ETA ~ Normal), igual que `p_ok` escribe "llegar en ventana". Aritmetica pura: ni un si-entonces.
    """
    u = max(float(umbral), 1e-6)
    return _recorte((_exceso_esperado(eta, sigma, fin) - _exceso_esperado(eta, sigma, fin + u)) / u, 0.0, 1.0)


def _cita(s: ServicioView) -> float:
    """Hora programada por el cliente = inicio de la ventana ORIGINAL (Seba 23-12 09:39). No se mueve al
    reprogramar: el folio se mide contra lo que el cliente programo."""
    return float(s.ventana_original[0])


def _perdidas(proy: Sequence[Proy], cola: Sequence[ServicioView], umbral: float) -> List[float]:
    """Perdida esperada (desde la cita) de cada servicio de una cola proyectada (mismo orden que `proy`)."""
    return [_perdida(p.eta_cd, p.sigma_cd, _cita(s), umbral) for p, s in zip(proy, cola)]


def _p_citas(proy: Sequence[Proy], cola: Sequence[ServicioView]) -> List[float]:
    """P(llegar a la hora programada) de cada servicio de una cola proyectada (misma creencia que `p_ok`)."""
    return [p_ok(p.eta_cd, p.sigma_cd, _cita(s)) for p, s in zip(proy, cola)]


@dataclass
class _Cand:
    servicio: ServicioView
    camion: CamionView
    pos: int
    pr: Proy
    estaticas: np.ndarray  # N_ESTATICAS valores


def _estaticas(estado: Estado, s: ServicioView, c: CamionView, pos: int, largo: int, pr: Proy,
               d_cola: float, ganancia_origen: float, es_actual: float, glob: Tuple[float, float, float], *,
               perdida: float, d_cola_perdida: float, ganancia_origen_perdida: float,
               p_cita: float, d_cola_cita: float, ganancia_origen_cita: float) -> np.ndarray:
    ahora = estado.ahora
    holgura = s.ventana[1] - pr.eta_cd
    return np.array([
        pr.p_ok,
        _recorte(holgura / 60.0, -4.0, 4.0) / 2.0,
        _recorte(holgura / max(pr.sigma_cd, 1.0), -4.0, 4.0) / 2.0,
        min(pr.sigma_cd / 60.0, 4.0) / 2.0,
        _recorte((pr.t_inicio - ahora) / 60.0, 0.0, 8.0) / 4.0,
        _recorte((s.ventana[0] - pr.eta_cd) / 60.0, 0.0, 4.0) / 2.0,
        _recorte((pr.t_libre - pr.t_inicio) / 60.0, 0.0, 12.0) / 6.0,
        _recorte(d_cola, -3.0, 1.0),
        _recorte(ganancia_origen, -1.0, 3.0),
        min(largo, 6) / 3.0,
        float(pos >= largo),
        float(s.tipo_mov == "expo"),
        es_actual,
        min(s.re_pivotes, estado.cfg.max_re_pivotes) / max(1, estado.cfg.max_re_pivotes),
        float(c.en_falla),
        glob[0],
        glob[1],
        glob[2],
        _recorte(perdida, 0.0, 1.0),
        _recorte(d_cola_perdida, -1.0, 3.0),
        _recorte(ganancia_origen_perdida, -1.0, 3.0),
        _recorte(p_cita, 0.0, 1.0),
        _recorte(d_cola_cita, -3.0, 1.0),
        _recorte(ganancia_origen_cita, -1.0, 3.0),
    ], dtype=float)


def _globales(estado: Estado, disp: Sequence[CamionView]) -> Tuple[float, float, float]:
    h = (estado.ahora / 60.0) % 24.0
    ang = 2.0 * math.pi * h / 24.0
    libres = sum(1 for c in disp if c.estado == "libre") / max(1, len(disp))
    return math.sin(ang), math.cos(ang), float(libres)


def _presion(estado: Estado, disp: Sequence[CamionView]) -> float:
    por_hacer = sum(1 for s in estado.servicios if s.estado in ("pendiente", "asignado") and s.tipo_mov != "retorno_vacio")
    return min(por_hacer / max(1, len(disp)), 4.0) / 2.0


def _matriz(grupos: Dict[str, List[_Cand]], orden_camiones: Dict[str, int], presion: float) -> Tuple[np.ndarray, List[_Cand]]:
    """Filas de la red para todos los candidatos en juego + su referencia, en orden determinista.

    `grupos`: servicio_id -> candidatos de ese servicio. Las entradas relativas (rango, brecha,
    unicidad, demanda) se calculan sobre el MEJOR candidato de cada camion para ese servicio.
    """
    mejor_sc: Dict[str, Dict[str, float]] = {}
    for sid, cands in grupos.items():
        m: Dict[str, float] = {}
        for k in cands:
            m[k.camion.id] = max(m.get(k.camion.id, -1.0), k.pr.p_ok)
        mejor_sc[sid] = m
    # demanda de cada camion: fraccion de servicios en juego cuyo mejor camion es ese
    favorito: Dict[str, int] = {}
    for sid in sorted(mejor_sc):
        m = mejor_sc[sid]
        if not m:
            continue
        top = min(m, key=lambda cid: (-m[cid], orden_camiones.get(cid, 1 << 30)))
        favorito[top] = favorito.get(top, 0) + 1
    n_serv = max(1, len(mejor_sc))
    estaticas: List[np.ndarray] = []
    relativas: List[Tuple[float, float, float, float, float]] = []
    refs: List[_Cand] = []
    for sid in sorted(grupos):
        m = mejor_sc[sid]
        asc = sorted(m.values())
        p1 = asc[-1] if asc else 0.0
        p2 = asc[-2] if len(asc) > 1 else p1
        n_c = max(1, len(asc) - 1)
        for k in grupos[sid]:
            mayores = len(asc) - bisect.bisect_right(asc, m[k.camion.id] + 1e-12)
            estaticas.append(k.estaticas)
            relativas.append((mayores / n_c, p1 - k.pr.p_ok, p1 - p2,
                              favorito.get(k.camion.id, 0) / n_serv, presion))
            refs.append(k)
    if not refs:
        return np.zeros((0, N_ENTRADAS)), refs
    return np.hstack([np.vstack(estaticas), np.asarray(relativas, dtype=float)]), refs


# ---------------------------------------------------------------------------------------
# Colas tentativas: lo que el motor tendra tras aplicar lo emitido en ESTA llamada
# ---------------------------------------------------------------------------------------
class _Tentativo:
    """Copia de las colas que emula `Engine._colocar` / `_aplicar_pivote` + `Engine._kick`.

    El motor aplica la lista de a una: inserta en la posicion pedida y, si el camion esta libre y la
    cabeza de su cola ya puede partir (`ahora + 1e-9 >= ready_t`), la arranca en el acto y la saca de
    la cola. Sin esta emulacion las posiciones siguientes quedan corridas (hallazgo H1 de la review).
    Es mecanica del mundo, no criterio de decision.
    """

    def __init__(self, estado: Estado, disp: Sequence[CamionView]) -> None:
        self.estado = estado
        self.cam: Dict[str, CamionView] = {c.id: c for c in disp}
        self.libre: Dict[str, Tuple[float, str, float]] = {c.id: estado_libre(estado, c) for c in disp}
        self.cola: Dict[str, List[ServicioView]] = {c.id: cola_de(estado, c) for c in disp}
        self.ocupado: Dict[str, bool] = {c.id: c.servicio_actual is not None for c in disp}
        self.arrancados: Dict[str, Proy] = {}
        self.tocados: set = set()
        self.umbral = float(estado.cfg.umbral_rechazo_min)  # regla del CD: limite del mundo, no criterio
        self.base: Dict[str, float] = {}
        self.base_perdida: Dict[str, float] = {}
        self.base_cita: Dict[str, float] = {}
        for cid in self.cola:
            self._rebase(cid)

    def _rebase(self, cid: str) -> None:
        proy = _proyectar_desde(self.estado, self.cam[cid], self.libre[cid], self.cola[cid])
        self.base[cid] = _suma_p(proy)
        self.base_perdida[cid] = float(sum(_perdidas(proy, self.cola[cid], self.umbral)))
        self.base_cita[cid] = float(sum(_p_citas(proy, self.cola[cid])))

    def _arrancar(self, cid: str) -> None:
        if self.ocupado[cid] or not self.cola[cid]:
            return
        cabeza = self.cola[cid][0]
        if self.estado.ahora + 1e-9 >= cabeza.ready_t:
            pr = _proyectar_desde(self.estado, self.cam[cid], self.libre[cid], [cabeza])[0]
            self.arrancados[cabeza.id] = pr
            self.libre[cid] = (pr.t_libre, cabeza.retorno, pr.sigma_libre ** 2)
            self.cola[cid] = self.cola[cid][1:]
            self.ocupado[cid] = True

    def poner(self, cid: str, s: ServicioView, pos: int) -> None:
        cola = self.cola[cid]
        self.cola[cid] = cola[:pos] + [s] + cola[pos:]
        self._arrancar(cid)
        self._rebase(cid)
        self.tocados.add(cid)

    def sacar(self, cid: str, sid: str) -> None:
        self.cola[cid] = [q for q in self.cola[cid] if q.id != sid]
        self._arrancar(cid)
        self._rebase(cid)
        self.tocados.add(cid)

    def proyeccion_final(self) -> Dict[str, Proy]:
        """sid -> proyeccion al CERRAR la llamada (arrancados + colas de los camiones tocados)."""
        out: Dict[str, Proy] = dict(self.arrancados)
        for cid in sorted(self.tocados):
            for pr in _proyectar_desde(self.estado, self.cam[cid], self.libre[cid], self.cola[cid]):
                out.setdefault(pr.servicio_id, pr)
        return out

    def colas(self) -> Dict[str, Tuple[str, ...]]:
        return {cid: tuple(q.id for q in cola) for cid, cola in self.cola.items()}


# ---------------------------------------------------------------------------------------
# La politica
# ---------------------------------------------------------------------------------------
class CerebroPolicy:
    """`sim.interfaces.Policy` con decision aprendida. Ver docstring del modulo."""

    nombre = VERSION

    def __init__(self, theta: Optional[np.ndarray] = None, ruta: Optional[str] = None,
                 registrar: bool = False, max_registro: int = 2000) -> None:
        if os.environ.get(ENV_DEMO, "") != "on":
            raise RuntimeError(
                f"MÓDULO DEMOSTRACIÓN (sello '{SELLO_MODULO}', decisión #58 / PR #115): la política "
                f"aprendida requiere el feature-flag explícito {ENV_DEMO}=on. Cero despacho operativo: "
                "sin ese flag ningún invocante la pasa; el despacho real jamás la usa. Reversible: "
                "revertir el merge del PR #115 si Seba veta.")
        if theta is None:
            ruta = ruta or os.environ.get(ENV_PESOS)
            if not ruta:
                raise RuntimeError(
                    f"cerebro sin pesos: exporta {ENV_PESOS}=/ruta/pesos.json (fuera del repo) o pasa theta"
                )
            theta = cargar_pesos(Path(ruta))
        theta = np.asarray(theta, dtype=float)
        if theta.shape != (n_parametros(),) or not np.all(np.isfinite(theta)):
            raise ValueError(f"theta invalido: forma {theta.shape}, se esperaba ({n_parametros()},)")
        self.theta = theta
        self.sha16 = huella(theta)
        self.registrar = bool(registrar)
        self.max_registro = int(max_registro)
        self.bitacora: List[Dict[str, Any]] = []
        #: colas que el cerebro espera que el motor tenga al aplicar lo ultimo que emitio (lo verifica un test)
        self.colas_esperadas: Dict[str, Tuple[str, ...]] = {}
        self.arranques_esperados: Tuple[str, ...] = ()

    # ------------------------------------------------------------------ utilidades
    def _anotar(self, entrada: Dict[str, Any]) -> None:
        if self.registrar and len(self.bitacora) < self.max_registro:
            self.bitacora.append(entrada)

    @staticmethod
    def _candidatos(estado: Estado, s: ServicioView, c: CamionView, tent: _Tentativo, umbral: float,
                    glob: Tuple[float, float, float], prometidos: Dict[str, float],
                    ganancia_origen: float = 0.0, ganancia_origen_perdida: float = 0.0,
                    ganancia_origen_cita: float = 0.0) -> List[_Cand]:
        """Candidatos (s en c) en CUALQUIER posicion de la cola tentativa de c.

        Mascara del mundo, y nada mas: (1) el motor acepta solo confianza >= umbral; (2) lo que esta
        llamada ya le prometio al motor en este camion (`prometidos`: sid -> umbral) tiene que seguir
        cumpliendo su umbral despues de la insercion, para que la confianza reportada al cerrar la
        llamada sea verdad (hallazgo H3). La posicion la elige la red, no una regla (hallazgo H2).
        """
        cola = tent.cola[c.id]
        libre = tent.libre[c.id]
        base_c = tent.base[c.id]
        base_l = tent.base_perdida[c.id]
        base_h = tent.base_cita[c.id]
        out: List[_Cand] = []
        for pos in range(len(cola) + 1):
            lista = cola[:pos] + [s] + cola[pos:]
            proy = _proyectar_desde(estado, c, libre, lista)
            pr = proy[pos]
            if not (pr.p_ok >= umbral - 1e-12):
                continue
            if any(not (q.p_ok >= prometidos[q.servicio_id] - 1e-12) for q in proy if q.servicio_id in prometidos):
                continue
            d_cola = _suma_p(proy) - pr.p_ok - base_c
            perd = _perdidas(proy, lista, tent.umbral)
            pc = _p_citas(proy, lista)
            est = _estaticas(estado, s, c, pos, len(cola), pr, d_cola, ganancia_origen, 0.0, glob,
                             perdida=perd[pos], d_cola_perdida=float(sum(perd)) - perd[pos] - base_l,
                             ganancia_origen_perdida=ganancia_origen_perdida,
                             p_cita=pc[pos], d_cola_cita=float(sum(pc)) - pc[pos] - base_h,
                             ganancia_origen_cita=ganancia_origen_cita)
            out.append(_Cand(s, c, pos, pr, est))
        return out

    # ------------------------------------------------------------------ assign
    def assign(self, estado: Estado) -> Sequence[Asignacion]:
        cfg = estado.cfg
        disp = sorted(estado.disponibles(), key=lambda c: c.id)
        pend = sorted((s for s in estado.pendientes() if s.tipo_mov != "retorno_vacio"), key=lambda s: s.id)
        if not disp or not pend:
            return []
        orden = {c.id: k for k, c in enumerate(disp)}
        glob = _globales(estado, disp)
        presion = _presion(estado, disp)
        tent = _Tentativo(estado, disp)
        prometidos: Dict[str, float] = {}
        cand: Dict[Tuple[str, str], List[_Cand]] = {}
        for c in disp:
            for s in pend:
                cand[(s.id, c.id)] = self._candidatos(estado, s, c, tent, cfg.conf_asignar, glob, prometidos)
        restantes = {s.id: s for s in pend}
        elegidos: List[Tuple[_Cand, float]] = []
        while restantes:
            grupos = {}
            for sid in sorted(restantes):
                lista = [k for c in disp for k in cand[(sid, c.id)]]
                if lista:
                    grupos[sid] = lista
            if not grupos:
                break  # lo que queda no tiene camion aceptable: lo toma el operador de respaldo
            X, refs = _matriz(grupos, orden, presion)
            q = puntuar(X, self.theta)
            j = int(np.argmax(q))
            k = refs[j]
            elegidos.append((k, float(q[j])))
            self._anotar(self._por_que(estado, "asignar", k.servicio.id, j, q, refs))
            del restantes[k.servicio.id]
            prometidos[k.servicio.id] = cfg.conf_asignar
            tent.poner(k.camion.id, k.servicio, k.pos)
            for sid in restantes:
                cand[(sid, k.camion.id)] = self._candidatos(estado, restantes[sid], k.camion, tent,
                                                            cfg.conf_asignar, glob, prometidos)
        final = tent.proyeccion_final()
        self.colas_esperadas = tent.colas()
        self.arranques_esperados = tuple(sorted(tent.arrancados))
        return [
            Asignacion(servicio_id=k.servicio.id, camion_id=k.camion.id,
                       confianza=float(final[k.servicio.id].p_ok), eta_cd_min=float(final[k.servicio.id].eta_cd),
                       posicion=int(k.pos), motivo=f"{VERSION}:{puntaje:.4f}")
            for k, puntaje in elegidos
        ]

    # ------------------------------------------------------------------ repivot
    def repivot(self, estado: Estado, alertas: Sequence[Alerta]) -> Sequence[Cambio]:
        cfg = estado.cfg
        en_juego = sorted({a.servicio_id for a in alertas if a.pivotable})
        disp = sorted(estado.disponibles(), key=lambda c: c.id)
        if not en_juego or not disp:
            return []
        orden = {c.id: k for k, c in enumerate(disp)}
        glob = _globales(estado, disp)
        presion = _presion(estado, disp)
        tent = _Tentativo(estado, disp)
        prometidos: Dict[str, float] = {}
        movidos: List[Tuple[_Cand, float]] = []
        pendientes = [sid for sid in en_juego if estado.servicio(sid).estado == "asignado"]
        while pendientes:
            grupos: Dict[str, List[_Cand]] = {}
            quedarse: Dict[str, _Cand] = {}
            for sid in pendientes:
                s = estado.servicio(sid)
                cur = s.camion
                lista: List[_Cand] = []
                gan = 0.0
                gan_l = 0.0
                gan_h = 0.0
                if cur in tent.cola:
                    cola_cur = tent.cola[cur]
                    pos_cur = next((i for i, x in enumerate(cola_cur) if x.id == sid), None)
                    if pos_cur is not None:
                        c_cur = tent.cam[cur]
                        proy_cur = _proyectar_desde(estado, c_cur, tent.libre[cur], cola_cur)
                        pr = proy_cur[pos_cur]
                        perd_cur = _perdidas(proy_cur, cola_cur, tent.umbral)
                        pc_cur = _p_citas(proy_cur, cola_cur)
                        est = _estaticas(estado, s, c_cur, pos_cur, len(cola_cur) - 1, pr, 0.0, 0.0, 1.0, glob,
                                         perdida=perd_cur[pos_cur], d_cola_perdida=0.0, ganancia_origen_perdida=0.0,
                                         p_cita=pc_cur[pos_cur], d_cola_cita=0.0, ganancia_origen_cita=0.0)
                        k0 = _Cand(s, c_cur, pos_cur, pr, est)
                        quedarse[sid] = k0
                        lista.append(k0)
                        sin_s = [x for x in cola_cur if x.id != sid]
                        proy_sin = _proyectar_desde(estado, c_cur, tent.libre[cur], sin_s)
                        gan = _suma_p(proy_sin) - (tent.base[cur] - pr.p_ok)
                        # baja de la perdida esperada del RESTO de la cola actual si el servicio se va
                        gan_l = (tent.base_perdida[cur] - perd_cur[pos_cur]) - float(sum(_perdidas(proy_sin, sin_s, tent.umbral)))
                        # cambio de llegadas a la hora del RESTO de la cola actual si el servicio se va
                        gan_h = float(sum(_p_citas(proy_sin, sin_s))) - (tent.base_cita[cur] - pc_cur[pos_cur])
                for c in disp:
                    if c.id == cur or c.id in s.camiones_previos:
                        continue
                    lista.extend(self._candidatos(estado, s, c, tent, cfg.conf_pivot, glob, prometidos,
                                                  ganancia_origen=gan, ganancia_origen_perdida=gan_l,
                                                  ganancia_origen_cita=gan_h))
                if lista and (len(lista) > 1 or sid not in quedarse):
                    grupos[sid] = lista
            if not grupos:
                break
            X, refs = _matriz(grupos, orden, presion)
            q = puntuar(X, self.theta)
            mejor = None  # (ventaja, indice)
            for sid in sorted(grupos):
                idx = [i for i, k in enumerate(refs) if k.servicio.id == sid]
                k0 = quedarse.get(sid)
                mov = [i for i in idx if refs[i] is not k0]
                if not mov:
                    continue
                i1 = max(mov, key=lambda i: (q[i], -i))
                # sin opcion "quedarse" (cola actual no visible) mover gana por construccion, con margen finito
                q0 = next((q[i] for i in idx if refs[i] is k0), q[i1] - 1.0)
                ventaja = float(q[i1] - q0)
                if ventaja > 0.0 and (mejor is None or ventaja > mejor[0]):
                    mejor = (ventaja, i1)
            if mejor is None:
                break
            ventaja, j = mejor
            k = refs[j]
            s = k.servicio
            movidos.append((k, ventaja))
            self._anotar(self._por_que(estado, "mover", s.id, j, q, refs, ventaja=ventaja))
            prometidos[s.id] = cfg.conf_pivot
            if s.camion in tent.cola:
                tent.sacar(s.camion, s.id)
            tent.poner(k.camion.id, s, k.pos)
            pendientes = [sid for sid in pendientes if sid != s.id]
        final = tent.proyeccion_final()
        self.colas_esperadas = tent.colas()
        self.arranques_esperados = tuple(sorted(tent.arrancados))
        return [
            Cambio(k.servicio.id, "reasignar", float(final[k.servicio.id].p_ok), camion_id=k.camion.id,
                   posicion=int(k.pos), motivo=f"{VERSION}:{v:.4f}")
            for k, v in movidos
        ]

    # ------------------------------------------------------------------ explicacion
    def _por_que(self, estado: Estado, accion: str, sid: str, j: int, q: np.ndarray, refs: List[_Cand],
                 ventaja: Optional[float] = None) -> Dict[str, Any]:
        """Registro de la decision: el elegido y las mejores alternativas del MISMO servicio."""
        if not self.registrar:
            return {}
        idx = sorted((i for i, k in enumerate(refs) if k.servicio.id == sid), key=lambda i: -q[i])[:4]
        return {
            "t": round(float(estado.ahora), 3),
            "accion": accion,
            "servicio": sid,
            "elegido": {"camion": refs[j].camion.id, "pos": refs[j].pos, "puntaje": round(float(q[j]), 4),
                        "p_ok": round(float(refs[j].pr.p_ok), 4),
                        "p_cita": round(float(refs[j].estaticas[_I["p_cita"]]), 4),
                        "perdida": round(float(refs[j].estaticas[_I["perdida"]]), 4)},
            "alternativas": [
                {"camion": refs[i].camion.id, "pos": refs[i].pos, "puntaje": round(float(q[i]), 4),
                 "p_ok": round(float(refs[i].pr.p_ok), 4),
                 "p_cita": round(float(refs[i].estaticas[_I["p_cita"]]), 4),
                 "perdida": round(float(refs[i].estaticas[_I["perdida"]]), 4)}
                for i in idx if i != j
            ][:3],
            "ventaja": None if ventaja is None else round(float(ventaja), 4),
            "pesos": self.sha16,
        }


class CerebroPrior(CerebroPolicy):
    """El cerebro SIN entrenar (pesos de `prior()`): referencia para medir lo aprendido. No es producto."""

    nombre = f"{VERSION}_prior"

    def __init__(self) -> None:
        super().__init__(theta=prior())
