"""Explicacion de decisiones YA emitidas por la politica del Modo Dios.

Este modulo es un adaptador de salida: no puntua candidatos, no agrega guardas y no vuelve a
invocar a la politica. Lee su bitacora (`CerebroPolicy`, greedy o `PlannerPolicy`) y el estado
observable del motor para que el RADAR muestre la evidencia que ya produjo la decision.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from sim.detector import GuardRails


def _numero(valor: Any) -> Optional[float]:
    return float(valor) if isinstance(valor, (int, float)) else None


def _por_que_no(elegido: Dict[str, Any], alternativa: Dict[str, Any], accion: str) -> str:
    explicito = alternativa.get("por_que")
    if explicito:
        return str(explicito)
    camion = alternativa.get("camion", "alternativa")
    q0, q1 = _numero(elegido.get("puntaje")), _numero(alternativa.get("puntaje"))
    if q0 is not None and q1 is not None:
        if q1 < q0:
            return f"{camion}: puntaje {q1:.4f} < {q0:.4f} del elegido (delta {q0 - q1:.4f})"
        return f"{camion}: no supera al elegido; el puntaje redondeado es {q1:.4f} vs {q0:.4f}"
    eta0, eta1 = _numero(elegido.get("eta_min")), _numero(alternativa.get("eta_min"))
    p0, p1 = _numero(elegido.get("p_ok")), _numero(alternativa.get("p_ok"))
    if accion == "asignar" and eta0 is not None and eta1 is not None:
        if eta1 == eta0:
            return f"{camion}: misma ETA {eta1:.1f} min; greedy desempata por id de camion"
        return f"{camion}: ETA {eta1:.1f} min vs {eta0:.1f} min del elegido (+{eta1 - eta0:.1f} min)"
    if accion == "mover" and p0 is not None and p1 is not None:
        return f"{camion}: P(en ventana) {p1:.4f} vs {p0:.4f} del elegido"
    if eta0 is not None and eta1 is not None and p0 is not None and p1 is not None:
        return f"{camion}: ETA {eta1:.1f} vs {eta0:.1f} min; P(en ventana) {p1:.4f} vs {p0:.4f}"
    return f"{camion}: quedo por debajo del candidato elegido en la bitacora de la politica"


def _costo_cambio(crudo: Dict[str, Any], accion: str, es_cerebro: bool) -> Dict[str, Any]:
    declarado = "costo_cambio_min" in crudo
    if "costo_cambio_min" in crudo:
        minutos = crudo.get("costo_cambio_min")
    elif accion == "asignar":
        minutos = 0.0
    else:
        minutos = None
    motivo = crudo.get("costo_cambio_motivo")
    if not motivo:
        if not declarado and accion == "asignar":
            motivo = "asignacion inicial: no hay camion previo que reemplazar"
        elif es_cerebro and minutos is None:
            motivo = "sin costo temporal separado: la politica aprendida compara puntaje y ventaja"
        elif minutos is None:
            motivo = "la politica no declara un costo temporal fijo para esta decision"
        else:
            motivo = "costo de cambio declarado por la politica"
    return {
        "min": minutos,
        "unidades": crudo.get("costo_cambio_unidades"),
        "motivo": motivo,
    }


def restricciones_motor(motor: Any) -> Dict[str, Any]:
    """Valores de guardas ya existentes; no convierte una guarda inexistente en una nueva."""
    cfg = motor.cfg
    policy = motor.policy
    pv = getattr(policy, "_pv", None)
    congelado = getattr(pv, "freeze_horizon_min", None)
    costo = getattr(pv, "costo_cambio_min", getattr(policy, "costo_cambio_min", None))
    return {
        "politica": getattr(policy, "nombre", type(policy).__name__),
        "expo_inmutable": True,
        "congelado_45_min": {
            "min": congelado,
            "aplica_en_esta_politica": congelado is not None,
            "fuente": "autopivot" if congelado is not None else "no modelado como guarda separada en esta politica",
        },
        "cooldown_min": float(cfg.cooldown_min),
        "max_re_pivotes": int(cfg.max_re_pivotes),
        "conf_asignar": float(cfg.conf_asignar),
        "conf_pivot": float(cfg.conf_pivot),
        "costo_cambio_min": costo,
        "anti_loop_aba": True,
    }


def _estado_guardas(motor: Any, servicio_id: str) -> Dict[str, Any]:
    servicio = motor.svc_by_id.get(servicio_id)
    if servicio is None:
        return {}
    restante = None
    if servicio.ultimo_pivote_t is not None:
        restante = max(0.0, float(motor.cfg.cooldown_min) - float(motor.t - servicio.ultimo_pivote_t))
    return {
        "bloqueo_pivote_ahora": GuardRails(motor.cfg).bloqueo_pivote(servicio, motor.t),
        "re_pivotes_ahora": int(servicio.re_pivotes),
        "cooldown_restante_min_ahora": None if restante is None else round(restante, 3),
        "nota": "estado al publicar el snapshot; la entrada conserva las restricciones registradas al decidir",
    }


def decisiones_bitacora(motor: Any) -> List[Dict[str, Any]]:
    """Normaliza la bitacora existente, con elegido + hasta tres alternativas por decision."""
    bitacora = getattr(motor.policy, "bitacora", None)
    if not isinstance(bitacora, list):
        return []
    salida: List[Dict[str, Any]] = []
    for secuencia, crudo in enumerate(bitacora):
        if not isinstance(crudo, dict):
            continue
        servicio_id = str(crudo.get("servicio", ""))
        accion = str(crudo.get("accion", "decidir"))
        elegido = dict(crudo.get("elegido") or {})
        elegido["elegido"] = True
        candidatos = [elegido]
        descartes: List[str] = []
        for item in list(crudo.get("alternativas") or [])[:3]:
            if not isinstance(item, dict):
                continue
            alternativa = dict(item)
            motivo = _por_que_no(elegido, alternativa, accion)
            alternativa["elegido"] = False
            alternativa["por_que_no"] = motivo
            candidatos.append(alternativa)
            descartes.append(motivo)
        es_cerebro = bool(crudo.get("pesos"))
        fila = {
            "secuencia": secuencia,
            "t_min": crudo.get("t", crudo.get("t_min")),
            "accion": accion,
            "servicio": servicio_id,
            "fuente": "cerebro" if es_cerebro else getattr(motor.policy, "nombre", type(motor.policy).__name__),
            "elegido": elegido,
            "candidatos": candidatos,
            "por_que_no_otros": descartes,
            "motivo": crudo.get("motivo") or "candidato con mejor evidencia en la bitacora de la politica",
            "costo_cambio": _costo_cambio(crudo, accion, es_cerebro),
            "restricciones_aplicadas": list(crudo.get("restricciones") or []),
            "estado_guardas": _estado_guardas(motor, servicio_id),
            "ventaja": crudo.get("ventaja"),
            "pesos": crudo.get("pesos"),
            "mejora_unidades": crudo.get("mejora_unidades"),
            "umbral_unidades": crudo.get("umbral_unidades"),
        }
        salida.append(fila)
    return salida


def enriquecer_snapshot(snapshot: Dict[str, Any], motor: Any) -> Dict[str, Any]:
    """Devuelve una copia con explicaciones; el snapshot base conserva su esquema exacto."""
    doc = dict(snapshot)
    doc["decisiones"] = decisiones_bitacora(motor)
    doc["restricciones"] = restricciones_motor(motor)
    return doc
