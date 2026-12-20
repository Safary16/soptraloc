from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pytest

from apps.ml.features import TripRecord, add_queue_features
from apps.ml.models import (
    ModelArtifact,
    TrainingOptions,
    evaluate_artifact,
    train_models,
)
from apps.ml.predictor import LightGBMPredictor
from apps.ml.registry import ModelRegistry
from sim.interfaces import TimePredictor, UncertainTimePredictor


OPTIONS = TrainingOptions(
    num_boost_round=180,
    early_stopping_rounds=25,
    num_leaves=15,
    min_data_in_leaf=8,
    num_threads=1,
    seed=19,
)


def synthetic_trips(n: int = 720) -> list[TripRecord]:
    """Generador acotado: no abre CSV, secretos ni archivos de datos reales."""
    rng = np.random.default_rng(20261219)
    start = datetime(2026, 1, 1, 6, 0)
    records = []
    for idx in range(n):
        salida = start + timedelta(hours=4 * idx)
        destination = idx % 4
        origin = idx % 3
        hour = salida.hour + salida.minute / 60.0
        queue = (idx // 3) % 5
        viaje = (
            28.0 + destination * 9.0 + origin * 3.0 + 1.4 * hour
            + 2.2 * queue + rng.normal(0.0, 9.0 + destination)
        )
        estadia = (
            35.0 + destination * 14.0 + 4.0 * queue
            + (10.0 if salida.weekday() >= 5 else 0.0) + rng.normal(0.0, 13.0)
        )
        viaje = max(2.0, viaje)
        estadia = max(2.0, estadia)
        records.append(TripRecord(
            origen=f"SYN-OR-{origin}",
            destino=f"SYN-CD-{destination}",
            tipo_destino="cd",
            origen_tipo="terminal" if origin == 0 else "hub",
            camion=f"SYN-PT-{idx % 12}",
            conductor=f"SYN-DRV-{idx % 8}",
            salida_origen=salida,
            llegada_destino=salida + timedelta(minutes=viaje),
            viaje_min=viaje,
            estadia_min=estadia,
            cola_cd_60=queue,
            cola_cd_60_salida=queue,
        ))
    return records


@pytest.fixture(scope="module")
def artifact() -> ModelArtifact:
    return train_models(synthetic_trips(), dataset_sha256="synthetic-v1", options=OPTIONS)


def test_training_reproducible(artifact: ModelArtifact) -> None:
    records = synthetic_trips()
    second = train_models(records, dataset_sha256="synthetic-v1", options=OPTIONS)
    test_rows = records[artifact.metadata["split"]["test_start_index"]:]
    for target in ("viaje_min", "estadia_min"):
        first_p50, first_p90 = artifact.predict_records(test_rows, target)
        second_p50, second_p90 = second.predict_records(test_rows, target)
        np.testing.assert_allclose(first_p50, second_p50, rtol=0.0, atol=1e-12)
        np.testing.assert_allclose(first_p90, second_p90, rtol=0.0, atol=1e-12)
        assert artifact.metadata["metrics"][target]["lightgbm"]["n"] == len(test_rows)


def test_p90_coverage_and_temporal_holdout(artifact: ModelArtifact) -> None:
    assert artifact.metadata["split"]["train_last_departure"] < artifact.metadata["split"]["test_first_departure"]
    for target in ("viaje_min", "estadia_min"):
        coverage = artifact.metadata["metrics"][target]["lightgbm"]["cobertura_p90_pct"]
        # Banda estadística amplia para no confundir azar sintético con regresión.
        assert 78.0 <= coverage <= 100.0
        assert artifact.metadata["metrics"][target]["baseline_tabla"]["mae_min"] > 0


def test_registry_round_trip_and_aliases(artifact: ModelArtifact, tmp_path) -> None:
    registry = ModelRegistry(tmp_path / "external-model-registry")
    first = registry.save(artifact, version="synthetic_v1", alias="challenger")
    # La puerta trasera a champion está cerrada (gobierno 20-12): ni promote ni save.
    with pytest.raises(PermissionError):
        registry.promote(first, "champion")
    with pytest.raises(PermissionError):
        registry.save(artifact, version="synthetic_v0", alias="champion")
    assert "synthetic_v0" not in registry.list_versions()
    loaded = registry.load(first)
    test_rows = synthetic_trips()[artifact.metadata["split"]["test_start_index"]:]
    for target in ("viaje_min", "estadia_min"):
        expected = artifact.predict_records(test_rows, target)
        actual = loaded.predict_records(test_rows, target)
        np.testing.assert_allclose(expected[0], actual[0], rtol=0.0, atol=1e-10)
        np.testing.assert_allclose(expected[1], actual[1], rtol=0.0, atol=1e-10)
    registry.save(artifact, version="synthetic_v2", alias="challenger")
    assert registry.current_champion() is None
    with pytest.raises(FileNotFoundError):
        registry.resolve("champion")
    assert registry.resolve("challenger") == "synthetic_v2"
    assert registry.list_versions() == ["synthetic_v1", "synthetic_v2"]
    assert all((tmp_path / "external-model-registry" / "versions" / first).iterdir())
    assert not list((tmp_path / "external-model-registry").rglob("*.csv"))


def test_predictor_satisfies_protocols(artifact: ModelArtifact) -> None:
    predictor = LightGBMPredictor(artifact)
    assert isinstance(predictor, TimePredictor)
    assert isinstance(predictor, UncertainTimePredictor)
    travel = {
        "leg": "carry", "origen": "SYN-OR-1", "destino": "SYN-CD-2",
        "tipo_nodo": "cd", "hora": 10.5, "dow": 2,
        "conductor": "SYN-DRV-3", "patente": "SYN-PT-4", "cola_cd_60": 2,
    }
    dwell = dict(travel, leg="dwell_D", origen=None, nodo="SYN-CD-2")
    for features in (travel, dwell):
        p50 = predictor.predict(features)
        sigma = predictor.predict_dist(features)[1]
        probability = predictor.probability_within_window(features, 90.0)
        assert np.isfinite(p50) and p50 >= 0.0
        assert np.isfinite(sigma) and sigma >= 0.0
        assert 0.0 <= probability <= 1.0
        p50_2, p90 = predictor.predict_quantiles(features)
        assert p90 >= p50_2 == p50


def test_queue_counts_only_past_arrivals_of_other_trucks() -> None:
    base = datetime(2026, 2, 1, 8, 0)

    def rec(truck: str, minute: int, destination: str = "SYN-CD") -> TripRecord:
        departure = base + timedelta(minutes=minute - 20)
        return TripRecord(
            origen="SYN-OR", destino=destination, tipo_destino="cd", origen_tipo="hub",
            camion=truck, conductor="SYN-DRV", salida_origen=departure,
            llegada_destino=base + timedelta(minutes=minute), viaje_min=20.0,
            estadia_min=30.0,
        )

    result = add_queue_features([
        rec("SYN-T1", 0), rec("SYN-T2", 30), rec("SYN-T3", 120), rec("SYN-T4", 15, "SYN-OTHER")
    ])
    # Estadía (t = llegada): T1 ya no cuenta a T2, que llegó DESPUÉS (la versión ±60 daba 1).
    assert [row.cola_cd_60 for row in result] == [0, 1, 0, 0]
    # Viaje (t = salida, 20 min antes): T2 sale a los 10 y T1 llegó a los 0 -> 1.
    assert [row.cola_cd_60_salida for row in result] == [0, 1, 0, 0]


def test_eval_holdout_and_reliability(artifact: ModelArtifact) -> None:
    result = evaluate_artifact(artifact, synthetic_trips(), test_only=True)
    for target in ("viaje_min", "estadia_min"):
        table = result[target]["calibracion_30min"]
        assert table["n"] == artifact.metadata["split"]["test"]
        assert sum(row["n"] for row in table["bins"]) == table["n"]
        assert 0.0 <= table["brier"] <= 1.0
