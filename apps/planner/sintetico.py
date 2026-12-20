"""Datos SINTETICOS para el planificador (tests + bench): mundo de nodos, modelo de
tiempos P50/P90 y generador de instancias estilo día operativo típico (sin datos reales).

Convenciones de nodos (igual que sim): 'HUB' | 'T01'.. terminal | 'C01'.. CD.
Safary16
"""

from __future__ import annotations

import math
import random
from typing import Dict, List, Optional, Tuple

from .model import Camion, Servicio, TimeModel, Tramo

H = 24 * 60


class MundoSintetico:
    """Celdas en un cuadrado [0, L)^2; distancia = euclidea * escala (km)."""

    def __init__(self, seed: int, n_terminales: int = 12, n_cd: int = 4, L: float = 40.0, escala_km: float = 1.0):
        rng = random.Random(seed)
        self.nodes: Dict[str, Tuple[float, float]] = {}
        self.nodes["HUB"] = (L / 2, L / 2)
        for i in range(1, n_terminales + 1):
            self.nodes[f"T{i:02d}"] = (rng.uniform(0, L), rng.uniform(0, L))
        for i in range(1, n_cd + 1):
            self.nodes[f"C{i:02d}"] = (rng.uniform(0, L), rng.uniform(0, L))
        self.escala_km = escala_km

    def distancia(self, a: Optional[str], b: str) -> float:
        if a is None or a not in self.nodes:
            # posicion desconocida: se usa el nodo mas cercano como origen
            a = min(self.nodes, key=lambda n: self._d2(n, b))
        return self._d2(a, b) * self.escala_km

    def _d2(self, a: str, b: str) -> float:
        x1, y1 = self.nodes[a]
        x2, y2 = self.nodes[b]
        return math.hypot(x1 - x2, y1 - y2)


class TimeModelSintetico(TimeModel):
    """Duracion de tramo proporcional a distancia + ruido por conductor; p90 = p50 * k90."""

    def __init__(
        self,
        mundo: MundoSintetico,
        vel_kmh: float = 40.0,
        base_min: float = 20.0,
        transbordo: Tuple[float, float] = (30.0, 45.0),
        seed: int = 1,
    ) -> None:
        self.mundo = mundo
        self.vel_kmh = vel_kmh
        self.base_min = base_min
        self.transbordo_val = transbordo
        self.rng = random.Random(seed)
        self._cache: Dict[Tuple[str, str], Tuple[float, float]] = {}

    def tramo(self, tramo: Tramo, camion: Camion, hora: float) -> Tuple[float, float]:
        key = (tramo.id, camion.id)
        if key in self._cache:
            return self._cache[key]
        try:
            d = self.mundo.distancia(tramo.origen, tramo.destino)
        except KeyError:
            d = 20.0
        p50 = self.base_min + d / self.vel_kmh * 60.0
        p50 *= 1.0 + 0.15 * self.rng.random()  # ruido por tramo
        k90 = 1.25 + 0.25 * self.rng.random()
        self._cache[key] = (p50, p50 * k90)
        return self._cache[key]

    def transbordo(self, servicio: Optional[Servicio] = None) -> Tuple[float, float]:
        return self.transbordo_val

    def distancia(self, a: Optional[str], b: str) -> float:
        return self.mundo.distancia(a, b)


def generar_instancia(
    seed: int,
    n_servicios: int = 60,
    n_camiones: int = 80,
    t_plan: float = 270.0,
    frac_2_tramos: float = 0.35,
    frac_expo: float = 0.15,
) -> Tuple[List[Servicio], List[Camion], MundoSintetico, TimeModelSintetico]:
    """Dia sintetico: expo ventana 30-60 min, imp 60-120; camiones libres 06:00-08:00."""
    rng = random.Random(seed)
    mundo = MundoSintetico(seed)
    tm = TimeModelSintetico(mundo, seed=seed + 1)
    terminales = [n for n in mundo.nodes if n.startswith("T")]
    cds = [n for n in mundo.nodes if n.startswith("C")]

    camiones: List[Camion] = []
    for i in range(n_camiones):
        camiones.append(Camion(
            id=f"T{i:03d}",
            disponible_desde=float(rng.randint(6 * 60, 8 * 60)),
            posicion=rng.choice(terminales + cds),
            conductor=f"DRV-{i:03d}",
        ))

    servicios: List[Servicio] = []
    for i in range(n_servicios):
        tipo = rng.choices(
            ("imp", "expo", "retorno_vacio"),
            weights=(1.0 - frac_expo - 0.05, frac_expo, 0.05),
        )[0]
        p = rng.choice(terminales)
        d = rng.choice(cds if tipo == "imp" else terminales)
        r = rng.choice(terminales)
        ready = float(rng.randint(6 * 60, 9 * 60))
        ini = float(rng.randint(9 * 60, 19 * 60))
        ancho = rng.randint(30, 60) if tipo == "expo" else rng.randint(60, 120)
        if tipo == "expo":
            tramos = (Tramo(f"{i:03d}#carry", p, d),)
            entrega = 0
        elif tipo == "retorno_vacio":
            tramos = (Tramo(f"{i:03d}#retorno", p, r),)
            entrega = 0
        else:
            dos = rng.random() < frac_2_tramos
            if dos:
                tramos = (Tramo(f"{i:03d}#carry", p, d), Tramo(f"{i:03d}#retorno", d, r))
                entrega = 0  # la entrega es al terminar el carry (D); el retorno no tiene ventana
            else:
                tramos = (Tramo(f"{i:03d}#carry", p, d),)
                entrega = 0
        servicios.append(Servicio(
            id=f"S{i:03d}", tipo=tipo, ventana_ini=ini, ventana_fin=ini + ancho,
            tramos=tramos, ready=ready, entrega_tramo=entrega,
        ))
    return servicios, camiones, mundo, tm


def nuevo_servicio(rng: random.Random, idx: int, mundo: MundoSintetico) -> Servicio:
    """Servicio dinamico que aparece durante el dia (para autopivot)."""
    terminales = [n for n in mundo.nodes if n.startswith("T")]
    cds = [n for n in mundo.nodes if n.startswith("C")]
    p = rng.choice(terminales)
    d = rng.choice(cds)
    r = rng.choice(terminales)
    ini = float(rng.randint(13 * 60, 17 * 60))
    return Servicio(
        id=f"N{idx:03d}", tipo="imp",
        ventana_ini=ini, ventana_fin=ini + float(rng.randint(60, 120)),
        tramos=(Tramo(f"N{idx:03d}#carry", p, d), Tramo(f"N{idx:03d}#retorno", d, r)),
        ready=float(rng.randint(11 * 60, 12 * 60)), entrega_tramo=0,
    )