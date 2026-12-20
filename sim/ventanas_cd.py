"""Ventanas operativas y mezcla de pernocta para la permanencia en un CD.

Se activa solo con ``SOPTRALOC_SIM_VENTANAS_CD``. El JSON se indexa por el
seudonimo ``CD-...`` y usa minutos desde medianoche. Fuera de la ventana se
extrae primero el Bernoulli ``tasa_pernocta``: si ocurre, la permanencia es la
espera hasta la siguiente apertura mas un residuo por cuantiles; si no, queda la
permanencia base. Con ``tasa_pernocta=1`` todo arribo fuera de horario espera.
Sin la variable de entorno no se lee ningun archivo ni cambia la verdad actual.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Mapping, Optional, Tuple

from . import anon_bridge
from .rng import KeyedRNG

ENV_VENTANAS_CD = "SOPTRALOC_SIM_VENTANAS_CD"


@dataclass(frozen=True)
class VentanaCD:
    apertura_min: int
    cierre_min: int
    residuo_q: Tuple[Tuple[float, float], ...]
    tasa_pernocta: float

    @classmethod
    def desde_dict(cls, raw: Mapping) -> "VentanaCD":
        apertura, cierre = int(raw["apertura_min"]), int(raw["cierre_min"])
        if not (0 <= apertura < 1440 and 0 <= cierre < 1440) or apertura == cierre:
            raise ValueError("ventana CD invalida: apertura/cierre deben distinguirse en [0, 1440)")
        tasa = float(raw["tasa_pernocta"])
        if not 0.0 <= tasa <= 1.0:
            raise ValueError("tasa_pernocta debe estar en [0, 1]")
        residuo = sorted((float(q), float(v)) for q, v in dict(raw["residuo_q"]).items())
        if not residuo or any(not 0.0 <= q <= 1.0 for q, _ in residuo):
            raise ValueError("residuo_q requiere cuantiles en [0, 1]")
        if any(v < 0.0 or not math.isfinite(v) for _, v in residuo):
            raise ValueError("los residuos deben ser minutos finitos no negativos")
        return cls(apertura, cierre, tuple(residuo), tasa)

    def dentro(self, t_inicio: float) -> bool:
        minute = float(t_inicio) % 1440.0
        if self.apertura_min < self.cierre_min:
            return self.apertura_min <= minute < self.cierre_min
        return minute >= self.apertura_min or minute < self.cierre_min

    def espera_min(self, t_inicio: float) -> float:
        minute = float(t_inicio) % 1440.0
        return (float(self.apertura_min) - minute) % 1440.0

    def residuo(self, u: float) -> float:
        u = min(1.0, max(0.0, float(u)))
        if u <= self.residuo_q[0][0]:
            return self.residuo_q[0][1]
        for (q0, v0), (q1, v1) in zip(self.residuo_q, self.residuo_q[1:]):
            if u <= q1:
                if q1 == q0:
                    return v1
                w = (u - q0) / (q1 - q0)
                return v0 + w * (v1 - v0)
        return self.residuo_q[-1][1]


class VentanasCD:
    def __init__(self, raw: Mapping[str, Mapping]):
        self.items: Dict[str, VentanaCD] = {
            str(pseudo): VentanaCD.desde_dict(value) for pseudo, value in raw.items()
        }

    @classmethod
    def desde_entorno(cls) -> Optional["VentanasCD"]:
        raw_path = os.environ.get(ENV_VENTANAS_CD, "").strip()
        if not raw_path:
            return None
        path = Path(raw_path).expanduser().resolve()
        if anon_bridge.dentro_del_repo(path):
            raise RuntimeError("SOPTRALOC_SIM_VENTANAS_CD no puede apuntar dentro del repo publico")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("el JSON de ventanas CD debe ser un objeto por seudonimo")
        return cls(raw)

    def aplicar(
        self,
        pseudo: str,
        t_inicio: float,
        base_min: float,
        key: Tuple,
        rng: KeyedRNG,
        *,
        deterministic: bool = False,
    ) -> float:
        ventana = self.items.get(str(pseudo))
        if ventana is None or ventana.dentro(t_inicio):
            return base_min
        pernocta = (
            ventana.tasa_pernocta >= 0.5 if deterministic
            else rng.u("ventana_pernocta_v1", pseudo, *key) < ventana.tasa_pernocta
        )
        if not pernocta:
            return base_min
        u_residuo = 0.5 if deterministic else rng.u("ventana_residuo_v1", pseudo, *key)
        return ventana.espera_min(t_inicio) + ventana.residuo(u_residuo)
