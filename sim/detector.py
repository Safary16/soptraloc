"""Detector de desviacion + guardrails DUROS (fuera de la politica).

Detector: compara la ETA predicha (con `estado.predictor`) contra la ventana del servicio,
usando el progreso simulado observable (fase en curso, cuanto lleva en ella). Un servicio genera
alerta cuando P(llegar en ventana) con el plan actual cae por debajo del umbral con que habria
sido asignado (`conf_asignar` = 0,65). Severidad 'alta' si p_ok < `conf_pivot` (0,45) o la
ETA excede la ventana en mas de 60 min (§10.5: aviso al operador).

GuardRails: las reglas de negocio que NINGUNA politica puede saltarse (verdict V3.1: "constraints
duros fuera del modelo"). Las aplica el motor sobre cada `Cambio`:

  EXPO_INMUTABLE        EXPO nunca se reprograma ni se reasigna (ventana fija de puerto)
  NO_PIVOTABLE_TIPO     el retorno de vacio es automatico: no se pivotea
  NO_PIVOTABLE_ESTADO   solo servicios 'asignado' que NO han partido (jamas 'en_curso')
  MAX_RE_PIVOTES        tope de re_pivotes por servicio (2); al tercero -> intervencion humana
  COOLDOWN              >= 15 min entre pivotes del mismo servicio
  ANTI_LOOP_ABA         no volver a un camion del que ya se saco el servicio (A->B->A)
  CAMION_NO_DISPONIBLE  destino inexistente / ausente / igual al actual
  CONFIANZA_BAJA        confianza del cambio < conf_pivot (0,45)
  YA_REPROGRAMADO / REPROGRAMAR_INVALIDO / REPROGRAMAR_EXCEDE   reglas de reprogramacion (solo imp)
  VENTANA_DESTINO_EXCEDE  la nueva ventana supera el limite duro configurado para el destino
"""

from __future__ import annotations

import math
from math import sqrt
from typing import Any, Dict, List, Optional, Tuple

from .config import SimConfig
from .interfaces import Alerta, Cambio, Estado
from .planning import Proy, cola_de, p_ok, proyectar_cola, _restante_fase, _leg

MOTIVOS_BLOQUEO = (
    "EXPO_INMUTABLE",
    "NO_PIVOTABLE_TIPO",
    "NO_PIVOTABLE_ESTADO",
    "MAX_RE_PIVOTES",
    "COOLDOWN",
    "ANTI_LOOP_ABA",
    "CAMION_NO_DISPONIBLE",
    "CONFIANZA_BAJA",
    "YA_REPROGRAMADO",
    "REPROGRAMAR_INVALIDO",
    "REPROGRAMAR_EXCEDE",
    "VENTANA_DESTINO_EXCEDE",
    "CAMBIO_INVALIDO",
)


class GuardRails:
    """Validaciones duras. Funciona sobre cualquier objeto con los atributos de ServicioView."""

    def __init__(self, cfg: SimConfig):
        self.cfg = cfg

    def bloqueo_pivote(self, s: Any, ahora: float) -> Optional[str]:
        """Razon por la que `s` NO puede pivotear ahora (o None si puede)."""
        if s.tipo_mov == "expo":
            return "EXPO_INMUTABLE"
        if s.tipo_mov != "imp":
            return "NO_PIVOTABLE_TIPO"
        if s.estado != "asignado":
            return "NO_PIVOTABLE_ESTADO"
        if s.re_pivotes >= self.cfg.max_re_pivotes:
            return "MAX_RE_PIVOTES"
        if s.ultimo_pivote_t is not None and (ahora - s.ultimo_pivote_t) < self.cfg.cooldown_min - 1e-9:
            return "COOLDOWN"
        return None

    def validar_cambio(self, s: Any, cambio: Cambio, camion_destino: Any, ahora: float) -> Optional[str]:
        """None si el cambio es legal; si no, el codigo del bloqueo."""
        r = self.bloqueo_pivote(s, ahora)
        if r is not None:
            return r
        conf = cambio.confianza
        if conf is None or not math.isfinite(conf) or conf < self.cfg.conf_pivot - 1e-12:
            return "CONFIANZA_BAJA"
        if cambio.tipo == "reasignar":
            if camion_destino is None or camion_destino.estado == "ausente" or camion_destino.id == s.camion:
                return "CAMION_NO_DISPONIBLE"
            if camion_destino.id in s.camiones_previos:
                return "ANTI_LOOP_ABA"
            return None
        if cambio.tipo == "reprogramar":
            if s.reprogramado:
                return "YA_REPROGRAMADO"
            nv = cambio.nueva_ventana
            if nv is None or not (nv[1] > nv[0]) or nv[0] < s.ventana[0] - 1e-9:
                return "REPROGRAMAR_INVALIDO"
            if nv[1] - s.ventana_original[1] > self.cfg.max_reprogramar_min + 1e-9:
                return "REPROGRAMAR_EXCEDE"
            limite = self.cfg.ventana_fin_max_por_destino.get(s.destino)
            if limite is not None and nv[1] > float(limite) + 1e-9:
                return "VENTANA_DESTINO_EXCEDE"
            return None
        return "CAMBIO_INVALIDO"


def proyectar_en_curso(estado: Estado, camion) -> Optional[Proy]:
    """ETA al CD del servicio principal que el camion YA ejecuta (si aun no llego al CD)."""
    if camion.servicio_actual is None:
        return None
    s = estado.servicio(camion.servicio_actual)
    if s.tipo_mov == "retorno_vacio" or camion.fase not in ("deadhead", "dwell_P", "carry"):
        return None
    rem, sd_rem, _ = _restante_fase(estado, camion, s)
    t = estado.ahora + rem
    var = sd_rem * sd_rem
    if camion.fase == "deadhead":
        mu, sd = _leg(estado, camion, s, "dwell_P", t, nodo=s.origen)
        t += mu
        var += sd * sd
    if camion.fase in ("deadhead", "dwell_P"):
        mu, sd = _leg(estado, camion, s, "carry", t, a=s.origen, b=s.destino)
        t += mu
        var += sd * sd
    sig = sqrt(var)
    return Proy(s.id, camion.fase_inicio or estado.ahora, t, sig, p_ok(t, sig, s.ventana[1]), t, sig)


class Detector:
    def __init__(self, cfg: SimConfig, guard: Optional[GuardRails] = None):
        self.cfg = cfg
        self.guard = guard or GuardRails(cfg)

    def evaluar(self, estado: Estado) -> List[Alerta]:
        cfg = self.cfg
        out: List[Alerta] = []
        for c in estado.camiones:
            if c.estado == "ausente" and c.servicio_actual is None:
                continue
            items: List[Tuple[Any, Proy]] = []
            pe = proyectar_en_curso(estado, c)
            if pe is not None:
                items.append((estado.servicio(pe.servicio_id), pe))
            cola = cola_de(estado, c) if c.cola else []
            if cola:
                items.extend(zip(cola, proyectar_cola(estado, c, cola)))
            for s, pr in items:
                if pr.p_ok >= cfg.conf_asignar:
                    continue
                delta = pr.eta_cd - s.ventana[1]
                bloqueo = self.guard.bloqueo_pivote(s, estado.ahora)
                out.append(
                    Alerta(
                        servicio_id=s.id,
                        camion_id=c.id,
                        eta_cd_min=pr.eta_cd,
                        ventana_fin=s.ventana[1],
                        delta_min=delta,
                        p_ok=pr.p_ok,
                        sigma_min=pr.sigma_cd,
                        severidad="alta" if (pr.p_ok < cfg.conf_pivot or delta > 60.0) else "media",
                        pivotable=bloqueo is None,
                        bloqueo=bloqueo,
                        re_pivotes=s.re_pivotes,
                        motivo="p_ok<conf_asignar",
                    )
                )
        out.sort(key=lambda a: (-a.delta_min, a.servicio_id))
        return out
