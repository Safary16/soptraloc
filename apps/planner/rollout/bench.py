"""Benchmark local: python -m apps.planner.rollout.bench --repeticiones 20.

Usa exclusivamente vistas sinteticas. Cada repeticion mide una asignacion y un
repivot con alternativas; dos warm-ups quedan fuera de los percentiles.
"""
from __future__ import annotations

import argparse
import json
import platform
from dataclasses import replace
from pathlib import Path
from typing import Optional, Sequence

import numpy as np

from sim.config import SimConfig
from sim.interfaces import Alerta, Estado
from apps.planner.rollout.policy import RolloutPolicy
from apps.planner.rollout.tests.toys import camion, servicio


class _Predictor:
    def predict_dist(self, f):
        leg = f["leg"]
        numero = int(f["servicio_id"][1:]) if f["servicio_id"] else 1
        if leg == "carry":
            mu = 35.0 + 4.0 * (numero % 5)
        elif leg == "deadhead":
            origen, destino = f["origen"] or "HUB", f["destino"] or "HUB"
            mu = 6.0 + (origen != destino) * (4.0 + numero % 3)
        else:
            mu = {"dwell_P": 6.0, "dwell_D": 12.0, "retorno": 14.0, "dwell_R": 4.0}[leg]
        return mu, max(0.5, 0.25 * mu)

    def predict(self, f):
        return self.predict_dist(f)[0]


def _escenario():
    camiones = [camion(f"T{i:02d}", ubicacion="HUB" if i % 2 else "T01") for i in range(8)]
    servicios = [
        servicio(
            f"S{i:02d}", origen="T01" if i % 2 else "T02", destino="C01" if i % 3 else "C02",
            ventana=(350.0, 570.0 + 15.0 * (i % 4)),
            ready_t=300.0 + 5.0 * (i % 3),
        )
        for i in range(12)
    ]
    cfg = SimConfig(t_plan=300.0, t_inicio=300.0)
    return Estado(
        ahora=300.0, dow=2, camiones=tuple(camiones), servicios=tuple(servicios),
        cfg=cfg, predictor=_Predictor(),
    )


def _estado_repivot(estado: Estado):
    asignaciones = RolloutPolicy(k=1).base.assign(estado)
    por_servicio = {a.servicio_id: a.camion_id for a in asignaciones}
    servicios = tuple(
        replace(s, estado="asignado", camion=por_servicio[s.id]) for s in estado.servicios
    )
    colas = {c.id: [] for c in estado.camiones}
    for a in asignaciones:
        colas[a.camion_id].append(a.servicio_id)
    camiones = tuple(replace(c, cola=tuple(colas[c.id])) for c in estado.camiones)
    servicios_por_id = {s.id: s for s in servicios}
    alertas = []
    for a in asignaciones[:3]:
        s = servicios_por_id[a.servicio_id]
        alertas.append(Alerta(
            servicio_id=s.id, camion_id=s.camion, eta_cd_min=s.ventana[1] + 45.0,
            ventana_fin=s.ventana[1], delta_min=45.0, p_ok=0.2, sigma_min=30.0,
            severidad="alta", pivotable=True, bloqueo=None, re_pivotes=0,
        ))
    nuevo = Estado(
        ahora=estado.ahora, dow=estado.dow, camiones=camiones, servicios=servicios,
        cfg=estado.cfg, predictor=estado.predictor,
    )
    return nuevo, alertas


def medir(repeticiones: int = 20, k: int = 10, f: int = 300):
    estado = _escenario()
    repivot, alertas = _estado_repivot(estado)
    calentamiento = RolloutPolicy(k=k, f=f, seed=17)
    for _ in range(2):
        calentamiento.assign(estado)
        calentamiento.repivot(repivot, alertas)
    policy = RolloutPolicy(k=k, f=f, seed=71)
    for _ in range(repeticiones):
        policy.assign(estado)
        policy.repivot(repivot, alertas)
    stats = policy.estadisticas()
    lat = np.asarray(policy.latencias_ms)
    t_f = np.asarray(policy.t_f_ms)
    salida = {
        "config": {"k": k, "f": f, "repeticiones_por_tipo": repeticiones, "warmups_por_tipo": 2},
        "n_decisiones": len(lat),
        "t_f_mediano_ms": float(np.median(t_f)),
        "t_f_p95_ms": float(np.percentile(t_f, 95)),
        "latencia_p50_ms": float(np.percentile(lat, 50)),
        "latencia_p95_ms": float(np.percentile(lat, 95)),
        "latencia_max_ms": float(lat.max()),
        "por_tipo": {},
        "condicion_2": {
            "t_f_max_ms": 2.0,
            "p95_max_ms": 10000.0,
            "cumple": bool(np.median(t_f) <= 2.0 and np.percentile(lat, 95) <= 10000.0),
        },
        "host": {"maquina": platform.machine(), "python": platform.python_version()},
        "muestras": stats["historial"],
    }
    for tipo in ("assign", "repivot"):
        filas = [h for h in policy.historial if h["tipo"] == tipo]
        lat_tipo = [h["latencia_ms"] for h in filas]
        salida["por_tipo"][tipo] = {
            "n": len(filas),
            "k_mediano": float(np.median([h["k"] for h in filas])) if filas else None,
            "p50_ms": float(np.percentile(lat_tipo, 50)) if filas else None,
            "p95_ms": float(np.percentile(lat_tipo, 95)) if filas else None,
        }
    return salida


def main(argv: Optional[Sequence[str]] = None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repeticiones", type=int, default=20)
    ap.add_argument("--k", type=int, default=10)
    ap.add_argument("--f", type=int, default=300)
    ap.add_argument("--out", type=str)
    args = ap.parse_args(argv)
    if args.repeticiones < 1:
        ap.error("--repeticiones debe ser positivo")
    resultado = medir(args.repeticiones, args.k, args.f)
    texto = json.dumps(resultado, ensure_ascii=True, indent=1) + "\n"
    if args.out:
        Path(args.out).write_text(texto, encoding="utf-8")
    print(json.dumps({k: v for k, v in resultado.items() if k != "muestras"}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
