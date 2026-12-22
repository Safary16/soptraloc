"""Prior del operador: un regularizador SUAVE sobre las decisiones del despachador.

QUE ES (DICTAMEN 43 de Safari, frente (c) del corazón de `EL CORAZON`): un premio chico que empuja la
política hacia el orden que el despachador humano elegiría, **aprendido de las parejas
(decisión ↔ consecuencia) medidas en la planilla**. No decide nada: suma un sesgo pequeño y declarable.

QUE NO ES: no es criterio, no es un árbol, no es una regla del mundo. El criterio lo ponen el juez del
mundo gemelo (`sim/folio.py` + `jugar_hasta`) y el self-play. Si este módulo desapareciera, el sistema
seguiría decidiendo; solo perdería un empujoncito.

DE DONDE SALEN LOS PESOS (nada acá es opinión):
  * Parejas: `$P/campo_v1_work/49_pares_planilla.py` -> 20 re-secuenciaciones del operador medidas.
  * Residuos (regla de Safari: *parejas = residuos, no crudos*): `51_residuos_pares.py`
    -> k = 12/20 = 60 %, p = 0,2517 contra el crítico inscrito k >= 15  (**INDETERMINADO**).
  * Ajuste: `52_fit_prior.py` -> logística L2 sobre 4 features **ex-ante**, validada leave-one-out:
    LOO-AUC = 0,760 con nulo por permutación p = 0,045 (200 perms, media del nulo 0,454).
  * **Por eso el peso por defecto es 0,0 y no 0,1:** al descomponer el modelo, la feature dominante
    (`promesa_sep_min`) **sola** rinde LOO-AUC = 0,32, o sea anti-predictiva fuera del train. El 0,76
    depende de una combinación que con n = 20 se fabrica fácil. El módulo queda **atornillado e inerte**:
    se activa subiendo `PESO_POR_DEFECTO` tras el re-test con el aro más grande (decisión declarada,
    con su número, en `reportes/pre_reward_model_v0_20261222.md`).

UNIDADES: los features son minutos; la salida es un número adimensional en [-1, 1].
PII: este archivo no ve identidades. Los pesos son agregados ajustados fuera del repo.
"""

from __future__ import annotations

from typing import Mapping, Sequence

__all__ = ["FEATURES", "PESO_MAXIMO", "PESO_POR_DEFECTO", "PriorInvalido", "prior_operador", "aplicar_prior"]

CLAVE_ESQUEMA = "soptraloc.prior_operador/v1"

#: Orden fijo de los features. Cambiar el orden = cambiar el significado de los pesos.
FEATURES: tuple[str, ...] = (
    "dificultad_plan_menos_adelantado",   # min: línea base (desarrollo) del plan menos la del adelantado
    "promesa_sep_min",                    # min: hora prometida del adelantado menos la del plan
    "orden_sep",                          # puestos del plan que separan la dupla
    "mismo_sector",                       # 1.0 si ambos servicios caen en el mismo sector
)

#: Techo físico del empujón. No es negociable en el código: un peso mayor se rechaza.
PESO_MAXIMO = 0.10

#: 0,0 = atornillado pero inerte. Ver docstring: re-test con el aro antes de subirlo.
PESO_POR_DEFECTO = 0.0

#: Ajuste de `52_fit_prior.py` (intercepto + pesos sobre features estandarizadas).
_INTERCEPTO = 0.493135
_PESOS_Z = (-0.925915, 1.196811, 0.092010, 0.107103)
_MU = (175.85, -45.0, 19.25, 0.1)
_SD = (189.6523, 156.245, 14.2403, 0.3)


class PriorInvalido(ValueError):
    """Entrada que no puede puntuarse: features faltantes, no numéricos o peso fuera de rango."""


def _vector(feature: Mapping[str, float]) -> tuple[float, ...]:
    faltan = [f for f in FEATURES if f not in feature]
    if faltan:
        raise PriorInvalido(f"faltan features del prior: {faltan}")
    v = []
    for f in FEATURES:
        try:
            x = float(feature[f])
        except (TypeError, ValueError) as exc:            # no es numérico -> no se adivina
            raise PriorInvalido(f"feature no numérica: {f}") from exc
        if x != x or x in (float("inf"), float("-inf")):   # NaN/inf: mejor gritar que sumar basura
            raise PriorInvalido(f"feature no finita: {f}")
        v.append(x)
    return tuple(v)


def puntuar(feature: Mapping[str, float]) -> float:
    """Score lineal en la escala original (sin comprimir). Puramente monotón: cero ramas de dominio."""
    v = _vector(feature)
    z = [(x - mu) / sd for x, mu, sd in zip(v, _MU, _SD)]
    return _INTERCEPTO + sum(p * zi for p, zi in zip(_PESOS_Z, z))


def prior_operador(feature: Mapping[str, float]) -> float:
    """Empujón acotado en [-1, 1]. La compresión es `tanh`, así que ningún feature grita por grande que sea."""
    from math import tanh                                  # local: el módulo no trae dependencias

    return float(tanh(puntuar(feature)))


def aplicar_prior(logits: Sequence[float], empujones: Sequence[float],
                  peso: float = PESO_POR_DEFECTO) -> list[float]:
    """Suma `peso * empujon` a cada logit. Con `peso = 0` sale idéntico al de entrada (el default)."""
    p = float(peso)
    if p != p or p in (float("inf"), float("-inf")):
        raise PriorInvalido("peso no finito")
    if abs(p) > PESO_MAXIMO + 1e-12:
        raise PriorInvalido(f"peso {p} excede el techo declarado PESO_MAXIMO = {PESO_MAXIMO}")
    if len(logits) != len(empujones):
        raise PriorInvalido("logits y empujones de distinta longitud")
    return [float(g) + p * float(e) for g, e in zip(logits, empujones)]
