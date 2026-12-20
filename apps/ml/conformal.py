"""Corrección conformal P90 sensible a recencia, sin mirar el holdout final."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Sequence

import numpy as np


@dataclass(frozen=True)
class RecencyOptions:
    half_life_days: float | None = 3.0
    window_days: float | None = 5.0
    min_samples: int = 30

    def __post_init__(self) -> None:
        for name in ("half_life_days", "window_days"):
            value = getattr(self, name)
            if value is not None and value <= 0:
                raise ValueError(f"{name} debe ser positivo o None")
        if self.min_samples < 2:
            raise ValueError("min_samples debe ser >= 2")


def _subset_window(
    residuals: np.ndarray, ages_days: np.ndarray, options: RecencyOptions
) -> tuple[np.ndarray, np.ndarray]:
    if options.window_days is None:
        return residuals, ages_days
    mask = ages_days <= options.window_days
    return residuals[mask], ages_days[mask]


def weighted_conformal_offset(
    actual: Sequence[float],
    predicted_p90: Sequence[float],
    timestamps: Sequence[datetime],
    options: RecencyOptions | None = None,
) -> tuple[float, dict[str, float | int | None]]:
    """Cuantil de residuos con pesos exponenciales según edad relativa.

    El nivel finito usa el tamaño efectivo de Kish. El último timestamp es la
    referencia de recencia; no se usa ninguna observación posterior.
    """
    options = options or RecencyOptions()
    y = np.asarray(actual, dtype=np.float64)
    high = np.asarray(predicted_p90, dtype=np.float64)
    if y.ndim != 1 or y.shape != high.shape or not y.size or len(timestamps) != y.size:
        raise ValueError("actual/p90/timestamps deben tener igual largo no vacío")
    ordered = sorted(zip(timestamps, y - high), key=lambda item: item[0])
    times = [item[0] for item in ordered]
    residuals = np.asarray([item[1] for item in ordered], dtype=np.float64)
    latest = times[-1]
    try:
        ages = np.asarray([(latest - value).total_seconds() / 86400.0 for value in times])
    except TypeError as exc:
        raise ValueError("timestamps deben compartir zona horaria") from exc
    if np.any(ages < -1e-9):
        raise ValueError("edades de calibración negativas")
    residuals, ages = _subset_window(residuals, ages, options)
    if residuals.size < options.min_samples:
        # Ventana reciente insuficiente: fallback explícito a toda la historia
        # de validación, manteniendo los pesos de recencia seleccionados.
        ordered = sorted(zip(timestamps, y - high), key=lambda item: item[0])
        residuals = np.asarray([item[1] for item in ordered], dtype=np.float64)
        ages = np.asarray([(latest - item[0]).total_seconds() / 86400.0 for item in ordered])
    if options.half_life_days is None:
        weights = np.ones(residuals.size, dtype=np.float64)
    else:
        weights = np.power(0.5, ages / options.half_life_days)
    order = np.argsort(residuals)
    sorted_residuals = residuals[order]
    sorted_weights = weights[order]
    total = float(sorted_weights.sum())
    effective_n = total * total / max(float(np.square(sorted_weights).sum()), 1e-15)
    level = min(1.0, math.ceil((effective_n + 1.0) * 0.9) / effective_n)
    cumulative = np.cumsum(sorted_weights)
    position = int(np.searchsorted(cumulative, level * total, side="left"))
    position = min(position, residuals.size - 1)
    offset = float(sorted_residuals[position])
    return offset, {
        "n_input": int(y.size),
        "n_used": int(residuals.size),
        "effective_n": round(effective_n, 3),
        "level": round(level, 6),
        "window_days": options.window_days,
        "half_life_days": options.half_life_days,
    }


def select_recency_options(
    actual: Sequence[float],
    predicted_p90: Sequence[float],
    timestamps: Sequence[datetime],
) -> tuple[RecencyOptions, dict[str, object]]:
    """Selecciona recencia con backtests expansivos DENTRO de validación.

    Hay tres bloques de evaluación sucesivos (40-60, 60-80 y 80-100 %). Para
    cada uno, el offset se calcula solo con residuos anteriores al bloque.
    """
    y = np.asarray(actual, dtype=np.float64)
    high = np.asarray(predicted_p90, dtype=np.float64)
    if y.ndim != 1 or y.shape != high.shape or not y.size or len(timestamps) != y.size:
        raise ValueError("actual/p90/timestamps deben tener igual largo no vacío")
    order = np.argsort(np.asarray(timestamps, dtype=object))
    y, high = y[order], high[order]
    times = [timestamps[int(idx)] for idx in order]
    candidates = [
        RecencyOptions(half_life_days=half, window_days=window)
        for window in (2.0, 5.0, None)
        for half in (1.0, 3.0, None)
    ]
    diagnostics = []
    for candidate in candidates:
        coverages = []
        offsets = []
        folds = 0
        for start_fraction, end_fraction in ((0.4, 0.6), (0.6, 0.8), (0.8, 1.0)):
            start = int(len(y) * start_fraction)
            end = int(len(y) * end_fraction)
            if start < 30 or end - start < 10:
                continue
            try:
                offset, info = weighted_conformal_offset(
                    y[:start], high[:start], times[:start], candidate
                )
            except ValueError:
                continue
            if int(info["n_used"]) < candidate.min_samples:
                continue
            coverage = float(np.mean(y[start:end] <= high[start:end] + offset))
            coverages.append(coverage)
            offsets.append(offset)
            folds += 1
        if folds:
            loss = float(np.mean(np.abs(np.asarray(coverages) - 0.90)))
            diagnostics.append({
                "options": asdict(candidate), "folds": folds,
                "coverage_error": loss,
                "coverage_mean": float(np.mean(coverages)),
                "mean_abs_offset": float(np.mean(np.abs(offsets))),
            })
    if not diagnostics:
        fallback = RecencyOptions()
        return fallback, {"selection": "fallback_small_validation", "candidates": []}
    diagnostics.sort(key=lambda item: (
        round(float(item["coverage_error"]), 12),
        round(float(item["mean_abs_offset"]), 12),
        item["options"]["window_days"] is None,
        item["options"]["half_life_days"] is None,
    ))
    best = diagnostics[0]
    selected = RecencyOptions(**best["options"])
    return selected, {
        "selection": "expanding_blocked_validation_only",
        "folds": best["folds"],
        "coverage_error": best["coverage_error"],
        "coverage_mean": best["coverage_mean"],
        "candidates": diagnostics,
    }
