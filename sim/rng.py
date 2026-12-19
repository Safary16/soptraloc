"""RNG sin estado, por claves (counter-based).

Cada variate aleatorio es una funcion PURA de (seed, *clave): no hay un flujo secuencial que
dependa del orden de las llamadas. Consecuencias utiles para un EVALUADOR:

* Determinismo: misma seed -> mismos numeros, sin importar PYTHONHASHSEED, el orden de
  iteracion ni el numero de workers (nunca se usa hash() ni random global).
* Numeros aleatorios comunes (CRN): la duracion base de un tramo esta ligada a
  (servicio, tramo) y NO al camion ni a la politica; dos politicas evaluadas con la misma seed
  enfrentan el mismo "clima" => comparacion pareada con mucha menos varianza.
"""

from __future__ import annotations

import hashlib
import math
from statistics import NormalDist
from typing import Any, Sequence

_ND = NormalDist()
_TWO64 = float(1 << 64)


class KeyedRNG:
    """u(seed, *clave) -> float en (0, 1) abierto, determinista."""

    __slots__ = ("seed",)

    def __init__(self, seed: int):
        self.seed = int(seed)

    # ------------------------------------------------------------------ base
    def u(self, *key: Any) -> float:
        raw = "|".join((str(self.seed),) + tuple(str(k) for k in key)).encode("utf-8")
        x = int.from_bytes(hashlib.blake2b(raw, digest_size=8).digest(), "big")
        return (x + 0.5) / _TWO64

    def child(self, *key: Any) -> "KeyedRNG":
        """Sub-generador independiente (seed derivada de la clave)."""
        raw = "|".join((str(self.seed), "child") + tuple(str(k) for k in key)).encode("utf-8")
        return KeyedRNG(int.from_bytes(hashlib.blake2b(raw, digest_size=8).digest(), "big"))

    # ------------------------------------------------------------ distribuciones
    def uniform(self, a: float, b: float, *key: Any) -> float:
        return a + (b - a) * self.u(*key)

    def normal(self, *key: Any) -> float:
        return _ND.inv_cdf(self.u(*key))

    def lognormal_mean_sd(self, mean: float, sd: float, *key: Any) -> float:
        """Lognormal con media y desviacion estandar dadas (matching de momentos)."""
        if mean <= 0.0:
            return 0.0
        if sd <= 0.0:
            return float(mean)
        s2 = math.log(1.0 + (sd / mean) ** 2)
        mu = math.log(mean) - 0.5 * s2
        return math.exp(mu + math.sqrt(s2) * self.normal(*key))

    def lognormal_factor(self, sigma: float, *key: Any) -> float:
        """Factor multiplicativo de media 1 (lognormal con sigma log dado)."""
        if sigma <= 0.0:
            return 1.0
        return math.exp(sigma * self.normal(*key) - 0.5 * sigma * sigma)

    def randint(self, a: int, b: int, *key: Any) -> int:
        """Entero uniforme en [a, b] (inclusive)."""
        return a + min(int(self.u(*key) * (b - a + 1)), b - a)

    def choice(self, seq: Sequence[Any], *key: Any) -> Any:
        return seq[min(int(self.u(*key) * len(seq)), len(seq) - 1)]

    def weighted_choice(self, items: Sequence[Any], weights: Sequence[float], *key: Any) -> Any:
        total = float(sum(weights))
        x = self.u(*key) * total
        acc = 0.0
        for item, w in zip(items, weights):
            acc += w
            if x < acc:
                return item
        return items[-1]

    def sample(self, seq: Sequence[Any], k: int, *key: Any) -> list:
        """k elementos distintos, en orden pseudoaleatorio determinista."""
        k = max(0, min(int(k), len(seq)))
        keyed = sorted(range(len(seq)), key=lambda i: (self.u(*key, "s", i), i))
        return [seq[i] for i in keyed[:k]]
