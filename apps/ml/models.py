"""Modelos LightGBM por cuantiles, split temporal y baseline jerárquico."""
from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence

import lightgbm as lgb
import numpy as np

from .calibration import WindowCalibrator
from .conformal import select_recency_options, weighted_conformal_offset
from .features import (
    CATEGORICAL_INDICES,
    FEATURE_NAMES,
    FEATURE_SPEC,
    TARGETS,
    FeatureEncoder,
    TripRecord,
    parse_datetime,
)

# Estrato de cola larga: post hoc (por duración REAL), solo descriptivo. Las
# filas del estrato siguen dentro de TODOS los scores globales; el estrato se
# reporta aparte para que el buen promedio no esconda su error.
UMBRAL_COLA_LARGA_MIN = 240.0


@dataclass(frozen=True)
class TrainingOptions:
    test_fraction: float = 0.20
    validation_fraction: float = 0.15
    num_boost_round: int = 1200
    early_stopping_rounds: int = 100
    learning_rate: float = 0.05
    num_leaves: int = 31
    min_data_in_leaf: int = 15
    num_threads: int = 2
    seed: int = 7


@dataclass(frozen=True)
class TemporalSplit:
    fit: int
    validation: int
    train_full: int
    test: int


@dataclass
class ModelArtifact:
    encoder: FeatureEncoder
    boosters: dict[str, lgb.Booster]
    calibrators: dict[str, WindowCalibrator]
    metadata: dict[str, Any]

    def predict_matrix(self, matrix: np.ndarray, target: str) -> tuple[np.ndarray, np.ndarray]:
        threads = int(self.metadata.get("training_options", {}).get("num_threads", 2))
        p50 = np.asarray(self.boosters[f"{target}:p50"].predict(matrix, num_threads=threads))
        p90 = np.asarray(self.boosters[f"{target}:p90"].predict(matrix, num_threads=threads))
        legacy = int(self.metadata.get("format_version", 1)) < 2
        if not legacy:
            p50 = np.maximum(0.0, p50)
        # Corrección conformal aditiva estimada EXCLUSIVAMENTE en validación.
        adjustment = float(self.metadata.get("quantile_adjustments_p90_min", {}).get(target, 0.0))
        base_p90 = p90 if legacy else np.maximum(p50, p90)
        p90 = base_p90 + adjustment
        # Repara el posible cruce de cuantiles sin alterar el P50 usado en MAE.
        return p50, np.maximum(p50, p90)

    def predict_records(self, records: Sequence[TripRecord], target: str) -> tuple[np.ndarray, np.ndarray]:
        return self.predict_matrix(self.encoder.matrix(records, target), target)

    def predict_mapping(self, values: Mapping[str, Any], target: str) -> tuple[float, float]:
        matrix = np.asarray([self.encoder.vector(values)], dtype=np.float64)
        p50, p90 = self.predict_matrix(matrix, target)
        return float(p50[0]), float(p90[0])


def temporal_split(n_rows: int, options: TrainingOptions) -> TemporalSplit:
    if n_rows < 20:
        raise ValueError("se requieren al menos 20 viajes válidos para split fit/val/test")
    if not (0.05 <= options.test_fraction <= 0.5):
        raise ValueError("test_fraction fuera de rango")
    n_test = max(1, int(round(n_rows * options.test_fraction)))
    train_full = n_rows - n_test
    n_val = max(1, int(round(train_full * options.validation_fraction)))
    fit = train_full - n_val
    if min(fit, n_val, n_test) < 1:
        raise ValueError("split temporal vacío")
    return TemporalSplit(fit=fit, validation=n_val, train_full=train_full, test=n_test)


def _split_at_cutoff(
    records: Sequence[TripRecord], options: TrainingOptions, holdout_start: str | datetime | None
) -> TemporalSplit:
    if holdout_start is None:
        return temporal_split(len(records), options)
    cutoff = parse_datetime(holdout_start)
    train_full = len(records)
    for idx, rec in enumerate(records):
        try:
            after = (rec.salida_origen, rec.llegada_destino) >= (cutoff, cutoff)
        except TypeError as exc:
            raise ValueError("holdout_start y registros deben compartir zona horaria") from exc
        if after:
            train_full = idx
            break
    n_val = max(1, int(round(train_full * options.validation_fraction)))
    fit = train_full - n_val
    test = len(records) - train_full
    if min(fit, n_val, test) < 1:
        raise ValueError("holdout_start produce split temporal vacío")
    return TemporalSplit(fit=fit, validation=n_val, train_full=train_full, test=test)


def _quantile(values: Sequence[float], q: float) -> float:
    ordered = sorted(map(float, values))
    if not ordered:
        raise ValueError("cuantil de secuencia vacía")
    position = (len(ordered) - 1) * q
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    fraction = position - lower
    return ordered[lower] * (1.0 - fraction) + ordered[upper] * fraction


class HierarchicalTableBaseline:
    """Mediana/cuantil empírico: ruta (n>=3) -> destino (n>=3) -> global."""

    def __init__(self, min_samples: int = 3):
        self.min_samples = min_samples
        self.global_values: list[float] = []
        self.route_values: dict[tuple[str, str], list[float]] = {}
        self.destination_values: dict[str, list[float]] = {}

    def fit(self, records: Sequence[TripRecord], target: str) -> "HierarchicalTableBaseline":
        self.global_values = [float(getattr(rec, target)) for rec in records if getattr(rec, target) is not None]
        if not self.global_values:
            raise ValueError(f"sin valores de entrenamiento para {target}")
        for rec in records:
            raw = getattr(rec, target)
            if raw is None:
                continue
            value = float(raw)
            self.route_values.setdefault((rec.origen, rec.destino), []).append(value)
            self.destination_values.setdefault(rec.destino, []).append(value)
        return self

    def predict(self, records: Sequence[TripRecord]) -> tuple[np.ndarray, np.ndarray, dict[str, int]]:
        level_counts = {"ruta": 0, "destino": 0, "global": 0}
        p50: list[float] = []
        p90: list[float] = []
        for rec in records:
            route = (rec.origen, rec.destino)
            if len(self.route_values.get(route, ())) >= self.min_samples:
                values = self.route_values[route]
                level_counts["ruta"] += 1
            elif len(self.destination_values.get(rec.destino, ())) >= self.min_samples:
                values = self.destination_values[rec.destino]
                level_counts["destino"] += 1
            else:
                values = self.global_values
                level_counts["global"] += 1
            p50.append(_quantile(values, 0.5))
            p90.append(_quantile(values, 0.9))
        return np.asarray(p50), np.asarray(p90), level_counts


def pinball_loss(actual: np.ndarray, quantile: np.ndarray, alpha: float) -> np.ndarray:
    """Pérdida cuantílica por fila (regla de puntaje propia para el cuantil alpha)."""
    diff = np.asarray(actual, dtype=np.float64) - np.asarray(quantile, dtype=np.float64)
    return np.maximum(alpha * diff, (alpha - 1.0) * diff)


def quantile_score(actual: np.ndarray, p50: np.ndarray, p90: np.ndarray) -> np.ndarray:
    """Pinball(0,5) + pinball(0,9) por fila: premia calibración Y nitidez.

    Una banda que solo "cubre" ensanchándose empeora este puntaje; por eso el
    gate lo usa en vez de la cobertura puntual.
    """
    return pinball_loss(actual, p50, 0.5) + pinball_loss(actual, p90, 0.9)


def regression_metrics(
    actual: Sequence[float], p50: Sequence[float], p90: Sequence[float]
) -> dict[str, float | int]:
    y = np.asarray(actual, dtype=np.float64)
    med = np.asarray(p50, dtype=np.float64)
    high = np.asarray(p90, dtype=np.float64)
    if y.ndim != 1 or y.shape != med.shape or y.shape != high.shape or not y.size:
        raise ValueError("actual/p50/p90 deben ser vectores no vacíos de igual largo")
    error = np.abs(y - med)
    return {
        "n": int(y.size),
        "mae_min": round(float(error.mean()), 3),
        "cobertura_p90_pct": round(float(np.mean(y <= high) * 100.0), 2),
        "dentro_15min_pct": round(float(np.mean(error <= 15.0) * 100.0), 2),
        "dentro_30min_pct": round(float(np.mean(error <= 30.0) * 100.0), 2),
        "pinball_p90": round(float(pinball_loss(y, high, 0.9).mean()), 4),
        "quantile_score": round(float(quantile_score(y, med, high).mean()), 4),
    }


def long_tail_strata(
    actual: Sequence[float],
    p50: Sequence[float],
    p90: Sequence[float],
    threshold_min: float = UMBRAL_COLA_LARGA_MIN,
) -> dict[str, Any]:
    """Estrato de anomalías largas reportado APARTE, nunca restado del global."""
    y = np.asarray(actual, dtype=np.float64)
    med = np.asarray(p50, dtype=np.float64)
    high = np.asarray(p90, dtype=np.float64)
    if y.shape != med.shape or y.shape != high.shape:
        raise ValueError("actual/p50/p90 deben tener igual largo")
    tail = y > threshold_min
    error = np.abs(y - med)
    total_error = float(error.sum())
    return {
        "umbral_min": threshold_min,
        "definicion": "post hoc por duración real; descriptivo, no es estrato ex ante",
        "global_incluye_cola_larga": True,
        "n_total": int(y.size),
        "n_cola_larga": int(tail.sum()),
        "pct_error_abs_en_cola_larga": (
            round(100.0 * float(error[tail].sum()) / total_error, 2) if total_error > 0 else 0.0
        ),
        "normal": regression_metrics(y[~tail], med[~tail], high[~tail]) if (~tail).any() else None,
        "cola_larga": regression_metrics(y[tail], med[tail], high[tail]) if tail.any() else None,
    }


def segmented_metrics(
    records: Sequence[TripRecord], p50: Sequence[float], p90: Sequence[float], target: str
) -> dict[str, dict[str, dict[str, float | int]]]:
    if target not in TARGETS:
        raise ValueError(f"target desconocido: {target}")
    actual_by_source: dict[str, list[float]] = {}
    p50_by_source: dict[str, list[float]] = {}
    p90_by_source: dict[str, list[float]] = {}
    actual_by_month: dict[str, list[float]] = {}
    p50_by_month: dict[str, list[float]] = {}
    p90_by_month: dict[str, list[float]] = {}
    for idx, rec in enumerate(records):
        for group, actuals, medians, highs in (
            (rec.fuente, actual_by_source, p50_by_source, p90_by_source),
            (rec.salida_origen.strftime("%Y-%m"), actual_by_month, p50_by_month, p90_by_month),
        ):
            actuals.setdefault(group, []).append(float(getattr(rec, target)))
            medians.setdefault(group, []).append(float(p50[idx]))
            highs.setdefault(group, []).append(float(p90[idx]))
    return {
        "por_fuente": {
            key: regression_metrics(actual_by_source[key], p50_by_source[key], p90_by_source[key])
            for key in sorted(actual_by_source)
        },
        "por_mes": {
            key: regression_metrics(actual_by_month[key], p50_by_month[key], p90_by_month[key])
            for key in sorted(actual_by_month)
        },
    }


def _params(options: TrainingOptions, alpha: float) -> dict[str, Any]:
    return {
        "objective": "quantile", "alpha": alpha,
        "learning_rate": options.learning_rate, "num_leaves": options.num_leaves,
        "min_data_in_leaf": options.min_data_in_leaf, "feature_fraction": 0.9,
        "bagging_fraction": 0.8, "bagging_freq": 1, "lambda_l2": 1.0,
        "cat_smooth": 10, "cat_l2": 10, "max_cat_to_onehot": 4,
        "num_threads": options.num_threads, "verbose": -1, "seed": options.seed,
        "deterministic": True, "force_row_wise": True,
    }


def _dataset(X: np.ndarray, y: np.ndarray, reference: lgb.Dataset | None = None) -> lgb.Dataset:
    return lgb.Dataset(
        X, y, feature_name=list(FEATURE_NAMES), categorical_feature=list(CATEGORICAL_INDICES),
        reference=reference, free_raw_data=False,
    )


def _target_indices(records: Sequence[TripRecord], target: str) -> np.ndarray:
    indices = []
    for idx, rec in enumerate(records):
        value = getattr(rec, target)
        if value is not None and math.isfinite(float(value)):
            indices.append(idx)
    return np.asarray(indices, dtype=np.int64)


def _prediction_times(records: Sequence[TripRecord], indices: np.ndarray, target: str) -> list[datetime]:
    return [records[int(idx)].salida_origen if target == "viaje_min" else records[int(idx)].llegada_destino for idx in indices]


def train_models(
    records: Sequence[TripRecord],
    *,
    dataset_sha256: str = "synthetic",
    options: TrainingOptions | None = None,
    holdout_start: str | datetime | None = None,
    recency_conformal: bool = False,
) -> ModelArtifact:
    """Entrena cuatro modelos; validación calibra y test queda intocable."""
    options = options or TrainingOptions()
    ordered = sorted(records, key=lambda rec: (rec.salida_origen, rec.llegada_destino, rec.grupo_id))
    if any(rec.viaje_min is None and rec.estadia_min is None for rec in ordered):
        raise ValueError("hay registros sin ningún target")
    split = _split_at_cutoff(ordered, options, holdout_start)
    encoder = FeatureEncoder().fit(ordered)
    train_rows = ordered[:split.train_full]
    boosters: dict[str, lgb.Booster] = {}
    calibrators: dict[str, WindowCalibrator] = {}
    quantile_adjustments_p90: dict[str, float] = {}
    conformal_reports: dict[str, Any] = {}
    target_reports: dict[str, Any] = {}
    started = time.perf_counter()

    for target in TARGETS:
        target_start = time.perf_counter()
        X = encoder.matrix(ordered, target)
        available = _target_indices(ordered, target)
        y_available = np.asarray([getattr(ordered[int(idx)], target) for idx in available], dtype=np.float64)
        fit_idx = available[available < split.fit]
        val_idx = available[(available >= split.fit) & (available < split.train_full)]
        train_idx = available[available < split.train_full]
        test_idx = available[available >= split.train_full]
        if min(len(fit_idx), len(val_idx), len(test_idx)) < 1:
            raise ValueError(f"split temporal vacío para {target}")
        val_positions = np.searchsorted(available, val_idx)
        test_positions = np.searchsorted(available, test_idx)
        quantile_models: dict[str, lgb.Booster] = {}
        timing: dict[str, float] = {}
        trees: dict[str, int] = {}
        val_predictions: dict[str, np.ndarray] = {}
        for alpha, name in ((0.5, "p50"), (0.9, "p90")):
            t0 = time.perf_counter()
            dfit = _dataset(X[fit_idx], y_available[np.searchsorted(available, fit_idx)])
            dval = _dataset(X[val_idx], y_available[val_positions], reference=dfit)
            early = lgb.train(
                _params(options, alpha), dfit, num_boost_round=options.num_boost_round,
                valid_sets=[dval],
                callbacks=[lgb.early_stopping(options.early_stopping_rounds, verbose=False)],
            )
            best_iteration = max(1, early.best_iteration)
            val_predictions[name] = np.maximum(0.0, np.asarray(early.predict(
                X[val_idx], num_threads=options.num_threads
            )))
            dtrain = _dataset(X[train_idx], y_available[np.searchsorted(available, train_idx)])
            final = lgb.train(_params(options, alpha), dtrain, num_boost_round=best_iteration)
            timing[name] = round(time.perf_counter() - t0, 3)
            trees[name] = final.num_trees()
            quantile_models[name] = final
            boosters[f"{target}:{name}"] = final
        val_p50 = val_predictions["p50"]
        val_p90 = np.maximum(val_p50, val_predictions["p90"])
        y_val = y_available[val_positions]
        calibrator = WindowCalibrator.fit(y_val, val_p50)
        calibrators[target] = calibrator
        val_times = _prediction_times(ordered, val_idx, target)
        if recency_conformal:
            selected, selection_report = select_recency_options(y_val, val_p90, val_times)
            p90_offset, offset_report = weighted_conformal_offset(y_val, val_p90, val_times, selected)
            conformal_reports[target] = {"method": "recency_weighted", **selection_report, "final": offset_report}
        else:
            level = min(1.0, math.ceil((len(val_p90) + 1) * 0.9) / len(val_p90))
            p90_offset = _quantile((y_val - val_p90).tolist(), level)
            conformal_reports[target] = {"method": "unweighted_temporal", "level": level, "n_used": len(val_p90)}
        quantile_adjustments_p90[target] = float(p90_offset)
        test_records = [ordered[int(idx)] for idx in test_idx]
        y_test = y_available[test_positions]
        p50 = np.maximum(0.0, np.asarray(quantile_models["p50"].predict(
            X[test_idx], num_threads=options.num_threads
        )))
        base_p90 = np.maximum(p50, np.asarray(quantile_models["p90"].predict(
            X[test_idx], num_threads=options.num_threads
        )))
        p90 = np.maximum(p50, base_p90 + p90_offset)
        baseline = HierarchicalTableBaseline().fit(train_rows, target)
        b50, b90, baseline_levels = baseline.predict(test_records)
        model_metrics = regression_metrics(y_test, p50, p90)
        baseline_metrics = regression_metrics(y_test, b50, b90)
        improvement = 100.0 * (
            float(baseline_metrics["mae_min"]) - float(model_metrics["mae_min"])
        ) / max(float(baseline_metrics["mae_min"]), 1e-9)
        target_reports[target] = {
            "lightgbm": model_metrics,
            "baseline_tabla": baseline_metrics,
            "mejora_mae_vs_tabla_pct": round(improvement, 2),
            "baseline_niveles_test": baseline_levels,
            "conformal_p90_offset_min": round(float(p90_offset), 4),
            "cobertura_p90_validacion_pre_conformal_pct": round(float(np.mean(y_val <= val_p90) * 100.0), 2),
            "cobertura_p90_validacion_post_conformal_pct": round(float(np.mean(y_val <= val_p90 + p90_offset) * 100.0), 2),
            "segmentos_holdout": segmented_metrics(test_records, p50, p90, target),
            "estratos": long_tail_strata(y_test, p50, p90),
            "arboles": trees,
            "entrenamiento_s": timing,
            "duracion_total_target_s": round(time.perf_counter() - target_start, 3),
            "calibracion_30min": calibrator.reliability_table(y_test, p50, window_min=30.0),
        }

    metadata = {
        "format_version": 2,
        "dataset_sha256": dataset_sha256,
        "n_rows": len(ordered),
        "features": list(FEATURE_NAMES),
        "feature_spec": dict(FEATURE_SPEC),
        "categorical_features": list(CATEGORICAL_INDICES),
        "targets": list(TARGETS),
        "quantile_adjustments_p90_min": quantile_adjustments_p90,
        "conformal": conformal_reports,
        "training_options": asdict(options),
        "split": {
            **asdict(split),
            "test_start_index": split.train_full,
            "holdout_start_requested": parse_datetime(holdout_start).isoformat() if holdout_start else None,
            "train_last_departure": train_rows[-1].salida_origen.isoformat(),
            "test_first_departure": ordered[split.train_full].salida_origen.isoformat(),
            "test_last_departure": ordered[-1].salida_origen.isoformat(),
            "available_by_target": {
                target: {
                    "fit": int(np.sum(_target_indices(ordered, target) < split.fit)),
                    "validation": int(np.sum((_target_indices(ordered, target) >= split.fit) & (_target_indices(ordered, target) < split.train_full))),
                    "test": int(np.sum(_target_indices(ordered, target) >= split.train_full)),
                } for target in TARGETS
            },
        },
        "metrics": target_reports,
        "training_seconds": round(time.perf_counter() - started, 3),
    }
    return ModelArtifact(encoder, boosters, calibrators, metadata)


def holdout_start_after_training(artifact: ModelArtifact, records: Sequence[TripRecord]) -> int:
    """Índice del primer registro con salida ESTRICTAMENTE posterior al entrenamiento.

    Sirve cuando ``records`` no es la lista exacta del entrenamiento (p. ej. el
    CSV recargado con reglas de integridad nuevas que ya no borran extremos):
    ahí ``test_start_index`` deja de calzar y un corte por índice podría meter
    filas de entrenamiento al holdout. El corte por tiempo no puede.
    """
    last = artifact.metadata.get("split", {}).get("train_last_departure")
    if not last:
        raise ValueError("el modelo no declara train_last_departure")
    cutoff = parse_datetime(last)
    ordered = sorted(records, key=lambda rec: (rec.salida_origen, rec.llegada_destino, rec.grupo_id))
    for idx, rec in enumerate(ordered):
        if rec.salida_origen > cutoff:
            return idx
    raise ValueError("ningún registro es posterior al entrenamiento del modelo")


def evaluate_artifact(
    artifact: ModelArtifact,
    records: Sequence[TripRecord],
    *,
    test_only: bool = True,
    start_index: int | None = None,
) -> dict[str, Any]:
    ordered = sorted(records, key=lambda rec: (rec.salida_origen, rec.llegada_destino, rec.grupo_id))
    if test_only:
        start = int(artifact.metadata["split"]["test_start_index"]) if start_index is None else int(start_index)
        if start >= len(ordered):
            raise ValueError("test_start_index incompatible con el dataset")
        ordered = ordered[start:]
    reports = {}
    for target in TARGETS:
        selected = [rec for rec in ordered if getattr(rec, target) is not None]
        if not selected:
            continue
        y = np.asarray([getattr(rec, target) for rec in selected], dtype=np.float64)
        p50, p90 = artifact.predict_records(selected, target)
        p50 = np.maximum(0.0, p50)
        p90 = np.maximum(p50, p90)
        reports[target] = {
            "lightgbm": regression_metrics(y, p50, p90),
            "segmentos_holdout": segmented_metrics(selected, p50, p90, target),
            "estratos": long_tail_strata(y, p50, p90),
            "calibracion_30min": artifact.calibrators[target].reliability_table(y, p50),
        }
    return reports
