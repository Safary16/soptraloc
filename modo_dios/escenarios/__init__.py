"""Escenarios "tipo examen" del modo Dios.

Cada escenario vive en `modo_dios/escenarios/<nombre>.json` y es SINTETICO (ids locales
C01.. / S001.., nodos anonimizados, sin nombres reales). Trae:
  - escenario base: `estrato` (normal/moderado/extremo/cisne_negro) y `seed`
  - `cfg`: overrides de SimConfig (opcional)
  - `hasta`: minuto/hora de cierre del examen
  - `eventos`: guion de caos con hora [{"hora": "14:30", "tipo": "falla", "objetivo": "C07", ...}]
  - `descripcion`: texto didactico de lo que se espera observar
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from sim.config import SimConfig
from sim.data import cargar_datos
from sim.policies import crear_politica
from sim.predictors import TablaMedianasPredictor
from sim.scenarios import generar_mundo

from ..motor import EngineDios, parse_hora, renombrar_camiones

DIR_ESCENARIOS = Path(__file__).resolve().parent

ORDEN_ESCENARIOS = (
    "dia_normal",
    "huelga_portuaria",
    "dos_camiones_caidos_y_atascos",
    "punta_con_lluvia",
    "cisne_negro",
)

POLITICAS: Dict[str, str] = {
    "greedy": "greedy",
    "rollout": "apps.planner.rollout.policy:RolloutPolicy",
    "planner": "apps.planner.policy:PlannerPolicy",
    "cerebro": "cerebro.politica:CerebroPolicy",
}

_DATOS: Dict[str, Any] = {}
_PRED: Dict[int, Any] = {}


def listar_escenarios() -> List[str]:
    nombres = sorted(p.stem for p in DIR_ESCENARIOS.glob("*.json"))
    ordenados = [n for n in ORDEN_ESCENARIOS if n in nombres]
    return ordenados + [n for n in nombres if n not in ordenados]


def cargar_escenario(nombre: str) -> Dict[str, Any]:
    ruta = DIR_ESCENARIOS / f"{nombre}.json"
    if not ruta.exists():
        raise ValueError(f"escenario desconocido: {nombre!r} (disponibles: {listar_escenarios()})")
    doc = json.loads(ruta.read_text(encoding="utf-8"))
    doc.setdefault("nombre", nombre)
    return doc


def datos_cache(data_dir: Optional[str] = None, *, recargar: bool = False):
    clave = str(data_dir or "")
    if recargar or clave not in _DATOS:
        _DATOS[clave] = cargar_datos(data_dir)
    return _DATOS[clave]


def predictor_para(datos) -> TablaMedianasPredictor:
    clave = id(datos)
    if clave not in _PRED:
        _PRED[clave] = TablaMedianasPredictor(datos)
    return _PRED[clave]


def spec_politica(nombre: str) -> str:
    clave = str(nombre).strip().lower()
    if clave not in POLITICAS:
        raise ValueError(f"politica desconocida: {nombre!r} (use {' | '.join(POLITICAS)})")
    return POLITICAS[clave]


def _activar_bitacora(policy):
    """El registro es opt-in del Modo Dios y no interviene en la accion de la politica."""
    if hasattr(policy, "bitacora") and hasattr(policy, "registrar"):
        policy.registrar = True
    return policy


def crear_politica_dios(nombre: str, mundo) -> Any:
    """Carga la politica por spec. Si el import falla por un archivo a medio escribir,
    reintenta UNA vez a los 60 s (politica de convivencia con los otros frentes)."""
    spec = spec_politica(nombre)
    try:
        return _activar_bitacora(crear_politica(spec, mundo))
    except (ImportError, SyntaxError):
        time.sleep(60)
        return _activar_bitacora(crear_politica(spec, mundo))


def eventos_norm(esc: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Normaliza el guion del escenario a eventos con `t_min` numerico, ordenados."""
    out: List[Dict[str, Any]] = []
    for ev in esc.get("eventos") or []:
        e = dict(ev)
        e["t_min"] = parse_hora(e.get("hora", e.get("t", 0)))
        out.append(e)
    out.sort(key=lambda e: e["t_min"])
    return out


def preparar_motor(esc: Dict[str, Any], politica: str = "greedy", *, datos=None,
                   coords=None) -> EngineDios:
    cfg = SimConfig(**(esc.get("cfg") or {}))
    d = datos if datos is not None else datos_cache()
    mundo = renombrar_camiones(
        generar_mundo(d, int(esc["seed"]), str(esc.get("estrato", "normal")), cfg)
    )
    policy = crear_politica_dios(politica, mundo)
    pred = predictor_para(d)
    return EngineDios(mundo, policy, pred, cfg=cfg, coords=coords)


def aplicar_evento_con_formato(eng: EngineDios, ev: Dict[str, Any]) -> Dict[str, Any]:
    """Acepta eventos con t_min/hora y los aplica en el minuto actual del motor."""
    return eng.aplicar_evento(ev)


def hasta_de(esc: Dict[str, Any], hasta: Any = None, cfg: Optional[SimConfig] = None) -> float:
    if hasta is not None:
        return parse_hora(hasta)
    t = parse_hora(esc.get("hasta", 1440))
    if cfg is not None:
        t = min(t, cfg.t_max)
    return t


def ejecutar(esc: Dict[str, Any], politica: str = "greedy", *, hasta: Any = None,
             snapshots: bool = False, paso: float = 5.0, datos=None, coords=None,
             eventos_extra: Optional[List[Dict[str, Any]]] = None,
             al_snapshot: Optional[Callable[[EngineDios, Dict[str, Any]], None]] = None) -> Dict[str, Any]:
    """Corre un escenario; `al_snapshot` observa cada marca sin intervenir en el motor."""
    eng = preparar_motor(esc, politica, datos=datos, coords=coords)
    t_fin = min(hasta_de(esc, hasta, eng.cfg), eng.cfg.t_max)
    eventos = eventos_norm(esc)
    for extra in eventos_extra or []:
        e = dict(extra)
        e["t_min"] = parse_hora(e.get("t_min", e.get("hora", 0)))
        eventos.append(e)
    eventos.sort(key=lambda e: e["t_min"])
    eventos = [e for e in eventos if e["t_min"] <= t_fin + 1e-9]

    snaps: List[Dict[str, Any]] = []
    snaps_visor: List[Dict[str, Any]] = []
    if not snapshots:
        for ev in eventos:
            eng.run_until(max(ev["t_min"], eng.t))
            eng.aplicar_evento(ev)
            eng._procesar_hasta(eng.t)  # drena asignaciones del mismo instante
        eng.run_until(t_fin)
        return {"motor": eng, "snapshots": snaps, "snapshots_visor": snaps_visor,
                "escenario": esc, "politica": politica, "hasta": t_fin}

    paso = max(1.0, float(paso))
    pasos: List[float] = []
    t = float(eng.cfg.t_inicio)
    while t <= t_fin + 1e-9:
        pasos.append(round(t, 6))
        t += paso
    if not pasos or pasos[-1] < t_fin - 1e-9:
        pasos.append(float(t_fin))
    marcas = sorted(set(pasos) | {float(e["t_min"]) for e in eventos if eng.t <= e["t_min"] <= t_fin})
    por_t: Dict[float, List[Dict[str, Any]]] = {}
    for ev in eventos:
        por_t.setdefault(float(ev["t_min"]), []).append(ev)
    for marca in marcas:
        eng.run_until(marca)
        for ev in por_t.get(marca, []):
            eng.aplicar_evento(ev)
        if por_t.get(marca):
            eng._procesar_hasta(eng.t)
        snaps.append(eng.snapshot())
        snaps_visor.append(eng.snapshot_visor())
        if al_snapshot is not None:
            al_snapshot(eng, snaps[-1])
    return {"motor": eng, "snapshots": snaps, "snapshots_visor": snaps_visor,
            "escenario": esc, "politica": politica, "hasta": t_fin}
