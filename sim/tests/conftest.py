"""Fixtures de los tests del simulador.

* Por defecto TODO corre sobre datos SINTETICOS (sim.synthetic), una clave de TEST por entorno y
  un directorio temporal para el mapa de pseudonimos: ningun test genera claves ni toca `~/.config`.
* Los tests con datos REALES (PII) se activan solos si existen los archivos privados y se OMITEN
  si no. Tambien usan clave de test y mapa temporal; nunca leen ni sobrescriben secretos reales.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List

import pytest

from sim import anon_bridge, data
from sim.synthetic import escribir_datos_sinteticos

os.environ.setdefault(anon_bridge.ENV_SECRET, "clave-solo-tests-simulador-no-es-la-real")
REPO = anon_bridge.REPO_ROOT


@pytest.fixture(scope="session", autouse=True)
def _entorno_aislado(tmp_path_factory):
    """Clave de test por entorno y mapa temporal para todos los tests sinteticos."""
    mp = pytest.MonkeyPatch()
    mp.setenv(anon_bridge.ENV_PRIVATE_DIR, str(tmp_path_factory.mktemp("privado_sint")))
    mp.setenv(anon_bridge.ENV_SECRET, "clave-solo-tests-simulador-no-es-la-real")
    yield
    mp.undo()


@pytest.fixture(scope="session")
def sint(tmp_path_factory) -> Dict[str, Any]:
    """Archivos sinteticos (mismo formato que los privados) + valores sensibles plantados."""
    return escribir_datos_sinteticos(tmp_path_factory.mktemp("sim_sint") / "datos")


@pytest.fixture(scope="session")
def datos_sinteticos(sint, _entorno_aislado):
    return data.cargar_datos(sint["dir"])


# ---------------------------------------------------------------------------------------
# Datos reales (opcionales)
# ---------------------------------------------------------------------------------------
def _dir_real() -> Path | None:
    p = data.resolver_data_dir(None)
    ok = (p / data.ARCHIVO_SERVICIOS).exists() and (p / data.ARCHIVO_RUTAS).exists()
    return p if ok else None


@pytest.fixture()
def entorno_real(monkeypatch, tmp_path):
    """Omite sin datos reales; con datos, aisa clave de test y mapa temporal."""
    p = _dir_real()
    if p is None:
        pytest.skip("datos reales privados no disponibles")
    monkeypatch.setenv(anon_bridge.ENV_PRIVATE_DIR, str(tmp_path / "privado_real"))
    monkeypatch.setenv(anon_bridge.ENV_SECRET, "clave-solo-tests-datos-privados")
    # ROOT FIX del sweep PII (Safari, dictamen 29§4): el mapa inverso que persiste `Anon` tiene
    # CLAVES REALES (patente/conductor…) y cada corrida dejaba una copia en tmp (TMPDIR bajo el
    # workspace). En tests NUNCA se persiste: el cache vive solo en memoria.
    monkeypatch.setattr(anon_bridge.load_anon_module().Anon, "_persist", lambda self: None)
    return p


@pytest.fixture()
def datos_reales(entorno_real):
    return data.cargar_datos(entorno_real)


# ---------------------------------------------------------------------------------------
# Utilidades de busqueda de PII
# ---------------------------------------------------------------------------------------
def _norm(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


def valores_sensibles_reales(directorio: Path) -> Dict[str, List[str]]:
    """Valores CRUDOS del JSON de entrada (servicios + rutas), separados en completos y tokens."""
    completos, tokens = set(), set()
    svc = json.loads((directorio / data.ARCHIVO_SERVICIOS).read_text(encoding="utf-8"))
    for r in svc:
        for v in (r.get("contenedor"), r.get("destino")):
            if v:
                completos.add(v)
                completos.add(v.replace(" ", ""))
        for t in (r.get("tramo1_retira_region") or {}, r.get("tramo2_entrega_cd") or {}):
            for k in ("patente", "conductor", "rut"):
                v = t.get(k) or ""
                if v:
                    completos.add(v)
            for tok in re.findall(r"[A-Za-z0-9]{5,}", t.get("patente") or ""):
                tokens.add(tok)
            rut = (t.get("rut") or "").replace(".", "").replace("-", "")
            if len(rut) >= 7:
                tokens.add(rut)
            for tok in (t.get("conductor") or "").split():
                if len(tok) >= 5:
                    tokens.add(tok)
    rutas = json.loads((directorio / data.ARCHIVO_RUTAS).read_text(encoding="utf-8"))
    for k, v in rutas.items():
        completos.update({k, v.get("origen", ""), v.get("destino", "")})
    completos = {c for c in completos if c and len(c) >= 4}
    return {"completos": sorted(completos), "tokens": sorted(tokens)}


def hallazgos(texto: str, completos: List[str], tokens: List[str] | None = None) -> List[str]:
    """Valores sensibles presentes en `texto` (valores completos: subcadena; tokens: palabra completa)."""
    bajo, bajo_n = texto.lower(), _norm(texto)
    out = [v for v in completos if v.lower() in bajo or _norm(v) in bajo_n]
    for tok in tokens or []:
        pat = r"(?<![a-z0-9])" + re.escape(_norm(tok)) + r"(?![a-z0-9])"
        if re.search(pat, bajo_n):
            out.append(tok)
    return out
