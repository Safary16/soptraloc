"""Autopivot: re-planificacion por eventos (frente F3, capa 1 motor).

Eventos que disparan: atraso detectado (P90 no cierra ventana), camion caido, servicio
nuevo. Reglas (plan V4 §5.3 + encargo F3):
  - CONGELA lo iniciado (en_ruta/entregado) y lo que sale en < `freeze_horizon_min`
    (45 min por defecto): mismo camion, mismo inicio, inmutable.
  - Cooldown de `cooldown_min` (15 min) por servicio; maximo `max_re_pivotes` (2)
    re-pivotes por servicio: al llegar al tope o dentro del cooldown, congelado.
  - EXPO nunca se mueve: si ya tiene camion queda congelado; si su camion cae,
    NO se reasigna (ventana dura): queda sin servir y el diff lo marca 'expo_inmutable'
    para escalar. EXPO pendiente (sin camion) si puede asignarse.
  - Costo de cambio = `costo_cambio_min` (20 min) de atraso por reasignacion
    (se convierte a unidades de objetivo: costo_cambio_min * w_late50).
  - Umbral de mejora minima `min_mejora_min`: se adopta el plan reoptimizado solo si
    mejora al plan de referencia (mismos camiones, re-timizados) en al menos ese
    equivalente en minutos; si no, gana el conservador (anti-nerviosismo).
  - Devuelve un DIFF auditable con el motivo de cada cambio.

Flujo: P_cand (reoptimizacion libre con w_cambio y hints) vs P_ref (mismo camion por
servicio voluntario, solo re-timiza). Mejora = objetivo(P_ref) - objetivo(P_cand).
Se adopta P_cand si mejora >= umbral; si P_ref es INFEASIBLE se adopta P_cand.
Safary16
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Set, Tuple

from .autoplan import ParametrosPlanner, resolver
from .model import CambioPlan, Camion, EstadoServicio, PlanResult, Servicio, Snapshot, TimeModel


class ParametrosPivote:
    def __init__(
        self,
        freeze_horizon_min: float = 45.0,
        cooldown_min: float = 15.0,
        max_re_pivotes: int = 2,
        costo_cambio_min: float = 20.0,  # atraso equivalente por reasignacion (V4)
        min_mejora_min: float = 10.0,  # umbral de mejora minima (minutos equivalentes)
        limite_seg_extra: float = 0.0,  # presupuesto extra sobre planner.limite_seg
    ) -> None:
        self.freeze_horizon_min = freeze_horizon_min
        self.cooldown_min = cooldown_min
        self.max_re_pivotes = max_re_pivotes
        self.costo_cambio_min = costo_cambio_min
        self.min_mejora_min = min_mejora_min
        self.limite_seg_extra = limite_seg_extra


def _indexado(
    servicios: Sequence[Servicio], camiones: Sequence[Camion]
) -> Tuple[Dict[str, int], Dict[str, int]]:
    return {s.id: i for i, s in enumerate(servicios)}, {c.id: i for i, c in enumerate(camiones)}


def repivotar(
    servicios: Sequence[Servicio],
    camiones: Sequence[Camion],
    tm: TimeModel,
    snap: Snapshot,
    plan_anterior: PlanResult,
    pp: Optional[ParametrosPlanner] = None,
    pv: Optional[ParametrosPivote] = None,
) -> Tuple[PlanResult, List[CambioPlan], Dict]:
    """Re-planifica lo no congelado y devuelve (plan nuevo, diff auditable, resumen).

    `servicios` son los ACTIVOS (pendientes/asignados/en_ruta; ya se excluyo lo
    entregado). `plan_anterior` es el plan vigente (PlanResult factible).
    """
    pp = pp or ParametrosPlanner()
    pv = pv or ParametrosPivote()
    sidx, tidx = _indexado(servicios, camiones)
    ahora = snap.ahora

    # ---- plan anterior por (servicio, tramo) -------------------------------------
    prev_truck: Dict[Tuple[int, int], int] = {}
    prev_start: Dict[Tuple[int, int], float] = {}
    for a in plan_anterior.asignaciones:
        if a.servicio_id in sidx:
            prev_truck[sidx[a.servicio_id], a.tramo_idx] = tidx[a.camion_id]
            prev_start[sidx[a.servicio_id], a.tramo_idx] = a.inicio
    prev_ids = {a.servicio_id for a in plan_anterior.asignaciones}
    caidos: Set[int] = {tidx[c] for c in snap.camiones_fuera if c in tidx}

    # ---- clasificar cada servicio -------------------------------------------------
    fijos: Dict[Tuple[int, int], Tuple[int, float]] = {}
    forzar_na: Set[int] = set()
    forzar_camion: Dict[Tuple[int, int], int] = {}
    motivos_frozen: Dict[str, str] = {}
    nuevos: List[str] = []

    for i, s in enumerate(servicios):
        est = snap.estado_servicio.get(s.id, EstadoServicio.PROGRAMADO)
        cam_actual = snap.camion.get(s.id)
        cam_t: Optional[int] = tidx[cam_actual] if cam_actual in tidx else None
        K = len(s.tramos)

        if est == EstadoServicio.ENTREGADO:
            continue  # fuera del horizonte (defensivo; el caller ya los excluyo)
        es_nuevo = s.id not in prev_ids
        if es_nuevo:
            nuevos.append(s.id)

        # reglas de congelado / exclusion-------------------------------------------
        motivo = None
        if est == EstadoServicio.EN_RUTA:
            motivo = "en_ruta (iniciado)"
        elif est == EstadoServicio.ASIGNADO and cam_t is not None:
            salida = snap.salida_programada.get(s.id, prev_start.get((i, 0), 0.0))
            if ahora + pv.freeze_horizon_min >= salida:
                motivo = f"sale en < {pv.freeze_horizon_min:.0f} min (congelado)"
        if motivo is None and snap.re_pivotes.get(s.id, 0) >= pv.max_re_pivotes:
            motivo = f"tope de re-pivotes ({pv.max_re_pivotes})"
        if motivo is None and snap.ultimo_pivote.get(s.id, -1e9) + pv.cooldown_min > ahora:
            motivo = f"cooldown de {pv.cooldown_min:.0f} min"
        if motivo is None and s.es_expo and cam_t is not None:
            if cam_t in caidos:
                motivo = "expo_inmutable"  # camion caido: escalar, no mover
            else:
                motivo = "EXPO inmutable (no se mueve)"

        if motivo is not None:
            if motivo == "expo_inmutable":
                forzar_na.add(i)  # sin servir: escalar
            else:
                for k in range(K):
                    if (i, k) not in prev_truck or prev_truck[i, k] in caidos:
                        continue
                    if k == 0:
                        inicio = snap.inicio_real.get(s.id, prev_start.get((i, k), 0.0))
                    else:
                        # tramo 2 (p. ej. retorno de vacio): su inicio PLANIFICADO
                        # (si el camion 0 ya salio, el retorno aun no parte: se deja
                        # con su inicio de plan, que cumple cadena y NoOverlap).
                        inicio = prev_start.get((i, k), 0.0)
                        base = snap.inicio_real.get(s.id, prev_start.get((i, 0), 0.0))
                        if base > 0:
                            d0 = tm.tramo(s.tramos[0], camiones[prev_truck[i, 0]], 0.0)[0]
                            inicio = max(inicio, base + d0 + tm.transbordo(s)[0])
                    fijos[i, k] = (prev_truck[i, k], inicio)
            motivos_frozen[s.id] = motivo
            continue

        # ---- servicios libres -----------------------------------------------------
        if not es_nuevo:
            roto = any(prev_truck.get((i, k)) in caidos for k in range(K))
            if roto:
                # pierde su camion: el cambio es obligatorio, fuera del costo de cambio
                continue
            for k in range(K):
                if (i, k) in prev_truck:
                    forzar_camion[i, k] = prev_truck[i, k]

    # ---- presupuesto de tiempo ----------------------------------------------------
    pp_cand = _clonar(pp, limite_seg=pp.limite_seg + pv.limite_seg_extra)

    # ---- P_cand: reoptimizacion con hints y costo de cambio ------------------------
    hint: Dict[Tuple[int, int], int] = {}
    for (i, k), t in prev_truck.items():
        if (i, k) not in fijos and t not in caidos:
            hint[i, k] = t
    w_cambio = pv.costo_cambio_min * pp.w_late50
    cand = resolver(servicios, camiones, tm, pp_cand, now=ahora, fijos=fijos,
                    vetados=caidos, hint=hint, w_cambio=w_cambio, forzar_na=forzar_na)

    # ---- P_ref: mismo camion por servicio voluntario (anti-nerviosismo) -------------
    ref = resolver(servicios, camiones, tm, pp_cand, now=ahora, fijos=fijos,
                   vetados=caidos, hint=forzar_camion or None, forzar_na=forzar_na,
                   forzar_camion=forzar_camion)

    # ---- decision por umbral de mejora minima --------------------------------------
    adoptado = cand
    decision = "candidato"
    mejora = None
    if cand.factible and ref.factible:
        mejora = ref.objetivo - cand.objetivo
        umbral = pv.min_mejora_min * pp.w_late50
        if mejora < umbral:
            adoptado, decision = ref, "conservador (mejora bajo umbral)"
    elif ref.factible:
        adoptado, decision = ref, "conservador (candidato sin solucion)"
    elif cand.factible:
        decision = "candidato (referencia INFEASIBLE)"
    else:
        decision = "SIN SOLUCION (cand y ref infeasible)"

    # ---- diff auditable ------------------------------------------------------------
    diff: List[CambioPlan] = []
    for i, s in enumerate(servicios):
        antes = prev_truck.get((i, 0))
        antes_id = camiones[antes].id if antes is not None else None
        despues_a = adoptado.asignacion_de(s.id, 0)
        despues_id = despues_a.camion_id if despues_a else None
        if s.id in motivos_frozen:
            m = motivos_frozen[s.id]
            if m == "expo_inmutable":
                diff.append(CambioPlan(s.id, "expo_inmutable", antes_id, None,
                                       "EXPO inmutable y camion caido: escalar (sin reasignar)"))
            else:
                diff.append(CambioPlan(s.id, "congelar", antes_id, antes_id, m))
            continue
        if antes_id is None and despues_id is not None:
            motivo = "servicio nuevo" if s.id not in prev_ids else "primera asignacion"
            diff.append(CambioPlan(s.id, "asignar", None, despues_id, motivo))
        elif antes_id is not None and despues_id is None:
            diff.append(CambioPlan(s.id, "no_asignado", antes_id, None,
                                   "sin camion viable en el re-plan"))
        elif antes_id is not None and despues_id is not None and antes_id != despues_id:
            motivo = ("camion caido" if antes in caidos
                      else "mejora de plan (umbral superado)")
            diff.append(CambioPlan(s.id, "reasignar", antes_id, despues_id, motivo))
        elif antes_id is not None and despues_id is not None:
            diff.append(CambioPlan(s.id, "mantener", antes_id, despues_id, "sin cambios"))

    resumen = {
        "ahora": ahora,
        "decision": decision,
        "mejora_unidades": mejora,
        "umbral_unidades": pv.min_mejora_min * pp.w_late50,
        "congelados": len(motivos_frozen),
        "congelados_detalle": motivos_frozen,
        "nuevos": nuevos,
        "camiones_caidos": list(snap.camiones_fuera),
        "w_cambio": w_cambio,
        "reasignaciones": adoptado.reasignaciones if adoptado is cand else 0,
        "cambios_diff": len([c for c in diff if c.tipo in ("reasignar", "asignar", "no_asignado")]),
        "cand_estado": cand.estado, "ref_estado": ref.estado,
        "cand_seg": cand.segundos, "ref_seg": ref.segundos,
    }
    return adoptado, diff, resumen


def _clonar(pp: ParametrosPlanner, **kw) -> ParametrosPlanner:
    n = ParametrosPlanner(
        limite_seg=pp.limite_seg, workers=pp.workers, seed=pp.seed,
        w_late50=pp.w_late50, w_late90=pp.w_late90, w_km=pp.w_km,
        w_na=pp.w_na, w_na_expo=pp.w_na_expo, vel_media_kmh=pp.vel_media_kmh,
    )
    for k, v in kw.items():
        setattr(n, k, v)
    return n