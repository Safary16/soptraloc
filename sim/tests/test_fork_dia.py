"""Tests del FORK VERIFICADO — el contrato es el NOMBRE del test: clonar + REPRODUCIR.

Si `partida_en_fork` no reproduce, métrico por métrico, la misma partida corrida en el proceso
padre, el día ABORTA. Esto reemplaza al `deepcopy`, que 'corre el reloj, no la física' (copia
terminaba el día en 306 ticks con 0/31 desenlaces con cualquier semilla = la fábula del artefacto
`55_repro_deepcopy_fantasma.py`). deepcopy = prohibido como atajo de juez; fork verificado = único
camino canónico.
"""
from __future__ import annotations

import pytest

from sim.config import SimConfig
from sim.env import TorreEnv
from sim.folio import NO_OP, jugar_partida
from sim.fork_dia import partida_en_fork

SEED = 20261220


def _grilla_coords(topo) -> dict:
    return {info.pseudo: (-33.0 - 0.05 * k, -70.6 + 0.017 * k)
            for k, (_nodo, info) in enumerate(sorted(topo.nodos.items()))}


@pytest.fixture()
def coords(datos_sinteticos):
    return _grilla_coords(datos_sinteticos.topologia)


def _fabrica(datos, coords):
    def abrir(semilla: int) -> TorreEnv:
        env = TorreEnv(datos=datos, cfg=SimConfig(), seed=int(semilla), coords=coords)
        env.reset({"seed": int(semilla), "estrato": "normal"})
        return env
    return abrir


def _medida(p):
    return (p.en_ventana, p.total_main, p.media_gap_min, p.peor_gap_min, p.riesgo_gap,
            p.pasos, p.cerrado)


def test_fork_reproduce_el_desenlace_del_dia_vivo_exacto(datos_sinteticos, coords):
    """El mismo día, la misma acción, la misma semilla: vivo (proceso propio) == clon (fork)."""
    fabrica = _fabrica(datos_sinteticos, coords)
    vivo = jugar_partida(fabrica, [], NO_OP, SEED)
    clon = partida_en_fork(fabrica, [], NO_OP, SEED)
    assert _medida(clon) == _medida(vivo), (
        f"el fork NO reprodujo el desenlace del día vivo: clon={_medida(clon)} "
        f"vivo={_medida(vivo)}"
    )


def test_fork_es_determinista_entre_dos_llamadas(datos_sinteticos, coords):
    """Dos forks del mismo día = misma medida: el contrato de reproducibilidad es por construcción."""
    fabrica = _fabrica(datos_sinteticos, coords)
    a = partida_en_fork(fabrica, [], NO_OP, SEED)
    b = partida_en_fork(fabrica, [], NO_OP, SEED)
    assert _medida(a) == _medida(b)


def test_el_padre_sigue_sano_tras_fork(datos_sinteticos, coords):
    """El padre puede seguir jugando su día después de soltar un fork (el hijo muta su copia COW)."""
    fabrica = _fabrica(datos_sinteticos, coords)
    env_padre = fabrica(SEED)
    _ = partida_en_fork(fabrica, [], NO_OP, SEED)
    assert not env_padre.done, "el fork debe dejar al padre exactamente como estaba"
    _obs, _r, _done, _info = env_padre.step(NO_OP)
    assert _obs is not None
    env_padre.cerrar()
