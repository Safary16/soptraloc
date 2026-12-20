"""Fixtures de los tests de modo_dios: datos SINTETICOS y entorno aislado (sin datos reales)."""

from __future__ import annotations

import csv
import sys
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parents[2]
if str(RAIZ) not in sys.path:
    sys.path.insert(0, str(RAIZ))

from sim import anon_bridge, data  # noqa: E402
from sim.synthetic import escribir_datos_sinteticos  # noqa: E402

import os  # noqa: E402

os.environ.setdefault(anon_bridge.ENV_SECRET, "clave-solo-tests-simulador-no-es-la-real")


@pytest.fixture(scope="session", autouse=True)
def _entorno_aislado(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    mp.setenv(anon_bridge.ENV_PRIVATE_DIR, str(tmp_path_factory.mktemp("privado_sint")))
    mp.setenv(anon_bridge.ENV_SECRET, "clave-solo-tests-simulador-no-es-la-real")
    mp.delenv("SOPTRALOC_SIM_COORDS", raising=False)
    mp.delenv("SOPTRALOC_MODO_DIOS_OUT", raising=False)
    yield
    mp.undo()


@pytest.fixture(scope="session")
def datos_sint(tmp_path_factory, _entorno_aislado):
    escritos = escribir_datos_sinteticos(tmp_path_factory.mktemp("modo_dios_sint") / "datos")
    return data.cargar_datos(escritos["dir"])


@pytest.fixture(scope="session")
def coords_csv(datos_sint, tmp_path_factory):
    """CSV de coordenadas para TODOS los nodos del topo sintetico (formato del archivo privado)."""
    ruta = tmp_path_factory.mktemp("coords") / "cd_coordenadas_anon.csv"
    nodos = list(datos_sint.topologia.terminales) + list(datos_sint.topologia.cds) + ["HUB"]
    with ruta.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["destino_pseudo", "lat", "lng", "tipo", "volumen"])
        for i, nodo in enumerate(nodos):
            w.writerow([nodo, -33.5 + i * 0.001, -70.7 + i * 0.001, "cd_cliente", 10 + i])
    return ruta
