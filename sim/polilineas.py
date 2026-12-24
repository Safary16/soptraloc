"""Polilíneas observadas: la curva real de cada tramo, leída de las trazas GPS.

El radar dibujaba cada fase de movimiento caminando los **centros de las celdas h3** de
`route_cells`. Eso da rutas correctas pero **rectas dentro de cada celda**: con celda res-8
(arista ~470 m) y un fijo cada ~12 m, el 89,2 % de los tramos del simulador no cambian nada
el rumbo, contra el 27,2 % del mundo real (medido y documentado en
`reportes/15_diag_rumbo.md` del campo privado). El camión del simulador no mueve el volante.

Este módulo trae la curva que **sí está medida**: para cada par de lugares con suficientes
pasadas, `campo_v1_work/30_polilineas_observadas.py` reconstruye las trazas reales y saca la
mediana por cuantil de *arc length*. Aquí se reconsume ese resultado, ya claveado por nodo
(`campo_v1_work/31_polilineas_a_nodos.py`), para reemplazar **solo los vértices** de la
geometría.

Qué NO hace, y es lo importante:

* **No toca el tiempo ni la velocidad.** El perfil de velocidad por celda y el reescalado a la
  duracion comprometida D siguen viniendo de `_geometria_de_ruta`; la polilínea se remuestrea
  en las MISMAS fracciones de distancia. Por eso las llegadas (M1 del gate) no se mueven:
  cambiar la forma del camino no cambia cuándo se llega.
* **No inventa geometría.** Si un tramo no tiene polilínea observada, devuelve `None` y el
  radar sigue con los centros de celda de siempre. Nunca se interpola "a ojo" ni se dibuja
  una carretera que nadie recorrió.
* **No introduce determinismo.** La polilínea es un dato del mundo (como el campo de
  velocidades), no un criterio de decisión: no entra en el estado ni en la recompensa.

Fuera del repo por anonimización: el archivo puede contener coordenadas reales. Se apunta con
`SOPTRALOC_POLILINEAS` a un JSON generado fuera del repositorio; si el JSON está mal formado o
es inválido, **falla fuerte** en lugar de seguir en silencio.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Dict, List, Optional, Tuple

__all__ = ["Polilineas", "cargar_polilineas"]

_R = 6371008.8
_LAT_MIN, _LAT_MAX = -85.0, 85.0
_LNG_MIN, _LNG_MAX = -180.0, 180.0


def _hab_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * _R * math.asin(math.sqrt(h))


def _acum(puntos: List[Tuple[float, float]]) -> List[float]:
    s = [0.0]
    for i in range(1, len(puntos)):
        s.append(s[-1] + _hab_m(puntos[i - 1][0], puntos[i - 1][1], puntos[i][0], puntos[i][1]))
    return s


def _remuestrear(puntos: List[Tuple[float, float]], fracciones: List[float]) -> List[Tuple[float, float]]:
    """Puntos equiespaciados en ARC LENGTH evaluados en `fracciones` (0..1).

    Se remuestrea por distancia, no por índice: las polilíneas tienen densidades distintas
    según cuántos fijos dejó el GPS en cada tramo.
    """
    s = _acum(puntos)
    total = s[-1]
    if total <= 0.0:
        return [puntos[0]] * len(fracciones)
    la = [p[0] for p in puntos]
    ln = [p[1] for p in puntos]
    out: List[Tuple[float, float]] = []
    for f in fracciones:
        d = min(1.0, max(0.0, float(f))) * total
        # búsqueda lineal hacia adelante: son ~41 vertices, bisect no gana nada y duele más
        j = 1
        while j < len(s) - 1 and s[j] < d:
            j += 1
        span = s[j] - s[j - 1]
        g = 0.0 if span <= 0.0 else (d - s[j - 1]) / span
        out.append((la[j - 1] + (la[j] - la[j - 1]) * g, ln[j - 1] + (ln[j] - ln[j - 1]) * g))
    return out


class Polilineas:
    """Catálogo de caminos observados por tramo, con QC de uso."""

    def __init__(self, tramos: Dict[str, List[Tuple[float, float]]], fuente: str):
        self.tramos = tramos
        self.fuente = fuente
        self.golpes_obs = 0      # tramos dibujados con polilínea observada
        self.golpes_malla = 0    # tramos que quedaron en centros de celda
        self.uso_por_tramo: Dict[str, int] = {}

    def __bool__(self) -> bool:  # pragmatico: sirve para `if self._polilineas:`
        return bool(self.tramos)

    @staticmethod
    def clave(origen: str, destino: str) -> str:
        """`origen>destino`. Ese separador es el que escribe `31_polilineas_a_nodos.py`."""
        return f"{origen}>{destino}"

    def vertices(self, origen: str, destino: str,
                 fracciones: List[float]) -> Optional[List[Tuple[float, float]]]:
        """Vértices del camino observado a las distancias pedidas, o `None` si no hay dato.

        `None` significa "este tramo nunca se recorrió lo suficiente": el radar conserva su
        geometría de malla y el contador lo registra. No se rellena con nada.
        """
        k = self.clave(origen, destino)
        pts = self.tramos.get(k)
        if not pts:
            self.golpes_malla += 1
            return None
        self.golpes_obs += 1
        self.uso_por_tramo[k] = self.uso_por_tramo.get(k, 0) + 1
        return _remuestrear(pts, fracciones)

    def camino(self, origen: str, destino: str) -> Optional[List[Tuple[float, float]]]:
        """La polilínea OBSERVADA completa del tramo, o `None` si no hay dato (r20, P2).

        El observador la consume entera — km medidos por haversine sobre la traza — en vez de
        remuestrarse sobre la espina de celdas de route_cells (que medía otra cosa). Mismo
        criterio de la clase: no inventar, contar el uso. `None` = el tramo nunca se recorrió
        lo suficiente; el radar sigue con el resto de su cadena SIN relleno.
        """
        k = self.clave(origen, destino)
        pts = self.tramos.get(k)
        if not pts:
            self.golpes_malla += 1
            return None
        self.golpes_obs += 1
        self.uso_por_tramo[k] = self.uso_por_tramo.get(k, 0) + 1
        return list(pts)

    def resumen(self) -> Dict[str, object]:
        tot = self.golpes_obs + self.golpes_malla
        return {
            "fuente": os.path.basename(self.fuente),
            "tramos_disponibles": len(self.tramos),
            "dibujos_observados": self.golpes_obs,
            "dibujos_de_malla": self.golpes_malla,
            "fraccion_observada": round(self.golpes_obs / tot, 4) if tot else 0.0,
            "tramos_usados": len(self.uso_por_tramo),
        }


def _validar(tramos_raw: object, fuente: str) -> Dict[str, List[Tuple[float, float]]]:
    if not isinstance(tramos_raw, dict) or not tramos_raw:
        raise ValueError(f"polilineas: {fuente} no trae un diccionario 'tramos' no-vacio")
    out: Dict[str, List[Tuple[float, float]]] = {}
    for k, v in tramos_raw.items():
        if not isinstance(k, str) or ">" not in k:
            raise ValueError(f"polilineas: clave de tramo invalida en {fuente}: {k!r}")
        pts = v.get("puntos") if isinstance(v, dict) else v
        if not isinstance(pts, (list, tuple)) or len(pts) < 3:
            raise ValueError(f"polilineas: tramo {k} necesita >=3 puntos en {fuente}")
        limpio: List[Tuple[float, float]] = []
        for p in pts:
            try:
                la, ln = float(p[0]), float(p[1])
            except (TypeError, ValueError, IndexError) as exc:
                raise ValueError(f"polilineas: punto invalido en tramo {k} de {fuente}") from exc
            if not (_LAT_MIN <= la <= _LAT_MAX and _LNG_MIN <= ln <= _LNG_MAX):
                raise ValueError(f"polilineas: punto fuera de rango en tramo {k}: {p}")
            limpio.append((la, ln))
        out[k] = limpio
    return out


def cargar_polilineas(ruta: Optional[str] = None) -> Optional[Polilineas]:
    """Polilíneas del campo, o `None` si la feature está apagada.

    Prioridad: `ruta` explicita > `SOPTRALOC_POLILINEAS`. Si la variable apunta a un archivo
    inexistente o inválido **falla**: una variable de entorno rota no puede degradar el mundo
    en silencio (misma condicion que las micro-paradas).
    """
    destino = ruta or os.environ.get("SOPTRALOC_POLILINEAS") or ""
    destino = destino.strip()
    if not destino:
        return None
    p = Path(destino)
    if not p.is_file():
        raise FileNotFoundError(f"SOPTRALOC_POLILINEAS apunta a un archivo inexistente: {p}")
    try:
        datos = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"SOPTRALOC_POLILINEAS ilegible ({p}): {exc}") from exc
    tramos = _validar(datos.get("tramos") if isinstance(datos, dict) else None, str(p))
    return Polilineas(tramos, str(p))
