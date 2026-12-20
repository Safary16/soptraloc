"""CLI del motor: entrenar y evaluar sin registrar datos crudos en el log."""
from __future__ import annotations

import argparse
import json
import os
import resource
import time
from pathlib import Path
from typing import Any

from .features import load_trips_csv
from .models import evaluate_artifact, train_models
from .multisource import (
    ServiceSource,
    audit_source_identities,
    load_multisource,
    load_unified_csv,
    write_unified_csv,
)
from .registry import DEFAULT_MODEL_DIR, ModelRegistry, sha256_file


def peak_rss_mb() -> float:
    # Linux reporta KiB; el host objetivo y CI usan Linux.
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


def _load_anonymized(path: str) -> tuple[list[Any], Any, str]:
    data_hash = sha256_file(path)
    records, report = load_trips_csv(path, anonymize=True)
    if len(records) < 20:
        raise ValueError("menos de 20 filas válidas después de limpieza")
    return records, report, data_hash


def train_command(args: argparse.Namespace) -> dict[str, Any]:
    started = time.perf_counter()
    records, load_report, data_hash = _load_anonymized(args.data)
    artifact = train_models(records, dataset_sha256=data_hash)
    registry = ModelRegistry(args.out)
    version = registry.save(artifact, alias="challenger")
    registry.promote(version, "champion")
    # Read-back completo del alias que quedará en producción local.
    loaded = registry.load("champion")
    summary = {
        "status": "ok",
        "version": version,
        "champion": str(registry.root / "champion.json"),
        "dataset_sha256": data_hash,
        "load": load_report.__dict__,
        "anonymization": "apps.core.anon HMAC; origen/destino/patente/conductor seudonimizados",
        "split": loaded.metadata["split"],
        "features": loaded.metadata["features"],
        "metrics": loaded.metadata["metrics"],
        "training_seconds": loaded.metadata["training_seconds"],
        "elapsed_seconds_including_io": round(time.perf_counter() - started, 3),
        "peak_rss_mb": peak_rss_mb(),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def _service_spec(text: str) -> ServiceSource:
    try:
        label, format_name, path = text.split(":", 2)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("servicio debe ser LABEL:FORMATO:RUTA") from exc
    return ServiceSource(label=label, format=format_name, path=path)


def promotion_gate(reference: dict[str, Any], challenger: dict[str, Any]) -> dict[str, Any]:
    """Regla fija: ningún target empeora MAE y viaje mejora cobertura o MAE."""
    no_mae_regression = all(
        float(challenger[target]["lightgbm"]["mae_min"])
        <= float(reference[target]["lightgbm"]["mae_min"])
        for target in ("viaje_min", "estadia_min")
    )
    travel_improvement = (
        float(challenger["viaje_min"]["lightgbm"]["cobertura_p90_pct"])
        > float(reference["viaje_min"]["lightgbm"]["cobertura_p90_pct"])
        or float(challenger["viaje_min"]["lightgbm"]["mae_min"])
        < float(reference["viaje_min"]["lightgbm"]["mae_min"])
    )
    travel_coverage = float(challenger["viaje_min"]["lightgbm"]["cobertura_p90_pct"])
    return {
        "no_mae_regression_both_targets": no_mae_regression,
        "travel_coverage_or_mae_improvement": travel_improvement,
        "travel_coverage_objective_85_95": 85.0 <= travel_coverage <= 95.0,
        "eligible": no_mae_regression and travel_improvement,
    }


def train_multisource_command(args: argparse.Namespace) -> dict[str, Any]:
    started = time.perf_counter()
    registry = ModelRegistry(args.out)
    reference = registry.load(args.compare)
    cutoff = args.holdout_start or reference.metadata["split"]["test_first_departure"]
    records, load_report = load_multisource(args.gps, args.service, args.destinations)
    written = write_unified_csv(records, args.unified_out)
    # El entrenamiento consume el read-back de la tabla firmada, no solo memoria.
    records = load_unified_csv(args.unified_out)
    data_hash = sha256_file(args.unified_out)
    identity_audit = audit_source_identities(args.gps, args.service, args.destinations)
    artifact = train_models(
        records, dataset_sha256=data_hash, holdout_start=cutoff, recency_conformal=True
    )
    start_index = int(artifact.metadata["split"]["test_start_index"])
    challenger_metrics = evaluate_artifact(artifact, records, start_index=start_index)
    reference_metrics = evaluate_artifact(reference, records, start_index=start_index)
    gate = promotion_gate(reference_metrics, challenger_metrics)
    artifact.metadata.update({
        "multisource_load": load_report,
        "identity_audit": identity_audit,
        "unified_csv": written,
        "comparison_same_holdout": {
            "reference_version": reference.metadata["version"],
            "gate": gate,
            "reference": reference_metrics,
            "challenger": challenger_metrics,
        },
    })
    version = registry.save(artifact, alias="challenger")
    promoted = bool(args.promote and gate["eligible"])
    if promoted:
        registry.promote(version, "champion")
    summary = {
        "status": "ok",
        "version": version,
        "reference_version": reference.metadata["version"],
        "holdout_start": cutoff,
        "dataset_sha256": data_hash,
        "unified_csv": written,
        "load": load_report,
        "identity_audit": identity_audit,
        "split": artifact.metadata["split"],
        "gate": gate,
        "promoted": promoted,
        "champion_after": registry.resolve("champion"),
        "comparison": {"reference": reference_metrics, "challenger": challenger_metrics},
        "conformal": artifact.metadata["conformal"],
        "training_seconds": artifact.metadata["training_seconds"],
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "peak_rss_mb": peak_rss_mb(),
    }
    summary_path = Path(args.unified_out).with_suffix(".training.json")
    temporary = summary_path.with_suffix(".training.json.tmp")
    temporary.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, summary_path)
    compact = {
        "status": "ok", "version": version, "promoted": promoted,
        "champion_after": summary["champion_after"], "rows_records": load_report["rows_records"],
        "targets": load_report["targets"], "gate": gate,
        "comparison": {
            target: {
                name: metrics[target]["lightgbm"]
                for name, metrics in (("v1", reference_metrics), ("v2", challenger_metrics))
            } for target in ("viaje_min", "estadia_min")
        },
        "summary_path": str(summary_path), "elapsed_seconds": summary["elapsed_seconds"],
    }
    print(json.dumps(compact, ensure_ascii=False, indent=2))
    return summary


def eval_command(args: argparse.Namespace) -> dict[str, Any]:
    started = time.perf_counter()
    records, load_report, data_hash = _load_anonymized(args.data)
    registry = ModelRegistry(args.model_dir)
    artifact = registry.load(args.version)
    expected_hash = artifact.metadata.get("dataset_sha256")
    if expected_hash != data_hash:
        raise ValueError("el CSV no calza con dataset_sha256 del modelo; se omite eval para evitar leakage")
    metrics = evaluate_artifact(artifact, records, test_only=True)
    summary = {
        "status": "ok",
        "version": artifact.metadata["version"],
        "dataset_sha256": data_hash,
        "scope": "holdout temporal; mismo CSV/hash del entrenamiento",
        "load": load_report.__dict__,
        "metrics": metrics,
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "peak_rss_mb": peak_rss_mb(),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m apps.ml.cli")
    subparsers = parser.add_subparsers(dest="command", required=True)
    train = subparsers.add_parser("train", help="entrena P50/P90 y promueve champion")
    train.add_argument("--data", required=True)
    train.add_argument("--out", default=str(DEFAULT_MODEL_DIR))
    train.set_defaults(func=train_command)
    multi = subparsers.add_parser("train-multisource", help="unifica fuentes, entrena challenger y compara")
    multi.add_argument("--gps", required=True)
    multi.add_argument("--service", required=True, action="append", type=_service_spec, help="LABEL:single|bi:RUTA")
    multi.add_argument("--destinations", required=True)
    multi.add_argument("--unified-out", required=True)
    multi.add_argument("--out", default=str(DEFAULT_MODEL_DIR))
    multi.add_argument("--compare", default="champion")
    multi.add_argument("--holdout-start")
    multi.add_argument("--promote", action="store_true", help="promueve solo si pasa el gate")
    multi.set_defaults(func=train_multisource_command)
    evaluate = subparsers.add_parser("eval", help="evalúa holdout temporal del CSV firmado")
    evaluate.add_argument("--data", required=True)
    evaluate.add_argument("--model-dir", default=str(DEFAULT_MODEL_DIR))
    evaluate.add_argument("--version", default="champion")
    evaluate.set_defaults(func=eval_command)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
