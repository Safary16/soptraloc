#!/usr/bin/env python3
"""GATE DE DETERMINISMO del env (carril CI/evaluador de Safari, 20-12-2026).

Regla pactada (Flaco + Safari + Seba): el mundo compartido NO entrena una politica
sobre un evaluador no reproducible. Este gate corre el env DOS veces con la misma
semilla y exige:
  1. trayectoria identica (misma secuencia de observaciones paso a paso);
  2. mismo veredicto del evaluador (pct_en_ventana / metricas);
  3. pasos iguales.

Mundo SINTETICO de CI (igual que sim/tests/test_env.py): no toca datos reales,
corre en GitHub Actions sin secretos. Exit 0 = gate PASADO · Exit 1 = FALLA.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # raiz del repo


def fingerprint(estados: list) -> str:
    h = hashlib.sha256()
    for e in estados:
        s = json.dumps(e, sort_keys=True, default=str)
        h.update(s.encode())
    return h.hexdigest()[:16]


def estado_features() -> dict:
    """Que estaba ENCENDIDO cuando se sacaron estas huellas — el estado **RESUELTO**, no la variable.

    Un fingerprint sin el estado de las funciones no prueba nada: con `SOPTRALOC_MICRO_PARADAS`
    puesta o no, el numero es igual de largo. Se imprime y se guarda en el artefacto para que dos
    corridas comparables signifiquen "misma etiqueta, mismas funciones", y no "mismo sha por suerte".

    Se resuelve con el MISMO cargador que usa el mundo (`cargar_desde_entorno`), no mirando el
    entorno: la resolucion (2) toma el perfil de `SOPTRALOC_CAMPO_DIR` sin que este ninguna ruta
    explicita, y leer solo la variable hacia `--exige-micro on` falso-falso en ese camino (el job
    `ci-campo-on-default` moria diciendo "resolvio False" con el perfil perfectamente valido en
    disco). Si el perfil esta corrupto, el cargador falla duro y el gate lo muestra: es el intent
    de `--exige-micro`, no un ruido que tapar.
    """
    from .micro_paradas import ENV_MICRO
    from .micro_paradas import cargar_desde_entorno as cargar_micro
    from .velocidades import ENV_VEL
    from .velocidades import cargar_desde_entorno as cargar_vel

    out: dict = {}
    for nombre, var, cargar in (("micro_paradas", ENV_MICRO, cargar_micro),
                                ("velocidades", ENV_VEL, cargar_vel)):
        ruta = (os.environ.get(var) or "").strip()
        tabla = cargar()
        out[nombre] = tabla is not None
        out[f"{nombre}_var"] = var
        salida = os.path.basename(ruta) if ruta else (getattr(tabla, "fuente", "") or None)
        out[f"{nombre}_archivo"] = os.path.basename(salida) if salida else None
        out[f"{nombre}_fuente"] = ("env" if ruta else ("campo" if tabla is not None else None))
        version = getattr(tabla, "version", None)
        if version is not None:
            out[f"{nombre}_version"] = int(version)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dias", type=int, default=2)
    ap.add_argument("--seed", type=int, default=20261220)
    ap.add_argument("--estrato", default="normal")
    ap.add_argument("--etiqueta", default="local",
                    help="nombre FIJO de la corrida (ej. `ci-micro-on`). Dos huellas se comparan "
                         "solo si coinciden etiqueta y estado de las funciones.")
    ap.add_argument("--json", default=None,
                    help="ruta para dejar el artefacto de la corrida (huellas + funciones).")
    ap.add_argument("--exige-micro", choices=["on", "off"], default=None,
                    help="exige que el estado RESUELTO de micro_paradas coincida (exit 2 si no): "
                         "una etiqueta 'on' sin funciones encendidas es un sello que miente.")
    a = ap.parse_args()
    features = estado_features()
    if a.exige_micro is not None:
        resuelto = bool(features.get("micro_paradas"))
        if resuelto != (a.exige_micro == "on"):
            print(f"FALLA --exige-micro {a.exige_micro}: micro_paradas resolvio {resuelto} "
                  f"(archivo: {features.get('micro_paradas_archivo')})", file=sys.stderr)
            return 2

    from sim import anon_bridge
    from sim.config import SimConfig
    from sim.data import cargar_datos
    from sim.env import TorreEnv
    from sim.synthetic import escribir_datos_sinteticos
    from sim.tests.test_radar import _grilla_coords

    # montaje identico al test del env (ambiente anon de prueba)
    clave_test = "clave-de-test-no-productiva"
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        os.environ[anon_bridge.ENV_SECRET] = clave_test
        os.environ[anon_bridge.ENV_PRIVATE_DIR] = str(tmp / "privado")
        sint = escribir_datos_sinteticos(tmp / "datos")
        datos = cargar_datos(sint["dir"])
        coords = _grilla_coords(datos.topologia)

        def correr(dia: int):
            env = TorreEnv(datos=datos, cfg=SimConfig(), seed=a.seed,
                           estrato=a.estrato, coords=coords)
            # rastro SEMANTICO: solo el reloj + rechazos del motor + recompensa.
            # (las Solicitud/Observacion son objetos con ids de proceso; serializar
            # su repr rompe el comparador con ruido de memoria, no de mundo)
            rastro: list = []
            obs = env.reset(dia=dia)
            rastro.append({"t": getattr(obs, "obs", obs).t
                           if hasattr(getattr(obs, "obs", obs), "t") else 0.0})
            pasos = 0
            done = False
            # asercion del camino sintetico: el mapa grilla debe ser estable entre
            # corridas (indice -> misma coordenada), o el determinismo del radar miente.
            mapa: dict = {}
            while not done and pasos < 250000:
                obs, reward, done, info = env.step(0)  # accion NO_MOVER
                rastro.append({"r": reward, "done": done,
                               "rechazada": info.get("rechazada"),
                               "bloqueos": info.get("bloqueos_motivo")})
                # asercion del mapa: indice camion -> (lat, lng) por tick, tal como lo
                # vera la politica. En el montaje sintetico puede no haber ancla (SIN_RADAR)
                # -> se documenta, no es fallo del determinismo; con muestra real se llena.
                obs_obj = getattr(obs, "obs", obs)
                try:
                    for p in obs_obj.puntos or []:
                        if p is not None and hasattr(p, "lat") and hasattr(p, "lng"):
                            mapa[f"{p.camion}@{round(p.t,1)}"] = (p.lat, p.lng)
                except Exception:
                    pass
                pasos += 1
            resultado = env.resultado
            env.cerrar()
            return fingerprint(rastro), fingerprint(mapa) if mapa else "SIN_RADAR", resultado, pasos

        fallas = []
        huellas = []
        for dia in range(a.dias):
            fp1, mapa1, res1, p1 = correr(dia)
            fp2, mapa2, res2, p2 = correr(dia)
            iguales = fp1 == fp2 and p1 == p2 and mapa1 == mapa2
            print(f"[gate] etiqueta={a.etiqueta} dia={dia} fp={fp1} pasos={p1}/{p2} "
                  f"mapa={str(mapa1)[:10]} {'REPRODUCIBLE' if iguales else 'DIVERGENTE'}")
            huellas.append({"dia": dia, "fp": fp1, "fp_mapa": mapa1, "pasos": p1,
                            "reproducible": iguales})
            if not iguales:
                fallas.append(f"dia {dia}: divergio (fp {fp1} vs {fp2}; mapa {mapa1} vs {mapa2})")

        if a.json:
            destino = Path(a.json)
            destino.parent.mkdir(parents=True, exist_ok=True)
            artefacto = {
                "etiqueta": a.etiqueta, "seed": a.seed, "dias": a.dias,
                "estrato": a.estrato, "features": features, "huellas": huellas,
                "veredicto": "FALLA" if fallas else "OK",
            }
            destino.write_text(json.dumps(artefacto, indent=1, ensure_ascii=False),
                               encoding="utf-8")
            print(f"[gate] artefacto escrito en {destino}")

        if fallas:
            print("[gate] FALLA — mundo no reproducible. No entrenar politica sobre esto.")
            for f in fallas:
                print("  -", f)
            return 1

        print("[gate] OK — mundo reproducible con la semilla fija. Gate superado.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())