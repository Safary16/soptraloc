"""Tests del FORK VERIFICADO — el contrato es el NOMBRE del test: clonar + REPRODUCIR.

Si `partida_en_fork` (o `partida_desde_env_vivo`) no reproduce, métrico por métrico, la misma
partida corrida en el proceso padre, el día ABORTA. deepcopy = prohibido como atajo de juez
('corre el reloj, no la física': la copia terminaba 306 ticks con 0/31 desenlaces con cualquier
semilla = la fábula del artefacto `55_repro_deepcopy_fantasma.py`).

Acá el test 3 (padre sano) NO es vacío: le pasa el `env` VIVO al fork y después comprueba que el
padre ve exactamente el mismo reloj y sigue jugando su día. El test 4 bifurca a mitad de jornada
(50 ticks de `historia`) = el escenario donde el fantasma del deepcopy apareció en `campo` (los
contadores, `_fin_programado` y predictores memoizados jugando).
"""
from __future__ import annotations

import pytest

from sim.config import SimConfig
from sim.env import TorreEnv
from sim.folio import NO_OP, jugar_partida
from sim.fork_dia import partida_desde_env_vivo, partida_en_fork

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
    """Métricas de REPRODUCIBILIDAD (contratos: mismas si el desenlace coincide).

    `pasos` queda FUERA de la reproducibilidad: un fork a mitad de jornada juega desde ahí al cierre
    (donde `jugar_partida` cuenta también los ticks de la historia pagada antes). Lo que se mide es
    el desenlace (`n_en_ventana` y compañeros), por lo mismo que tu TESTIGO de Flaco decide con
    `n_en_ventana` = y nada más.
    """
    return (p.en_ventana, p.total_main, p.media_gap_min, p.peor_gap_min, p.riesgo_gap,
            p.cerrado)


def test_fork_reproduce_el_desenlace_del_dia_vivo_exacto(datos_sinteticos, coords):
    """El mismo día, la misma acción, la misma semilla: vivo (proceso propio) == clon (fork)."""
    fabrica = _fabrica(datos_sinteticos, coords)
    vivo = jugar_partida(fabrica, [], NO_OP, SEED)
    clon = partida_en_fork(fabrica, [], NO_OP, SEED)
    assert _medida(clon) == _medida(vivo), (
        f"el fork NO reprodujo el desenlace del día vivo: clon={_medida(clon)} "
        f"vivo={_medida(vivo)}"
    )
    assert clon.pasos == vivo.pasos, (
        "día completo desde tick 0 = `pasos` es comparable y debe coincidir (fuerza extra)"
    )


def test_fork_es_determinista_entre_dos_llamadas(datos_sinteticos, coords):
    """Dos forks del mismo día = misma medida: el contrato de reproducibilidad es por construcción."""
    fabrica = _fabrica(datos_sinteticos, coords)
    a = partida_en_fork(fabrica, [], NO_OP, SEED)
    b = partida_en_fork(fabrica, [], NO_OP, SEED)
    assert _medida(a) == _medida(b)
    assert a.pasos == b.pasos, "dos forks del mismo día = también el conteo de pasos idéntico"


def test_env_vivo_se_hereda_intacto_y_el_padre_sigue_jugando_su_dia(datos_sinteticos, coords):
    """Test NO vacío: le pasa el `env` VIVO al fork y comprueba que el padre no se mueve (COW)."""
    fabrica = _fabrica(datos_sinteticos, coords)
    env_padre = fabrica(SEED)
    for _ in range(20):
        if env_padre.done:
            break
        env_padre.step(NO_OP)
    reloj_antes = (float(env_padre._t), int(getattr(env_padre.engine, "t", 0)))
    _ = partida_desde_env_vivo(env_padre, NO_OP, semilla=SEED)
    reloj_despues = (float(env_padre._t), int(getattr(env_padre.engine, "t", 0)))
    assert reloj_antes == reloj_despues, "el fork mutó el reloj del padre (COW inservible)"
    _obs, _r, _done, _info = env_padre.step(NO_OP)   # el padre sigue jugando SU día
    assert _obs is not None
    env_padre.cerrar()


def test_fork_a_mitad_del_dia_reproduce_al_vivo(datos_sinteticos, coords):
    """Escenario del fantasma: 50 ticks de `historia` antes de bifurcar + `accion` = desenlace exacto."""
    fabrica = _fabrica(datos_sinteticos, coords)
    historia = [NO_OP] * 50
    accion = NO_OP
    vivo = jugar_partida(fabrica, historia, accion, SEED)
    env_mid = fabrica(SEED)
    for accion_pasada in historia:
        if env_mid.done:
            break
        env_mid.step(accion_pasada)
    clon = partida_desde_env_vivo(env_mid, accion, semilla=SEED,
                                  umbral_gap_min=vivo.umbral_gap_min, tope_pasos=vivo.pasos + 1)
    assert _medida(clon) == _medida(vivo), (
        f"el fork a mitad del día NO reprodujo al vivo: clon={_medida(clon)} "
        f"vivo={_medida(vivo)}"
    )
