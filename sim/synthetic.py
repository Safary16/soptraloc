"""Datos SINTETICOS con el mismo formato que los privados (tests y CI sin acceso a datos reales).

Todo es inventado. Los valores "sensibles" llevan prefijos inconfundibles (ZZ...) a proposito:
permiten PLANTAR PII falsa y comprobar que ningun resultado, JSON ni estructura la retiene.
`escribir_datos_sinteticos(dir)` escribe los tres archivos con los nombres por defecto de
`sim.data` (servicios .json, rutas .json, viajes .csv) y devuelve las rutas y la lista de
valores sensibles plantados.
"""

from __future__ import annotations

import csv
import json
import math
import random
import statistics as st
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .data import ARCHIVO_RUTAS, ARCHIVO_SERVICIOS, ARCHIVO_VIAJES, FRANJAS, franja_de

_HUB = "SITIO-HUB-TEST"
_FR_MULT = {"noche_22-06": 0.9, "punta_am_06-10": 1.25, "valle_10-16": 1.0, "punta_pm_16-22": 1.3}


def _p90(xs: List[float]) -> float:
    s = sorted(xs)
    return s[min(len(s) - 1, int(0.9 * len(s)))]


def _ln(rnd: random.Random, mean: float, sd: float) -> float:
    s2 = math.log(1.0 + (sd / mean) ** 2)
    return math.exp(math.log(mean) - 0.5 * s2 + math.sqrt(s2) * rnd.gauss(0.0, 1.0))


def escribir_datos_sinteticos(directorio: str | Path, seed: int = 7) -> Dict[str, Any]:
    rnd = random.Random(seed)
    d = Path(directorio)
    d.mkdir(parents=True, exist_ok=True)

    # ---- rutas hub -> destino: (nombre, tipo, media_tramo, sd_tramo, media_perm, sd_perm, n_viajes)
    rutas: List[Tuple[str, str, float, float, float, float, int]] = [
        ("TERMINAL-TEST-01", "deposito_terminal", 100.0, 10.0, 60.0, 40.0, 220),
        ("TERMINAL-TEST-02", "deposito_terminal", 20.0, 4.0, 27.0, 9.0, 160),
        ("TERMINAL-TEST-03", "deposito_terminal", 35.0, 9.0, 26.0, 14.0, 90),
        ("TERMINAL-TEST-04", "deposito_terminal", 90.0, 9.0, 33.0, 22.0, 40),
        ("TERMINAL-TEST-05", "deposito_terminal", 120.0, 18.0, 25.0, 12.0, 12),
        ("Synthetic CD Lo Test", "cd_cliente", 22.0, 5.0, 35.0, 13.0, 17),
    ]
    for i in range(12):
        rutas.append((f"CD-TEST-{i:02d} PLANTA", "cd_cliente", 15.0 + 3.0 * i, 4.0 + 0.4 * i,
                      30.0 + 8.0 * i, 12.0 + 5.0 * i, (60, 45, 35, 30, 22, 18, 12, 9, 7, 5, 4, 3)[i]))
    otras_origenes = [("DEPOSITO-ORIGEN-TEST-A", "TERMINAL-TEST-01", 15.0, 3.0, 20.0, 8.0, 6)]

    filas_csv: List[List[str]] = []
    rutas_json: Dict[str, Any] = {}

    def _viajes(origen: str, nombre: str, tipo: str, mt: float, st_: float, mp: float, sp: float, n: int) -> None:
        tr_all, pm_all = [], []
        por_f: Dict[str, List[float]] = {f: [] for f in FRANJAS}
        for _ in range(n):
            h = rnd.uniform(0.0, 24.0)
            fr = franja_de(h)
            tr = max(0.5, _ln(rnd, mt, st_) * _FR_MULT[fr])
            pm = max(1.0, _ln(rnd, mp, sp))
            tr_all.append(tr)
            pm_all.append(pm)
            por_f[fr].append(tr)
            ini = f"2026-02-{1 + rnd.randint(0, 26):02d} {int(h):02d}:{rnd.randint(0, 59):02d}:00"
            filas_csv.append([
                f"{origen} -> {nombre}", origen, nombre, tipo, "999000111222333",  # imei FALSO
                "ZZTEST99", "TEST-V1", "estancia", ini, ini, ini, f"{tr:.1f}", f"{pm:.1f}",
            ])
        rutas_json[f"{origen} -> {nombre}"] = {
            "origen": origen, "destino": nombre, "tipo_destino": tipo, "n_obs": n,
            "media_tramo_min": round(st.mean(tr_all), 1),
            "desv_tramo_min": round(st.pstdev(tr_all), 1),
            "mediana_tramo_min": round(st.median(tr_all), 1),
            "p90_tramo_min": round(_p90(tr_all), 1),
            "min_tramo_min": round(min(tr_all), 1), "max_tramo_min": round(max(tr_all), 1),
            "cv_tramo": round(st.pstdev(tr_all) / st.mean(tr_all), 2),
            "media_permanencia_cd_min": round(st.mean(pm_all), 1),
            "desv_permanencia_min": round(st.pstdev(pm_all), 1),
            "mediana_permanencia_cd_min": round(st.median(pm_all), 1),
            "p90_permanencia_cd_min": round(_p90(pm_all), 1),
            "min_permanencia_min": round(min(pm_all), 1), "max_permanencia_min": round(max(pm_all), 1),
            "tramo_por_franja": {
                f: {"n": len(v), "media_min": round(st.mean(v), 1), "mediana_min": round(st.median(v), 1)}
                for f, v in por_f.items() if v
            },
        }

    for nombre, tipo, mt, s_t, mp, sp, n in rutas:
        _viajes(_HUB, nombre, tipo, mt, s_t, mp, sp, n)
    for origen, nombre, mt, s_t, mp, sp, n in otras_origenes:
        _viajes(origen, nombre, "deposito_terminal", mt, s_t, mp, sp, n)

    # ---- servicios (PII FALSA, distintiva)
    pool = [(f"TX{k:02d} (QQQQ{k:02d})", f"ZZNOMBRE{k:02d} ZZAPELLIDO{k:02d}", f"7777{k:04d}-K") for k in range(36)]
    tam_dias = [14, 22, 18, 30, 12, 26, 16, 20, 24]
    servicios: List[Dict[str, Any]] = []
    sensibles: List[str] = []
    n_cont = 0
    for di, n in enumerate(tam_dias):
        n_camiones = max(3, math.ceil(n / 1.4))
        flota = rnd.sample(pool, n_camiones)
        for j in range(n):
            pat, cond, rut = flota[j % n_camiones]
            n_cont += 1
            cont = f"ZZZZ {700000 + n_cont:06d}-7"
            t2 = {"patente": "", "conductor": "", "rut": ""}
            if rnd.random() < 0.15:
                p2 = rnd.choice(pool)
                t2 = {"patente": p2[0], "conductor": p2[1], "rut": p2[2]}
            servicios.append({
                "fecha": f"2026-03-{2 + di:02d} 00:00", "contenedor": cont, "destino": "CD Deposito Synthetic",
                "tramo1_retira_region": {"patente": pat, "conductor": cond, "rut": rut},
                "tramo2_entrega_cd": t2,
            })
            sensibles.append(cont)
    for pat, cond, rut in pool:
        sensibles.extend([pat, cond, rut])
    sensibles.extend(["CD Deposito Synthetic", _HUB, "ZZTEST99", "999000111222333"])
    sensibles.extend(r[0] for r in rutas)
    sensibles.extend(o[0] for o in otras_origenes)

    paths = {
        "servicios": d / ARCHIVO_SERVICIOS, "rutas": d / ARCHIVO_RUTAS, "viajes": d / ARCHIVO_VIAJES,
    }
    paths["servicios"].write_text(json.dumps(servicios, ensure_ascii=False), encoding="utf-8")
    paths["rutas"].write_text(json.dumps(rutas_json, ensure_ascii=False), encoding="utf-8")
    with open(paths["viajes"], "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["ruta", "origen", "destino", "tipo_destino", "imei", "patente", "vehiculo", "origen_tipo",
                    "salida_origen", "llegada_destino", "salida_destino", "tramo_min", "permanencia_min"])
        w.writerows(filas_csv)
    return {"dir": d, **paths, "sensibles": sorted(set(sensibles))}
