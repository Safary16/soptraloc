"""Benchmark local del motor del planner (frente F3): tiempos y calidad en instancias
SINTETICAS. Sin datos reales.

Uso:
    python -m apps.planner.bench [--out /ruta/fuera/del/repo.json]

Mide:
  - AUTOPLAN 60 servicios x 80 camiones y 120 x 40 (10 s, 2 workers)
  - AUTOPIVOT a las 12:00: cae el camion mas cargado + 3 servicios nuevos,
    con y sin costo de cambio (reasignaciones, atraso).
Safary16
"""

from __future__ import annotations

import argparse
import json
import random
import time

from .autoplan import ParametrosPlanner, planificar
from .autopivot import ParametrosPivote, repivotar
from .model import EstadoServicio, Snapshot
from .sintetico import generar_instancia, nuevo_servicio

PP10 = ParametrosPlanner(limite_seg=10.0, workers=2, seed=7)
PV = ParametrosPivote()


def correr_caso(S: int, T: int, seed: int) -> dict:
    rng = random.Random(99)
    svcs, camiones, mundo, tm = generar_instancia(seed, n_servicios=S, n_camiones=T)
    plan = planificar(svcs, camiones, tm, PP10)
    autoplan = {
        "estado": plan.estado, "segundos": plan.segundos,
        "objetivo": plan.objetivo, "cota": plan.cota,
        "asignados": len(plan.asignaciones), "no_asignados": len(plan.no_asignados),
        "atraso50_total_min": round(plan.atraso50_total, 1),
        "atraso90_total_min": round(plan.atraso90_total, 1),
        "con_atraso": plan.con_atraso, "km_vacio": round(plan.km_vacio_total, 1),
    }
    # ---- escenario de pivote a las 12:00 -------------------------------------------
    ahora = 12 * 60
    if not plan.factible:
        return {"servicios": S, "camiones": T, "autoplan": autoplan, "autopivot": None}
    por_camion: dict = {}
    for a in plan.asignaciones:
        if a.inicio < ahora:
            por_camion.setdefault(a.camion_id, 0)  # iniciado -> congelado (sin conteo)
    for a in plan.asignaciones:  # segundo paso: los no iniciados por camion
        pass
    carga: dict = {}
    for a in plan.asignaciones:
        if a.inicio >= ahora:
            carga[a.camion_id] = carga.get(a.camion_id, 0) + 1
    caido = max(carga, key=carga.get) if carga else camiones[0].id
    nuevos = [nuevo_servicio(rng, i, mundo) for i in range(3)]
    todos = list(svcs) + nuevos
    snap = Snapshot(
        ahora=ahora,
        estado_servicio={s.id: (EstadoServicio.EN_RUTA if plan.asignacion_de(s.id) is not None
                                and plan.asignacion_de(s.id).inicio < ahora else EstadoServicio.PROGRAMADO)
                         for s in svcs if plan.asignacion_de(s.id) is not None},
        inicio_real={s.id: plan.asignacion_de(s.id).inicio for s in svcs
                     if plan.asignacion_de(s.id) is not None and plan.asignacion_de(s.id).inicio < ahora},
        salida_programada={s.id: plan.asignacion_de(s.id).inicio for s in svcs
                           if plan.asignacion_de(s.id) is not None and plan.asignacion_de(s.id).inicio >= ahora},
        camion={s.id: plan.asignacion_de(s.id).camion_id for s in svcs
                if plan.asignacion_de(s.id) is not None},
        re_pivotes={}, ultimo_pivote={},
        camiones_fuera=(caido,),
    )
    pv_sin = ParametrosPivote(costo_cambio_min=0.0)
    pv_con = ParametrosPivote(costo_cambio_min=20.0)
    res = {"hora": "12:00", "camion_caido": caido, "servicios_del_caido": carga.get(caido, 0),
           "nuevos": len(nuevos), "ahora": ahora}
    for etiqueta, pv in (("sin_costo_cambio", pv_sin), ("con_costo_cambio", pv_con)):
        tp = time.perf_counter()
        plan2, diff, resumen = repivotar(todos, camiones, tm, snap, plan, PP10, pv)
        res[etiqueta] = {
            "estado": plan2.estado, "segundos_repivot": round(time.perf_counter() - tp, 2),
            "decision": resumen["decision"], "mejora": resumen["mejora_unidades"],
            "congelados": resumen["congelados"], "reasignaciones": plan2.reasignaciones if plan2.factible else None,
            "cambios_diff": resumen["cambios_diff"],
            "atraso50_total_min": round(plan2.atraso50_total, 1) if plan2.factible else None,
            "no_asignados": len(plan2.no_asignados) if plan2.factible else None,
            "reasignados_motivo_caido": sum(1 for c in diff if c.tipo == "reasignar"
                                            and "camion caido" in c.motivo),
        }
    return {"servicios": S, "camiones": T, "autoplan": autoplan, "autopivot": res}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    rep = {"nota": "instancias SINTETICAS (seed): miden costo de computo y comportamiento, no calidad real",
           "casos": {}}
    for nombre, S, T in (("dia_holgado_60x80", 60, 80), ("dia_apretado_120x40", 120, 40)):
        caso = correr_caso(S, T, seed=20261219)
        rep["casos"][nombre] = caso
        print(f"== {nombre} ==")
        print(json.dumps(caso, ensure_ascii=False, indent=1))
    if args.out:
        json.dump(rep, open(args.out, "w"), ensure_ascii=False, indent=2)
        print("out ->", args.out)


if __name__ == "__main__":
    main()