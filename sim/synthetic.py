"""Datos SINTETICOS con el mismo formato que los privados (tests y CI sin acceso a datos reales).

Todo es inventado. Los valores "sensibles" llevan prefijos inconfundibles (ZZ...) a proposito:
permiten PLANTAR PII falsa y comprobar que ningun resultado, JSON ni estructura la retiene.
`escribir_datos_sinteticos(dir)` escribe los tres archivos con los nombres por defecto de
`sim.data` (servicios .json, rutas .json, viajes .csv) y devuelve las rutas y la lista de
valores sensibles plantados.
"""

from __future__ import annotations

import csv
import hashlib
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


ARCHIVO_MICRO_SINTETICO = "micro_paradas_sim.json"


def escribir_micro_paradas_sinteticas(directorio: "str | Path", seed: int = 7) -> Path:
    """Perfil de micro-paradas SINTETICO en el **contrato version 2** (pool B), CI sin datos privados.

    Existe para la condicion (b) de Safari (20-12): en CI la feature tiene que estar ENCENDIDA en el
    mundo de entrenamiento, pero el perfil real vive fuera del repo (datos privados).

    Version 2 (P1, Flaco 21-12): el artefacto vigente del campo es `version: 2` (pool B = trafico puro
    en tramite, despues de que el pool MIXTO v1 fuera rechazado). El generador escribia `version: 1`, 
    asi que CI ejercitaba un contrato que el mundo ya no usa y —peor— el guardia de
    `cargar_desde_entorno` PAUSA el default-ON con version < 2: el job `ci-campo-on-default` encendia
    la feature en el papel y la corrria apagada. Ahora CI ejercita el mismo contrato que produccion.

    Todo es inventado con `seed` fija y magnitudes del orden de lo observado; **no** es verdad de mundo
    y no se usa para reportar metricas del gate R-0. Los percentiles, los descartes y el `sha256_body`
    se CALCULAN de lo sorteado (nada de numeros pegados a mano que podrian desmentir al sorteo).

    Se escribe en `directorio` (los llamadores lo ponen FUERA del repo: el cargador de
    `sim.micro_paradas` rechaza rutas dentro del repo publico a proposito).
    """
    rnd = random.Random(seed)
    d = Path(directorio)
    d.mkdir(parents=True, exist_ok=True)

    # Cortes: los MISMOS nombres y valores del artefacto del campo (son el contrato, no un ajuste).
    cortes = {"ruido_max_min": 0.25, "micro_max_min": 3.0, "cola_larga_min": 240.0,
              "gap_max_s": 300.0, "pierna_min_km": 0.5, "ventana_predio_min": 12.0,
              "hueco_corte_min": 5.0}
    piso = 0.02  # piso del cargador (DURACION_MIN_MIN): lo que cae debajo se descarta y se declara

    # 322 rachas como el pool B real; una fraccion cae debajo del piso y se descarta DECLARADA.
    brutas: List[float] = []
    while len(brutas) < 322:
        x = 0.004 + math.exp(rnd.gauss(-0.75, 1.45))
        brutas.append(round(min(max(x, 0.004), 22.0), 3))
    duraciones = [x for x in brutas if x >= piso]
    descartadas = [x for x in brutas if x < piso]

    n_piernas = 340
    ventanas = [round(0.5 + rnd.random() * 78.0, 2) for _ in range(n_piernas)]
    kms = [round(v * (0.055 + rnd.random() * 0.03), 3) for v in ventanas]
    cuentas = []
    med_v = sorted(ventanas)[len(ventanas) // 2]
    # Densidad del campo: pool B real = 313 paradas sobre 2.021 piernas ~= 0,155 por pierna (casi
    # siempre 0). Si CI se sinteticara con 6 paradas por pierna, los tests ejercitarian un regimen
    # ~40x mas denso que produccion y dejarian de valer como evidencia del codigo de produccion.
    for idx, v in enumerate(ventanas):
        p = min(0.45, 0.13 * max(0.2, v / max(med_v, 1e-9)))   # pierna mas larga, algo mas de trafico
        c = 0
        if rnd.random() < p:
            c = 1 + int(rnd.random() < 0.18) + int(rnd.random() < 0.05)
        # Guarda de cobertura para CI: el perfil sintetico existe para EJERCITAR el codigo del perfil
        # en cada push. Si todas las piernas de un mundo de test caen en piernas con 0 paradas, el job
        # "micro ENCENDIDA" corre apagado en la practica (eso es lo que rompio el test del radar con la
        # densidad realista). Se fuerza 1 parada cada 3 piernas: sigue siendo un regimen del orden del
        # campo (~0,15/pierna) pero garantiza que el camino con paradas se ejecuta siempre.
        if idx % 3 == 0:
            c = max(c, 1)
        cuentas.append(c)
    fracciones = [round(min(0.6, (c * 0.6) / max(v, 0.5)), 4) for c, v in zip(cuentas, ventanas)]

    def resumen(vals: List[float]) -> Dict[str, float]:
        if not vals:
            return {"n": 0}
        s = sorted(vals)
        q = lambda p: round(s[min(len(s) - 1, int(p * (len(s) - 1)))], 3)  # noqa: E731 - percentil por indice
        return {"n": len(s), "mediana": q(0.5), "p25": q(0.25), "p75": q(0.75), "p90": q(0.90),
                "media": round(sum(s) / len(s), 3), "total_min": round(sum(s), 1)}

    datos: Dict[str, Any] = {
        "version": 2,
        "fuente": "sintetico-ci (no es observacion de campo): pool B sintetico con seed fija",
        "generado_utc": "2026-12-21T00:00:00Z",
        "cortes": cortes,
        "cadencia_mediana_s": round(11.0 + rnd.random() * 4.0, 2),
        "muestra": {"camiones": 3, "camiones_dia": 9, "puntos": 12345, "sintetico": True,
                    "rachas_en_tramite": n_piernas, "clase_A_porton": 0, "pool_B": len(brutas),
                    "piernas_en_tramite": n_piernas},
        "duraciones_min": duraciones,
        "descartes_declarados": {
            "debajo_del_piso_del_cargador": {
                "piso_min": piso, "n": len(descartadas),
                "max_min": round(max(descartadas), 4) if descartadas else 0.0,
                "rachas_de_un_solo_punto": len(descartadas),
                "motivo": "duracion sintetica por debajo del piso del cargador (inusable)",
            }
        },
        "ventana_por_pierna": ventanas,
        "km_por_pierna": kms,
        "n_micro_por_pierna": cuentas,
        "pierna_ventana_mediana_min": round(sorted(ventanas)[n_piernas // 2], 2),
        "fraccion_parado_mediana": round(sorted(fracciones)[n_piernas // 2], 4),
        "fraccion_parado_p95": round(fracciones[min(n_piernas - 1, int(0.95 * n_piernas))], 4),
        "micro_por_km_media": round(sum(cuentas) / max(sum(kms), 1e-9), 4),
        "perfil_B": resumen(duraciones),
        "perfil_B_completo_sin_cortes": resumen(brutas),
    }
    texto = json.dumps(datos, ensure_ascii=False)
    datos["sha256_body"] = hashlib.sha256(texto.encode("utf-8")).hexdigest()
    ruta = d / ARCHIVO_MICRO_SINTETICO
    ruta.write_text(json.dumps(datos, ensure_ascii=False), encoding="utf-8")
    return ruta
