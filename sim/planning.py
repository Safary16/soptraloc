"""Proyeccion de colas con un TimePredictor: ETA, incertidumbre y P(llegar en ventana).

Lo usan por igual el detector de desviacion, las politicas incluidas y cualquier politica
enchufable (importar `proyectar_cola`). Es una funcion PURA sobre el `Estado` (vistas de solo
lectura): no toca el motor ni ve duraciones futuras.

Modelo de proyeccion (espeja la cadena que ejecuta el motor):

    imp/expo : deadhead(ubic->P) , dwell_P , carry(P->D) , [espera ventana] , dwell_D ,
               retorno(D->R) , dwell_R           (el camion queda libre en R)
    retorno_vacio (hijo automatico): retorno , dwell_R

Para el tramo EN CURSO se usa lo observable: `elapsed = ahora - fase_inicio`. Restante =
prediccion - elapsed; si ya se paso de la prediccion se asume una cola corta
(max(espera_minima, 0.5 sigma)). Si el camion reporto falla, se suma la reparacion estimada.

La incertidumbre se acumula asumiendo tramos INDEPENDIENTES (suma de varianzas). Es un
supuesto optimista (el factor trafico del dia y los eventos correlacionan los tramos en la
verdad del simulador); por eso la confianza de las politicas sale sobre-confiada y la
calibracion se mide en el EvalRunner en vez de darse por buena.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import erf, sqrt
from typing import List, Optional, Sequence, Tuple

from .data import franja_de
from .interfaces import CamionView, Estado, ServicioView

CADENA_MAIN = ("deadhead", "dwell_P", "carry", "espera", "dwell_D", "retorno", "dwell_R")
CADENA_RET = ("retorno", "dwell_R")
FASES_MAIN = ("deadhead", "dwell_P", "carry", "espera", "dwell_D")  # las que ejecuta el servicio principal
FASES_RET = ("retorno", "dwell_R")  # las que ejecuta el hijo retorno_vacio


def tipo_nodo(nodo: str) -> str:
    """Convencion de ids del simulador: HUB | T01.. (terminal) | C01.. (CD)."""
    if nodo == "HUB":
        return "hub"
    return "terminal" if nodo.startswith("T") else "cd"


def phi(z: float) -> float:
    return 0.5 * (1.0 + erf(z / sqrt(2.0)))


def p_ok(eta: float, sigma: float, ventana_fin: float) -> float:
    """P(llegada <= fin de ventana) con llegada ~ Normal(eta, sigma)."""
    if sigma <= 1e-9:
        return 1.0 if eta <= ventana_fin else 0.0
    return phi((ventana_fin - eta) / sigma)


def features(
    leg: str,
    t: float,
    *,
    origen: Optional[str] = None,
    destino: Optional[str] = None,
    nodo: Optional[str] = None,
    servicio_id: str = "",
    tipo_mov: str = "imp",
    conductor: str = "",
    patente: str = "",
    dow: int = 0,
    elapsed: float = 0.0,
) -> dict:
    h = (t / 60.0) % 24.0
    ref = destino if destino is not None else nodo
    return {
        "leg": leg,
        "servicio_id": servicio_id,
        "origen": origen,
        "destino": destino,
        "nodo": nodo,
        "tipo_nodo": tipo_nodo(ref) if ref else "hub",
        "tipo_mov": tipo_mov,
        "hora": h,
        "franja": franja_de(h),
        "dow": dow,
        "conductor": conductor,
        "patente": patente,
        "peso": None,
        "elapsed": elapsed,
    }


def pred_dist(estado: Estado, feats: dict) -> Tuple[float, float]:
    """(mu, sigma) minutos del predictor del estado. Usa predict_dist / predict_std si existen."""
    p = estado.predictor
    fn = getattr(p, "predict_dist", None)
    if fn is not None:
        mu, sd = fn(feats)
        return float(mu), float(sd)
    mu = float(p.predict(feats))
    sdf = getattr(p, "predict_std", None)
    sd = float(sdf(feats)) if sdf is not None else estado.cfg.sigma_fallback_cv * mu
    return mu, sd


@dataclass(frozen=True)
class Proy:
    servicio_id: str
    t_inicio: float
    eta_cd: float  # media de la llegada al CD (antes de esperar la apertura de ventana)
    sigma_cd: float
    p_ok: float
    t_libre: float  # cuando el camion queda libre tras este servicio (incluye retorno de vacio)
    sigma_libre: float


def _leg(estado: Estado, camion: CamionView, s: ServicioView, leg: str, t: float, a=None, b=None, nodo=None, elapsed=0.0):
    f = features(
        leg,
        t,
        origen=a,
        destino=b,
        nodo=nodo,
        servicio_id=s.id,
        tipo_mov=s.tipo_mov,
        conductor=camion.conductor,
        patente=camion.patente,
        dow=estado.dow,
        elapsed=elapsed,
    )
    return pred_dist(estado, f)


def _restante_fase(estado: Estado, camion: CamionView, s: ServicioView) -> Tuple[float, float, str]:
    """(minutos restantes esperados, sigma, nodo al terminar la fase) de la fase EN CURSO."""
    now = estado.ahora
    fase = camion.fase or "deadhead"
    ini = camion.fase_inicio if camion.fase_inicio is not None else now
    el = max(0.0, now - ini)
    cfg = estado.cfg
    if fase == "espera":
        return max(0.0, s.ventana[0] - now), 0.0, s.destino
    if fase == "deadhead":
        mu, sd = _leg(estado, camion, s, "deadhead", ini, a=camion.fase_origen, b=s.origen, elapsed=el)
        fin = s.origen
    elif fase == "dwell_P":
        mu, sd = _leg(estado, camion, s, "dwell_P", ini, nodo=s.origen, elapsed=el)
        fin = s.origen
    elif fase == "carry":
        mu, sd = _leg(estado, camion, s, "carry", ini, a=s.origen, b=s.destino, elapsed=el)
        fin = s.destino
    elif fase == "dwell_D":
        mu, sd = _leg(estado, camion, s, "dwell_D", ini, nodo=s.destino, elapsed=el)
        fin = s.destino
    elif fase == "retorno":
        mu, sd = _leg(estado, camion, s, "retorno", ini, a=s.destino, b=s.retorno, elapsed=el)
        fin = s.retorno
    else:  # dwell_R
        mu, sd = _leg(estado, camion, s, "dwell_R", ini, nodo=s.retorno, elapsed=el)
        fin = s.retorno
    if el < mu:
        rem = mu - el
        sd_rem = sd * max(0.3, 1.0 - el / max(mu, 1.0))
    else:
        rem = max(cfg.espera_minima_restante_min, 0.5 * sd)
        sd_rem = 0.5 * sd
    if camion.en_falla and camion.falla_desde is not None and fase in ("deadhead", "carry", "retorno"):
        rem += max(0.0, camion.falla_desde + cfg.falla_reparacion_estimada_min - now)
    return rem, sd_rem, fin


def estado_libre(estado: Estado, camion: CamionView) -> Tuple[float, str, float]:
    """(t_libre, ubicacion al quedar libre, varianza acumulada) del camion segun lo observable."""
    now = estado.ahora
    if camion.servicio_actual is None:
        return now, camion.ubicacion, 0.0
    s = estado.servicio(camion.servicio_actual)
    cadena = CADENA_RET if s.tipo_mov == "retorno_vacio" else CADENA_MAIN
    fase = camion.fase or cadena[0]
    if fase not in cadena:
        fase = cadena[0]
    i = cadena.index(fase)
    rem, sd_rem, _fin = _restante_fase(estado, camion, s)
    t = now + rem
    var = sd_rem * sd_rem
    loc = s.retorno
    for nxt in cadena[i + 1 :]:
        if nxt == "espera":
            t = max(t, s.ventana[0])
            continue
        if nxt == "dwell_P":
            mu, sd = _leg(estado, camion, s, "dwell_P", t, nodo=s.origen)
        elif nxt == "carry":
            mu, sd = _leg(estado, camion, s, "carry", t, a=s.origen, b=s.destino)
        elif nxt == "dwell_D":
            mu, sd = _leg(estado, camion, s, "dwell_D", t, nodo=s.destino)
        elif nxt == "retorno":
            mu, sd = _leg(estado, camion, s, "retorno", t, a=s.destino, b=s.retorno)
        elif nxt == "dwell_R":
            mu, sd = _leg(estado, camion, s, "dwell_R", t, nodo=s.retorno)
        else:  # deadhead (no deberia ocurrir tras la fase actual)
            mu, sd = _leg(estado, camion, s, "deadhead", t, a=camion.ubicacion, b=s.origen)
        t += mu
        var += sd * sd
    return t, loc, var


def proyectar_cola(estado: Estado, camion: CamionView, cola: Sequence[ServicioView]) -> List[Proy]:
    """Proyecta `cola` (servicios 'asignado' o hipoteticos) tras lo que el camion ya esta haciendo."""
    t, loc, var = estado_libre(estado, camion)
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
        eta, sig = tt, sqrt(v)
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
        out.append(Proy(s.id, t0, eta, sig, pr, tt, sqrt(v)))
        t, loc, var = tt, s.retorno, v
    return out


def cola_de(estado: Estado, camion: CamionView) -> List[ServicioView]:
    return [estado.servicio(i) for i in camion.cola]


def posicion_edf(cola: Sequence[ServicioView], s: ServicioView) -> int:
    """Indice de insercion por fin de ventana (earliest-deadline-first) manteniendo estabilidad."""
    for i, q in enumerate(cola):
        if q.ventana[1] > s.ventana[1]:
            return i
    return len(cola)
