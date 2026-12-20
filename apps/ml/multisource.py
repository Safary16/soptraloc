"""Unificación privada de observaciones GPS y servicios.

Los archivos de servicios ya contienen seudónimos. El diccionario externo se
lee solo para traducir el seudónimo del destino administrativo al seudónimo de
la geocerca usada por GPS. Nunca se escriben nombres crudos en la salida.
"""
from __future__ import annotations

import csv
import math
import os
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from .features import (
    MIN_RESOLUCION_MIN,
    UMBRALES_LARGOS_REPORTE_MIN,
    TripRecord,
    add_queue_features,
    load_trips_csv,
    parse_datetime,
)

Pseudonym = Callable[[str], str]
SERVICE_FORMATS = {"single", "bi"}


@dataclass(frozen=True)
class ServiceSource:
    label: str
    format: str
    path: str | Path

    def __post_init__(self) -> None:
        if not self.label or any(ch in self.label for ch in ":,/\\\n\r\t"):
            raise ValueError("etiqueta de fuente inválida")
        if self.format not in SERVICE_FORMATS:
            raise ValueError(f"formato de servicio no soportado: {self.format}")


class DestinationResolver:
    """Mapa destino administrativo seudonimizado -> geocerca seudonimizada."""

    def __init__(self, entries: Mapping[str, tuple[str, float]], ambiguous_count: int = 0):
        self.entries = dict(entries)
        self.ambiguous_count = int(ambiguous_count)

    @classmethod
    def from_csv(
        cls, path: str | Path, *, pseudonym: Pseudonym | None = None
    ) -> "DestinationResolver":
        if pseudonym is None:
            from apps.core.anon import Anon

            pseudonym = Anon().pseudonym_cd
        candidates: dict[str, set[tuple[str, float]]] = defaultdict(set)
        with Path(path).open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                geocerca = str(row.get("nombre_geocerca") or "").strip()
                if not geocerca:
                    continue
                # Una identidad administrativa ambigua no se resuelve por orden de fila.
                administrative = pseudonym(str(row["nombre_crudo_planilla"]))
                confidence = float(row.get("confianza") or 0.0)
                candidates[administrative].add((pseudonym(geocerca), confidence))
        unambiguous = {
            key: values for key, values in candidates.items()
            if len({value[0] for value in values}) == 1
        }
        ambiguous_count = len(candidates) - len(unambiguous)
        # Sin evidencia para desambiguar, excluir es más seguro que elegir por orden.
        return cls(
            {key: max(values, key=lambda value: value[1]) for key, values in unambiguous.items()},
            ambiguous_count=ambiguous_count,
        )

    def resolve(self, administrative_pseudo: str, min_confidence: float = 0.8) -> str | None:
        entry = self.entries.get(administrative_pseudo)
        if entry is None or entry[1] < min_confidence:
            return None
        return entry[0]


def normalize_truck_text(value: Any) -> str:
    """Canonicaliza ``externo (INTERNO)`` antes de seudonimizar una patente."""
    text = str(value or "").strip().upper().replace(" ", "")
    match = re.search(r"\(([A-Z0-9]+)\)", text)
    return match.group(1) if match else re.sub(r"[^A-Z0-9]", "", text)


def _rows(path: str | Path) -> Iterable[dict[str, str]]:
    with Path(path).open(encoding="utf-8-sig", newline="") as handle:
        yield from csv.DictReader(handle)


def _optional_datetime(value: Any) -> datetime | None:
    if value is None or not str(value).strip():
        return None
    return parse_datetime(value)


def _optional_float(value: Any, stats: Counter[str] | None = None, name: str = "target") -> float | None:
    """Duración opcional. Sin tope superior: una estadía larga válida se conserva.

    Solo devuelve ``None`` por vacío o por integridad (no finita, bajo la
    resolución de medición), y en ese caso lo cuenta en ``stats``. Antes,
    todo valor fuera de [1, 1440] desaparecía como "target ausente" sin rastro.
    """
    if value is None or not str(value).strip():
        return None
    number = float(value)
    counter = stats if stats is not None else Counter()
    if not math.isfinite(number):
        counter[f"{name}_no_finito"] += 1
        return None
    if number < MIN_RESOLUCION_MIN:
        counter[f"{name}_bajo_resolucion"] += 1
        return None
    return number


def _types_by_destination(records: Sequence[TripRecord]) -> dict[str, str]:
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for rec in records:
        counts[rec.destino][rec.tipo_destino] += 1
    return {key: counts[key].most_common(1)[0][0] for key in counts}


def _service_record(
    row: Mapping[str, Any],
    *,
    resolver: DestinationResolver,
    destination_types: Mapping[str, str],
    stats: Counter[str],
    source: str,
    origin: str,
    origin_type: str,
    truck: str,
    departure: datetime | None,
    arrival: datetime | None,
    travel: float | None,
    dwell: float | None,
    departure_cd: datetime | None,
    quality: str,
) -> TripRecord | None:
    administrative = str(row.get("destino_pseudo") or "")
    destination = resolver.resolve(administrative)
    if destination is None:
        stats["discarded_destination"] += 1
        return None
    if arrival is None or (travel is None and dwell is None):
        stats["discarded_missing_target"] += 1
        return None
    if travel is not None and (departure is None or arrival < departure):
        stats["discarded_chronology"] += 1
        return None
    if dwell is not None and departure_cd is not None and departure_cd < arrival:
        stats["discarded_chronology"] += 1
        return None
    # La identidad del conductor no es portable entre las fuentes disponibles.
    semantics = []
    if travel is not None:
        semantics.append("region_santiago" if origin_type == "region" else "viaje_al_cd")
    if dwell is not None:
        semantics.append("estadia_cd")
    return TripRecord(
        origen=origin,
        destino=destination,
        tipo_destino=destination_types.get(destination, "?"),
        origen_tipo=origin_type,
        camion=truck,
        conductor="",
        salida_origen=departure or arrival,
        llegada_destino=arrival,
        viaje_min=travel,
        estadia_min=dwell,
        fuente=source,
        tramos_semanticos=tuple(semantics),
        salida_destino=departure_cd,
        calidad=quality,
    )


def _load_single(
    source: ServiceSource,
    resolver: DestinationResolver,
    destination_types: Mapping[str, str],
) -> tuple[list[TripRecord], Counter[str]]:
    stats: Counter[str] = Counter()
    records = []
    for row in _rows(source.path):
        stats["rows_input"] += 1
        if resolver.resolve(str(row.get("destino_pseudo") or "")) is not None:
            stats["mapped_geocerca"] += 1
        try:
            arrival = _optional_datetime(row.get("llegada_cd"))
            travel = _optional_float(row.get("viaje_min"), stats, "viaje_min")
            dwell = _optional_float(row.get("estadia_cd_min"), stats, "estadia_min")
            rec = _service_record(
                row,
                resolver=resolver,
                destination_types=destination_types,
                stats=stats,
                source=source.label,
                origin="SERVICIO",
                origin_type="desconocido",
                truck=str(row.get("patente_pseudo") or ""),
                departure=_optional_datetime(row.get("salida_origen")),
                arrival=arrival,
                travel=travel,
                dwell=dwell,
                departure_cd=_optional_datetime(row.get("salida_cd")),
                quality=str(row.get("calidad_match") or ""),
            )
        except (TypeError, ValueError, OverflowError):
            stats["discarded_parse"] += 1
            continue
        if rec is not None:
            records.append(rec)
    stats["records"] = len(records)
    return records, stats


def _load_bi(
    source: ServiceSource,
    resolver: DestinationResolver,
    destination_types: Mapping[str, str],
) -> tuple[list[TripRecord], Counter[str]]:
    stats: Counter[str] = Counter()
    records = []
    for row in _rows(source.path):
        stats["rows_input"] += 1
        if resolver.resolve(str(row.get("destino_pseudo") or "")) is not None:
            stats["mapped_geocerca"] += 1
        try:
            arrival_santiago = _optional_datetime(row.get("llegada_santiago"))
            arrival_cd = _optional_datetime(row.get("llegada_cd"))
            first = _optional_float(row.get("tramo1_min"), stats, "tramo1_min")
            second = _optional_float(row.get("tramo2_min"), stats, "tramo2_min")
            dwell = _optional_float(row.get("estadia_cd_min"), stats, "estadia_min")
            # Etapa regional: el destino administrativo se conserva como contexto
            # del servicio; origen_tipo distingue su semántica de la etapa al CD.
            regional = _service_record(
                row,
                resolver=resolver,
                destination_types=destination_types,
                stats=stats,
                source=source.label,
                origin="REGION",
                origin_type="region",
                truck=str(row.get("patente_tr1_pseudo") or ""),
                departure=_optional_datetime(row.get("salida_origen")),
                arrival=arrival_santiago,
                travel=first,
                dwell=None,
                departure_cd=None,
                quality=str(row.get("calidad") or ""),
            )
            if regional is not None:
                records.append(regional)
            second_departure = arrival_cd - timedelta(minutes=second) if arrival_cd and second else None
            truck2 = str(row.get("patente_tr2_pseudo") or row.get("patente_tr1_pseudo") or "")
            urban = _service_record(
                row,
                resolver=resolver,
                destination_types=destination_types,
                stats=stats,
                source=source.label,
                origin="SANTIAGO",
                origin_type="santiago",
                truck=truck2,
                departure=second_departure,
                arrival=arrival_cd,
                travel=second,
                dwell=dwell,
                departure_cd=_optional_datetime(row.get("salida_cd")),
                quality=str(row.get("calidad") or ""),
            )
            if urban is not None:
                records.append(urban)
        except (TypeError, ValueError, OverflowError):
            stats["discarded_parse"] += 1
            continue
    stats["records"] = len(records)
    return records, stats


def _deduplicate_gps(
    gps: Sequence[TripRecord], services: Sequence[TripRecord]
) -> tuple[list[TripRecord], list[TripRecord], dict[str, int]]:
    """Prefiere el registro de servicio cuando es la misma observación GPS.

    La llegada de servicios puede estar redondeada al minuto. Se exige igualdad
    de camión y geocerca, llegada a <=90 s y al menos una duración a <=1 min.
    Targets ausentes en servicio se heredan del mismo evento GPS.
    """
    index: dict[tuple[str, str], list[int]] = defaultdict(list)
    for idx, rec in enumerate(gps):
        index[(rec.camion, rec.destino)].append(idx)
    used: set[int] = set()
    stats = {"eventos_duplicados": 0, "viajes_duplicados": 0, "estadias_duplicadas": 0, "targets_heredados": 0}
    enriched = []
    for service in services:
        best: tuple[float, int] | None = None
        for idx in index.get((service.camion, service.destino), []):
            if idx in used:
                continue
            candidate = gps[idx]
            seconds = abs((candidate.llegada_destino - service.llegada_destino).total_seconds())
            if seconds > 90.0:
                continue
            matches = []
            for target in ("viaje_min", "estadia_min"):
                left = getattr(service, target)
                right = getattr(candidate, target)
                if left is not None and right is not None and abs(left - right) <= 1.0:
                    matches.append(target)
            if not matches:
                continue
            score = seconds + sum(abs(getattr(service, t) - getattr(candidate, t)) for t in matches)
            if best is None or score < best[0]:
                best = (score, idx)
        if best is None:
            enriched.append(service)
            continue
        idx = best[1]
        candidate = gps[idx]
        used.add(idx)
        stats["eventos_duplicados"] += 1
        updates: dict[str, Any] = {}
        for target, counter in (("viaje_min", "viajes_duplicados"), ("estadia_min", "estadias_duplicadas")):
            left, right = getattr(service, target), getattr(candidate, target)
            if left is not None and right is not None and abs(left - right) <= 1.0:
                stats[counter] += 1
            if left is None and right is not None:
                updates[target] = right
                stats["targets_heredados"] += 1
        if service.viaje_min is None and candidate.viaje_min is not None:
            updates.update(salida_origen=candidate.salida_origen, origen=candidate.origen, origen_tipo=candidate.origen_tipo)
        semantics = set(service.tramos_semanticos)
        if updates.get("viaje_min") is not None:
            semantics.add("viaje_al_cd")
        if updates.get("estadia_min") is not None:
            semantics.add("estadia_cd")
        updates["tramos_semanticos"] = tuple(name for name in ("region_santiago", "viaje_al_cd", "estadia_cd") if name in semantics)
        enriched.append(replace(service, **updates))
    remaining = [rec for idx, rec in enumerate(gps) if idx not in used]
    return remaining, enriched, stats


def load_multisource(
    gps_path: str | Path,
    services: Sequence[ServiceSource],
    destination_dictionary: str | Path,
    *,
    anonymize: bool = True,
    pseudonym: Pseudonym | None = None,
    deduplicate: bool = True,
    min_confidence: float = 0.8,
) -> tuple[list[TripRecord], dict[str, Any]]:
    """Carga, traduce identidades y devuelve registros ordenados con una cola común."""
    if not 0.0 <= min_confidence <= 1.0:
        raise ValueError("min_confidence fuera de rango")
    resolver = DestinationResolver.from_csv(destination_dictionary, pseudonym=pseudonym)
    if min_confidence != 0.8:
        resolver = DestinationResolver({
            key: value for key, value in resolver.entries.items() if value[1] >= min_confidence
        }, ambiguous_count=resolver.ambiguous_count)
        # Los valores filtrados conservan la protección del umbral estándar.
        resolver = DestinationResolver(
            {key: (value[0], 0.8) for key, value in resolver.entries.items()},
            ambiguous_count=resolver.ambiguous_count,
        )
    gps, gps_report = load_trips_csv(gps_path, anonymize=anonymize)
    gps = [replace(rec, conductor="") for rec in gps]
    destination_types = _types_by_destination(gps)
    gps_destinations = {rec.destino for rec in gps}
    source_reports: dict[str, Any] = {"gps": {**asdict(gps_report), "records": len(gps)}}
    service_records = []
    for source in services:
        if source.label == "gps":
            raise ValueError("la etiqueta gps está reservada")
        loader = _load_single if source.format == "single" else _load_bi
        loaded, stats = loader(source, resolver, destination_types)
        service_records.extend(loaded)
        mapped_to_gps = sum(rec.destino in gps_destinations for rec in loaded)
        source_reports[source.label] = {
            **dict(stats),
            "records_mapped_to_gps_destination": mapped_to_gps,
            "records_mapped_to_gps_destination_pct": round(100.0 * mapped_to_gps / max(len(loaded), 1), 2),
        }
    if deduplicate:
        gps, service_records, dedup_stats = _deduplicate_gps(gps, service_records)
    else:
        dedup_stats = {"eventos_duplicados": 0, "viajes_duplicados": 0, "estadias_duplicadas": 0, "targets_heredados": 0}
    records = sorted([*gps, *service_records], key=lambda rec: (rec.salida_origen, rec.llegada_destino))
    records = [replace(rec, grupo_id=f"R{idx:08d}") for idx, rec in enumerate(records, start=1)]
    records = add_queue_features(records)
    report = {
        "sources": source_reports,
        "deduplication": dedup_stats,
        "rows_records": len(records),
        "targets": {
            target: sum(getattr(rec, target) is not None for rec in records)
            for target in ("viaje_min", "estadia_min")
        },
        # Duraciones largas que quedan en el aprendizaje (antes se borraban >1440).
        "retained_long": {
            f"{target}>{threshold:g}": sum(
                getattr(rec, target) is not None and getattr(rec, target) > threshold
                for rec in records
            )
            for target in ("viaje_min", "estadia_min")
            for threshold in UMBRALES_LARGOS_REPORTE_MIN
        },
        "by_source": dict(Counter(rec.fuente for rec in records)),
        "driver_feature": "disabled: identities are not comparable across sources",
        "destination_ambiguous_excluded": resolver.ambiguous_count,
    }
    return records, report


def audit_source_identities(
    gps_path: str | Path,
    services: Sequence[ServiceSource],
    destination_dictionary: str | Path,
) -> dict[str, Any]:
    """Auditoría agregada de las filas originales, sin imprimir identificadores."""
    from apps.core.anon import Anon

    anon = Anon()
    resolver = DestinationResolver.from_csv(destination_dictionary, pseudonym=anon.pseudonym_cd)
    gps_destinations = set()
    gps_trucks = set()
    gps_driver_columns: set[str] = set()
    with Path(gps_path).open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        gps_driver_columns = {name for name in (reader.fieldnames or []) if "conductor" in name.lower() or "driver" in name.lower()}
        for row in reader:
            if row.get("destino"):
                gps_destinations.add(anon.pseudonym_cd(row["destino"]))
            if row.get("patente"):
                gps_trucks.add(anon.pseudonym_patente(normalize_truck_text(row["patente"])))
    report: dict[str, Any] = {
        "gps_driver_columns": sorted(gps_driver_columns),
        "destination_ambiguous_excluded": resolver.ambiguous_count,
        "sources": {},
    }
    driver_sets: dict[str, set[str]] = {}
    for source in services:
        stats: Counter[str] = Counter()
        trucks = set()
        drivers = set()
        truck_fields = ("patente_pseudo",) if source.format == "single" else ("patente_tr1_pseudo", "patente_tr2_pseudo")
        driver_fields = ("conductor_pseudo",) if source.format == "single" else ("conductor_tr1_pseudo", "conductor_tr2_pseudo")
        for row in _rows(source.path):
            stats["rows_input"] += 1
            administrative = str(row.get("destino_pseudo") or "")
            any_mapping = resolver.resolve(administrative, min_confidence=0.0)
            accepted = resolver.resolve(administrative, min_confidence=0.8)
            has_dwell = bool(str(row.get("estadia_cd_min") or "").strip())
            stats["with_estadia"] += has_dwell
            for mapping, prefix in ((any_mapping, "mapped"), (accepted, "accepted")):
                if mapping is not None:
                    stats[f"{prefix}_geocerca"] += 1
                if mapping in gps_destinations:
                    stats[f"{prefix}_gps_destination"] += 1
                    stats[f"with_estadia_{prefix}_gps_destination"] += has_dwell
            trucks.update(row[field] for field in truck_fields if row.get(field))
            drivers.update(row[field] for field in driver_fields if row.get(field))
        driver_sets[source.label] = drivers
        stats["trucks_unique"] = len(trucks)
        stats["trucks_intersection_gps"] = len(trucks & gps_trucks)
        stats["rows_with_gps_truck"] = sum(
            any(row.get(field) in gps_trucks for field in truck_fields) for row in _rows(source.path)
        )
        result = dict(stats)
        for numerator, denominator, name in (
            ("mapped_gps_destination", "rows_input", "mapped_to_gps_pct"),
            ("accepted_gps_destination", "rows_input", "accepted_to_gps_pct"),
            ("with_estadia_mapped_gps_destination", "with_estadia", "with_estadia_mapped_to_gps_pct"),
        ):
            result[name] = round(100.0 * stats[numerator] / max(stats[denominator], 1), 2)
        result["trucks_intersection_gps_pct"] = round(100.0 * stats["trucks_intersection_gps"] / max(len(trucks), 1), 2)
        report["sources"][source.label] = result
    labels = sorted(driver_sets)
    report["driver_unique_counts"] = {label: len(driver_sets[label]) for label in labels}
    report["driver_pairwise_intersections"] = {
        f"{left}|{right}": len(driver_sets[left] & driver_sets[right])
        for idx, left in enumerate(labels) for right in labels[idx + 1:]
    }
    report["driver_feature_allowed"] = False
    report["truck_normalization"] = "parenthesized canonical identifier before HMAC"
    return report


UNIFIED_COLUMNS = (
    "grupo_id", "fuente", "tramo_semantico", "target", "duracion_min",
    "fecha", "salida_origen", "llegada_destino", "salida_destino",
    "origen", "destino", "tipo_destino", "origen_tipo", "camion", "conductor", "calidad",
)


def write_unified_csv(records: Sequence[TripRecord], path: str | Path) -> dict[str, Any]:
    """Escribe una fila por target observado, sin valores administrativos crudos."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(destination.parent, 0o700)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    count = 0
    with temporary.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=UNIFIED_COLUMNS)
        writer.writeheader()
        for rec in sorted(records, key=lambda item: (item.salida_origen, item.llegada_destino, item.grupo_id)):
            for target, semantic in (("viaje_min", "viaje_al_cd"), ("estadia_min", "estadia_cd")):
                value = getattr(rec, target)
                if value is None:
                    continue
                if target == "viaje_min" and "region_santiago" in rec.tramos_semanticos:
                    semantic = "region_santiago"
                departure_cd = rec.salida_destino
                if target == "estadia_min" and departure_cd is None:
                    departure_cd = rec.llegada_destino + timedelta(minutes=value)
                writer.writerow({
                    "grupo_id": rec.grupo_id,
                    "fuente": rec.fuente,
                    "tramo_semantico": semantic,
                    "target": target,
                    "duracion_min": f"{value:.6f}",
                    "fecha": rec.llegada_destino.date().isoformat(),
                    "salida_origen": rec.salida_origen.isoformat(),
                    "llegada_destino": rec.llegada_destino.isoformat(),
                    "salida_destino": departure_cd.isoformat() if departure_cd else "",
                    "origen": rec.origen,
                    "destino": rec.destino,
                    "tipo_destino": rec.tipo_destino,
                    "origen_tipo": rec.origen_tipo,
                    "camion": rec.camion,
                    "conductor": "",
                    "calidad": rec.calidad,
                })
                count += 1
    os.chmod(temporary, 0o600)
    os.replace(temporary, destination)
    return {"path": str(destination), "rows_long": count, "records": len(records), "mode": "0600"}


def load_unified_csv(path: str | Path) -> list[TripRecord]:
    """Read-back de la tabla larga; no requiere clave ni datos crudos."""
    grouped: dict[str, dict[str, Any]] = {}
    for row in _rows(path):
        group = grouped.setdefault(row["grupo_id"], {"row": row, "targets": {}, "semantics": set()})
        group["targets"][row["target"]] = float(row["duracion_min"])
        group["semantics"].add(row["tramo_semantico"])
    records = []
    for group_id, item in grouped.items():
        row = item["row"]
        departure_cd = _optional_datetime(row["salida_destino"])
        records.append(TripRecord(
            origen=row["origen"], destino=row["destino"], tipo_destino=row["tipo_destino"],
            origen_tipo=row["origen_tipo"], camion=row["camion"], conductor="",
            salida_origen=parse_datetime(row["salida_origen"]),
            llegada_destino=parse_datetime(row["llegada_destino"]),
            viaje_min=item["targets"].get("viaje_min"), estadia_min=item["targets"].get("estadia_min"),
            fuente=row["fuente"], tramos_semanticos=tuple(sorted(item["semantics"])),
            grupo_id=group_id, salida_destino=departure_cd, calidad=row["calidad"],
        ))
    records.sort(key=lambda rec: (rec.salida_origen, rec.llegada_destino, rec.grupo_id))
    return add_queue_features(records)
