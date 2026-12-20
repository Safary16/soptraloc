"""Ingesta CSV y features auditable para ETA y estadía.

Los nombres de nodos y vehículos se reemplazan por seudónimos HMAC mediante
``apps.core.anon`` cuando ``anonymize=True``. El núcleo no importa Django.
La cola cuenta camiones distintos con llegada al mismo destino dentro de ±60
minutos (excluye la fila focal), usando únicamente los datos entregados.
"""
from __future__ import annotations

import csv
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, replace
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
    cola_cd_60: int = 0
    fuente: str = "gps"
    tramos_semanticos: tuple[str, ...] = ()
    grupo_id: str = ""
    salida_destino: datetime | None = None
    calidad: str = ""


@dataclass(frozen=True)
class LoadReport:
    rows_csv: int
    rows_used: int
    discarded_parse: int
    discarded_range: int
    anonymized: bool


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


def add_queue_features(records: Sequence[TripRecord], window_minutes: int = 60) -> list[TripRecord]:
    """Devuelve registros con ``cola_cd_60``; complejidad O(n·k), k=ventana local.

    Se agrupan llegadas por destino. Para cada servicio se cuentan patentes
    seudonimizadas distintas en el intervalo cerrado [llegada-w, llegada+w].
    El camión de la fila focal solo se excluye de esa fila, no de sus vecinos.
    """
    if window_minutes < 0:
        raise ValueError("window_minutes debe ser >= 0")
    by_destination: dict[str, list[int]] = {}
    for idx, rec in enumerate(records):
        by_destination.setdefault(rec.destino, []).append(idx)
    queues = [0] * len(records)
    delta = timedelta(minutes=window_minutes)
    for indices in by_destination.values():
        indices.sort(key=lambda i: records[i].llegada_destino)
        arrivals = [records[i].llegada_destino for i in indices]
        for focal in indices:
            rec = records[focal]
            lo = bisect_left(arrivals, rec.llegada_destino - delta)
            hi = bisect_right(arrivals, rec.llegada_destino + delta)
            trucks = {
                records[indices[pos]].camion
                for pos in range(lo, hi)
                if indices[pos] != focal
            }
            queues[focal] = len(trucks)
    return [replace(rec, cola_cd_60=queues[i]) for i, rec in enumerate(records)]


def load_trips_csv(
    path: str | Path,
    *,
    anonymize: bool = False,
    min_minutes: float = 1.0,
    max_minutes: float = 1440.0,
) -> tuple[list[TripRecord], LoadReport]:
    """Carga el CSV genérico y acepta aliases de la fuente GPS histórica.

    ``viaje_min``: tramo_min; ``estadia_min``: permanencia_min. Las filas se
    ordenan por salida para que todos los cortes posteriores sean temporales.
    Ninguna fila cruda se incluye en logs, excepciones o metadatos.
    """
    anon = None
    if anonymize:
        # Import perezoso: features/modelos pueden funcionar sin el proyecto Django.
        from apps.core.anon import Anon

        anon = Anon()
    records: list[TripRecord] = []
    bad = out_of_range = rows_csv = 0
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
                continue
            if not (
                min_minutes <= viaje <= max_minutes
                and min_minutes <= estadia <= max_minutes
                and llegada >= salida
            ):
                out_of_range += 1
                continue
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
    return records, LoadReport(rows_csv, len(records), bad, out_of_range, anonymize)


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
        if target not in TARGETS:
            raise ValueError(f"target desconocido: {target}")
        instant = rec.salida_origen if target == "viaje_min" else rec.llegada_destino
        return {
            **{name: getattr(rec, name) for name in CATEGORICAL_FEATURES},
            "hora": instant.hour + instant.minute / 60.0 + instant.second / 3600.0,
            "dia_semana": instant.weekday(),
            "cola_cd_60": rec.cola_cd_60,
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
