"""Ingesta CSV y features auditable para ETA y estadía.

Los nombres de nodos y vehículos se reemplazan por seudónimos HMAC mediante
``apps.core.anon`` cuando ``anonymize=True``. El núcleo no importa Django.

Causalidad (gobierno de ML, 20-12-2026): toda feature usa solo información
disponible en el instante de decisión del target, ``t = salida_origen`` para
``viaje_min`` y ``t = llegada_destino`` para ``estadia_min``. La cola cuenta
camiones distintos, excluido el camión focal, con llegada al mismo destino en
la ventana semiabierta ``[t - 60, t)``. Una llegada en ``t`` o después nunca
entra. La versión anterior usaba una ventana ±60 min anclada en la llegada:
veía llegadas futuras y, para viaje, la propia hora de llegada.

Extremos (directiva 20-12-2026): una duración larga válida es logística, no
ruido. Ninguna fila se excluye por magnitud; solo por integridad (no
parseable, no finita, cronología invertida o bajo la resolución de medición),
y cada exclusión queda contada con su motivo en ``LoadReport``.
"""
from __future__ import annotations

import csv
import math
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

TARGETS = ("viaje_min", "estadia_min")
CATEGORICAL_FEATURES = (
    "origen", "destino", "tipo_destino", "origen_tipo", "camion", "conductor",
)
NUMERIC_FEATURES = ("hora", "dia_semana", "cola_cd_60")
FEATURE_NAMES = CATEGORICAL_FEATURES + NUMERIC_FEATURES
CATEGORICAL_INDICES = tuple(range(len(CATEGORICAL_FEATURES)))

# Contrato de causalidad que viaja en la metadata de cada modelo. El gobierno
# rechaza promover versiones entrenadas con otra definición (p. ej. la ±60).
FEATURE_SPEC_VERSION = 2
FEATURE_SPEC = {
    "version": FEATURE_SPEC_VERSION,
    "instante_decision": {"viaje_min": "salida_origen", "estadia_min": "llegada_destino"},
    "hora": "hora local del instante de decisión del target",
    "dia_semana": "día de la semana del instante de decisión del target",
    "cola_cd_60": (
        "camiones distintos, excluido el focal, con llegada al mismo destino en "
        "[t-60, t); t = instante de decisión del target"
    ),
    "categoricas": "estáticas (seudónimos de origen, destino, tipos, camión, conductor)",
}
# Bajo un minuto la geocerca no distingue estadía de cruce: es un límite de
# medición (integridad), no un recorte de magnitud.
MIN_RESOLUCION_MIN = 1.0
# Umbrales solo para REPORTAR cuántas duraciones largas se retienen; no filtran.
UMBRALES_LARGOS_REPORTE_MIN = (240.0, 1440.0)


@dataclass(frozen=True)
class TripRecord:
    origen: str
    destino: str
    tipo_destino: str
    origen_tipo: str
    camion: str
    conductor: str
    salida_origen: datetime
    llegada_destino: datetime
    viaje_min: float | None
    estadia_min: float | None
    # Cola causal anclada en la llegada (decisión de estadía).
    cola_cd_60: int = 0
    fuente: str = "gps"
    tramos_semanticos: tuple[str, ...] = ()
    grupo_id: str = ""
    salida_destino: datetime | None = None
    calidad: str = ""
    # Cola causal anclada en la salida del origen (decisión de viaje).
    cola_cd_60_salida: int = 0


@dataclass(frozen=True)
class LoadReport:
    """Conteos de la carga. ``discarded_range`` ya NO incluye duraciones largas:
    solo integridad (cronología invertida o duración bajo la resolución)."""

    rows_csv: int
    rows_used: int
    discarded_parse: int
    discarded_range: int
    anonymized: bool
    exclusion_reasons: dict[str, int] = field(default_factory=dict)
    retained_long: dict[str, int] = field(default_factory=dict)


def parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def _first(row: Mapping[str, Any], *names: str, default: Any = "") -> Any:
    for name in names:
        value = row.get(name)
        if value is not None and str(value).strip() != "":
            return value
    return default


def decision_instant(rec: TripRecord, target: str) -> datetime:
    """Instante en que se predice ``target``: toda feature debe ser <= a él."""
    if target not in TARGETS:
        raise ValueError(f"target desconocido: {target}")
    return rec.salida_origen if target == "viaje_min" else rec.llegada_destino


def add_queue_features(records: Sequence[TripRecord], window_minutes: int = 60) -> list[TripRecord]:
    """Devuelve registros con las dos colas causales; O(n log n + n·k).

    Para cada fila y cada instante de decisión ``t`` (salida del origen para
    viaje, llegada al destino para estadía) cuenta patentes seudonimizadas
    distintas con llegada al mismo destino en ``[t - w, t)``. Se excluye toda
    fila del camión focal (no solo la fila focal): la propia entidad no cuenta.
    Solo entran llegadas estrictamente anteriores a ``t``.
    """
    if window_minutes < 0:
        raise ValueError("window_minutes debe ser >= 0")
    by_destination: dict[str, list[tuple[datetime, str]]] = {}
    for rec in records:
        by_destination.setdefault(rec.destino, []).append((rec.llegada_destino, rec.camion))
    arrivals: dict[str, list[tuple[datetime, str]]] = {}
    times: dict[str, list[datetime]] = {}
    for destination, items in by_destination.items():
        items.sort(key=lambda item: item[0])
        arrivals[destination] = items
        times[destination] = [item[0] for item in items]
    delta = timedelta(minutes=window_minutes)

    def count(rec: TripRecord, instant: datetime) -> int:
        moments = times[rec.destino]
        lo = bisect_left(moments, instant - delta)
        hi = bisect_left(moments, instant)  # excluye llegadas en t o después
        return len({
            truck for _, truck in arrivals[rec.destino][lo:hi] if truck != rec.camion
        })

    return [
        replace(
            rec,
            cola_cd_60=count(rec, decision_instant(rec, "estadia_min")),
            cola_cd_60_salida=count(rec, decision_instant(rec, "viaje_min")),
        )
        for rec in records
    ]


def _retained_long(counter: Counter[str], target: str, value: float) -> None:
    for threshold in UMBRALES_LARGOS_REPORTE_MIN:
        if value > threshold:
            counter[f"{target}>{threshold:g}"] += 1


def load_trips_csv(
    path: str | Path,
    *,
    anonymize: bool = False,
    min_minutes: float = MIN_RESOLUCION_MIN,
) -> tuple[list[TripRecord], LoadReport]:
    """Carga el CSV genérico y acepta aliases de la fuente GPS histórica.

    ``viaje_min``: tramo_min; ``estadia_min``: permanencia_min. Las filas se
    ordenan por salida para que todos los cortes posteriores sean temporales.
    Ninguna fila cruda se incluye en logs, excepciones o metadatos.

    No hay tope superior: el antiguo ``max_minutes=1440`` borraba en silencio
    las estadías largas válidas. ``min_minutes`` es la resolución de medición.
    """
    anon = None
    if anonymize:
        # Import perezoso: features/modelos pueden funcionar sin el proyecto Django.
        from apps.core.anon import Anon

        anon = Anon()
    records: list[TripRecord] = []
    bad = out_of_range = rows_csv = 0
    reasons: Counter[str] = Counter()
    retained: Counter[str] = Counter()
    with Path(path).open(newline="", encoding="utf-8-sig") as handle:
        for raw in csv.DictReader(handle):
            rows_csv += 1
            try:
                salida = parse_datetime(raw["salida_origen"])
                llegada = parse_datetime(raw["llegada_destino"])
                viaje = float(_first(raw, "viaje_min", "tramo_min"))
                estadia = float(_first(raw, "estadia_min", "permanencia_min"))
                origen = str(_first(raw, "origen", default="?")).strip()
                destino = str(_first(raw, "destino", "nodo", default="?")).strip()
                patente = str(_first(raw, "patente", "camion", "vehiculo", "imei", default="?"))
                conductor = str(_first(raw, "conductor", "conductor_pseudo", default="?"))
            except (KeyError, TypeError, ValueError, OverflowError):
                bad += 1
                reasons["no_parseable"] += 1
                continue
            # Solo integridad. Ninguna rama mira si la duración es "demasiado larga".
            if not (math.isfinite(viaje) and math.isfinite(estadia)):
                bad += 1
                reasons["no_finito"] += 1
                continue
            try:
                inverted = llegada < salida
            except TypeError:  # mezcla de fechas con y sin zona horaria
                bad += 1
                reasons["zona_horaria_mixta"] += 1
                continue
            if inverted:
                out_of_range += 1
                reasons["cronologia_invertida"] += 1
                continue
            if viaje < min_minutes or estadia < min_minutes:
                out_of_range += 1
                reasons["bajo_resolucion"] += 1
                continue
            _retained_long(retained, "viaje_min", viaje)
            _retained_long(retained, "estadia_min", estadia)
            if anon is not None:
                origen = anon.pseudonym_cd(origen)
                destino = anon.pseudonym_cd(destino)
                patente = anon.pseudonym_patente(patente)
                conductor = anon.pseudonym_driver(conductor)
            records.append(TripRecord(
                origen=origen,
                destino=destino,
                tipo_destino=str(_first(raw, "tipo_destino", "tipo_nodo", default="?")).strip(),
                origen_tipo=str(_first(raw, "origen_tipo", default="?")).strip(),
                camion=patente,
                conductor=conductor,
                salida_origen=salida,
                llegada_destino=llegada,
                viaje_min=viaje,
                estadia_min=estadia,
            ))
    records = [
        replace(
            rec,
            fuente="gps",
            tramos_semanticos=("viaje_al_cd", "estadia_cd"),
            grupo_id=f"G{idx:08d}",
        )
        for idx, rec in enumerate(records, start=1)
    ]
    records.sort(key=lambda rec: (rec.salida_origen, rec.llegada_destino))
    records = add_queue_features(records)
    return records, LoadReport(
        rows_csv, len(records), bad, out_of_range, anonymize,
        exclusion_reasons=dict(sorted(reasons.items())),
        retained_long=dict(sorted(retained.items())),
    )


class FeatureEncoder:
    """Códigos categóricos estables y serializables; 0=categoría desconocida."""

    def __init__(self, mappings: Mapping[str, Mapping[str, int]] | None = None):
        self.mappings: dict[str, dict[str, int]] = {
            name: dict((mappings or {}).get(name, {})) for name in CATEGORICAL_FEATURES
        }

    def fit(self, records: Iterable[TripRecord]) -> "FeatureEncoder":
        values: dict[str, set[str]] = {name: set() for name in CATEGORICAL_FEATURES}
        for rec in records:
            for name in CATEGORICAL_FEATURES:
                values[name].add(str(getattr(rec, name)))
        self.mappings = {
            name: {value: code for code, value in enumerate(sorted(values[name]), start=1)}
            for name in CATEGORICAL_FEATURES
        }
        return self

    def raw_mapping(self, rec: TripRecord, target: str) -> dict[str, Any]:
        instant = decision_instant(rec, target)
        # Cada target lee la cola anclada en SU instante de decisión: para viaje
        # la llegada todavía no ocurrió, así que no puede anclar ninguna feature.
        queue = rec.cola_cd_60_salida if target == "viaje_min" else rec.cola_cd_60
        return {
            **{name: getattr(rec, name) for name in CATEGORICAL_FEATURES},
            "hora": instant.hour + instant.minute / 60.0 + instant.second / 3600.0,
            "dia_semana": instant.weekday(),
            "cola_cd_60": queue,
        }

    def vector(self, values: Mapping[str, Any]) -> list[float]:
        row: list[float] = []
        for name in CATEGORICAL_FEATURES:
            raw = str(values.get(name, "") or "")
            row.append(float(self.mappings[name].get(raw, 0)))
        for name in NUMERIC_FEATURES:
            value = values.get(name, 0.0)
            try:
                row.append(float(value if value is not None else 0.0))
            except (TypeError, ValueError):
                row.append(0.0)
        return row

    def matrix(self, records: Sequence[TripRecord], target: str) -> np.ndarray:
        if not records:
            return np.empty((0, len(FEATURE_NAMES)), dtype=np.float64)
        return np.asarray(
            [self.vector(self.raw_mapping(rec, target)) for rec in records], dtype=np.float64
        )

    def to_dict(self) -> dict[str, dict[str, int]]:
        return {name: dict(self.mappings[name]) for name in CATEGORICAL_FEATURES}

    @classmethod
    def from_dict(cls, data: Mapping[str, Mapping[str, int]]) -> "FeatureEncoder":
        return cls(data)
