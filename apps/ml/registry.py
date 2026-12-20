"""Registry de modelos LightGBM fuera del repositorio.

Cada versión contiene texto nativo de LightGBM, encoder y calibradores JSON.
``champion.json`` y ``challenger.json`` son punteros atómicos a versiones;
no se copian bosques ni se guardan pickles inseguros.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import lightgbm as lgb

from .calibration import WindowCalibrator
from .features import TARGETS, FeatureEncoder
from .models import ModelArtifact

DEFAULT_MODEL_DIR = Path.home() / "Proyectos/soptraloc-arch-privado/modelos"
REPO_ROOT = Path(__file__).resolve().parents[2]
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_json(path: Path, data: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


class ModelRegistry:
    def __init__(self, root: str | Path = DEFAULT_MODEL_DIR):
        self.root = Path(root).expanduser().resolve()
        if self.root == REPO_ROOT or REPO_ROOT in self.root.parents:
            raise ValueError("el registry de modelos debe estar FUERA del repositorio")
        self.versions_dir = self.root / "versions"

    def _version_dir(self, version: str) -> Path:
        if not _VERSION_RE.fullmatch(version):
            raise ValueError("versión inválida")
        return self.versions_dir / version

    def save(self, artifact: ModelArtifact, *, version: str | None = None, alias: str | None = "challenger") -> str:
        version = version or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        directory = self._version_dir(version)
        if directory.exists():
            raise FileExistsError(f"ya existe la versión {version}")
        directory.mkdir(parents=True)
        for key, booster in artifact.boosters.items():
            target, quantile = key.split(":")
            if target not in TARGETS or quantile not in {"p50", "p90"}:
                raise ValueError(f"modelo inválido: {key}")
            (directory / f"{target}_{quantile}.txt").write_text(
                booster.model_to_string(), encoding="utf-8"
            )
        _atomic_json(directory / "encoder.json", artifact.encoder.to_dict())
        _atomic_json(directory / "calibration.json", {
            target: artifact.calibrators[target].to_dict() for target in TARGETS
        })
        metadata = dict(artifact.metadata)
        metadata.update({
            "version": version,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "lightgbm_version": lgb.__version__,
            "python_version": platform.python_version(),
            "model_format": "lightgbm_text+safe_json",
        })
        _atomic_json(directory / "metadata.json", metadata)
        # Read-back mínimo: ninguna versión queda registrada si faltan archivos.
        for target in TARGETS:
            for quantile in ("p50", "p90"):
                filename = directory / f"{target}_{quantile}.txt"
                if not filename.is_file() or filename.stat().st_size == 0:
                    raise OSError(f"artefacto incompleto: {filename.name}")
        if alias:
            self.promote(version, alias)
        return version

    def promote(self, version: str, alias: str = "champion") -> None:
        if alias not in {"champion", "challenger"}:
            raise ValueError("alias debe ser champion o challenger")
        directory = self._version_dir(version)
        if not (directory / "metadata.json").is_file():
            raise FileNotFoundError(f"versión inexistente o incompleta: {version}")
        self.root.mkdir(parents=True, exist_ok=True)
        _atomic_json(self.root / f"{alias}.json", {"version": version})

    def resolve(self, reference: str = "champion") -> str:
        if reference in {"champion", "challenger"}:
            pointer = self.root / f"{reference}.json"
            if not pointer.is_file():
                raise FileNotFoundError(f"no existe alias {reference}: {pointer}")
            version = json.loads(pointer.read_text(encoding="utf-8"))["version"]
        else:
            version = reference
        self._version_dir(version)  # valida caracteres antes de resolver ruta
        return version

    def load(self, reference: str = "champion") -> ModelArtifact:
        version = self.resolve(reference)
        directory = self._version_dir(version)
        metadata = json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
        encoder = FeatureEncoder.from_dict(json.loads(
            (directory / "encoder.json").read_text(encoding="utf-8")
        ))
        calibration_data = json.loads((directory / "calibration.json").read_text(encoding="utf-8"))
        calibrators = {
            target: WindowCalibrator.from_dict(calibration_data[target]) for target in TARGETS
        }
        boosters = {}
        for target in TARGETS:
            for quantile in ("p50", "p90"):
                text = (directory / f"{target}_{quantile}.txt").read_text(encoding="utf-8")
                boosters[f"{target}:{quantile}"] = lgb.Booster(model_str=text)
        return ModelArtifact(encoder, boosters, calibrators, metadata)

    def list_versions(self) -> list[str]:
        if not self.versions_dir.is_dir():
            return []
        return sorted(path.name for path in self.versions_dir.iterdir() if path.is_dir())
