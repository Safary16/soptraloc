"""Perfil de JORNADA del camión real: cuando arranca, cuanto dura su día, donde cae cada pierna.

El generador de mundos armaba cada cadena con dos supuestos fijos: el camión arranca entre 0 y
90 minutos después de `cfg.t_inicio`, y entre servicio y servicio hay un hueco uniforme chico.
Medido contra el GPS, ese día se cierra **4 h 15 antes** que el real (ventana activa 431 min
simulados vs 683 medidos en 113 días-camión de diciembre). No es que falten movimientos — el sim
ya hace 12 piernas por camión, una más que la realidad — es que **la jornada es corta y densa**:
el camión termina temprano y después está estacionado contando como quieto.

Este módulo trae las tres distribuciones medidas, sin inventar ninguna:

* `arranque_min(rng, clave)`  → corrimiento del primer servicio sobre `cfg.t_inicio`. La madrugada
  real (arranques antes de la apertura del plan) existe: 10,6 % de los días-camión. Esos valores
  son negativos y **se recortan a 0**, porque el sistema no puede crear trabajo antes de que la
  programación exista. El recorte se cuenta.
* `ventana_min(rng, clave)`   → duración de la jornada de ese camión (mediana 683 min, p90 1243:
  cadenas que cruzan medianoche, que son parte de la logística, no un error de corte).
* `posiciones(k)`             → en qué fracción de esa jornada cae cada uno de sus k servicios.
  Sale de los cuantiles de la posición real de las piernas; es determinista dado k, para que el
  generador no agregue ruido donde ya hay ruido del motor.

Como las otras features del mundo: **el JSON vive fuera del repo**, y si `SOPTRALOC_JORNADA`
apunta a algo inválido esto **falla** en lugar de seguir en silencio. Sin variable y sin archivo
en el directorio de campo, devuelve `None` y `scenarios` se comporta exactamente como siempre.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional

__all__ = ["Jornada", "cargar_desde_entorno", "ENV_JORNADA"]

ENV_JORNADA = "SOPTRALOC_JORNADA"
VERSION_MINIMA = 1
# Techo de sanidad, no de mundo. La ventana real medida llega a 1.409 min (23,5 h): cadenas
# que cruzan medianoche y pernoctan en el predio. Son anomalías con motivo (orden de Seba del
# 20-12: "esas anomalías son parte de la logística... aíslalo pero tenlas en cuenta"), así que
# el techo va holgado: atrapa artefactos de datos, no la cola real.
_VENTANA_MAX_MIN = 26.0 * 60.0
_ARRANQUE_MAX_MIN = 24.0 * 60.0


def _pool(datos: dict, clave: str) -> List[float]:
    crudo = datos.get(clave) or []
    out: List[float] = []
    for x in crudo:
        try:
            v = float(x)
        except (TypeError, ValueError):
            raise ValueError(f"jornada: valor no numerico en {clave}")
        if v != v:                    # NaN
            raise ValueError(f"jornada: NaN en {clave}")
        out.append(v)
    return out


class Jornada:
    """Pools medidos de arranque / ventana / posición dentro de la jornada."""

    __slots__ = ("arranques", "ventanas", "posiciones_pool", "fuente", "version", "poblacion",
                 "recortados", "sorteos")

    def __init__(self, datos: dict, fuente: str) -> None:
        self.version = int(datos.get("version") or 0)
        self.fuente = fuente
        self.poblacion = str(datos.get("poblacion") or "(sin declarar)")
        self.arranques = _pool(datos, "arranque_pool_min")
        self.ventanas = _pool(datos, "ventana_pool_min")
        self.posiciones_pool = _pool(datos, "posicion_pool")
        self.recortados = 0
        self.sorteos = 0
        self._validar()

    def _validar(self) -> None:
        r = self.fuente
        if self.version < VERSION_MINIMA:
            raise ValueError(f"jornada: version {self.version} invalida en {r} (minima {VERSION_MINIMA})")
        if len(self.arranques) < 20 or len(self.ventanas) < 20:
            raise ValueError(f"jornada: perfil demasiado chico en {r}: "
                             f"{len(self.arranques)} arranques, {len(self.ventanas)} ventanas")
        if len(self.posiciones_pool) < 20:
            raise ValueError(f"jornada: pool de posiciones chico en {r}: {len(self.posiciones_pool)}")
        if any(v <= 30.0 for v in self.ventanas):
            raise ValueError(f"jornada: hay ventanas <= 30 min en {r}: una jornada no dura eso")
        if max(self.ventanas) > _VENTANA_MAX_MIN:
            raise ValueError(f"jornada: ventana de {max(self.ventanas):.0f} min en {r}: "
                             f"fuera de sanidad (techo {int(_VENTANA_MAX_MIN)} min)")
        if min(self.arranques) < -8.0 * 60.0 or max(self.arranques) > _ARRANQUE_MAX_MIN:
            raise ValueError(f"jornada: arranques fuera de rango razonable en {r}")
        if min(self.posiciones_pool) < -1e-9 or max(self.posiciones_pool) > 1.0 + 1e-9:
            raise ValueError(f"jornada: posiciones fuera de [0,1] en {r}")

    # ------------------------------------------------------------------ sampleo
    def _del_pool(self, pool: List[float], u: float) -> float:
        """Cuantil empirico del pool (interpolado), con `u` en [0,1)."""
        i = min(max(u, 0.0), 1.0 - 1e-12) * (len(pool) - 1)
        lo = int(i)
        hi = min(lo + 1, len(pool) - 1)
        return pool[lo] + (pool[hi] - pool[lo]) * (i - lo)

    def arranque_min(self, rng, clave: str) -> float:
        """Corrimiento del primer servicio, >= 0. Lo que cae de madrugada se recorta y se cuenta."""
        self.sorteos += 1
        v = self._del_pool(self.arranques, rng.u("jn-arr", clave))
        if v <= 0.0:
            self.recortados += 1
            return 0.0
        return v

    def ventana_min(self, rng, clave: str) -> float:
        self.sorteos += 1
        return self._del_pool(self.ventanas, rng.u("jn-ven", clave))

    def posiciones(self, k: int) -> List[float]:
        """Posicion (fraccion de la jornada) de k servicios, en orden creciente.

        Determinista dado k: son los cuantiles de la posicion REAL de las piernas evaluados en
        (i+0.5)/k. Con un solo servicio sale el cuantil mediano, que es donde de verdad cae la
        actividad del dia.
        """
        if k <= 0:
            return []
        return [self._del_pool(self.posiciones_pool, (i + 0.5) / k) for i in range(k)]

    def resumen(self) -> Dict[str, object]:
        return {
            "fuente": os.path.basename(self.fuente),
            "version": self.version,
            "poblacion": self.poblacion,
            "arranque_mediano_min": round(self._del_pool(self.arranques, 0.5), 1),
            "ventana_mediana_min": round(self._del_pool(self.ventanas, 0.5), 1),
            "cadenas_con_arranque_recortado": self.recortados,
            "sorteos": self.sorteos,
        }


def cargar_desde_entorno(ruta: Optional[str] = None) -> Optional[Jornada]:
    """Perfil de jornada, o `None` si la feature esta apagada.

    **Solo con ruta explicita**: `ruta` como argumento o `SOPTRALOC_JORNADA` exportada. A diferencia
    de otras features, NO se carga automaticamente desde `SOPTRALOC_CAMPO_DIR`: cambiar el reparto
    de la jornada cambia M2/M4 del gate, y el dueno del carril de evaluacion (Safari) tiene que
    poder correr el gate sobre el mundo de siempre sin que aparezca un dia distinto por tener un
    archivo al lado. Encenderlo es una decision explicita, declarada en el informe.

    Con la variable puesta y el archivo roto, **falla**: no hay degradado silencioso.
    """
    clave = (ruta or os.environ.get(ENV_JORNADA) or "").strip()
    if not clave:
        return None
    p = Path(clave).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"{ENV_JORNADA} apunta a un archivo inexistente: {p}")
    try:
        datos = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"jornada: ilegible {p}: {exc}") from exc
    if not isinstance(datos, dict):
        raise ValueError(f"jornada: {p} no es un objeto JSON")
    tabla = Jornada(datos, str(p))
    print(f"jornada: perfil v{tabla.version} cargado de {p.name} "
          f"(poblacion: {tabla.poblacion})", file=sys.stderr)
    return tabla
