"""Politicas incluidas (implementan `sim.interfaces.Policy`) y registro/cargador de plug-ins.

* `GreedyBaselinePolicy` -- BASELINE A VENCER (referencia de evaluacion, no el producto).
  assign: por orden de fin de ventana, cada servicio al camion con MENOR ETA predicha al CD
  (cola tentativa incluida); confianza = P(llegar en ventana) del predictor.
  repivot (simple): para cada alerta pivotable busca el camion con mayor P(en ventana); si cumple
  conf_pivot y mejora >= `delta_mejora` sobre el plan actual, reasigna; si no hay camion viable y es
  `imp`, propone reprogramar la ventana. Nunca propone cambios sobre EXPO.

* `PlanNominalPolicy` -- referencia, NO un candidato: reproduce el plan nominal con que el
  generador fabrico las ventanas (equivalente al "plan humano rigido": sin repivot). Sirve de
  sanity check del mundo (sin ruido debe cumplir ~100 %) y de piso/techo de contexto.

Plug-ins: una politica nueva es cualquier clase con `assign` y `repivot` (ver `sim.interfaces`).
Se instancia UNA VEZ POR ROLLOUT (sin estado compartido entre rollouts => resultados reproducibles
sin importar el numero de workers). `--policy paquete.modulo:Clase` la carga en el CLI.
"""

from __future__ import annotations

import importlib
from math import ceil
from typing import Any, Callable, Dict, List, Mapping, Sequence

from .interfaces import Alerta, Asignacion, Cambio, Estado, Policy
from .planning import cola_de, p_ok, posicion_edf, proyectar_cola


class GreedyBaselinePolicy:
    nombre = "greedy"

    def __init__(self, delta_mejora: float = 0.10):
        self.delta_mejora = float(delta_mejora)

    # ------------------------------------------------------------------ assign
    def assign(self, estado: Estado) -> Sequence[Asignacion]:
        out: List[Asignacion] = []
        disp = estado.disponibles()
        tent = {c.id: cola_de(estado, c) for c in disp}
        for s in sorted(estado.pendientes(), key=lambda x: (x.ventana[1], x.ventana[0], x.id)):
            mejor = None
            for c in disp:
                pr = proyectar_cola(estado, c, tent[c.id] + [s])[-1]
                clave = (pr.eta_cd, c.id)
                if mejor is None or clave < mejor[0]:
                    mejor = (clave, c, pr)
            if mejor is None:
                continue
            _, c, pr = mejor
            out.append(
                Asignacion(
                    servicio_id=s.id,
                    camion_id=c.id,
                    confianza=pr.p_ok,
                    eta_cd_min=pr.eta_cd,
                    motivo="menor_eta_predicha",
                )
            )
            tent[c.id].append(s)
        return out

    # ------------------------------------------------------------------ repivot
    def repivot(self, estado: Estado, alertas: Sequence[Alerta]) -> Sequence[Cambio]:
        cfg = estado.cfg
        disp = estado.disponibles()
        tent = {c.id: cola_de(estado, c) for c in disp}
        cambios: List[Cambio] = []
        urgentes = sorted((a for a in alertas if a.pivotable), key=lambda x: (-x.delta_min, x.servicio_id))
        for a in urgentes:
            s = estado.servicio(a.servicio_id)
            mejor = None
            for c in disp:
                if c.id == a.camion_id or c.en_falla or c.id in s.camiones_previos:
                    continue
                base = [q for q in tent[c.id] if q.id != s.id]
                pos = posicion_edf(base, s)
                pr = proyectar_cola(estado, c, base[:pos] + [s] + base[pos:])[pos]
                clave = (-pr.p_ok, pr.eta_cd, c.id)
                if mejor is None or clave < mejor[0]:
                    mejor = (clave, c, pos, pr)
            if mejor is not None:
                _, c, pos, pr = mejor
                if pr.p_ok >= cfg.conf_pivot and pr.p_ok >= a.p_ok + self.delta_mejora:
                    cambios.append(
                        Cambio(s.id, "reasignar", pr.p_ok, camion_id=c.id, posicion=pos, motivo="mayor_p_ok")
                    )
                    if a.camion_id in tent:
                        tent[a.camion_id] = [q for q in tent[a.camion_id] if q.id != s.id]
                    base = [q for q in tent[c.id] if q.id != s.id]
                    tent[c.id] = base[:pos] + [s] + base[pos:]
                    continue
            if s.tipo_mov == "imp" and not s.reprogramado and a.delta_min > 0:
                shift = min(cfg.max_reprogramar_min, ceil((a.delta_min + 15.0) / 30.0) * 30.0)
                w0, w1 = s.ventana
                conf = p_ok(a.eta_cd_min, a.sigma_min, w1 + shift)
                if conf >= cfg.conf_pivot:
                    cambios.append(
                        Cambio(
                            s.id,
                            "reprogramar",
                            conf,
                            nueva_ventana=(w0 + shift, w1 + shift),
                            motivo="ventana_inalcanzable",
                        )
                    )
        return cambios


class PlanNominalPolicy:
    nombre = "plan_nominal"

    def __init__(self, plan: Mapping[str, str]):
        self.plan = dict(plan)  # servicio_id -> camion_id del plan nominal

    def assign(self, estado: Estado) -> Sequence[Asignacion]:
        out: List[Asignacion] = []
        disp = {c.id for c in estado.disponibles()}
        tent = {c.id: cola_de(estado, c) for c in estado.disponibles()}
        for s in sorted(estado.pendientes(), key=lambda x: (x.ready_t, x.id)):
            cid = self.plan.get(s.id)
            if cid is None or cid not in disp:
                continue  # sin camion de plan o ausente: lo toma el operador de respaldo
            cola = tent[cid]
            pos = next((i for i, q in enumerate(cola) if q.ready_t > s.ready_t), len(cola))
            out.append(Asignacion(s.id, cid, 1.0, posicion=pos, motivo="plan_nominal"))
            tent[cid] = cola[:pos] + [s] + cola[pos:]
        return out

    def repivot(self, estado: Estado, alertas: Sequence[Alerta]) -> Sequence[Cambio]:
        return []  # plan rigido


# ---------------------------------------------------------------------------------------
# Registro y carga de plug-ins
# ---------------------------------------------------------------------------------------
PoliticaFactory = Callable[[Any], Policy]  # recibe el "mundo" del rollout (puede ignorarlo)

POLITICAS: Dict[str, PoliticaFactory] = {
    "greedy": lambda mundo: GreedyBaselinePolicy(),
    "plan_nominal": lambda mundo: PlanNominalPolicy(mundo.plan),
}


def crear_politica(spec: str, mundo: Any) -> Policy:
    """'greedy' | 'plan_nominal' | 'paquete.modulo:Clase' (clase con constructor sin argumentos)."""
    if spec in POLITICAS:
        return POLITICAS[spec](mundo)
    if ":" in spec:
        modulo, clase = spec.split(":", 1)
        obj = getattr(importlib.import_module(modulo), clase)()
        if not (hasattr(obj, "assign") and hasattr(obj, "repivot")):
            raise TypeError(f"{spec} no implementa Policy (assign/repivot)")
        return obj
    raise ValueError(f"politica desconocida: {spec!r} (disponibles: {sorted(POLITICAS)} o 'modulo:Clase')")
