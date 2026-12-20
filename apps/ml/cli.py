"""CLI del motor: entrenar y evaluar sin registrar datos crudos en el log.

Gobierno (20-12-2026): ``train`` y ``train-multisource`` registran un
challenger con su gate persistido y NUNCA promueven. ``promote`` mueve
champion solo con gate elegible + autorización; ``rollback`` lo revierte.
"""
from __future__ import annotations

import argparse
import json
import os
import resource
import time
from pathlib import Path
from typing import Any

from .features import load_trips_csv
from .gobierno import evaluate_gate, gate_summary
from .models import (
    ModelArtifact,
    evaluate_artifact,
    holdout_start_after_training,
    train_models,
)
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


def _champion_or_none(registry: ModelRegistry) -> ModelArtifact | None:
    return registry.load("champion") if registry.current_champion() else None


PROMOTION_HINT = (
    "entrenar no promueve: champion se mueve con `promote --version V --autorizado-por P "
    "--motivo M`, solo si el gate persistido es ELEGIBLE"
)


def train_command(args: argparse.Namespace) -> dict[str, Any]:
    started = time.perf_counter()
    records, load_report, data_hash = _load_anonymized(args.data)
    registry = ModelRegistry(args.out)
    champion_before = registry.current_champion()
    reference = _champion_or_none(registry)
    artifact = train_models(
        records, dataset_sha256=data_hash, holdout_start=getattr(args, "holdout_start", None)
    )
    gate = evaluate_gate(
        artifact,
        records,
        start_index=int(artifact.metadata["split"]["test_start_index"]),
        reference=reference,
        reference_alias="champion" if reference is not None else None,
    )
    version = registry.save(artifact, alias="challenger")
    gate_sha256 = registry.save_gate(version, gate)
    # Read-back completo de la versión registrada (no del champion, que no se toca).
    loaded = registry.load(version)
    if registry.current_champion() != champion_before:
        raise RuntimeError("el entrenamiento movió champion: viola el gobierno")
    summary = {
        "status": "ok",
        "version": version,
        "alias": "challenger",
        "promoted": False,
        "champion_after": champion_before,
        "promocion": PROMOTION_HINT,
        "gate": gate_summary(gate),
        "gate_sha256": gate_sha256,
        "dataset_sha256": data_hash,
        "load": load_report.__dict__,
        "anonymization": "apps.core.anon HMAC; origen/destino/patente/conductor seudonimizados",
        "split": loaded.metadata["split"],
        "features": loaded.metadata["features"],
        "feature_spec": loaded.metadata["feature_spec"],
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


def train_multisource_command(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "promote", False):
        # Falla ANTES de entrenar: la bandera antigua promovía sin autorización.
        raise SystemExit(f"--promote ya no existe. {PROMOTION_HINT}")
    started = time.perf_counter()
    registry = ModelRegistry(args.out)
    champion_before = registry.current_champion()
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
    gate = evaluate_gate(
        artifact, records, start_index=start_index, reference=reference, reference_alias=args.compare
    )
    artifact.metadata.update({
        "multisource_load": load_report,
        "identity_audit": identity_audit,
        "unified_csv": written,
        "comparison_same_holdout": {
            "reference_version": reference.metadata["version"],
            "gate": gate_summary(gate),
            "reference": reference_metrics,
            "challenger": challenger_metrics,
        },
    })
    version = registry.save(artifact, alias="challenger")
    gate_sha256 = registry.save_gate(version, gate)
    promoted = False
    if registry.current_champion() != champion_before:
        raise RuntimeError("el entrenamiento movió champion: viola el gobierno")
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
        "gate": gate_summary(gate),
        "gate_sha256": gate_sha256,
        "promoted": promoted,
        "promocion": PROMOTION_HINT,
        "champion_after": registry.current_champion(),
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
        "targets": load_report["targets"], "gate": gate_summary(gate),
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
    # Corte por TIEMPO: el cargador ya no borra extremos, así que el índice guardado
    # de un modelo viejo no calza con el CSV recargado y podría filtrar train.
    start_index = holdout_start_after_training(artifact, records)
    metrics = evaluate_artifact(artifact, records, test_only=True, start_index=start_index)
    summary = {
        "status": "ok",
        "version": artifact.metadata["version"],
        "dataset_sha256": data_hash,
        "scope": "holdout temporal: salidas posteriores al último viaje de entrenamiento; mismo CSV/hash",
        "holdout_start_index": start_index,
        "load": load_report.__dict__,
        "metrics": metrics,
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "peak_rss_mb": peak_rss_mb(),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def _governed(action: Any) -> dict[str, Any]:
    try:
        result = {"status": "ok", **action()}
    except (PermissionError, FileNotFoundError, ValueError) as exc:
        result = {"status": "rechazado", "motivo": str(exc)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def promote_command(args: argparse.Namespace) -> dict[str, Any]:
    registry = ModelRegistry(args.out)
    return _governed(lambda: registry.promote_champion(
        args.version, autorizado_por=args.autorizado_por, motivo=args.motivo
    ))


def rollback_command(args: argparse.Namespace) -> dict[str, Any]:
    registry = ModelRegistry(args.out)
    return _governed(lambda: registry.rollback_champion(
        autorizado_por=args.autorizado_por, motivo=args.motivo
    ))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m apps.ml.cli")
    subparsers = parser.add_subparsers(dest="command", required=True)
    train = subparsers.add_parser(
        "train", help="entrena P50/P90, registra challenger y su gate (NUNCA promueve)"
    )
    train.add_argument("--data", required=True)
    train.add_argument("--out", default=str(DEFAULT_MODEL_DIR))
    train.add_argument("--holdout-start", help="corte temporal del holdout (ISO); default 80/20")
    train.set_defaults(func=train_command)
    multi = subparsers.add_parser("train-multisource", help="unifica fuentes, entrena challenger y compara")
    multi.add_argument("--gps", required=True)
    multi.add_argument("--service", required=True, action="append", type=_service_spec, help="LABEL:single|bi:RUTA")
    multi.add_argument("--destinations", required=True)
    multi.add_argument("--unified-out", required=True)
    multi.add_argument("--out", default=str(DEFAULT_MODEL_DIR))
    multi.add_argument("--compare", default="champion")
    multi.add_argument("--holdout-start")
    multi.add_argument("--promote", action="store_true", help=argparse.SUPPRESS)
    multi.set_defaults(func=train_multisource_command)
    evaluate = subparsers.add_parser("eval", help="evalúa holdout temporal del CSV firmado")
    evaluate.add_argument("--data", required=True)
    evaluate.add_argument("--model-dir", default=str(DEFAULT_MODEL_DIR))
    evaluate.add_argument("--version", default="champion")
    evaluate.set_defaults(func=eval_command)
    promote = subparsers.add_parser(
        "promote", help="mueve champion: exige gate persistido ELEGIBLE + autorización"
    )
    promote.add_argument("--version", required=True)
    promote.add_argument("--autorizado-por", required=True)
    promote.add_argument("--motivo", required=True)
    promote.add_argument("--out", default=str(DEFAULT_MODEL_DIR))
    promote.set_defaults(func=promote_command)
    rollback = subparsers.add_parser("rollback", help="vuelve al champion anterior (con autorización)")
    rollback.add_argument("--autorizado-por", required=True)
    rollback.add_argument("--motivo", required=True)
    rollback.add_argument("--out", default=str(DEFAULT_MODEL_DIR))
    rollback.set_defaults(func=rollback_command)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result = args.func(args)
    return 2 if isinstance(result, dict) and result.get("status") == "rechazado" else 0


if __name__ == "__main__":
    raise SystemExit(main())
