"""Cable vivo Modo Dios -> archivo privado -> RADAR.

Un solo archivo representa el instante actual. Cada publicacion valida primero el esquema base,
agrega la bitacora como metadatos opcionales y reemplaza el JSON de forma atomica: el GET de
Django nunca observa un documento a medio escribir.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from .estado import REPO_ROOT, asegurar_directorio, validar_estado
from .explicacion import enriquecer_snapshot


class EscritorRadar:
    """Publica snapshots por tick en una ruta privada unica, con permisos 700/600."""

    def __init__(self, ruta: str | Path):
        self.ruta = Path(ruta).expanduser().resolve()
        if self.ruta == REPO_ROOT or self.ruta.is_relative_to(REPO_ROOT):
            raise ValueError("el estado vivo del radar no puede escribirse dentro del repo publico")
        if self.ruta.suffix.lower() != ".json":
            raise ValueError("el estado vivo del radar debe tener extension .json")
        asegurar_directorio(self.ruta.parent)
        self.publicaciones = 0

    def publicar(self, motor: Any, snapshot: Optional[Dict[str, Any]] = None) -> Path:
        base = motor.snapshot() if snapshot is None else snapshot
        errores = validar_estado(base)
        if errores:
            raise ValueError("snapshot invalido: " + "; ".join(errores[:5]))
        doc = enriquecer_snapshot(base, motor)
        temporal = self.ruta.with_name(self.ruta.name + ".parcial")
        temporal.write_text(
            json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
        )
        os.chmod(temporal, 0o600)
        temporal.replace(self.ruta)
        os.chmod(self.ruta, 0o600)
        self.publicaciones += 1
        return self.ruta
