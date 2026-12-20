"""Adaptador del registry al Protocol ``sim.interfaces.TimePredictor``."""
from __future__ import annotations

import math
from typing import Any, Mapping

from .models import ModelArtifact
from .registry import DEFAULT_MODEL_DIR, ModelRegistry


class LightGBMPredictor:
    """Predictor duck-typed: ``predict`` entrega el P50 en minutos.

    ``leg`` decide el target: dwell_* usa estadia_min; los demás viaje_min.
    ``predict_dist`` devuelve (P50, sigma normal equivalente P50-P90), nunca un
    sigma negativo aun si los cuantiles originales se cruzaran.
    """

    def __init__(
        self,
        source: str | ModelArtifact = "champion",
        *,
        registry_dir: str = str(DEFAULT_MODEL_DIR),
        registry: ModelRegistry | None = None,
    ):
        if isinstance(source, ModelArtifact):
            self.artifact = source
            self.version = str(source.metadata.get("version", "in-memory"))
        else:
            registry = registry or ModelRegistry(registry_dir)
            self.artifact = registry.load(source)
            self.version = self.artifact.metadata["version"]

    @staticmethod
    def target_for(features: Mapping[str, Any]) -> str:
        return "estadia_min" if str(features.get("leg", "")).startswith("dwell_") else "viaje_min"

    def _values(self, features: Mapping[str, Any]) -> dict[str, Any]:
        target = self.target_for(features)
        destination = features.get("nodo") if target == "estadia_min" else features.get("destino")
        destination = destination or features.get("destino")
        queue = features.get("cola_cd_60", features.get("cola", 0.0))
        if isinstance(queue, (list, tuple, set, frozenset)):
            queue = len(queue)
        return {
            "origen": features.get("origen") or "",
            "destino": destination or "",
            "tipo_destino": features.get("tipo_destino") or features.get("tipo_nodo") or "",
            "origen_tipo": features.get("origen_tipo") or "",
            "camion": features.get("patente") or features.get("camion") or features.get("vehiculo") or "",
            "conductor": features.get("conductor") or "",
            "hora": features.get("hora", 0.0),
            "dia_semana": features.get("dia_semana", features.get("dow", 0)),
            "cola_cd_60": queue,
        }

    def predict_quantiles(self, features: Mapping[str, Any]) -> tuple[float, float]:
        target = self.target_for(features)
        p50, p90 = self.artifact.predict_mapping(self._values(features), target)
        p50 = max(0.0, float(p50))
        return p50, max(p50, float(p90))

    def predict(self, features: Mapping[str, Any]) -> float:
        return self.predict_quantiles(features)[0]

    def predict_dist(self, features: Mapping[str, Any]) -> tuple[float, float]:
        p50, p90 = self.predict_quantiles(features)
        sigma = max(0.0, (p90 - p50) / 1.2815515655446004)
        if not math.isfinite(p50) or not math.isfinite(sigma):
            raise ValueError("predicción no finita")
        return p50, sigma

    def probability_within_window(self, features: Mapping[str, Any], window_min: float = 30.0) -> float:
        target = self.target_for(features)
        p50, _ = self.predict_quantiles(features)
        return float(self.artifact.calibrators[target].predict(p50, window_min))
