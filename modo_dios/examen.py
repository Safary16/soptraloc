"""Examen: corre cada escenario con greedy y con RolloutPolicy, mismas seeds, y entrega
una tarjeta de notas comparable.

Por escenario y politica:
  * % en ventana (sobre servicios principales, incluye urgentes inyectados)
  * atraso medio (min, solo sobre llegadas)
  * criticos = servicios "incendiados" (atraso > 30 min)
  * pivotes y re-pivotes
  * reaccion por evento inyectado: minuto absoluto y delta respecto de la hora del evento.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from .escenarios import (
    ORDEN_ESCENARIOS,
    cargar_escenario,
    ejecutar,
    listar_escenarios,
)
from .motor import fmt_hora

POLITICAS_EXAMEN = ("greedy", "rollout")


def _reacciones(motor) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for ev in motor.eventos_inyectados:
        t_reac = motor.reaccion_a_evento(ev)
        out.append({
            "t_min": ev["t_min"],
            "hora": fmt_hora(ev["t_min"]),
            "tipo": ev["tipo"],
            "objetivo": ev["objetivo"],
            "afectados": list(ev.get("afectados") or []),
            "reaccion_t_min": None if t_reac is None else round(t_reac, 1),
            "reaccion_delta_min": None if t_reac is None else round(t_reac - ev["t_min"], 1),
        })
    return out


def correr_escenario(esc: Dict[str, Any], politica: str, *, datos=None) -> Dict[str, Any]:
    res = ejecutar(esc, politica, datos=datos)
    motor = res["motor"]
    met = motor.metricas()
    return {
        "escenario": esc.get("nombre"),
        "politica": politica,
        "hasta": res["hasta"],
        "metricas": met,
        "reacciones": _reacciones(motor),
    }


def correr_examen(nombres: Optional[Sequence[str]] = None, *,
                  politicas: Sequence[str] = POLITICAS_EXAMEN,
                  datos=None) -> Dict[str, Any]:
    """Corre el examen completo. Devuelve {"escenarios": [...], "tarjetas": {...}}."""
    if nombres is None:
        disponibles = listar_escenarios()
        nombres = [n for n in ORDEN_ESCENARIOS if n in disponibles]
        nombres += [n for n in disponibles if n not in nombres]
    salida: Dict[str, Any] = {"escenarios": list(nombres), "tarjetas": {}, "politicas": list(politicas)}
    for nombre in nombres:
        esc = cargar_escenario(nombre)
        tarjetas: Dict[str, Any] = {}
        for pol in politicas:
            tarjetas[pol] = correr_escenario(esc, pol, datos=datos)
        salida["tarjetas"][nombre] = tarjetas
    return salida


def _celda_reacciones(reacciones: List[Dict[str, Any]]) -> str:
    if not reacciones:
        return "—"
    partes = []
    for r in reacciones:
        if r["reaccion_delta_min"] is None:
            partes.append(f"{r['tipo']} {r['objetivo']}@{r['hora']}: sin reaccion")
        else:
            partes.append(f"{r['tipo']} {r['objetivo']}@{r['hora']}: +{r['reaccion_delta_min']:g} min")
    return "; ".join(partes)


def formatear_tarjeta(examen: Dict[str, Any]) -> str:
    """Tarjeta de notas en Markdown (tabla greedy vs rollout)."""
    politicas = examen.get("politicas") or list(POLITICAS_EXAMEN)
    lineas = [
        "| Escenario | Politica | % en ventana | Atraso medio (min) | Criticos (incendiados) | Pivotes | Re-pivotes | Reaccion a eventos |",
        "|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for nombre in examen["escenarios"]:
        for pol in politicas:
            c = examen["tarjetas"][nombre][pol]
            m = c["metricas"]
            pct = "—" if m["pct_en_ventana"] is None else f"{m['pct_en_ventana']:.1f}%"
            atr = "—" if m["atraso_medio_min"] is None else f"{m['atraso_medio_min']:.1f}"
            crit = f"{m['criticos']}"
            if m["incendiados"]:
                crit += " (" + ", ".join(m["incendiados"]) + ")"
            lineas.append(
                f"| {nombre} | {pol} | {pct} | {atr} | {crit} | {m['pivotes']} | {m['re_pivotes']} "
                f"| {_celda_reacciones(c['reacciones'])} |"
            )
    return "\n".join(lineas)
