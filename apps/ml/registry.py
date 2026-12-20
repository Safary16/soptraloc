"""Registry de modelos LightGBM fuera del repositorio.

Cada versión contiene texto nativo de LightGBM, encoder y calibradores JSON.
``champion.json`` y ``challenger.json`` son punteros atómicos a versiones;
no se copian bosques ni se guardan pickles inseguros.

Gobierno: ``challenger`` se mueve libremente al registrar una versión;
``champion`` SOLO con :meth:`ModelRegistry.promote_champion`, que exige gate
persistido y autorización (ver ``apps.ml.gobierno``). Cada promoción o
reversión queda en ``promociones.jsonl`` (solo se agrega, nunca se reescribe).
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

import lightgbm as lgb

from .calibration import WindowCalibrator
from .features import TARGETS, FeatureEncoder
from .gobierno import GATE_FILENAME, check_authorization, check_gate_for_promotion
from .models import ModelArtifact

DEFAULT_MODEL_DIR = Path.home() / "Proyectos/soptraloc-arch-privado/modelos"
REPO_ROOT = Path(__file__).resolve().parents[2]
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
PROMOTION_LOG = "promociones.jsonl"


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
        if alias not in (None, "challenger"):
            # Se valida ANTES de escribir: guardar nunca puede ser una promoción.
            raise PermissionError("save solo registra challengers; champion exige promote_champion")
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

    def promote(self, version: str, alias: str = "challenger") -> None:
        """Mueve el alias ``challenger``. ``champion`` no se toca por esta puerta."""
        if alias == "champion":
            raise PermissionError(
                "champion solo se mueve con promote_champion (gate persistido + autorización)"
            )
        if alias != "challenger":
            raise ValueError("alias debe ser challenger")
        directory = self._version_dir(version)
        if not (directory / "metadata.json").is_file():
            raise FileNotFoundError(f"versión inexistente o incompleta: {version}")
        self.root.mkdir(parents=True, exist_ok=True)
        _atomic_json(self.root / f"{alias}.json", {"version": version})

    def save_gate(self, version: str, gate: Mapping[str, Any]) -> str:
        """Persiste el gate de ``version`` junto a sus artefactos; devuelve su sha256."""
        directory = self._version_dir(version)
        if not (directory / "metadata.json").is_file():
            raise FileNotFoundError(f"versión inexistente o incompleta: {version}")
        data = dict(gate)
        data["challenger_version"] = version
        path = directory / GATE_FILENAME
        _atomic_json(path, data)
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if loaded.get("challenger_version") != version or loaded.get("eligible") != data.get("eligible"):
            raise OSError("read-back del gate no calza")
        return sha256_file(path)

    def load_gate(self, reference: str) -> dict[str, Any]:
        path = self._version_dir(self.resolve(reference)) / GATE_FILENAME
        if not path.is_file():
            raise FileNotFoundError("la versión no tiene gate persistido")
        return json.loads(path.read_text(encoding="utf-8"))

    def current_champion(self) -> str | None:
        pointer = self.root / "champion.json"
        if not pointer.is_file():
            return None
        return str(json.loads(pointer.read_text(encoding="utf-8"))["version"])

    def _append_log(self, entry: Mapping[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n"
        descriptor = os.open(self.root / PROMOTION_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(descriptor, line.encode("utf-8"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def promotion_log(self) -> list[dict[str, Any]]:
        path = self.root / PROMOTION_LOG
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def promote_champion(
        self,
        version: str,
        *,
        autorizado_por: str,
        motivo: str,
        promotores: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """Única puerta a champion: gate persistido elegible + autorización definida."""
        who = check_authorization(autorizado_por, motivo, promotores)
        directory = self._version_dir(version)
        metadata_path = directory / "metadata.json"
        if not metadata_path.is_file():
            raise FileNotFoundError(f"versión inexistente o incompleta: {version}")
        gate_path = directory / GATE_FILENAME
        if not gate_path.is_file():
            raise PermissionError("sin gate persistido no hay promoción")
        gate_bytes = gate_path.read_bytes()
        gate = json.loads(gate_bytes.decode("utf-8"))
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        current = self.current_champion()
        if current == version:
            raise ValueError("la versión ya es champion")
        check_gate_for_promotion(gate, version=version, current_champion=current, metadata=metadata)
        now = datetime.now(timezone.utc).isoformat()
        entry = {
            "evento": "promocion",
            "utc": now,
            "version": version,
            "version_anterior": current,
            "autorizado_por": who,
            "motivo": str(motivo).strip(),
            "gate_sha256": hashlib.sha256(gate_bytes).hexdigest(),
            "veredicto_gate": gate.get("veredicto"),
        }
        # Primero el registro y después el puntero: un corte deja rastro, nunca un cambio mudo.
        self._append_log(entry)
        _atomic_json(self.root / "champion.json", {
            "version": version,
            "previous_version": current,
            "promoted_at_utc": now,
            "autorizado_por": who,
            "gate_sha256": entry["gate_sha256"],
        })
        return entry

    def rollback_champion(
        self,
        *,
        autorizado_por: str,
        motivo: str,
        promotores: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """Vuelve al champion anterior registrado en el puntero (con autorización)."""
        who = check_authorization(autorizado_por, motivo, promotores)
        pointer = self.root / "champion.json"
        if not pointer.is_file():
            raise FileNotFoundError("no hay champion que revertir")
        data = json.loads(pointer.read_text(encoding="utf-8"))
        previous = data.get("previous_version")
        if not previous:
            raise ValueError("el champion vigente no registra una versión anterior")
        if not (self._version_dir(previous) / "metadata.json").is_file():
            raise FileNotFoundError(f"versión anterior inexistente o incompleta: {previous}")
        # El anterior del anterior sale del registro: permite revertir en cadena.
        before_previous = None
        for item in self.promotion_log():
            if item.get("evento") == "promocion" and item.get("version") == previous:
                before_previous = item.get("version_anterior")
        now = datetime.now(timezone.utc).isoformat()
        entry = {
            "evento": "rollback",
            "utc": now,
            "version": previous,
            "version_revertida": data.get("version"),
            "autorizado_por": who,
            "motivo": str(motivo).strip(),
        }
        self._append_log(entry)
        _atomic_json(pointer, {
            "version": previous,
            "previous_version": before_previous,
            "rolled_back_at_utc": now,
            "autorizado_por": who,
        })
        return entry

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
