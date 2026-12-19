"""Domain randomization complementaria, determinista e indexada por rollout.

La VERDAD del entorno ya se randomiza en `timemodel.TruthModel`. Este modulo agrega una prueba de
robustez OPCIONAL: perturbar las predicciones para evaluar la politica bajo especificacion
incorrecta del modelo. No cambia la verdad ni se activa por defecto.

Cada factor es una funcion pura de (semilla, indice_global_de_rollout, servicio, fase). No hay un
contador implicito: repetir una prediccion no consume aleatoriedad y --workers no altera el
resultado. `planning.features` incluye el id local observable del servicio para esta clave.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Tuple

from .interfaces import TimePredictor
from .rng import KeyedRNG


@dataclass(frozen=True)
class DomainRandomizer:
    """Perturbaciones lognormales de tiempos y normales de bordes de ventana."""

    seed: int
    sigma_tiempo: float = 0.15
    sigma_tolerancia: float = 0.10

    def factor(self, servicio_id: str, fase: str, indice: int, sigma: float | None = None) -> float:
        """Factor multiplicativo de media 1, sin estado entre llamadas."""
        if indice < 0:
            raise ValueError("el indice de rollout debe ser >= 0")
        desv = self.sigma_tiempo if sigma is None else float(sigma)
        return KeyedRNG(self.seed).lognormal_factor(desv, "predictor", int(indice), servicio_id, fase)

    def perturbar_tiempo(
        self, servicio_id: str, fase: str, tiempo_base_min: float, indice: int = 0
    ) -> float:
        """Minutos perturbados; preserva el piso fisico del simulador."""
        return max(0.5, float(tiempo_base_min) * self.factor(servicio_id, fase, indice))

    def perturbar_ventana(
        self, servicio_id: str, ventana: Tuple[float, float], tipo_mov: str, indice: int = 0
    ) -> Tuple[float, float]:
        """Perturba ambos bordes; EXPO recibe la mitad del desplazamiento de IMP.

        Es una utilidad para escenarios sinteticos. Las restricciones duras de una ventana ya
        comprometida se imponen en `GuardRails`, no moviendola silenciosamente aqui.
        """
        w0, w1 = map(float, ventana)
        if not w1 > w0:
            raise ValueError("la ventana debe tener fin > inicio")
        escala = self.sigma_tolerancia * (w1 - w0) * (0.5 if tipo_mov == "expo" else 1.0)
        rng = KeyedRNG(self.seed)
        clave = ("ventana", int(indice), servicio_id)
        nuevo0 = max(0.0, w0 + escala * rng.normal(*clave, "inicio"))
        nuevo1 = max(nuevo0 + 10.0, w1 + escala * rng.normal(*clave, "fin"))
        return nuevo0, nuevo1


class RandomizedPredictor:
    """Decorador TimePredictor con ruido reproducible fijado antes de cada rollout."""

    def __init__(self, base: TimePredictor, randomizer: DomainRandomizer):
        self.base = base
        self.randomizer = randomizer
        self.nombre = f"{getattr(base, 'nombre', type(base).__name__)}+DR"
        self.cargado = getattr(base, "cargado", None)
        self.motivo_fallback = getattr(base, "motivo_fallback", None)
        self._indice_rollout = 0

    @property
    def indice_rollout(self) -> int:
        return self._indice_rollout

    def set_indice_rollout(self, indice: int) -> None:
        indice = int(indice)
        if indice < 0:
            raise ValueError("el indice de rollout debe ser >= 0")
        self._indice_rollout = indice

    def _servicio(self, features: Mapping[str, Any]) -> str:
        """ID estable; el fallback solo aplica a predictores usados fuera del motor."""
        explicito = features.get("servicio_id")
        if explicito:
            return str(explicito)
        partes = (features.get("origen"), features.get("destino"), features.get("nodo"), features.get("conductor"))
        return "|".join("-" if p is None else str(p) for p in partes)

    def predict(self, features: Mapping[str, Any]) -> float:
        return self.predict_dist(features)[0]

    def predict_dist(self, features: Mapping[str, Any]) -> Tuple[float, float]:
        base_dist = getattr(self.base, "predict_dist", None)
        if base_dist is not None:
            mu, sd = base_dist(features)
        else:
            mu = self.base.predict(features)
            sd = 0.20 * float(mu)
        servicio = self._servicio(features)
        fase = str(features.get("leg", "desconocida"))
        mu_dr = self.randomizer.perturbar_tiempo(servicio, fase, float(mu), self._indice_rollout)
        sd_dr = max(0.0, float(sd)) * self.randomizer.factor(servicio, fase + ":sd", self._indice_rollout, 0.10)
        return mu_dr, sd_dr

    def predict_std(self, features: Mapping[str, Any]) -> float:
        return self.predict_dist(features)[1]
