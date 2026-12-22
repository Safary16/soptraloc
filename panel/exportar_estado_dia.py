#!/usr/bin/env python3
"""Exporta `panel/estado_dia.js` — datos del PANEL DE OBSERVACIÓN, ENC4 Fase 1 (dictamen 27/38).

Mundo 100 % SINTÉTICO y determinista (seed fija) => PII-clean por construcción: no hay nombres,
direcciones ni patentes reales que borrar porque nunca entran (los únicos ids son seudónimos del
propio generador: S###, T##, C##, HUB, CNT-, PT-…). `es_simulacion: true` es DICTADO y duro: este
archivo solo describe simulación y el HTML lo muestra como sello, no como variable.

Salida: `panel/estado_dia.js` (= `window.ESTADO = {...}` para que el HTML funcione igual con
file:// que en GitHub Pages — sin fetch, sin CORS, sin tokens de mapa (el mapa es canvas propio;
un Mapbox token en un Pages público es credencial expuesta, no va en Fase 1).

Unidades: t en min desde medianoche; gap en min (real − fin de ventana programada); lat/lng en
grados.
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from sim.config import SimConfig                       # noqa: E402
from sim.data import cargar_datos                      # noqa: E402
from sim.engine import Engine                          # noqa: E402
from sim.policies import GreedyBaselinePolicy          # noqa: E402
from sim.predictors import TablaMedianasPredictor      # noqa: E402
from sim.radar import RadarDelDia                      # noqa: E402
from sim.scenarios import generar_mundo                # noqa: E402
from sim.synthetic import escribir_datos_sinteticos    # noqa: E402

SEED = 20261220
PASO_MUESTRA_MIN = 2          # reloj del panel: un frame cada 2 min sobre los ticks del radar
_PERMITIDO = re.compile(r"^(S\d+|T\d+|C\d+|HUB|CNT-[0-9a-f]+|PT-[0-9a-f]+|DRV-[0-9a-f]+|CD-[0-9a-f]+|LUG-[0-9a-f]+|deadhead|imp|expo|llegada|desvio|enumerado|programado|llegado|no_entregado|interpolado|campo|sintetico|falla|atasco|no-show|\d{4}-\d{2}-\d{2})$")
_CAMPOS_ESQUEMA = {"fuentes"}   # prosa de nuestros propios literales (rutas/códigos), sin datos


def _barrer_pii(est) -> None:
    """Verificación declarada: TODO id del estado es un seudónimo con forma conocida. Si algo más
    se cuela (nombre, dirección, RUT), esto revienta ANTES de escribir el archivo."""
    malos = []

    def _caminar(x, ruta):
        if isinstance(x, dict):
            for k, v in x.items():
                # las CLAVES son esquema propio (declaradas en este archivo); solo los VALORES
                # pueden traer datos, y solo entran si son seudónimos con forma conocida
                if k in _CAMPOS_ESQUEMA:
                    continue
                _caminar(v, f"{ruta}.{k}")
        elif isinstance(x, list):
            for i, v in enumerate(x):
                _caminar(v, f"{ruta}[{i}]")
        elif isinstance(x, str):
            if not _PERMITIDO.match(x):
                malos.append((ruta, x[:40]))

    _caminar(est, "$")
    if malos:
        raise SystemExit(f"PII o string no declarado en el estado: {malos[:5]}")


def main() -> int:
    carp = escribir_datos_sinteticos(
        Path(tempfile.mkdtemp(dir=str(Path.home() / "tmp"), prefix="panel_datos_")) / "datos",
        seed=SEED)
    datos = cargar_datos(carp["dir"])
    cfg = SimConfig(truth="pools")
    mundo = generar_mundo(datos, SEED, "normal", cfg)
    engine = Engine(mundo, GreedyBaselinePolicy(), TablaMedianasPredictor(datos), cfg=cfg)
    radar = RadarDelDia(engine)
    resultado = engine.run()
    detalle = radar.cobertura().get("detalle", [])

    # --- llegadas reales por servicio: la traza del motor si trae servicio; si no, se amarra el
    #     servicio a su pierna por (camión del plan, destino del servicio), la última antes del fin
    #     de la ventana + tolerancia. Unidad declarada: t1 de la pierna de entrega = llegada real.
    llegadas = {}
    for h in (resultado.get("traza") or []):
        if isinstance(h, dict) and h.get("servicio") and h.get("t") is not None:
            llegadas[h["servicio"]] = max(llegadas.get(h["servicio"], -1e9), float(h["t"]))
    if not llegadas:
        for fila in sorted(detalle, key=lambda f: f["t1"]):
            if fila.get("fase") == "deadhead":
                continue
            for s in mundo.servicios:
                if s.destino == fila["destino"] and mundo.plan.get(s.id) == fila["camion"]:
                    llegadas[s.id] = float(fila["t1"])

    servicios = []
    for s in mundo.servicios:
        real = llegadas.get(s.id)
        fin_ventana = float(s.ventana[1])
        servicios.append({
            "id": s.id,
            "contenedor": s.contenedor,
            "cd": s.destino,
            "camion": mundo.plan.get(s.id, ""),
            "tipo_mov": s.tipo_mov,
            "programada": [float(s.ventana[0]), fin_ventana],
            "llegada": None if real is None else round(real, 1),
            "gap": None if real is None else round(real - fin_ventana, 1),
            "estado": "llegado" if real is not None else "programado",
        })

    # --- reloj del panel: frames cada PASO_MUESTRA_MIN, solo puntos de ese minuto
    frames, ultimo = [], None
    for obs in radar.tick_desde(0.0):
        minuto = int(obs.t // PASO_MUESTRA_MIN) * PASO_MUESTRA_MIN
        if minuto == ultimo:
            continue
        ultimo = minuto
        frames.append({
            "t": round(float(obs.t), 1),
            "puntos": [[p.camion, round(p.lat, 5), round(p.lng, 5),
                        round(p.velocidad_kmh, 1), 1 if p.velocidad_kmh == 0.0 else 0]
                       for p in obs.puntos],
        })

    est = {
        "es_simulacion": True,
        "semilla": SEED,
        "dia": "2026-12-20",
        "fuentes": {"mundo": "sim.synthetic (sintético, determinista)", "radar": "sim.radar.RadarDelDia"},
        "servicios": servicios,
        "resumen": {k: round(v, 2) if isinstance(v, float) else v
                    for k, v in resultado["metricas"].items() if not isinstance(v, (list, dict))},
        "frames": frames,
        "eventos_disponibles": ["falla", "atasco", "no-show"],
    }
    _barrer_pii(est)
    salida = Path(__file__).resolve().parent / "estado_dia.js"
    salida.write_text("window.ESTADO = " + json.dumps(est, ensure_ascii=False) + ";\n",
                      encoding="utf-8")
    print(f"estado_dia.js: {len(servicios)} servicios, {len(frames)} frames, "
          f"{sum(1 for s in servicios if s['llegada'] is not None)} llegadas | PII: 0 strings "
          f"fuera del diccionario de seudónimos")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
