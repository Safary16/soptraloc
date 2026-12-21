"""Campo de velocidades REALES por celda h3, para que el radar deje de ir a una velocidad sola.

Que es y que NO es
------------------
Es **datos del mundo**: la distribucion de velocidad de movimiento medida en cada celda del mapa por
`campo_v1_work/07_calibrar_velocidades_desde_trazas.py` (trazas GPS reales), exportada por
`campo_v1_work/12_campo_velocidades.py`. **No es logica de decision**: no decide nada, no tiene reglas
si-entonces ni features nombradas como criterio. Regla dura anti-determinismo de Seba: la velocidad
observada por celda entra al entorno como fisica del entorno.

Como se engancha (y por que no toca ninguna llegada)
----------------------------------------------------
`sim/radar.py` arma la polilinea de cada tramo celda por celda y **ya reescala** las velocidades para
que la integral de tiempo cierre EXACTAMENTE en la duracion que compromete el motor
(`k = dur / t_raw`). Aca solo se cambia la **forma** de ese perfil: en vez de la velocidad latente del
campo (`mu * exp(z)`) se sortea la velocidad REAL de esa celda. El nivel lo sigue fijando el motor,
asi que la duracion del viaje y la hora de llegada **no cambian**. Lo que cambia es que dentro de un
mismo tramo hay celdas rapidas y celdas lentas, como en la calle.

Truncado declarado
------------------
La distribucion se reconstruye con **3 cuantiles** (p10 / mediana / p90) por tramos lineales. Las colas
mas alla de p10/p90 se cortan ahi (no se inventa una cola). Es una limitacion del dato exportado, no
un truco: queda en `resumen_velocidades()` del radar.

Apagado por defecto
-------------------
Sin `SOPTRALOC_VELOCIDADES` apuntando a un JSON **fuera del repo**, el radar es identico al de antes
(mismo comportamiento historico, mismo determinismo). Verificado con la suite de tests encendida y
apagada.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Dict, Optional, Tuple

from . import anon_bridge
from .rng import KeyedRNG

__all__ = ["ENV_VEL", "CampoVelocidades", "cargar_desde_entorno"]

ENV_VEL = "SOPTRALOC_VELOCIDADES"
_CACHE: Dict[str, Optional["CampoVelocidades"]] = {}


class CampoVelocidades:
    """Cuantiles reales por celda + muestreo determinista por inversa de 3 puntos."""

    __slots__ = ("celdas", "global_v", "fuente", "version", "min_n", "golpes_celda", "golpes_global",
                 "tiers", "golpes_tier")

    def __init__(self, datos: dict, fuente: str) -> None:
        celdas = datos.get("celdas") or {}
        glo = datos.get("global") or []
        if not isinstance(celdas, dict) or not celdas:
            raise ValueError(f"campo de velocidades sin celdas en {fuente}")
        if not (isinstance(glo, (list, tuple)) and len(glo) == 3):
            raise ValueError(f"campo de velocidades sin respaldo global util en {fuente}")
        self.celdas: Dict[str, Tuple[float, float, float]] = {}
        for k, v in celdas.items():
            if isinstance(v, (list, tuple)) and len(v) == 3:
                try:
                    self.celdas[str(k)] = (float(v[0]), float(v[1]), float(v[2]))
                except (TypeError, ValueError):
                    continue
        if not self.celdas:
            raise ValueError(f"campo de velocidades con celdas ilegibles en {fuente}")
        self.global_v: Tuple[float, float, float] = (float(glo[0]), float(glo[1]), float(glo[2]))
        self.fuente = fuente
        self.version = int(datos.get("version") or 1)
        self.min_n = int(datos.get("min_n_mov") or 0)
        self.golpes_celda = 0
        self.golpes_global = 0
        # Procedencia de cada celda: 1 = medida directa, 2 = heredada del padre res-7, 3 = vecinos.
        # Campos sin este mapa (exportaciones viejas) se cuentan como 1 para no romper el conteo.
        jer = datos.get("jerarquia") or {}
        tiers = jer.get("tier_por_celda") or {}
        self.tiers: Dict[str, int] = {str(k): int(v) for k, v in tiers.items() if str(k) in self.celdas}
        self.golpes_tier: Dict[int, int] = {}

    def __repr__(self) -> str:  # pragma: no cover - conveniencia de log
        return (f"CampoVelocidades(celdas={len(self.celdas)}, global={self.global_v}, "
                f"fuente={os.path.basename(self.fuente)})")

    def cuantiles(self, celda: str) -> Tuple[Tuple[float, float, float], bool]:
        """(p10, mediana, p90) de la celda, o el respaldo global. El bool dice si uso el respaldo.

        Conta la CAPA de la que sale el dato, no solo si hubo celda: una celda heredada del padre o
        interpolada de vecinos no es una medicion del lugar, y el informe tiene que poder decir
        cuanta parte del trayecto esta en cada caso.
        """
        v = self.celdas.get(str(celda))
        if v is not None:
            self.golpes_celda += 1
            capa = self.tiers.get(str(celda), 1)
            self.golpes_tier[capa] = self.golpes_tier.get(capa, 0) + 1
            return v, False
        self.golpes_global += 1
        return self.global_v, True

    def velocidad(self, rng: KeyedRNG, clave: Tuple, celda: str) -> float:
        """Sorteo determinista de la velocidad de la celda (inversa de 3 cuantiles, colas cortadas)."""
        (p10, p50, p90), _respaldo = self.cuantiles(celda)
        u = rng.u(*clave, "vel")
        if u <= 0.10:
            return p10
        if u <= 0.50:
            return p10 + (p50 - p10) * (u - 0.10) / 0.40
        if u <= 0.90:
            return p50 + (p90 - p50) * (u - 0.50) / 0.40
        return p90


def _leer(path: Path) -> Optional[CampoVelocidades]:
    clave = str(path)
    if clave in _CACHE:
        return _CACHE[clave]
    campo: Optional[CampoVelocidades] = None
    try:
        campo = CampoVelocidades(json.loads(path.read_text(encoding="utf-8")), fuente=str(path))
    except FileNotFoundError:
        raise FileNotFoundError(f"{ENV_VEL} apunta a un archivo que no existe: {path}") from None
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"AVISO velocidades: campo ilegible ({exc}); sigo sin campo real.", file=sys.stderr)
    _CACHE[clave] = campo
    return campo


def cargar_desde_entorno() -> Optional[CampoVelocidades]:
    """Campo desde `SOPTRALOC_VELOCIDADES`, o `None` si la feature esta apagada.

    Mismas garantías que `micro_paradas.cargar_desde_entorno`: ruta fuera del repo publico
    (el JSON lleva seudonimos/celdas, pero el repo es publico y no es lugar), error claro si el
    archivo no existe, y cache de lectura para no releer el disco por cada tramo.
    """
    ruta = os.environ.get(ENV_VEL, "").strip()
    if not ruta:
        return None
    path = Path(ruta).expanduser().resolve()
    if anon_bridge.dentro_del_repo(path):
        raise RuntimeError(f"{ENV_VEL} no puede apuntar dentro del repo publico: {path}")
    return _leer(path)
