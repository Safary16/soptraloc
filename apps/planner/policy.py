"""Adaptador del planner CP-SAT a la Policy del gimnasio (sim.interfaces).

Implementa `assign` y `repivot` sobre las vistas SOLO LECTURA del simulador, usando el
predictor del estado (P50 via predict_dist) como TimeModel. El gimnasio evalua (% en
ventana, IC95) contra greedy y plan_nominal con el EvalRunner:

    python -m sim.eval_runner --rollouts 200 --policy apps.planner.policy:PlannerPolicy \
        --compare out_greedy.json out_planner.json   # (mismas seeds = pareado)

Notas de diseño (v1):
  - km en vacio = 0 dentro del gimnasio (las vistas no traen mapa; el costo de km se
    activa inyectando un TimeModel con `distancia` real, p. ej. en produccion).
  - lo ya asignado (colas) se congela con el inicio proyectado; solo los 'pendiente'
    se re-optimizan en assign.
  - repivot re-planifica sobre las alertas pivotables del estado (el motor ya aplico
    cooldown / tope de re-pivotes / EXPO por GuardRails; aca se re-filtra con el mismo
    criterio del autopivot).
  - parametros por defecto rapido para el gimnasio (1.5 s, 1 worker, determinista).
Safary16
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence

from .autoplan import ParametrosPlanner, resolver
from .autopivot import ParametrosPivote, repivotar
from .model import Camion, EstadoServicio, PlanResult, Servicio, Snapshot, TimeModel, Tramo


class _AdapterTM(TimeModel):
    """TimeModel sobre el predictor del estado: resume CADA TRAMO como la cadena completa
    del motor (deadhead, dwell_P, carry / dwell_D, retorno, dwell_R) para que la ETA y
    el NoOverlap respeten los tiempos reales del gimnasio.

    tramo1 (carry)  : deadhead(ubicacion->P) + dwell_P + carry      -> la ENTREGA es el fin
    transbordo      : dwell_D (permanencia en el destino de la entrega)
    tramo2 (retorno): retorno + dwell_R
    p50 = suma de medias; p90 = suma + 1.28 * sqrt(suma de varianzas).
    """

    def __init__(self, estado, tipo_por_servicio: Dict[str, str]):
        self.estado = estado
        self.tipo_por_servicio = tipo_por_servicio

    def _feats(self, leg: str, t: float, origen=None, destino=None, nodo=None, servicio_id="",
               camion=None, elapsed=0.0):
        from sim.planning import features

        return features(
            leg, t, origen=origen, destino=destino, nodo=nodo, servicio_id=servicio_id,
            tipo_mov=self.tipo_por_servicio.get(servicio_id, "imp"),
            conductor=getattr(camion, "conductor", "") if camion else "",
            patente=getattr(camion, "patente", "") if camion else "",
            dow=self.estado.dow, elapsed=elapsed,
        )

    @staticmethod
    def _suma(legs):
        mu = sum(x[0] for x in legs)
        sd = (sum(x[1] * x[1] for x in legs)) ** 0.5
        return mu, mu + 1.28 * max(sd, 1.0)

    def tramo(self, tramo: Tramo, camion: Camion, hora: float):
        from sim.planning import pred_dist

        leg = tramo.id.split("#")[1] if "#" in tramo.id else "carry"
        sid = tramo.id.split("#")[0]
        cf = next((c for c in self.estado.camiones if c.id == camion.id), None)
        t0 = min(hora, 1439.0)
        if leg == "carry":
            legs = [
                pred_dist(self.estado, self._feats("deadhead", t0, origen=cf.ubicacion if cf else None,
                                                   destino=tramo.origen, servicio_id=sid, camion=cf)),
                pred_dist(self.estado, self._feats("dwell_P", t0, nodo=tramo.origen,
                                                   servicio_id=sid, camion=cf)),
                pred_dist(self.estado, self._feats("carry", t0, origen=tramo.origen, destino=tramo.destino,
                                                   servicio_id=sid, camion=cf)),
            ]
        else:  # retorno (tramo 2): el transbordo dwell_D ya fue descontado por `transbordo`
            legs = [
                pred_dist(self.estado, self._feats("retorno", t0, origen=tramo.origen, destino=tramo.destino,
                                                   servicio_id=sid, camion=cf)),
                pred_dist(self.estado, self._feats("dwell_R", t0, nodo=tramo.destino,
                                                   servicio_id=sid, camion=cf)),
            ]
        return self._suma(legs)

    def transbordo(self, servicio: Optional[Servicio] = None):
        from sim.planning import pred_dist

        if servicio is None or not servicio.tramos:
            return 15.0, 20.0
        nodo = servicio.tramos[0].destino
        feats = self._feats("dwell_D", 0.0, nodo=nodo, servicio_id=servicio.id)
        mu, sd = pred_dist(self.estado, feats)
        return mu, mu + 1.28 * max(sd, 1.0)

    def distancia(self, a: Optional[str], b: str) -> float:
        return 0.0  # sin mapa en el gimnasio (v1); ver nota del modulo


class PlannerPolicy:
    """Policy del gimnasio: planifica con CP-SAT y pivotea con el autopivot.

    Se instancia sin argumentos para el cargador de plug-ins (`modulo:Clase`).
    """

    nombre = "planner_cpsat"

    def __init__(self, limite_seg: float = 1.5, workers: int = 1, seed: int = 20261219,
                 costo_cambio_min: float = 20.0, min_mejora_min: float = 10.0,
                 registrar: bool = False, max_registro: int = 2000):
        self._pp = ParametrosPlanner(limite_seg=limite_seg, workers=workers, seed=seed)
        self._pv = ParametrosPivote(costo_cambio_min=costo_cambio_min, min_mejora_min=min_mejora_min)
        self.registrar = bool(registrar)
        self.max_registro = int(max_registro)
        self.bitacora: List[Dict[str, object]] = []

    def _anotar(self, entrada: Dict[str, object]) -> None:
        """Bitacora derivada del plan ya resuelto; no agrega objetivos ni restricciones."""
        if self.registrar and len(self.bitacora) < self.max_registro:
            self.bitacora.append(entrada)

    # ------------------------------------------------------------------ helpers
    def _build(self, estado) -> tuple:
        """Devuelve (servicios, camiones, tm, fijos, prev_plan, snap)."""
        from sim.planning import cola_de, estado_libre, proyectar_cola

        tipo = {s.id: s.tipo_mov for s in estado.servicios}
        tm = _AdapterTM(estado, tipo)

        camiones: List[Camion] = []
        cam_index: Dict[str, int] = {}
        for c in estado.camiones:
            if c.estado == "ausente":
                continue
            t_libre, _, _ = estado_libre(estado, c)
            cam_index[c.id] = len(camiones)
            camiones.append(Camion(c.id, disponible_desde=max(estado.ahora, t_libre),
                                   posicion=c.ubicacion, conductor=c.conductor))

        # proyeccion de colas: inicio estimado de lo ya asignado (se congela)
        proc: Dict[str, float] = {}
        for c in estado.camiones:
            cola = cola_de(estado, c)
            if not cola:
                continue
            proy = proyectar_cola(estado, c, cola)
            for q, pr in zip(cola, proy):
                proc[q.id] = pr.t_inicio

        servicios: List[Servicio] = []
        sidx: Dict[str, int] = {}
        for s in estado.servicios:
            origen, destino = s.origen, s.destino
            if s.tipo_mov == "retorno_vacio":
                tramos = (Tramo(f"{s.id}#retorno", origen, s.retorno),)
            elif s.tipo_mov == "expo":
                tramos = (Tramo(f"{s.id}#carry", origen, destino),)
            else:
                # imp: carry P->D y retorno D->R (2 tramos); la ventana aplica al carry
                tramos = (Tramo(f"{s.id}#carry", origen, destino),
                          Tramo(f"{s.id}#retorno", destino, s.retorno))
            sidx[s.id] = len(servicios)
            servicios.append(Servicio(
                id=s.id, tipo=s.tipo_mov, ventana_ini=s.ventana[0], ventana_fin=s.ventana[1],
                tramos=tramos, ready=s.ready_t, entrega_tramo=0,
            ))

        fijos: Dict = {}
        prev_asign: List = []
        for s in estado.servicios:
            if s.camion is None or s.camion not in cam_index:
                continue
            inicio = proc.get(s.id, s.ready_t)
            # congelar solo el tramo 0 (la cola del motor ejecuta la cadena entera en el
            # mismo camion; el tramo 2 del plan de un servicio YA asignado no se aplica)
            fijos[sidx[s.id], 0] = (cam_index[s.camion], inicio)
            prev_asign.append((s.id, s.camion, inicio))
        # PlanResult previo solo para ids (el autopivot re-deriva trucks del estado)
        from .model import AsignacionTramo

        prev_plan = PlanResult(
            estado="FEASIBLE", objetivo=0.0, cota=0.0, segundos=0.0, variables_bool=0,
            asignaciones=tuple(AsignacionTramo(sid, 0, cid, ini, ini + 60.0, 60.0, 80.0)
                               for sid, cid, ini in prev_asign),
        )
        snap = Snapshot(
            ahora=estado.ahora,
            estado_servicio={
                s.id: {"pendiente": EstadoServicio.PROGRAMADO, "asignado": EstadoServicio.ASIGNADO,
                       "en_curso": EstadoServicio.EN_RUTA}.get(s.estado, EstadoServicio.PROGRAMADO)
                for s in estado.servicios
            },
            inicio_real={c.servicio_actual: c.fase_inicio for c in estado.camiones
                         if c.servicio_actual is not None and c.fase_inicio is not None},
            salida_programada={s.id: proc.get(s.id, 0.0) for s in estado.servicios if s.camion},
            camion={s.id: s.camion for s in estado.servicios if s.camion},
            re_pivotes={s.id: s.re_pivotes for s in estado.servicios},
            ultimo_pivote={s.id: s.ultimo_pivote_t for s in estado.servicios
                           if s.ultimo_pivote_t is not None},
            camiones_fuera=tuple(c.id for c in estado.camiones if c.en_falla or c.estado == "ausente"),
        )
        return servicios, camiones, tm, fijos, prev_plan, snap

    def _confianza(self, estado, servicio_id: str, _arrival: float, camion_id: str, _sig_leg: float) -> float:
        """P(ventana) calculada con la MISMA proyeccion de cola del gimnasio (p_ok de
        proyectar_cola): asi la confianza del plan queda comparable a la de greedy y el
        motor no rechaza por calibracion distinta."""
        from sim.planning import cola_de, proyectar_cola

        camion = estado.camion(camion_id)
        s = estado.servicio(servicio_id)
        cola = cola_de(estado, camion)
        # posicion EDF sobre la cola tentativa (mismo criterio que greedy)
        pos = next((i for i, q in enumerate(cola) if q.ventana[1] > s.ventana[1]), len(cola))
        tent = cola[:pos] + [s] + cola[pos:]
        try:
            proy = proyectar_cola(estado, camion, tent)
            return proy[pos].p_ok
        except Exception:
            return 0.5

    # ------------------------------------------------------------------ Policy
    def assign(self, estado) -> Sequence:
        from sim.interfaces import Asignacion

        servicios, camiones, tm, fijos, _prev, _snap = self._build(estado)
        plan = resolver(servicios, camiones, tm, self._pp, now=estado.ahora, fijos=fijos,
                        forzar_camion={k: v[0] for k, v in fijos.items()})
        if not plan.factible:
            return []
        pend = {s.id for s in estado.pendientes()}
        # orden dentro de cada camion segun el plan (para la cola del motor)
        orden: Dict[str, int] = {}
        out = []
        for a in sorted(plan.asignaciones, key=lambda x: x.inicio):
            if a.tramo_idx != 0 or a.servicio_id not in pend:
                continue
            orden.setdefault(a.camion_id, 0)
            pos = orden[a.camion_id]
            orden[a.camion_id] += 1
            conf = self._confianza(estado, a.servicio_id, a.fin, a.camion_id, 0.0)
            out.append(Asignacion(
                servicio_id=a.servicio_id, camion_id=a.camion_id,
                confianza=conf,
                eta_cd_min=a.fin, posicion=pos, motivo=f"cpsat_p50 (estado {plan.estado})",
            ))
            self._anotar({
                "t": round(float(estado.ahora), 3),
                "accion": "asignar",
                "servicio": a.servicio_id,
                "elegido": {
                    "camion": a.camion_id, "pos": pos, "eta_min": round(float(a.fin), 4),
                    "p_ok": round(float(conf), 4), "costo_plan": round(float(plan.objetivo), 4),
                },
                "alternativas": [],
                "motivo": f"cpsat_p50 (estado {plan.estado}); el solver no conserva un ranking por camion",
                "costo_cambio_min": 0.0,
                "costo_cambio_motivo": "asignacion inicial: no hay camion previo que reemplazar",
                "restricciones": [
                    "plan CP-SAT factible",
                    "EXPO con ventana dura",
                    "servicios iniciados/congelados fijados por el plan previo",
                    f"congelado de salida: {self._pv.freeze_horizon_min:.0f} min",
                ],
            })
        return out

    def repivot(self, estado, alertas) -> Sequence:
        from sim.interfaces import Cambio

        urgentes = [a for a in alertas if a.pivotable]
        if not urgentes:
            return []
        servicios, camiones, tm, _fijos, prev_plan, snap = self._build(estado)
        if not servicios:
            return []
        plan2, diff, resumen = repivotar(servicios, camiones, tm, snap, prev_plan,
                                         self._pp, self._pv)
        if not plan2.factible:
            return []
        out: List[Cambio] = []
        for c in diff:
            if c.tipo != "reasignar" or not c.camion_despues:
                continue
            a = plan2.asignacion_de(c.servicio_id, 0)
            conf = self._confianza(estado, c.servicio_id, a.fin if a else 0.0, c.camion_despues, 0.0)
            out.append(Cambio(c.servicio_id, "reasignar", conf, camion_id=c.camion_despues,
                              motivo=f"autopivot: {c.motivo}"))
        for c in diff:
            asignacion = plan2.asignacion_de(c.servicio_id, 0)
            elegido = {
                "camion": c.camion_despues,
                "eta_min": None if asignacion is None else round(float(asignacion.fin), 4),
                "costo_plan": round(float(plan2.objetivo), 4),
            }
            alternativas = []
            if c.camion_antes and c.camion_antes != c.camion_despues:
                alternativas.append({
                    "camion": c.camion_antes,
                    "por_que": "plan de referencia/conservador descartado: " + c.motivo,
                })
            accion = {
                "reasignar": "mover", "asignar": "asignar", "mantener": "mantener",
                "congelar": "mantener", "expo_inmutable": "mantener",
            }.get(c.tipo, c.tipo)
            self._anotar({
                "t": round(float(estado.ahora), 3),
                "accion": accion,
                "servicio": c.servicio_id,
                "elegido": elegido,
                "alternativas": alternativas,
                "motivo": f"autopivot: {c.motivo}; {resumen['decision']}",
                "costo_cambio_min": self._pv.costo_cambio_min if c.tipo == "reasignar" else 0.0,
                "costo_cambio_unidades": resumen["w_cambio"] if c.tipo == "reasignar" else 0.0,
                "mejora_unidades": resumen["mejora_unidades"],
                "umbral_unidades": resumen["umbral_unidades"],
                "restricciones": [
                    f"congelado de salida: {self._pv.freeze_horizon_min:.0f} min",
                    f"cooldown: {self._pv.cooldown_min:.0f} min",
                    f"maximo de re-pivotes: {self._pv.max_re_pivotes}",
                    "EXPO inmutable",
                    f"costo de cambio: {self._pv.costo_cambio_min:.0f} min",
                ] + ([c.motivo] if c.tipo in ("congelar", "expo_inmutable") else []),
            })
        return out