"""Sitio de estacionamiento dentro del predio (capa de OBSERVACIÓN, no de decisión).

De dónde sale (medido el 20-12, sondas 32 y 33 sobre la muestra despachada del GPS):
  * Dentro de UNA parada el camión real **no se mueve**: entre fixes quietos consecutivos del mismo
    predio el desplazamiento es p50 0,0 m y p90 0,0 m, y el 99,9 % de los fixes llegan con la
    coordenada EXACTAMENTE idéntica. No existe ningún fix con 0 < velocidad <= 8 km/h dentro de
    150 m de un ancla: el aparato reporta congelado mientras está estacionado.
  * Entre paradas DISTINTAS del mismo predio los sitios sí cambian: dispersión de los centros de
    parada p50 26,0 m y p90 70,1 m (57 paradas en 44 predios).

Consecuencia para el sim: la "reptación" (pasear al camión mientras está quieto) NO existe en los
datos y agregarla sería inventar ruido. Lo que el sim sí aplasta es la variedad de sitios: estaciona
todos los camiones, en todas las paradas, en el mismo punto (el ancla).

Este módulo repone esa variedad con un **desplazamiento fijo por parada**, sorteo entre los offsets
reales medidos (`33_sitio_por_parada.py`). Cero geometría inventada: si el predio no está en el pool,
el camión queda en el ancla exacta. No toca tiempos de llegada (actúa solo en fases quietas, con
velocidad 0) ni `timemodel.dwell()`.

Apagado por default: se enciende SOLO con `SOPTRALOC_SITIOS` explícita, la misma política de
`sim/jornada.py`, para que el dueño del evaluador pueda correr el gate sobre el mundo de siempre.
"""

from __future__ import annotations

import json
import math
import os
import random
from pathlib import Path
from typing import Dict, List, Optional, Tuple

__all__ = ["Sitios", "cargar_desde_entorno", "ENV_SITIOS", "etiqueta_geocerca", "PREFIJO_BASE"]

ENV_SITIOS = "SOPTRALOC_SITIOS"
VERSION_MINIMA = 1
OFFSET_MAX_M = 150.0          # techo de sanidad: medido p90 70 m; por encima, el corte de racha falló
M_PER_DEG_LAT = 111_320.0

# El nodo HUB del simulador es la base de la flota (ahi duerme), no un punto de entrega. La regla de
# Seba del 20-12 separa los canastos: quieto en la base / en el CD / en el puerto CUENTA, quieto en
# la calle es el unico tiempo muerto. Si el radar sigue llamando "CD-" a la base, la quietud del
# patio se lee como entrega y el camion que duerme queda clasificado donde no esta.
PREFIJO_BASE = "BASE"


def etiqueta_geocerca(nodo) -> str:
    """Seudonimo que publica el radar para un nodo quieto: `BASE-<hash>` para el HUB, else el propio.

    Se conserva el hash del seudonimo original, asi que el cambio es de CANASTO, no de identidad:
    quien audite puede seguir el mismo nodo antes y despues (trazabilidad pedida en el VARA, punto 4).
    """
    pseudo = getattr(nodo, "pseudo", "") or ""
    if getattr(nodo, "tipo", "") == "hub" and "-" in pseudo:
        return PREFIJO_BASE + "-" + pseudo.split("-", 1)[1]
    return pseudo


class Sitios:
    """Pool medido de desplazamientos de estacionamiento, por ancla de predio."""

    def __init__(self, datos: Dict, fuente: str):
        self.fuente = fuente
        self.version = int(datos.get("version") or 0)
        self.poblacion = str(datos.get("poblacion") or "")
        self.definicion = str(datos.get("definicion") or "")
        bruto = datos.get("por_ancla") or {}
        if not isinstance(bruto, dict) or not bruto:
            raise ValueError(f"sitios: `por_ancla` vacio en {fuente}")
        self.por_ancla: Dict[str, List[Tuple[float, float]]] = {}
        for pseudo, vals in bruto.items():
            if not isinstance(vals, list) or not vals:
                raise ValueError(f"sitios: ancla {pseudo} sin offsets en {fuente}")
            limpio: List[Tuple[float, float]] = []
            for v in vals:
                if not isinstance(v, (list, tuple)) or len(v) != 2:
                    raise ValueError(f"sitios: offset mal formado en {pseudo}: {v!r}")
                dx, dy = float(v[0]), float(v[1])
                if math.hypot(dx, dy) > OFFSET_MAX_M:
                    raise ValueError(f"sitios: offset de {math.hypot(dx, dy):.0f} m en {pseudo} "
                                     f"pasa el techo de {OFFSET_MAX_M:.0f} m")
                limpio.append((dx, dy))
            self.por_ancla[str(pseudo)] = limpio
        self._usos = 0
        self._hubo_ofset = 0

    # ------------------------------------------------------------------ API del radar
    def ofset(self, camion: str, pseudo: str, fase_inicio: float) -> Optional[Tuple[float, float]]:
        """Desplazamiento (dx, dy) en metros, FIJO durante toda la parada. `None` si no hay pool.

        Determinista por (camion, predio, inicio de fase): la semilla se deriva de la identificacion
        y NO usa el RNG del motor, porque el observador no puede alterar el mundo que observa. Como
        depende del INICIO de fase y no del instante, la posicion queda congelada durante la parada
        (que es exactamente lo que hace el GPS real).
        """
        vals = self.por_ancla.get(pseudo)
        self._usos += 1
        if not vals:
            return None
        rnd = random.Random(f"sitio|{camion}|{pseudo}|{round(float(fase_inicio))}")
        self._hubo_ofset += 1
        return rnd.choice(vals)

    @staticmethod
    def desplazar(lat: float, lng: float, ofset: Tuple[float, float]) -> Tuple[float, float]:
        """Aplica el offset en metros sobre (lat, lng). Distancia pequena: plano local basta."""
        dx, dy = ofset
        klng = M_PER_DEG_LAT * math.cos(math.radians(lat))
        return lat + dy / M_PER_DEG_LAT, lng + dx / klng

    def resumen(self) -> Dict[str, object]:
        return {
            "version": self.version,
            "fuente": self.fuente,
            "poblacion": self.poblacion,
            "definicion": self.definicion,
            "anclas_con_pool": len(self.por_ancla),
            "offsets_totales": sum(len(v) for v in self.por_ancla.values()),
            "sorteos": self._usos,
            "sorteos_con_ofset": self._hubo_ofset,
        }


def cargar_desde_entorno(ruta: Optional[str] = None) -> Optional[Sitios]:
    """Pool de sitios, o `None` si la feature esta apagada.

    Solo con ruta explicita (`ruta` o `SOPTRALOC_SITIOS`). No se autofallback a `SOPTRALOC_CAMPO_DIR`
    por el mismo motivo que `jornada`: mover la posicion de los camiones quietos cambia la quietud
    por lugar del gate, y el evaluador tiene que poder correr el mundo de siempre.
    """
    clave = (ruta or os.environ.get(ENV_SITIOS) or "").strip()
    if not clave:
        return None
    p = Path(clave).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"{ENV_SITIOS} apunta a un archivo inexistente: {p}")
    try:
        datos = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"sitios: no se pudo leer {p}: {exc}") from exc
    if not isinstance(datos, dict):
        raise ValueError(f"sitios: {p} no es un objeto JSON")
    if int(datos.get("version") or 0) < VERSION_MINIMA:
        raise ValueError(f"sitios: {p} es version {datos.get('version')}, se exige >={VERSION_MINIMA}")
    return Sitios(datos, p.name)
