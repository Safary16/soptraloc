"""Calibración isotónica de P(duración observada <= ventana).

La variable explicativa es el margen del P50: ``ventana - P50`` (el negativo
del error del P50 respecto del límite). La isotónica es creciente: cuanto más
holgura deja el P50, mayor debe ser la probabilidad de cumplir.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

import numpy as np
from sklearn.isotonic import IsotonicRegression


@dataclass
class WindowCalibrator:
    calibration_p50: list[float]
    calibration_actual: list[float]
    default_window_min: float = 30.0
    _models: dict[float, IsotonicRegression] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        if len(self.calibration_p50) != len(self.calibration_actual):
            raise ValueError("calibration_p50 y calibration_actual deben tener igual largo")
        if not self.calibration_p50:
            raise ValueError("se requieren muestras de calibración")

    @classmethod
    def fit(
        cls, actual: Sequence[float], p50: Sequence[float], default_window_min: float = 30.0
    ) -> "WindowCalibrator":
        return cls(list(map(float, p50)), list(map(float, actual)), float(default_window_min))

    def _model(self, window_min: float) -> IsotonicRegression:
        window = round(float(window_min), 6)
        if window < 0:
            raise ValueError("window_min debe ser >= 0")
        if window not in self._models:
            p50 = np.asarray(self.calibration_p50, dtype=np.float64)
            actual = np.asarray(self.calibration_actual, dtype=np.float64)
            margin = window - p50
            within = (actual <= window).astype(np.float64)
            model = IsotonicRegression(
                increasing=True, out_of_bounds="clip", y_min=0.0, y_max=1.0
            )
            model.fit(margin, within)
            self._models[window] = model
        return self._models[window]

    def predict(self, p50: float | Sequence[float], window_min: float | None = None) -> Any:
        window = self.default_window_min if window_min is None else float(window_min)
        scalar = np.isscalar(p50)
        values = np.atleast_1d(np.asarray(p50, dtype=np.float64))
        margin = window - values
        probabilities = self._model(window).predict(margin)
        if scalar:
            return float(probabilities[0])
        return probabilities

    def reliability_table(
        self,
        actual: Sequence[float],
        p50: Sequence[float],
        *,
        window_min: float | None = None,
        bins: int = 10,
    ) -> dict[str, Any]:
        window = self.default_window_min if window_min is None else float(window_min)
        y = np.asarray(actual, dtype=np.float64)
        med = np.asarray(p50, dtype=np.float64)
        if y.shape != med.shape or y.ndim != 1 or y.size == 0:
            raise ValueError("actual y p50 deben ser vectores no vacíos de igual largo")
        probability = np.asarray(self.predict(med, window), dtype=np.float64)
        observed = (y <= window).astype(np.float64)
        table = []
        edges = np.linspace(0.0, 1.0, bins + 1)
        for idx in range(bins):
            upper = edges[idx + 1]
            mask = (probability >= edges[idx]) & (
                probability <= upper if idx == bins - 1 else probability < upper
            )
            count = int(mask.sum())
            table.append({
                "bin": f"{edges[idx]:.1f}-{upper:.1f}",
                "n": count,
                "predicted_mean": round(float(probability[mask].mean()), 4) if count else None,
                "observed_rate": round(float(observed[mask].mean()), 4) if count else None,
            })
        return {
            "window_min": float(window),
            "n": int(y.size),
            "base_rate": round(float(observed.mean()), 4),
            "brier": round(float(np.mean((probability - observed) ** 2)), 4),
            "ece": round(float(sum(
                row["n"] * abs(row["predicted_mean"] - row["observed_rate"])
                for row in table if row["n"]
            ) / y.size), 4),
            "bins": table,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": "isotonic_on_window_minus_p50",
            "calibration_p50": self.calibration_p50,
            "calibration_actual": self.calibration_actual,
            "default_window_min": self.default_window_min,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WindowCalibrator":
        if data.get("method") != "isotonic_on_window_minus_p50":
            raise ValueError("método de calibración no soportado")
        return cls(
            list(map(float, data["calibration_p50"])),
            list(map(float, data["calibration_actual"])),
            float(data.get("default_window_min", 30.0)),
        )
