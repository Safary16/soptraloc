from __future__ import annotations

import csv
import os
from pathlib import Path

from apps.ml.multisource import (
    DestinationResolver,
    ServiceSource,
    load_multisource,
    load_unified_csv,
    normalize_truck_text,
    write_unified_csv,
)


def _write(path: Path, fields: list[str], rows: list[dict[str, object]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def _fixtures(tmp_path: Path) -> tuple[Path, Path]:
    dictionary = tmp_path / "dictionary.csv"
    _write(
        dictionary,
        ["nombre_crudo_planilla", "gids", "nombre_geocerca", "metodo", "confianza", "volumen", "volumen_dic", "viajes_gps"],
        [{"nombre_crudo_planilla": "ADMIN UNO", "gids": "G1", "nombre_geocerca": "GEO UNO", "metodo": "sintetico", "confianza": 1.0, "volumen": 1, "volumen_dic": 1, "viajes_gps": 1}],
    )
    gps = tmp_path / "gps.csv"
    _write(
        gps,
        ["origen", "destino", "tipo_destino", "patente", "origen_tipo", "salida_origen", "llegada_destino", "salida_destino", "tramo_min", "permanencia_min"],
        [{"origen": "ORIGEN", "destino": "GEO UNO", "tipo_destino": "cd", "patente": "PT-SYN", "origen_tipo": "hub", "salida_origen": "2026-01-01 08:00:00", "llegada_destino": "2026-01-01 08:30:20", "salida_destino": "2026-01-01 09:10:20", "tramo_min": 30.333, "permanencia_min": 40.0}],
    )
    return gps, dictionary


def test_multisource_identity_deduplication_and_private_round_trip(tmp_path: Path) -> None:
    gps, dictionary = _fixtures(tmp_path)
    service = tmp_path / "service.csv"
    _write(
        service,
        ["destino_pseudo", "patente_pseudo", "conductor_pseudo", "salida_origen", "llegada_cd", "salida_cd", "viaje_min", "estadia_cd_min", "calidad_match"],
        [{"destino_pseudo": "ADMIN UNO", "patente_pseudo": "PT-SYN", "conductor_pseudo": "DRV-NO-COMPARTIDO", "salida_origen": "", "llegada_cd": "2026-01-01 08:30", "salida_cd": "2026-01-01 09:10", "viaje_min": "", "estadia_cd_min": 40.0, "calidad_match": "sintetico"}],
    )
    records, report = load_multisource(
        gps,
        [ServiceSource("servicio_reciente", "single", service)],
        dictionary,
        anonymize=False,
        pseudonym=lambda value: value,
    )
    assert len(records) == 1
    rec = records[0]
    assert rec.fuente == "servicio_reciente"
    assert rec.destino == "GEO UNO"
    assert rec.viaje_min == 30.333  # target ausente heredado del mismo evento
    assert rec.estadia_min == 40.0
    assert rec.conductor == ""
    assert report["deduplication"]["eventos_duplicados"] == 1
    assert report["deduplication"]["estadias_duplicadas"] == 1
    assert report["deduplication"]["targets_heredados"] == 1
    output = tmp_path / "private" / "unified.csv"
    written = write_unified_csv(records, output)
    assert written["rows_long"] == 2
    assert oct(os.stat(output).st_mode & 0o777) == "0o600"
    loaded = load_unified_csv(output)
    assert len(loaded) == 1
    assert loaded[0].viaje_min == rec.viaje_min
    assert loaded[0].estadia_min == rec.estadia_min
    assert {row["tramo_semantico"] for row in csv.DictReader(output.open())} == {"viaje_al_cd", "estadia_cd"}


def test_bileg_source_emits_three_semantic_observations(tmp_path: Path) -> None:
    gps, dictionary = _fixtures(tmp_path)
    service = tmp_path / "bileg.csv"
    _write(
        service,
        ["destino_pseudo", "patente_tr1_pseudo", "patente_tr2_pseudo", "salida_origen", "llegada_santiago", "llegada_cd", "salida_cd", "tramo1_min", "tramo2_min", "estadia_cd_min", "calidad"],
        [{"destino_pseudo": "ADMIN UNO", "patente_tr1_pseudo": "PT-A", "patente_tr2_pseudo": "PT-B", "salida_origen": "2025-01-01 00:00", "llegada_santiago": "2025-01-01 02:00", "llegada_cd": "2025-01-01 02:30", "salida_cd": "2025-01-01 03:00", "tramo1_min": 120, "tramo2_min": 30, "estadia_cd_min": 30, "calidad": "sintetico"}],
    )
    records, _ = load_multisource(
        gps, [ServiceSource("servicio_historico", "bi", service)], dictionary,
        anonymize=False, pseudonym=lambda value: value,
    )
    output = tmp_path / "unified.csv"
    write_unified_csv(records, output)
    rows = list(csv.DictReader(output.open()))
    historical = [row for row in rows if row["fuente"] == "servicio_historico"]
    assert len(historical) == 3
    assert {row["tramo_semantico"] for row in historical} == {"region_santiago", "viaje_al_cd", "estadia_cd"}


def test_truck_normalization_and_resolver_rejects_low_confidence(tmp_path: Path) -> None:
    assert normalize_truck_text("T000 (SYN123)") == "SYN123"
    dictionary = tmp_path / "low.csv"
    _write(
        dictionary,
        ["nombre_crudo_planilla", "nombre_geocerca", "confianza"],
        [{"nombre_crudo_planilla": "ADMIN", "nombre_geocerca": "GEO", "confianza": 0.2}],
    )
    resolver = DestinationResolver.from_csv(dictionary, pseudonym=lambda value: value)
    assert resolver.resolve("ADMIN") is None
