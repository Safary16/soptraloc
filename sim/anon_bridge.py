"""Puente a `apps/core/anon.py` (pseudonimizacion HMAC de PII). NO se edita ese modulo.

`anon.py` no depende de Django; si el import por paquete fallara se carga por ruta.

Superficie minima usada: `Anon(map_path)`, `Anon.anonymize_service(raw, anon)` y
`Anon.pseudonym_cd(nombre)`.

Decisiones de seguridad de este puente:
* El mapa inverso (real -> pseudonimo) que `anon.py` persiste en disco se redirige a un
  directorio PRIVADO (0700) FUERA del repo, distinto del mapa por defecto
  (`~/.config/soptraloc/anon_map.json`): dos instancias de `Anon` que escriben el mismo archivo
  se pisan entre si (cada una reescribe su cache completo), y otro frente puede estar usando
  ese mapa en paralelo.
* La clave HMAC es UNICA y canonica: la resuelve `apps.core.anon` desde
  `SOPTRALOC_ANON_SECRET` o su archivo privado. Este puente NUNCA genera, exporta ni persiste
  claves: si falta, deja propagar `AnonKeyMissing` (fallo cerrado).
* Nada del comportamiento del simulador depende del VALOR de los pseudonimos (ni orden ni
  semillas): los resultados son identicos con cualquier clave.
* Se rechaza usar un directorio privado dentro del arbol git del repo (repo PUBLICO).
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
ENV_PRIVATE_DIR = "SOPTRALOC_SIM_PRIVATE_DIR"
ENV_SECRET = "SOPTRALOC_ANON_SECRET"
MAP_NAME = "anon_map_sim.json"


def dentro_del_repo(path: os.PathLike | str) -> bool:
    p = Path(path).expanduser().resolve()
    return p == REPO_ROOT or REPO_ROOT in p.parents


def load_anon_module() -> ModuleType:
    """Importa apps.core.anon sin Django; si no se puede por paquete, por ruta de archivo."""
    try:
        return importlib.import_module("apps.core.anon")
    except Exception:  # noqa: BLE001 - cualquier fallo de import cae al metodo por ruta
        spec = importlib.util.spec_from_file_location(
            "soptraloc_anon_sim", REPO_ROOT / "apps" / "core" / "anon.py"
        )
        if spec is None or spec.loader is None:  # pragma: no cover
            raise ImportError("no se pudo cargar apps/core/anon.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


def private_dir() -> Path:
    """Directorio privado (0700) para el mapa inverso. Nunca dentro del repo."""
    raw = os.environ.get(ENV_PRIVATE_DIR)
    p = Path(raw).expanduser() if raw else Path.home() / ".config" / "soptraloc" / "sim"
    if dentro_del_repo(p):
        raise RuntimeError(
            f"{ENV_PRIVATE_DIR} apunta dentro del repo ({p}); el repo es PUBLICO: use un directorio externo"
        )
    p.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p, 0o700)
    except OSError:  # pragma: no cover
        pass
    return p


def ensure_secret() -> None:
    """Valida la clave canonica delegando en `apps.core.anon`; nunca crea archivos."""
    load_anon_module()._secret_key()


def make_anon(map_path: os.PathLike | str | None = None) -> Tuple[ModuleType, object]:
    """(modulo anon, instancia Anon) con clave canonica y mapa inverso privado."""
    ensure_secret()
    mod = load_anon_module()
    mp = Path(map_path) if map_path else private_dir() / MAP_NAME
    if dentro_del_repo(mp):
        raise RuntimeError(f"el mapa inverso de pseudonimos no puede estar dentro del repo: {mp}")
    return mod, mod.Anon(map_path=mp)


def repo_root_en_path() -> bool:
    return str(REPO_ROOT) in sys.path or "" in sys.path
