"""Correccion multiplicativa online de un predictor de tiempos.

El wrapper aprende unicamente con fases ya terminadas. Cada observacion es el
logaritmo recortado de ``real / prediccion_base`` y alimenta una jerarquia de
factores: dia por clase, nodo dentro de clase y conductor en conduccion. Los
niveles usan un prior centrado en cero con fuerza ``k``; por tanto, con pocas
observaciones la correccion queda cerca de la prediccion base.

Una instancia pertenece a un solo rollout. No hay estado global ni aleatorio.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Mapping, Optional, Tuple

from .interfaces import LEGS_CONDUCCION

_CLASES = frozenset(("conduccion", "permanencia"))


class _Estado:
    """Suficientes para una media con olvido y la dispersion residual."""

    __slots__ = ("masa", "suma", "suma2", "ultimo_t")

    def __init__(self) -> None:
        self.masa = 0.0
        self.suma = 0.0
        self.suma2 = 0.0
        self.ultimo_t: Optional[float] = None

    def decaer(self, t: float, vida_media_min: Optional[float]) -> None:
        if not vida_media_min or not math.isfinite(vida_media_min) or vida_media_min <= 0:
            return
        if self.ultimo_t is not None:
            dt = max(0.0, float(t) - self.ultimo_t)
            f = math.exp(-math.log(2.0) * dt / vida_media_min)
            self.masa *= f
            self.suma *= f
            self.suma2 *= f
        self.ultimo_t = max(self.ultimo_t, float(t)) if self.ultimo_t is not None else float(t)

    def agregar(self, t: float, x: float, vida_media_min: Optional[float]) -> None:
        self.decaer(t, vida_media_min)
        self.ultimo_t = float(t)
        self.masa += 1.0
        self.suma += x
        self.suma2 += x * x

    def media(self, k: float, t: float, vida_media_min: Optional[float]) -> float:
        self.decaer(t, vida_media_min)
        return self.suma / (k + self.masa)

    def var_posterior(self, k: float, t: float, vida_media_min: Optional[float]) -> float:
        self.decaer(t, vida_media_min)
        return 1.0 / (k + self.masa)

    def var_residuo(self, t: float, vida_media_min: Optional[float]) -> float:
        self.decaer(t, vida_media_min)
        if self.masa <= 1e-12:
            return 0.0
        media = self.suma / self.masa
        return max(0.0, self.suma2 / self.masa - media * media)


class NowcastPredictor:
    """Envuelve un predictor y aprende factores persistentes durante el dia.

    Parameters
    ----------
    base:
        Predictor original. Sus atributos publicos ``nombre`` y ``cargado`` se
        conservan para que el wrapper no cambie la identidad del modelo base.
    k:
        Fuerza del prior comun a todos los niveles; debe ser positiva.
    vida_media_min:
        Vida media del olvido exponencial. ``None`` (o infinito) conserva todo
        el dia; un valor positivo permite olvidar shocks transitorios.
    recorte:
        Cota absoluta del log-ratio observado y del error que se incorpora a la
        dispersion robusta. El valor fijado es 0,7.
    """

    def __init__(
        self,
        base: Any,
        *,
        k: float = 8.0,
        vida_media_min: Optional[float] = 120.0,
        recorte: float = 0.7,
    ) -> None:
        self.base = base
        self.k = float(k)
        self.vida_media_min = self._validar_vida_media(vida_media_min)
        self.recorte = float(recorte)
        if not math.isfinite(self.k) or self.k <= 0:
            raise ValueError("k debe ser finito y positivo")
        if not math.isfinite(self.recorte) or self.recorte <= 0:
            raise ValueError("recorte debe ser finito y positivo")
        self._dia: Dict[str, _Estado] = {}
        self._nodo: Dict[Tuple[str, str], _Estado] = {}
        self._conductor: Dict[str, _Estado] = {}
        self._residuo: Dict[str, _Estado] = {}
        self.n_observaciones = 0
        self.n_omitidas = 0

    @staticmethod
    def _validar_vida_media(valor: Optional[float]) -> Optional[float]:
        if valor is None:
            return None
        valor = float(valor)
        if math.isinf(valor) and valor > 0:
            return None
        if not math.isfinite(valor) or valor <= 0:
            raise ValueError("vida_media_min debe ser positiva, infinita o None")
        return valor

    @property
    def nombre(self) -> str:
        return str(getattr(self.base, "nombre", type(self.base).__name__))

    @property
    def cargado(self) -> Any:
        return getattr(self.base, "cargado", True)

    @property
    def motivo_fallback(self) -> Any:
        return getattr(self.base, "motivo_fallback", None)

    @staticmethod
    def _clasificar(features: Mapping[str, Any]) -> Tuple[str, bool]:
        leg = str(features.get("leg", ""))
        if leg in LEGS_CONDUCCION:
            return "conduccion", True
        if leg in ("dwell_P", "dwell_D", "dwell_R"):
            return "permanencia", False
        raise ValueError(f"fase no observable: {leg!r}")

    @staticmethod
    def _clave_nodo(features: Mapping[str, Any], conduccion: bool) -> str:
        if not conduccion:
            return str(features.get("nodo") or features.get("destino") or "")
        a = str(features.get("origen") or "")
        b = str(features.get("destino") or "")
        if b == "HUB" and a:
            return a
        return b or a

    def _estado(self, dic: Dict[Any, _Estado], clave: Any) -> _Estado:
        est = dic.get(clave)
        if est is None:
            est = dic[clave] = _Estado()
        return est

    def _factores(
        self,
        features: Mapping[str, Any],
        t: Optional[float] = None,
    ) -> Tuple[float, float, float, str, str, str]:
        clase, conduccion = self._clasificar(features)
        nodo = self._clave_nodo(features, conduccion)
        conductor = str(features.get("conductor") or "") if conduccion else ""
        if t is None:
            # Las corridas del gimnasio representan un dia; `hora` es la hora de
            # inicio de la fase, nunca su hora de termino.
            t = 60.0 * float(features.get("hora", 0.0))
        dia = self._estado(self._dia, clase)
        nod = self._estado(self._nodo, (nodo, clase))
        td = dia.media(self.k, t, self.vida_media_min)
        tn = nod.media(self.k, t, self.vida_media_min)
        tc = 0.0
        if conductor:
            tc = self._estado(self._conductor, conductor).media(self.k, t, self.vida_media_min)
        return td, tn, tc, clase, nodo, conductor

    def _var_posterior(
        self,
        t: float,
        clase: str,
        nodo: str,
        conductor: str,
    ) -> float:
        var = self._estado(self._dia, clase).var_posterior(self.k, t, self.vida_media_min)
        var += self._estado(self._nodo, (nodo, clase)).var_posterior(
            self.k, t, self.vida_media_min
        )
        if conductor:
            var += self._estado(self._conductor, conductor).var_posterior(
                self.k, t, self.vida_media_min
            )
        return var

    def _base_dist(self, features: Mapping[str, Any]) -> Tuple[float, float]:
        fn = getattr(self.base, "predict_dist", None)
        if fn is not None:
            mu, sd = fn(features)
            return float(mu), float(sd)
        mu = float(self.base.predict(features))
        fn_std = getattr(self.base, "predict_std", None)
        return mu, float(fn_std(features)) if fn_std is not None else 0.0

    def predict(self, features: Mapping[str, Any]) -> float:
        return self.predict_dist(features)[0]

    def predict_dist(self, features: Mapping[str, Any]) -> Tuple[float, float]:
        mu0, sd0 = self._base_dist(features)
        td, tn, tc, clase, nodo, conductor = self._factores(features)
        theta = td + tn + tc
        mult = math.exp(theta)
        t = 60.0 * float(features.get("hora", 0.0))
        var_post = self._var_posterior(t, clase, nodo, conductor)
        var_res = self._estado(self._residuo, clase).var_residuo(t, self.vida_media_min)
        mu = max(1e-9, mu0 * mult)
        sd = max(0.0, sd0 * mult * math.sqrt(1.0 + var_post + var_res))
        return mu, sd

    def predict_std(self, features: Mapping[str, Any]) -> float:
        return self.predict_dist(features)[1]

    def observar(self, features: Mapping[str, Any], *, real_min: float, t: float) -> None:
        """Incorpora una fase terminada; jamas debe llamarse con datos futuros."""
        try:
            clase, conduccion = self._clasificar(features)
        except ValueError:
            self.n_omitidas += 1
            return
        real = float(real_min)
        if not math.isfinite(real) or real <= 0 or not math.isfinite(t):
            self.n_omitidas += 1
            return
        mu0, _sd0 = self._base_dist(features)
        if not math.isfinite(mu0) or mu0 <= 0:
            self.n_omitidas += 1
            return
        t = float(t)
        nodo = self._clave_nodo(features, conduccion)
        conductor = str(features.get("conductor") or "") if conduccion else ""
        dia = self._estado(self._dia, clase)
        nod = self._estado(self._nodo, (nodo, clase))
        cond = self._estado(self._conductor, conductor) if conductor else None
        residuo = self._estado(self._residuo, clase)

        ratio = max(-self.recorte, min(self.recorte, math.log(real / mu0)))
        theta_dia = dia.media(self.k, t, self.vida_media_min)
        theta_nodo = nod.media(self.k, t, self.vida_media_min)
        theta_cond = cond.media(self.k, t, self.vida_media_min) if cond is not None else 0.0
        previo = theta_dia + theta_nodo + theta_cond
        error = max(-self.recorte, min(self.recorte, ratio - previo))
        residuo.agregar(t, error, self.vida_media_min)

        # El residuo actualizado de un nivel alimenta al siguiente.
        dia.agregar(t, ratio, self.vida_media_min)
        resto_nodo = ratio - dia.media(self.k, t, self.vida_media_min)
        nod.agregar(t, resto_nodo, self.vida_media_min)
        if cond is not None:
            resto_cond = resto_nodo - nod.media(self.k, t, self.vida_media_min)
            cond.agregar(t, resto_cond, self.vida_media_min)
        self.n_observaciones += 1

    # Alias en español neutro para pruebas/diagnostico, sin duplicar logica.
    @property
    def clases(self) -> frozenset:
        return _CLASES
