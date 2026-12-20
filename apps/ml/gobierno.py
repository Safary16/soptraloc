"""Gobierno de modelos: gate de promoción pre-registrado y autorización.

Contrato (G0 de la deliberación V6, 20-12-2026):

1. Entrenar NUNCA promueve. ``train`` y ``train-multisource`` registran un
   challenger y persisten su gate en ``versions/<v>/gate.json``.
2. ``champion`` solo se mueve con ``ModelRegistry.promote_champion``. Exige un
   gate persistido de ESA versión que sea elegible, que se haya calculado
   contra el champion vigente (o contra la tabla jerárquica si aún no hay
   champion) y con features causales. Exige además la autorización explícita
   de un promotor configurado FUERA del repo en ``SOPTRALOC_ML_PROMOTORES``.
   Sin promotores configurados, la promoción queda CERRADA.
3. Regla del gate. Es fija: cambiarla exige subir ``GATE_VERSION``.
   Δ = challenger − referencia y menor es mejor.
   - Evaluable: cada target tiene >= 30 filas y >= 14 días distintos en el
     holdout; con menos, el veredicto es INCONCLUSO.
   - Comparación limpia: ninguno de los dos modelos entrenó con el holdout.
   - Calibración: cobertura P90 del challenger en [85, 95] % en AMBOS targets.
   - Sin regresión: en cada target, ΔMAE <= 0 y Δquantile_score <= 0.
   - Mejora con incertidumbre: en al menos un target, el IC95 del
     Δquantile_score queda completamente < 0. El IC sale de un bootstrap
     pareado por DÍA, porque las filas de un mismo día no son independientes.
   - Cola larga (duración real > 240 min, post hoc): si el estrato es
     evaluable, su Δquantile_score no puede empeorar con significancia
     (IC95 inferior > 0). Si no es evaluable, queda "inconclusa" y el
     veredicto lo dice. Esas filas cuentan SIEMPRE en el global.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

from .features import (
    FEATURE_SPEC_VERSION,
    TARGETS,
    TripRecord,
    decision_instant,
    parse_datetime,
)
from .models import (
    UMBRAL_COLA_LARGA_MIN,
    HierarchicalTableBaseline,
    ModelArtifact,
    quantile_score,
    regression_metrics,
)

GATE_VERSION = 1
GATE_FILENAME = "gate.json"
COBERTURA_P90_BANDA = (85.0, 95.0)
MIN_FILAS_TARGET = 30
MIN_DIAS_TARGET = 14  # dos semanas: cada día de la semana aparece al menos dos veces
MIN_FILAS_COLA_LARGA = 30
MIN_DIAS_COLA_LARGA = 5
BOOTSTRAP_REPS = 2000
BOOTSTRAP_SEED = 20261220
PROMOTORES_ENV = "SOPTRALOC_ML_PROMOTORES"

REGLA = (
    f"gate v{GATE_VERSION}: evaluable (>= {MIN_FILAS_TARGET} filas y >= {MIN_DIAS_TARGET} días "
    "por target) Y comparación limpia Y features causales Y cobertura P90 del challenger en "
    f"[{COBERTURA_P90_BANDA[0]:g}, {COBERTURA_P90_BANDA[1]:g}] % en ambos targets Y ΔMAE <= 0 y "
    "Δquantile_score <= 0 en ambos targets Y IC95 (bootstrap pareado por día) del "
    "Δquantile_score < 0 en al menos un target Y sin regresión significativa en la cola larga "
    f"(> {UMBRAL_COLA_LARGA_MIN:g} min) cuando es evaluable"
)


def day_block_bootstrap(
    delta: Sequence[float],
    days: Sequence[str],
    *,
    reps: int = BOOTSTRAP_REPS,
    seed: int = BOOTSTRAP_SEED,
) -> dict[str, Any]:
    """IC95 percentil de la media de ``delta`` remuestreando DÍAS completos."""
    values = np.asarray(delta, dtype=np.float64)
    labels = np.asarray([str(day) for day in days])
    if values.shape != labels.shape:
        raise ValueError("delta y days deben tener igual largo")
    if values.size == 0:
        return {"media": None, "ic95": None, "n": 0, "dias": 0}
    unique, inverse = np.unique(labels, return_inverse=True)
    sums = np.bincount(inverse, weights=values)
    counts = np.bincount(inverse).astype(np.float64)
    rng = np.random.default_rng(seed)
    draws = rng.integers(0, unique.size, size=(reps, unique.size))
    stats = sums[draws].sum(axis=1) / counts[draws].sum(axis=1)
    low, high = np.percentile(stats, [2.5, 97.5])
    return {
        "media": round(float(values.mean()), 4),
        "ic95": [round(float(low), 4), round(float(high), 4)],
        "n": int(values.size),
        "dias": int(unique.size),
    }


def compare_target(
    actual: Sequence[float],
    challenger: tuple[Sequence[float], Sequence[float]],
    reference: tuple[Sequence[float], Sequence[float]],
    days: Sequence[str],
    *,
    seed: int = BOOTSTRAP_SEED,
) -> dict[str, Any]:
    """Comparación pareada fila a fila de un target sobre el mismo holdout."""
    y = np.asarray(actual, dtype=np.float64)
    c50, c90 = (np.asarray(values, dtype=np.float64) for values in challenger)
    r50, r90 = (np.asarray(values, dtype=np.float64) for values in reference)
    labels = np.asarray([str(day) for day in days])
    if not (y.shape == c50.shape == c90.shape == r50.shape == r90.shape == labels.shape):
        raise ValueError("actual, predicciones y días deben tener igual largo")
    if y.size == 0:
        raise ValueError("holdout vacío para el target")
    n_days = int(np.unique(labels).size)
    loss_mae = np.abs(y - c50) - np.abs(y - r50)
    loss_qs = quantile_score(y, c50, c90) - quantile_score(y, r50, r90)
    delta_mae = day_block_bootstrap(loss_mae, labels, seed=seed)
    delta_qs = day_block_bootstrap(loss_qs, labels, seed=seed + 1)
    coverage = float(np.mean(y <= c90) * 100.0)
    low, high = COBERTURA_P90_BANDA
    tail = y > UMBRAL_COLA_LARGA_MIN
    n_tail = int(tail.sum())
    days_tail = int(np.unique(labels[tail]).size) if n_tail else 0
    tail_evaluable = n_tail >= MIN_FILAS_COLA_LARGA and days_tail >= MIN_DIAS_COLA_LARGA
    delta_tail = day_block_bootstrap(loss_qs[tail], labels[tail], seed=seed + 2) if n_tail else None
    tail_ok = bool(delta_tail["ic95"][0] <= 0.0) if (tail_evaluable and delta_tail) else None
    return {
        "n": int(y.size),
        "dias": n_days,
        "evaluable": bool(y.size >= MIN_FILAS_TARGET and n_days >= MIN_DIAS_TARGET),
        "challenger": regression_metrics(y, c50, c90),
        "referencia": regression_metrics(y, r50, r90),
        "delta_mae": delta_mae,
        "delta_quantile_score": delta_qs,
        "cobertura_p90_challenger_pct": round(coverage, 2),
        "cobertura_en_banda": bool(low <= coverage <= high),
        "sin_regresion": bool(float(loss_mae.mean()) <= 0.0 and float(loss_qs.mean()) <= 0.0),
        "mejora_significativa": bool(delta_qs["ic95"][1] < 0.0),
        "cola_larga": {
            "umbral_min": UMBRAL_COLA_LARGA_MIN,
            "definicion": "post hoc por duración real; sus filas también cuentan en el global",
            "n": n_tail,
            "dias": days_tail,
            "evaluable": bool(tail_evaluable),
            "delta_quantile_score": delta_tail,
            "sin_regresion_significativa": tail_ok,
        },
    }


def decide(
    per_target: Mapping[str, Mapping[str, Any]],
    *,
    clean_comparison: bool,
    causal_features: bool,
) -> dict[str, Any]:
    """Aplica la regla pre-registrada. Devuelve criterios, elegibilidad y veredicto."""
    present = [target for target in TARGETS if target in per_target]
    missing = [target for target in TARGETS if target not in per_target]
    rows = [per_target[target] for target in present]
    criteria = {
        "evaluable": bool(not missing and all(row["evaluable"] for row in rows)),
        "comparacion_limpia": bool(clean_comparison),
        "features_causales": bool(causal_features),
        "cobertura_en_banda": bool(rows and all(row["cobertura_en_banda"] for row in rows)),
        "sin_regresion": bool(rows and all(row["sin_regresion"] for row in rows)),
        "mejora_significativa": bool(any(row["mejora_significativa"] for row in rows)),
        "cola_larga_sin_regresion_significativa": bool(
            all(row["cola_larga"]["sin_regresion_significativa"] is not False for row in rows)
        ),
    }
    eligible = all(criteria.values())
    failed = [name for name, ok in criteria.items() if not ok]
    if eligible:
        verdict = "ELEGIBLE"
    elif not criteria["evaluable"] or not criteria["comparacion_limpia"]:
        verdict = "INCONCLUSO: " + ", ".join(failed)
    else:
        verdict = "NO_ELEGIBLE: " + ", ".join(failed)
    if missing:
        verdict += f" | sin holdout para {', '.join(missing)}"
    tail_open = [target for target in present if not per_target[target]["cola_larga"]["evaluable"]]
    if tail_open:
        verdict += f" | cola larga inconclusa en {', '.join(tail_open)}"
    return {"criterios": criteria, "eligible": bool(eligible), "veredicto": verdict}


def _predict(artifact: ModelArtifact, rows: Sequence[TripRecord], target: str) -> tuple[np.ndarray, np.ndarray]:
    p50, p90 = artifact.predict_records(rows, target)
    p50 = np.maximum(0.0, p50)
    return p50, np.maximum(p50, p90)


def _ordered(records: Iterable[TripRecord]) -> list[TripRecord]:
    # Mismo orden que train_models/evaluate_artifact: los índices de split calzan.
    return sorted(records, key=lambda rec: (rec.salida_origen, rec.llegada_destino, rec.grupo_id))


def evaluate_gate(
    challenger: ModelArtifact,
    records: Sequence[TripRecord],
    *,
    start_index: int,
    reference: ModelArtifact | None = None,
    reference_alias: str | None = None,
    seed: int = BOOTSTRAP_SEED,
) -> dict[str, Any]:
    """Calcula el gate del challenger contra la referencia sobre el holdout común.

    ``reference=None`` compara contra la tabla jerárquica ajustada SOLO con las
    filas previas al holdout. Una referencia modelo se evalúa con las features
    causales actuales: es su desempeño honesto en servicio.
    """
    ordered = _ordered(records)
    start = int(start_index)
    if not 0 < start < len(ordered):
        raise ValueError("start_index deja train u holdout vacío")
    train_rows, test_rows = ordered[:start], ordered[start:]
    holdout_first = test_rows[0].salida_origen
    reasons: list[str] = []
    split = challenger.metadata.get("split", {})
    if int(split.get("test_start_index", -1)) != start or int(challenger.metadata.get("n_rows", -1)) != len(ordered):
        reasons.append("el holdout no es el del entrenamiento del challenger (otro split u otros datos)")
    if reference is None:
        reference_info: dict[str, Any] = {
            "tipo": "tabla_jerarquica",
            "alias": None,
            "version": None,
            "ajuste": "solo filas previas al holdout",
        }
    else:
        reference_info = {
            "tipo": "modelo",
            "alias": reference_alias,
            "version": reference.metadata.get("version"),
            "features_evaluacion": f"causales v{FEATURE_SPEC_VERSION} (desempeño honesto en servicio)",
        }
        last = reference.metadata.get("split", {}).get("train_last_departure")
        try:
            seen = last is None or not parse_datetime(last) < holdout_first
        except TypeError:
            seen = True
            reasons.append("referencia y holdout con zonas horarias no comparables")
        if seen:
            reasons.append("la referencia pudo entrenar con filas del holdout")
    per_target: dict[str, Any] = {}
    for offset, target in enumerate(TARGETS):
        selected = [rec for rec in test_rows if getattr(rec, target) is not None]
        if not selected:
            continue
        actual = [float(getattr(rec, target)) for rec in selected]
        if reference is None:
            b50, b90, _ = HierarchicalTableBaseline().fit(train_rows, target).predict(selected)
            reference_pred = (b50, np.maximum(b50, b90))
        else:
            reference_pred = _predict(reference, selected, target)
        days = [decision_instant(rec, target).date().isoformat() for rec in selected]
        per_target[target] = compare_target(
            actual, _predict(challenger, selected, target), reference_pred, days, seed=seed + 10 * offset
        )
    causal = challenger.metadata.get("feature_spec", {}).get("version") == FEATURE_SPEC_VERSION
    decision = decide(per_target, clean_comparison=not reasons, causal_features=causal)
    return {
        "gate_version": GATE_VERSION,
        "regla": REGLA,
        "calculado_utc": datetime.now(timezone.utc).isoformat(),
        "challenger_version": challenger.metadata.get("version"),
        "referencia": reference_info,
        "holdout": {
            "start_index": start,
            "filas": len(test_rows),
            "primera_salida": holdout_first.isoformat(),
            "ultima_salida": test_rows[-1].salida_origen.isoformat(),
        },
        "bootstrap": {"unidad": "día del instante de decisión", "reps": BOOTSTRAP_REPS, "semilla": seed},
        "motivos_comparacion_no_limpia": reasons,
        "por_target": per_target,
        **decision,
    }


def gate_summary(gate: Mapping[str, Any]) -> dict[str, Any]:
    """Vista compacta para logs/CLI (sin filas ni identificadores)."""
    return {
        "veredicto": gate.get("veredicto"),
        "eligible": gate.get("eligible"),
        "criterios": gate.get("criterios"),
        "referencia": gate.get("referencia"),
        "por_target": {
            target: {
                "n": row.get("n"),
                "dias": row.get("dias"),
                "cobertura_p90_challenger_pct": row.get("cobertura_p90_challenger_pct"),
                "delta_mae": row.get("delta_mae"),
                "delta_quantile_score": row.get("delta_quantile_score"),
                "cola_larga": {
                    key: row.get("cola_larga", {}).get(key)
                    for key in ("n", "dias", "evaluable", "sin_regresion_significativa")
                },
            }
            for target, row in (gate.get("por_target") or {}).items()
        },
    }


def authorized_promoters(environ: Mapping[str, str] | None = None) -> set[str]:
    raw = (os.environ if environ is None else environ).get(PROMOTORES_ENV, "")
    return {item.strip().casefold() for item in raw.split(",") if item.strip()}


def check_authorization(
    autorizado_por: str | None,
    motivo: str | None,
    promoters: Iterable[str] | None = None,
) -> str:
    """Autorización definida: el promotor debe estar en la lista configurada."""
    allowed = (
        authorized_promoters()
        if promoters is None
        else {str(item).strip().casefold() for item in promoters if str(item).strip()}
    )
    if not allowed:
        raise PermissionError(
            f"promoción CERRADA: no hay promotores configurados en {PROMOTORES_ENV}"
        )
    who = str(autorizado_por or "").strip()
    if not who or who.casefold() not in allowed:
        raise PermissionError("autorizado_por no está entre los promotores configurados")
    if not str(motivo or "").strip():
        raise PermissionError("la promoción exige un motivo explícito")
    return who


def check_gate_for_promotion(
    gate: Mapping[str, Any],
    *,
    version: str,
    current_champion: str | None,
    metadata: Mapping[str, Any],
) -> None:
    """Rechaza (PermissionError) todo gate que no habilite promover ``version``."""
    if gate.get("gate_version") != GATE_VERSION:
        raise PermissionError("el gate usa otra versión de la regla: hay que recalcularlo")
    if gate.get("challenger_version") != version:
        raise PermissionError("el gate persistido no corresponde a esta versión")
    criteria = gate.get("criterios") or {}
    if gate.get("eligible") is not True or not criteria or not all(criteria.values()):
        raise PermissionError(f"gate no elegible: {gate.get('veredicto')}")
    gate_reference = (gate.get("referencia") or {}).get("version")
    if gate_reference != current_champion:
        raise PermissionError(
            "gate obsoleto: se calculó contra otra referencia; el champion vigente cambió o "
            "el gate no se midió contra él"
        )
    if (metadata.get("feature_spec") or {}).get("version") != FEATURE_SPEC_VERSION:
        raise PermissionError("la versión no declara features causales vigentes")
