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

    def __init__(self, delta_mejora: float = 0.10, registrar: bool = False,
                 max_registro: int = 2000):
        self.delta_mejora = float(delta_mejora)
        self.registrar = bool(registrar)
        self.max_registro = int(max_registro)
        self.bitacora: List[Dict[str, Any]] = []

    def _anotar(self, entrada: Dict[str, Any]) -> None:
        """Observacion opt-in: nunca participa del ranking ni cambia la accion devuelta."""
        if self.registrar and len(self.bitacora) < self.max_registro:
            self.bitacora.append(entrada)

    @staticmethod
    def _candidato(c, pr, pos=None) -> Dict[str, Any]:
        return {
            "camion": c.id,
            "pos": pos,
            "eta_min": round(float(pr.eta_cd), 4),
            "p_ok": round(float(pr.p_ok), 4),
        }

    def _anotar_repivot(self, estado: Estado, alerta: Alerta, servicio,
                        accion: str, motivo: str, candidatos, elegido=None,
                        nueva_ventana=None) -> None:
        if not self.registrar:
            return
        ordenados = sorted(candidatos, key=lambda x: x[0])
        alternativas = [
            self._candidato(c, pr, pos)
            for _clave, c, pos, pr in ordenados
            if elegido is None or c.id != elegido["camion"]
        ][:3]
        if elegido is None:
            elegido = {
                "camion": alerta.camion_id,
                "eta_min": round(float(alerta.eta_cd_min), 4),
                "p_ok": round(float(alerta.p_ok), 4),
            }
        entrada = {
            "t": round(float(estado.ahora), 3),
            "accion": accion,
            "servicio": servicio.id,
            "elegido": elegido,
            "alternativas": alternativas,
            "ventaja": round(float(elegido["p_ok"] - alerta.p_ok), 4),
            "motivo": motivo,
            "costo_cambio_min": None,
            "costo_cambio_motivo": (
                "greedy no usa un costo temporal fijo: exige conf_pivot y "
                f"mejora de p_ok >= {self.delta_mejora:.2f}"
            ),
            "restricciones": [
                f"confianza de pivote >= {estado.cfg.conf_pivot:.2f}",
                f"mejora de p_ok >= {self.delta_mejora:.2f}",
                "sin volver a un camion previo",
            ],
        }
        if nueva_ventana is not None:
            entrada["elegido"]["nueva_ventana"] = [round(float(x), 3) for x in nueva_ventana]
        self._anotar(entrada)

    # ------------------------------------------------------------------ assign
    def assign(self, estado: Estado) -> Sequence[Asignacion]:
        out: List[Asignacion] = []
        disp = estado.disponibles()
        tent = {c.id: cola_de(estado, c) for c in disp}
        for s in sorted(estado.pendientes(), key=lambda x: (x.ventana[1], x.ventana[0], x.id)):
            mejor = None
            candidatos = []
            for c in disp:
                pr = proyectar_cola(estado, c, tent[c.id] + [s])[-1]
                clave = (pr.eta_cd, c.id)
                candidatos.append((clave, c, pr))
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
            self._anotar({
                "t": round(float(estado.ahora), 3),
                "accion": "asignar",
                "servicio": s.id,
                "elegido": self._candidato(c, pr, len(tent[c.id])),
                "alternativas": [
                    self._candidato(c_alt, pr_alt, len(tent[c_alt.id]))
                    for _clave, c_alt, pr_alt in sorted(candidatos, key=lambda x: x[0])
                    if c_alt.id != c.id
                ][:3],
                "motivo": "menor_eta_predicha",
                "costo_cambio_min": 0.0,
                "costo_cambio_motivo": "asignacion inicial: no hay camion previo que reemplazar",
                "restricciones": [f"confianza de asignacion >= {estado.cfg.conf_asignar:.2f}"],
            })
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
            candidatos = []
            for c in disp:
                if c.id == a.camion_id or c.en_falla or c.id in s.camiones_previos:
                    continue
                base = [q for q in tent[c.id] if q.id != s.id]
                pos = posicion_edf(base, s)
                pr = proyectar_cola(estado, c, base[:pos] + [s] + base[pos:])[pos]
                clave = (-pr.p_ok, pr.eta_cd, c.id)
                candidatos.append((clave, c, pos, pr))
                if mejor is None or clave < mejor[0]:
                    mejor = (clave, c, pos, pr)
            if mejor is not None:
                _, c, pos, pr = mejor
                if pr.p_ok >= cfg.conf_pivot and pr.p_ok >= a.p_ok + self.delta_mejora:
                    cambios.append(
                        Cambio(s.id, "reasignar", pr.p_ok, camion_id=c.id, posicion=pos, motivo="mayor_p_ok")
                    )
                    self._anotar_repivot(
                        estado, a, s, "mover", "mayor_p_ok", candidatos,
                        elegido=self._candidato(c, pr, pos),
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
                    self._anotar_repivot(
                        estado, a, s, "reprogramar", "ventana_inalcanzable", candidatos,
                        nueva_ventana=(w0 + shift, w1 + shift),
                    )
                    continue
            self._anotar_repivot(
                estado, a, s, "mantener",
                "sin_alternativa_con_confianza_y_mejora_suficientes", candidatos,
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
