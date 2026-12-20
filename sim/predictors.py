"""Predictores de tiempo enchufables (implementan `sim.interfaces.TimePredictor`).

* `TablaMedianasPredictor`: baseline. Mediana por ruta (de `gps_tiempos.json`) x factor de
  franja horaria; desviacion de la tabla como incertidumbre. Es el predictor a vencer.
  Usa la MEDIANA a proposito: la verdad es asimetrica a la derecha (sobre todo la permanencia en
  CD), asi que la mediana subestima la media y el baseline sale sistematicamente optimista.

* `LightGBMPredictor`: STUB documentado para el modelo ML (LightGBM ETA/permanencia).
  Carga un modelo `.txt` si `lightgbm` esta instalado en el entorno Python configurable
  y el archivo existe; si NO, cae a la tabla y lo dice en
  `motivo_fallback` (nunca falla en silencio: `cargado` es False y el reporte de eval lo registra).

Contrato de features: ver `sim.interfaces` (docstring del modulo). `featurizar_default`
define el vector numerico que espera un modelo entrenado con las columnas `FEATURE_ORDER`.
Para entrenar: generar filas con (features -> minutos reales) a partir de los viajes REALES
(CSV), con corte temporal (entrenar con el pasado, el simulador evalua sobre un dia que el
modelo no vio: el verdict V3.1 advierte data leakage si el modelo entrena con el mismo GPS
con el que se construyo el entorno), guardar con `booster.save_model('modelo.txt')` y pasar la
ruta a `LightGBMPredictor(model_path=...)`.
"""

from __future__ import annotations

import math
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, Tuple

from .config import SimConfig
from .data import HUB, Datos, Topologia, franja_de
from .timemodel import NominalModel

ENV_PREDICTOR = "SOPTRALOC_SIM_PREDICTOR"
_LEGS_CONDUCCION = {"deadhead", "carry", "retorno"}


class TablaMedianasPredictor:
    nombre = "tabla_medianas"

    def __init__(self, fuente: Datos | Topologia, detour: float = SimConfig.detour):
        topo = fuente.topologia if isinstance(fuente, Datos) else fuente
        self.nominal = NominalModel(topo, detour)

    # --- TimePredictor
    def predict(self, features: Mapping[str, Any]) -> float:
        return self.predict_dist(features)[0]

    # --- extension opcional (UncertainTimePredictor)
    def predict_dist(self, features: Mapping[str, Any]) -> Tuple[float, float]:
        fr = features.get("franja") or franja_de(float(features.get("hora", 12.0)))
        leg = features["leg"]
        if leg in ("deadhead", "carry", "retorno"):
            return self.nominal.tramo(features["origen"], features["destino"], fr, "med")
        return self.nominal.dwell(features["nodo"], "med")

    def predict_std(self, features: Mapping[str, Any]) -> float:
        return self.predict_dist(features)[1]


class CampoPosteriorPredictor:
    """ETA fisico del campo posterior, mezclado con la tabla por cobertura exacta.

    Solo lee rutas y posteriores ya persistidos. No invoca el muestreador de la
    verdad ni su calibracion EMOS, y permanencias y pares sin geometria caen a
    la tabla. La cobertura es la fraccion de distancia con una observacion en
    la clave exacta celda/direccion/15min/dow. El peso se calcula por componente
    hub->nodo, tambien para el sentido inverso, como en la geometria nominal.
    """

    nombre = "campo_posterior"

    def __init__(self, fallback: TablaMedianasPredictor, fuente: Datos | Topologia,
                 directory: Optional[str | Path] = None):
        from .campo import ENV_CAMPO_DIR, CampoSpeedModel

        self.fallback = fallback
        self.topo = fuente.topologia if isinstance(fuente, Datos) else fuente
        raw = str(directory or os.environ.get(ENV_CAMPO_DIR, "")).strip()
        if not raw:
            raise RuntimeError("predictor=campo requiere SOPTRALOC_CAMPO_DIR (directorio privado)")
        # calibration_path="" evita heredar SOPTRALOC_CAMPO_CAL, que pertenece a la verdad.
        self.campo = CampoSpeedModel(raw, calibration_path="")
        self.cargado = True
        self.motivo_fallback = ""
        self.n_consultas = 0
        self.n_conduccion = 0
        self.suma_cobertura = 0.0

    @lru_cache(maxsize=262144)
    def _componente_campo(self, nodo: str, hora: float, dow: int) -> Tuple[float, float, float, float]:
        """(mu, varianza, cobertura, distancia) de la geometria dirigida HUB->nodo."""
        rid = self.campo.route_key(self.topo.nodos[HUB].pseudo, self.topo.nodos[nodo].pseudo)
        if rid is None:
            return 0.0, 0.0, 0.0, 0.0
        mu_total = 0.0
        var_total = 0.0
        distancia_total = 0.0
        distancia_cubierta = 0.0
        inicio_min = float(hora) * 60.0
        for segment in self.campo.routes[rid]:
            slot, actual_dow = self.campo.latent_key_slot(inicio_min + mu_total, dow)
            for cell, direction, distance in segment.cells:
                mu, sigma = self.campo.query(cell, direction, slot, actual_dow)
                mu = max(0.5, float(mu))
                minutos = 0.06 * distance / mu
                mu_total += minutos
                var_total += (0.06 * distance * sigma / (mu * mu)) ** 2
                distancia_total += distance
                exact = self.campo.exact.get((cell, direction, slot, actual_dow))
                if exact is not None and exact[0] > 0.0:
                    distancia_cubierta += distance
        if distancia_total <= 0.0:
            return 0.0, 0.0, 0.0, 0.0
        return max(0.5, mu_total), max(0.0, var_total), distancia_cubierta / distancia_total, distancia_total

    def _componente(self, nodo: str, franja: str, hora: float, dow: int) -> Tuple[float, float, float]:
        mu_t, sd_t = self.fallback.nominal.tramo(HUB, nodo, franja, "med")
        mu_f, var_f, cobertura, distancia = self._componente_campo(nodo, hora, dow)
        if distancia <= 0.0 or cobertura <= 0.0:
            return mu_t, sd_t, 0.0
        peso = min(1.0, max(0.0, cobertura))
        mu = peso * mu_f + (1.0 - peso) * mu_t
        # Mezcla lineal de sigmas: no crea confianza artificial por combinar dos estimadores.
        sigma = peso * math.sqrt(var_f) + (1.0 - peso) * sd_t
        return max(0.5, mu), max(0.0, sigma), peso

    def predict(self, features: Mapping[str, Any]) -> float:
        return self.predict_dist(features)[0]

    def predict_dist(self, features: Mapping[str, Any]) -> Tuple[float, float]:
        self.n_consultas += 1
        if features["leg"] not in _LEGS_CONDUCCION:
            return self.fallback.predict_dist(features)
        origen, destino = features.get("origen"), features.get("destino")
        if not origen or not destino or origen == destino:
            return self.fallback.predict_dist(features)
        fr = features.get("franja") or franja_de(float(features.get("hora", 12.0)))
        hora = float(features.get("hora", 12.0)) % 24.0
        dow = int(features.get("dow", 0)) % 7
        factor = float(self.fallback.nominal.detour)
        if origen == HUB or destino == HUB:
            nodo = destino if origen == HUB else origen
            mu, sigma, cobertura = self._componente(nodo, fr, hora, dow)
        else:
            mu_a, sd_a, cobertura_a = self._componente(origen, fr, hora, dow)
            mu_b, sd_b, cobertura_b = self._componente(destino, fr, hora, dow)
            mu = factor * (mu_a + mu_b)
            sigma = factor * math.hypot(sd_a, sd_b)
            cobertura = 0.5 * (cobertura_a + cobertura_b)
        self.n_conduccion += 1
        self.suma_cobertura += cobertura
        return max(0.5, mu), max(0.0, sigma)

    def predict_std(self, features: Mapping[str, Any]) -> float:
        return self.predict_dist(features)[1]

    def diagnostico(self) -> dict:
        return {
            "calibracion_verdad_usada": False,
            "cobertura": "observed_15min_n>0_por_distancia",
            "n_consultas": self.n_consultas,
            "n_conduccion": self.n_conduccion,
            "cobertura_media_conduccion": (
                self.suma_cobertura / self.n_conduccion if self.n_conduccion else None
            ),
            **self.campo.summary(),
        }


def resolver_spec_predictor(spec: str) -> str:
    """Selector opt-in por entorno; no cambia ningun comportamiento si la variable falta."""
    selector = os.environ.get(ENV_PREDICTOR, "").strip().lower()
    if not selector:
        return spec
    if selector not in ("tabla", "campo"):
        raise ValueError(f"{ENV_PREDICTOR} desconocido: {selector!r} (tabla | campo)")
    if spec == selector:
        return spec
    if spec not in ("tabla", "tabla_medianas"):
        raise ValueError(f"{ENV_PREDICTOR} no puede combinarse con --predictor={spec!r}")
    return selector


# ---------------------------------------------------------------------------------------
# LightGBM (stub documentado)
# ---------------------------------------------------------------------------------------
FEATURE_ORDER = (
    "leg_id",  # 0 deadhead, 1 dwell_P, 2 carry, 3 dwell_D, 4 retorno, 5 dwell_R
    "origen_id",  # indice del nodo de partida (0 = hub; T01 -> 1..; C01 -> 100..) o -1
    "destino_id",
    "nodo_id",
    "tipo_mov_id",  # 0 imp, 1 expo, 2 retorno_vacio
    "hora",
    "dow",
    "elapsed",
    "tabla_mu",  # prediccion de la tabla como feature (el modelo aprende el residuo)
)
_LEGS = {"deadhead": 0, "dwell_P": 1, "carry": 2, "dwell_D": 3, "retorno": 4, "dwell_R": 5}
_MOV = {"imp": 0, "expo": 1, "retorno_vacio": 2}


def _nodo_id(nodo: Optional[str]) -> float:
    if not nodo:
        return -1.0
    if nodo == "HUB":
        return 0.0
    try:
        n = int(nodo[1:])
    except ValueError:
        return -1.0
    return float(n if nodo.startswith("T") else 100 + n)


def featurizar_default(features: Mapping[str, Any], tabla_mu: float) -> list:
    """Vector numerico (orden FEATURE_ORDER). Ids de nodo estables SOLO para el mismo `Datos`."""
    return [
        float(_LEGS.get(features["leg"], -1)),
        _nodo_id(features.get("origen")),
        _nodo_id(features.get("destino")),
        _nodo_id(features.get("nodo")),
        float(_MOV.get(features.get("tipo_mov", "imp"), 0)),
        float(features.get("hora", 12.0)),
        float(features.get("dow", 0)),
        float(features.get("elapsed", 0.0)),
        float(tabla_mu),
    ]


class LightGBMPredictor:
    """Predictor ML enchufable con caida segura a la tabla.

    Parametros
    ----------
    fallback : predictor de respaldo (p. ej. TablaMedianasPredictor). Obligatorio.
    model_path : ruta a un modelo LightGBM `.txt` (Booster.save_model). None => solo tabla.
    featurizer : callable(features, tabla_mu) -> list[float]; por defecto `featurizar_default`.
    sigma_fn : callable(features, mu) -> sigma minutos. Por defecto escala la desviacion de la
        tabla por mu/tabla_mu (un modelo calibrado debe aportar su propio sigma, p. ej. el
        residuo por ruta/franja medido en holdout).

    Atributos de diagnostico: `cargado` (bool) y `motivo_fallback` (str) -- el EvalRunner los
    vuelca al JSON para que un "ML" que en realidad es la tabla no pase desapercibido.
    """

    nombre = "lightgbm"

    def __init__(
        self,
        fallback: TablaMedianasPredictor,
        model_path: Optional[str | Path] = None,
        featurizer: Optional[Callable[[Mapping[str, Any], float], Sequence[float]]] = None,
        sigma_fn: Optional[Callable[[Mapping[str, Any], float], float]] = None,
    ):
        self.fallback = fallback
        self.featurizer = featurizer or featurizar_default
        self.sigma_fn = sigma_fn
        self.booster: Any = None
        self.cargado = False
        self.motivo_fallback = "sin model_path"
        if model_path is not None:
            self._cargar(Path(model_path))

    def _cargar(self, path: Path) -> None:
        try:
            import lightgbm as lgb  # import perezoso: el simulador no depende de la libreria
        except Exception:  # noqa: BLE001
            self.motivo_fallback = "lightgbm no instalado en el entorno Python configurado"
            return
        if not path.exists():
            self.motivo_fallback = "archivo de modelo inexistente"
            return
        try:
            self.booster = lgb.Booster(model_file=str(path))
        except Exception as exc:  # noqa: BLE001
            self.motivo_fallback = f"modelo ilegible ({type(exc).__name__})"
            return
        self.cargado = True
        self.motivo_fallback = ""

    # --- TimePredictor
    def predict(self, features: Mapping[str, Any]) -> float:
        return self.predict_dist(features)[0]

    def predict_dist(self, features: Mapping[str, Any]) -> Tuple[float, float]:
        mu_t, sd_t = self.fallback.predict_dist(features)
        if not self.cargado:
            return mu_t, sd_t
        x = list(self.featurizer(features, mu_t))
        y = float(self.booster.predict([x])[0])
        mu = max(0.5, y)
        if self.sigma_fn is not None:
            sigma = float(self.sigma_fn(features, mu))
        else:
            sigma = sd_t * (mu / mu_t) if mu_t > 1e-9 else sd_t
        return mu, sigma

    def predict_std(self, features: Mapping[str, Any]) -> float:
        return self.predict_dist(features)[1]
