"""Autoplan: CP-SAT predict-then-optimize para SOPTRALOC (frente F3).

Asigna cada TRAMO de cada servicio a un camion (tramo 1 y tramo 2 pueden ser camiones
distintos; el tramo 2 arranca cuando termina el tramo 1 + transbordo), respetando:
  - ventanas de llegada al destino con atraso penalizado (P50);
  - termino de RIESGO: penaliza tambien el atraso estimado con P90 (probabilidad de
    no llegar), con peso menor que el P50;
  - EXPO: ventana DURA sobre la llegada P90 (nunca atraso) y penalizacion 10x si queda
    sin asignar (escalar, no violar la ventana);
  - costo de km en vacio (acercamiento camion -> origen del tramo);
  - penalizacion alta por no asignar;
  - fijos (lo iniciado / congelado): mismo camion y mismo inicio, inmutables;
  - vetados (camiones caidos); hints (warm start del plan anterior); costo de cambio
    (estabilidad del plan; lo usa autopivot);
  - GUARD DE ESTADO: sin OPTIMAL/FEASIBLE NO se leen valores del solver
    (objetivo/Nones, asignaciones vacias), como en bench_cpsat.py.

Estructura del modelo (por servicio s con K tramos):
  na[s] bool  -> servicio entero sin asignar (sum_t b[s,k,t] + na[s] == 1 por tramo k)
  b[s,k,t]    -> tramo k del servicio s lo hace el camion t (intervalo opcional)
  endvar[s,k] -> fin nominal (P50) del tramo k (linearizacion O(T), sin cuadratica)
  arrival50[s] / arrival90[s] -> fin P50 / P90 del ULTIMO tramo
  late50[s] >= arrival50 - ventana_fin ;  late90[s] >= arrival90 - ventana_fin
  EXPO: arrival90[s] <= ventana_fin (duro)
  2 tramos: start[s,1,t] >= endvar[s,0] + transbordo (cadena)
Safary16
"""

from __future__ import annotations

import time
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ortools.sat.python import cp_model

from .model import AsignacionTramo, Camion, PlanResult, Servicio, TimeModel

H = 24 * 60  # horizonte: minutos en un dia


class ParametrosPlanner:
    """Perillas del optimizador (defaults = valores del plan V4 / bench_cpsat)."""

    def __init__(
        self,
        limite_seg: float = 10.0,
        workers: int = 2,
        seed: int = 7,
        w_late50: float = 10.0,  # minuto de atraso P50
        w_late90: float = 3.0,  # minuto de atraso P90 (riesgo)
        w_km: float = 1.0,  # km en vacio
        w_na: float = 5000.0,  # servicio no asignado
        w_na_expo: float = 50000.0,  # EXPO no asignada (escalar, nunca atrasar)
        vel_media_kmh: float = 40.0,  # acercamiento: km -> minutos
    ) -> None:
        self.limite_seg = limite_seg
        self.workers = workers
        self.seed = seed
        self.w_late50 = w_late50
        self.w_late90 = w_late90
        self.w_km = w_km
        self.w_na = w_na
        self.w_na_expo = w_na_expo
        self.vel_media_kmh = vel_media_kmh


def _i(x: float) -> int:
    """CP-SAT trabaja con enteros: minutos redondeados."""
    return int(round(x))


def _deadhead_min(tm: TimeModel, camion: Camion, origen: str, vel: float) -> int:
    return _i(tm.distancia(None, origen) / vel * 60.0)


def resolver(
    servicios: Sequence[Servicio],
    camiones: Sequence[Camion],
    tm: TimeModel,
    p: ParametrosPlanner,
    now: float = 0.0,
    fijos: Optional[Mapping[Tuple[int, int], Tuple[int, float]]] = None,
    vetados: Iterable[int] = (),
    hint: Optional[Mapping[Tuple[int, int], int]] = None,
    w_cambio: float = 0.0,
    forzar_na: Iterable[int] = (),
    forzar_camion: Optional[Mapping[Tuple[int, int], int]] = None,
) -> PlanResult:
    """Resuelve y devuelve un PlanResult con el guard de estado aplicado.

    fijos: {(s_idx, k_idx): (t_idx, inicio_min)} - inmutable (congelado/iniciado).
    vetados: indices de camiones no disponibles (caidos/ausentes).
    hint: {(s_idx, k_idx): t_idx} del plan anterior (warm start + costo de cambio).
    w_cambio: costo (en unidades de objetivo) por reasignar un tramo respecto del hint.
    forzar_na: indices de servicios que quedan sin asignar (p. ej. EXPO inmutable
        cuyo camion cayo -> escalar, nunca moverlo).
    forzar_camion: {(s_idx, k_idx): t_idx} - solo ese camion es candidato (plan de
        referencia conservador del autopivot).
    """
    fijos = fijos or {}
    forzar_camion = forzar_camion or {}
    vetados = set(vetados)
    S, T = len(servicios), len(camiones)
    tb: Dict[int, Tuple[int, int]] = {}
    for s in range(S):
        if len(servicios[s].tramos) > 1:
            t = tm.transbordo(servicios[s])
            tb[s] = (_i(t[0]), _i(t[1]))
    m = cp_model.CpModel()

    na: Dict[int, cp_model.IntVar] = {}
    b: Dict[Tuple[int, int, int], cp_model.IntVar] = {}
    start: Dict[Tuple[int, int, int], cp_model.IntVar] = {}
    endvar: Dict[Tuple[int, int], cp_model.IntVar] = {}
    arrival50: Dict[int, cp_model.IntVar] = {}
    arrival90: Dict[int, cp_model.IntVar] = {}
    late50: Dict[int, cp_model.IntVar] = {}
    late90: Dict[int, cp_model.IntVar] = {}
    dur50: Dict[Tuple[int, int, int], int] = {}
    dur90: Dict[Tuple[int, int, int], int] = {}
    km_cost: Dict[Tuple[int, int, int], int] = {}
    por_camion: Dict[int, List[cp_model.IntervalVar]] = {t: [] for t in range(T)}

    for s in range(S):
        svc = servicios[s]
        K = len(svc.tramos)
        na[s] = m.NewBoolVar(f"na{s}")
        if s in set(forzar_na):
            m.Add(na[s] == 1)
        arrival50[s] = m.NewIntVar(0, H, f"arr50{s}")
        arrival90[s] = m.NewIntVar(0, H, f"arr90{s}")
        late50[s] = m.NewIntVar(0, H, f"late50{s}")
        late90[s] = m.NewIntVar(0, H, f"late90{s}")
        # na=1 -> arrival en 0 (para que late=0 y no inflen el objetivo)
        m.Add(arrival50[s] == 0).OnlyEnforceIf(na[s])
        m.Add(arrival90[s] == 0).OnlyEnforceIf(na[s])

        for k in range(K):
            tramo = svc.tramos[k]
            es_entrega = k == svc.entrega_tramo
            if k < K - 1:
                endvar[s, k] = m.NewIntVar(0, H, f"end{s}_{k}")
                m.Add(endvar[s, k] == 0).OnlyEnforceIf(na[s])
            lits: List[cp_model.IntVar] = [na[s]]
            for t in range(T):
                if (s, k) in fijos:
                    if fijos[s, k][0] != t:
                        continue  # este tramo solo puede ir al camion fijado
                if (s, k) not in fijos and t in vetados:
                    continue
                if (s, k) in forzar_camion and forzar_camion[s, k] != t:
                    continue  # plan de referencia: conservar camion
                d50, d90 = tm.tramo(tramo, camiones[t], svc.ventana_ini)
                dur50[s, k, t] = _i(d50)
                dur90[s, k, t] = _i(d90)
                km_cost[s, k, t] = _i(tm.distancia(None, tramo.origen))
                be = m.NewBoolVar(f"x{s}_{k}_{t}")
                if (s, k) in fijos:
                    # congelado: el valor fijado manda (puede ser < now si ya salio)
                    st = m.NewIntVar(0, H, f"st{s}_{k}_{t}")
                    m.Add(be == 1)
                    m.Add(st == _i(fijos[s, k][1]))
                else:
                    lo = max(
                        now,
                        camiones[t].disponible_desde,
                        svc.ready,
                    )
                    lo = lo + _deadhead_min(tm, camiones[t], tramo.origen, p.vel_media_kmh)
                    st = m.NewIntVar(_i(lo), H, f"st{s}_{k}_{t}")
                    # debe poder llegar en ventana al destino (P50) si se asigna
                    m.Add(st + dur50[s, k, t] >= _i(svc.ventana_ini)).OnlyEnforceIf(be)
                iv = m.NewOptionalIntervalVar(st, dur50[s, k, t], st + dur50[s, k, t], be, f"iv{s}_{k}_{t}")
                por_camion[t].append(iv)
                # lateness del servicio (solo el tramo de ENTREGA define la llegada)
                if es_entrega:
                    m.Add(arrival50[s] >= st + dur50[s, k, t] - H * (1 - be))
                    m.Add(arrival50[s] <= st + dur50[s, k, t] + H * (1 - be))
                    m.Add(arrival90[s] >= st + dur90[s, k, t] - H * (1 - be))
                    m.Add(arrival90[s] <= st + dur90[s, k, t] + H * (1 - be))
                if k < K - 1:
                    # fin del tramo k (para la cadena con el siguiente), aun si
                    # este tramo es el de entrega
                    m.Add(endvar[s, k] >= st + dur50[s, k, t] - H * (1 - be))
                    m.Add(endvar[s, k] <= st + dur50[s, k, t] + H * (1 - be))
                b[s, k, t] = be
                start[s, k, t] = st
                lits.append(be)
                # cadena: el tramo k+1 empieza tras el fin del tramo k + transbordo
                if k > 0:
                    m.Add(st >= endvar[s, k - 1] + tb[s][0]).OnlyEnforceIf(be)
            m.AddExactlyOne(lits)
        # lateness
        m.Add(late50[s] >= arrival50[s] - _i(svc.ventana_fin))
        m.Add(late90[s] >= arrival90[s] - _i(svc.ventana_fin))
        if svc.es_expo:
            # ventana DURA al P90: nunca atraso (si no cabe, queda na con pena 10x)
            m.Add(arrival90[s] <= _i(svc.ventana_fin))

    for t in range(T):
        m.AddNoOverlap(por_camion[t])

    # ---- objetivo ---------------------------------------------------------------
    obj = []
    obj.append(p.w_late50 * sum(late50.values()))
    obj.append(p.w_late90 * sum(late90.values()))
    obj.append(p.w_km * sum(km_cost[key] * be for key, be in b.items()))
    obj.append(sum((p.w_na_expo if servicios[s].es_expo else p.w_na) * na[s] for s in range(S)))
    if w_cambio and hint:
        obj.append(w_cambio * sum(be for (s, k, t), be in b.items()
                                  if (s, k) not in fijos and (s, k) in hint and hint[s, k] != t))
    m.Minimize(sum(obj))

    # ---- warm start --------------------------------------------------------------
    if hint:
        for (s, k, t), be in b.items():
            m.AddHint(be, 1 if hint.get((s, k)) == t else 0)

    sol = cp_model.CpSolver()
    sol.parameters.max_time_in_seconds = p.limite_seg
    sol.parameters.num_workers = p.workers
    sol.parameters.random_seed = p.seed
    t0 = time.perf_counter()
    status = sol.Solve(m)
    seg = time.perf_counter() - t0

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        # GUARD DE ESTADO: sin solucion no se leen valores
        return PlanResult(
            estado=sol.StatusName(status), objetivo=None, cota=None, segundos=round(seg, 2),
            variables_bool=len(b), no_asignados=tuple(s.id for s in servicios),
        )

    asignaciones: List[AsignacionTramo] = []
    nas: List[str] = []
    late50_tot = late90_tot = km_tot = 0.0
    con_atraso = 0
    for s in range(S):
        svc = servicios[s]
        if sol.Value(na[s]):
            nas.append(svc.id)
            continue
        l50 = sol.Value(late50[s])
        l90 = sol.Value(late90[s])
        late50_tot += l50
        late90_tot += l90
        if l50 > 0:
            con_atraso += 1
        for k in range(len(svc.tramos)):
            for t in range(T):
                if (s, k, t) in b and sol.Value(b[s, k, t]):
                    ini = sol.Value(start[s, k, t])
                    asignaciones.append(AsignacionTramo(
                        servicio_id=svc.id, tramo_idx=k, camion_id=camiones[t].id,
                        inicio=float(ini), fin=float(ini + dur50[s, k, t]),
                        dur50=float(dur50[s, k, t]), dur90=float(dur90[s, k, t]),
                    ))
                    km_tot += km_cost[s, k, t]
    asignaciones.sort(key=lambda a: (a.servicio_id, a.tramo_idx))
    reasig = 0
    if hint:
        reasig = sum(1 for (s, k, t), be in b.items()
                     if (s, k) not in fijos and (s, k) in hint and hint[s, k] != t
                     and sol.Value(be))
    return PlanResult(
        estado=sol.StatusName(status),
        objetivo=int(sol.ObjectiveValue()), cota=int(sol.BestObjectiveBound()),
        segundos=round(seg, 2), variables_bool=len(b),
        asignaciones=tuple(asignaciones), no_asignados=tuple(nas),
        atraso50_total=late50_tot, atraso90_total=late90_tot, con_atraso=con_atraso,
        km_vacio_total=km_tot, reasignaciones=reasig,
    )


def planificar(
    servicios: Sequence[Servicio],
    camiones: Sequence[Camion],
    tm: TimeModel,
    p: Optional[ParametrosPlanner] = None,
    **kwargs,
) -> PlanResult:
    """API de alto nivel (por indices 0..)."""
    return resolver(servicios, camiones, tm, p or ParametrosPlanner(), **kwargs)