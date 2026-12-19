"""Modelos de tiempo: NOMINAL (lo que sabe la tabla) y VERDAD (muestreo estocastico del entorno).

Geometria: hub-and-spoke. Los datos GPS son sobre todo viajes hub -> destino (4.384 de 6.347
observaciones). t(hub, x) viene de la ruta hub->x; entre dos nodos no-hub se aproxima
t(a, b) = detour * (t(hub, a) + t(hub, b)) (supuesto declarado; `SimConfig.detour`).

NOMINAL = medianas + desviaciones de la tabla (con factor de franja horaria). Lo usan el
`TablaMedianasPredictor` y el generador de mundos (para fabricar ventanas factibles).

VERDAD = lo que el entorno realmente "hace". NO es la tabla: se muestrea (media/desv de la tabla,
o el pool empirico del CSV real si hay >= n_min viajes de la ruta) y se perturba por rollout
(domain randomization, verdict V3.1): factor de trafico del dia, jitter por ruta, escala de
dispersion, jitter de franja. Asi el predictor tiene error REAL que medir (la permanencia en CD,
CV ~0,6, es la fuente de error grande; el tramo, CV ~0,2).
"""

from __future__ import annotations

from typing import Dict, Tuple

from .config import Escenario, SimConfig
from .data import HUB, RutaStats, Topologia, franja_de
from .rng import KeyedRNG

_MIN_TRAMO = 0.5  # minutos


class NominalModel:
    """Tiempos 'de tabla': mediana (o media) y desviacion por tramo/permanencia."""

    def __init__(self, topo: Topologia, detour: float = 0.75):
        self.topo = topo
        self.detour = detour
        self._cache: Dict[Tuple, Tuple[float, float]] = {}

    def _fr(self, r: RutaStats, franja: str) -> float:
        return r.franja_ratio.get(franja, self.topo.franja_global.get(franja, 1.0))

    def _hub_leg(self, nodo: str, franja: str, stat: str) -> Tuple[float, float]:
        r = self.topo.ruta(nodo)
        if r is None:
            return 0.0, 0.0
        f = self._fr(r, franja)
        mu = r.tramo_med if stat == "med" else r.tramo_mean
        return mu * f, r.tramo_sd * f

    def tramo(self, a: str, b: str, franja: str, stat: str = "med") -> Tuple[float, float]:
        """(mu, sd) en minutos del tramo a->b (conduciendo)."""
        if a == b:
            return 0.0, 0.0
        k = ("t", a, b, franja, stat)
        v = self._cache.get(k)
        if v is not None:
            return v
        if a == HUB:
            v = self._hub_leg(b, franja, stat)
        elif b == HUB:
            v = self._hub_leg(a, franja, stat)
        else:
            ma, sa = self._hub_leg(a, franja, stat)
            mb, sb = self._hub_leg(b, franja, stat)
            v = (self.detour * (ma + mb), self.detour * (sa * sa + sb * sb) ** 0.5)
        self._cache[k] = v
        return v

    def dwell(self, nodo: str, stat: str = "med") -> Tuple[float, float]:
        """(mu, sd) en minutos de la permanencia en el nodo (descarga / carga / gate)."""
        k = ("d", nodo, stat)
        v = self._cache.get(k)
        if v is not None:
            return v
        r = self.topo.ruta(nodo)
        v = (0.0, 0.0) if r is None else ((r.perm_med if stat == "med" else r.perm_mean), r.perm_sd)
        self._cache[k] = v
        return v


class TruthModel:
    """Muestreo estocastico de la verdad del entorno. Puro: cada variate = f(seed, clave)."""

    def __init__(
        self,
        topo: Topologia,
        cfg: SimConfig,
        rng: KeyedRNG,
        esc: Escenario,
        *,
        deterministic: bool = False,
    ):
        self.topo = topo
        self.cfg = cfg
        self.rng = rng
        self.esc = esc
        self.det = bool(deterministic)
        self.nominal = NominalModel(topo, cfg.detour)
        if self.det:
            self.f_dia = 1.0
            self.f_dwell = 1.0
            self.cv_scale = 1.0
        else:
            self.f_dia = rng.lognormal_factor(esc.sigma_dia, "f_dia")
            self.f_dwell = rng.lognormal_factor(esc.sigma_dia * 1.2, "f_dwell")
            self.cv_scale = rng.uniform(esc.cv_scale[0], esc.cv_scale[1], "cv_scale")
        self._jt: Dict[str, float] = {}
        self._jp: Dict[str, float] = {}
        self._jf: Dict[Tuple[str, str], float] = {}

    # ----------------------------------------------------------- jitters por rollout
    def _jit_tramo(self, nodo: str) -> float:
        v = self._jt.get(nodo)
        if v is None:
            v = self.rng.lognormal_factor(self.esc.sigma_ruta, "jt", nodo)
            self._jt[nodo] = v
        return v

    def _jit_perm(self, nodo: str) -> float:
        v = self._jp.get(nodo)
        if v is None:
            v = self.rng.lognormal_factor(self.esc.sigma_ruta, "jp", nodo)
            self._jp[nodo] = v
        return v

    def _jit_franja(self, nodo: str, franja: str) -> float:
        k = (nodo, franja)
        v = self._jf.get(k)
        if v is None:
            v = self.rng.lognormal_factor(0.05, "jf", nodo, franja)
            self._jf[k] = v
        return v

    # ------------------------------------------------------------------ muestreo
    def _tramo_hub(self, nodo: str, franja: str, key: Tuple) -> float:
        r = self.topo.ruta(nodo)
        if r is None:
            return 0.0
        cs = self.cv_scale
        if r.emp_tramo:
            n = len(r.emp_tramo)
            x = r.emp_tramo[min(int(self.rng.u(*key, "ti") * n), n - 1)]
            x = r.tramo_mean + (x - r.tramo_mean) * cs
            x *= self.rng.lognormal_factor(self.cfg.sigma_kernel_empirico, *key, "tk")
        else:
            x = self.rng.lognormal_mean_sd(r.tramo_mean, r.tramo_sd * cs, *key, "tl")
        x = min(max(x, _MIN_TRAMO, 0.5 * r.tramo_min), 2.5 * max(r.tramo_max, 1.0))
        f = r.franja_ratio.get(franja, self.topo.franja_global.get(franja, 1.0))
        return x * f * self._jit_franja(nodo, franja) * self._jit_tramo(nodo)

    def tramo(self, a: str, b: str, t_inicio: float, key: Tuple) -> float:
        """Minutos de conduccion a->b empezando en t_inicio (antes de factores del conductor/eventos)."""
        if a == b:
            return 0.0
        fr = franja_de(t_inicio / 60.0)
        if self.det:
            return max(_MIN_TRAMO, self.nominal.tramo(a, b, fr, "med")[0])
        if a == HUB or b == HUB:
            base = self._tramo_hub(b if a == HUB else a, fr, key + ("h",))
        else:
            base = self.cfg.detour * (
                self._tramo_hub(a, fr, key + ("a",)) + self._tramo_hub(b, fr, key + ("b",))
            )
        return max(_MIN_TRAMO, base * self.f_dia)

    def dwell(self, nodo: str, t_inicio: float, key: Tuple) -> float:
        """Minutos de permanencia en el nodo (la fuente de error grande: CV ~0,6)."""
        r = self.topo.ruta(nodo)
        if r is None:
            return 0.0
        if self.det:
            return self.nominal.dwell(nodo, "med")[0]
        cs = self.cv_scale
        if r.emp_perm:
            n = len(r.emp_perm)
            x = r.emp_perm[min(int(self.rng.u(*key, "pi") * n), n - 1)]
            x = r.perm_mean + (x - r.perm_mean) * cs
            x *= self.rng.lognormal_factor(self.cfg.sigma_kernel_empirico, *key, "pk")
        else:
            x = self.rng.lognormal_mean_sd(r.perm_mean, r.perm_sd * cs, *key, "pl")
        x = min(max(x, 1.0, 0.5 * r.perm_min), 2.5 * max(r.perm_max, 1.0))
        return x * self._jit_perm(nodo) * self.f_dwell
