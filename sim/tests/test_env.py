"""Tests del entorno de RL Fase 1 (`sim/env.py`) sobre el motor de un dia.

Deterministas (semilla fija) y sobre datos SINTETICOS: no tocan datos reales ni `~/.config`.
Cubren el contrato pedido:

(a) `reset` devuelve el radar de TODA la flota con time-to-promise por servicio;
(b) una accion que viola un limite del mundo (EXPO / congelado / cooldown) es rechazada por
    el env y NO altera el mundo ni la recompensa;
(c) el reward no-cero aparece solo en la llegada al CD y su suma es exactamente el
    `n_en_ventana` del evaluador (misma definicion de exito, dos caminos);
(d) dos corridas con la misma semilla y las mismas acciones dan la misma trayectoria;
(e) `done=True` solo al cerrar el dia completo.

Extra: el shaping es potential-based (F = gamma*Phi(s') - Phi(s)) y esta apagado por defecto.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json

import pytest

from sim.config import SimConfig
from sim.env import TorreEnv

SEED = 20261220
_MAX_PASOS = 2000


def _grilla_coords(topo) -> dict:
    """Grilla sintetica pseudo -> (lat, lng) para TODOS los nodos (sin PII)."""
    return {
        info.pseudo: (-33.0 - 0.05 * k, -70.6 + 0.017 * k)
        for k, (_nodo, info) in enumerate(sorted(topo.nodos.items()))
    }


@pytest.fixture()
def coords(datos_sinteticos):
    return _grilla_coords(datos_sinteticos.topologia)


def _nuevo(datos, coords, **kwargs) -> TorreEnv:
    return TorreEnv(datos=datos, cfg=SimConfig(), seed=SEED, coords=coords, **kwargs)


def _phi(obs) -> float:
    return -float(sum(1 for _sid, _restante, ventana in obs.promesas if obs.t > ventana[1]))


def _buscar_servicio_movible(env: TorreEnv, obs):
    """(servicio, camiones destino) de un imp asignado que el mundo deja mover ahora."""
    for sid in env.servicio_ids:
        s = env.engine.svc_by_id[sid]
        if s.tipo_mov != "imp" or s.estado != "asignado" or not s.camion:
            continue
        if obs.t >= s.ready_t - env.congelado_min:
            continue
        destinos = [
            c.id for c in env.engine.camiones
            if c.estado != "ausente" and c.id != s.camion and c.id not in s.camiones_previos
        ]
        if destinos:
            return s, destinos
    return None, []


# ---------------------------------------------------------------------------------------
# (a) observacion
# ---------------------------------------------------------------------------------------
def test_reset_da_radar_de_toda_la_flota_y_time_to_promise(datos_sinteticos, coords):
    env = _nuevo(datos_sinteticos, coords)
    try:
        obs = env.reset(dia=0)
        ids = {c.id for c in env.engine.camiones}
        assert len(obs.puntos) == len(ids)
        assert {p.camion for p in obs.puntos} == ids
        assert all(p.t <= obs.t + 1e-9 for p in obs.puntos)  # el fijo nunca es del futuro
        assert obs.promesas, "sin promesas no hay time-to-promise"
        for sid, restante, ventana in obs.promesas:
            assert sid.startswith("S")
            assert restante == pytest.approx(ventana[0] - obs.t, abs=1e-9)
            assert ventana[0] < ventana[1]
    finally:
        env.cerrar()


def test_espacio_de_accion_es_discreto_y_fijo(datos_sinteticos, coords):
    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        assert env.n_acciones == 1 + env.n_servicios * env.n_camiones
        assert env.descripcion_accion(0) == "no-op"
        a = env.indice_accion(env.servicio_ids[0], env.camion_ids[0])
        assert a is not None and 0 < a < env.n_acciones
        assert env.descripcion_accion(a) == f"{env.servicio_ids[0]}->{env.camion_ids[0]}"
        assert env.descripcion_accion(env.n_acciones) is None
    finally:
        env.cerrar()


# ---------------------------------------------------------------------------------------
# (b) limites del mundo: rechazan sin tocar mundo ni recompensa
# ---------------------------------------------------------------------------------------
def test_expo_es_rechazada_por_el_env_y_no_altera_nada(datos_sinteticos, coords):
    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        expo = [sid for sid in env.servicio_ids if env.engine.svc_by_id[sid].tipo_mov == "expo"]
        assert expo, "el mundo sintetico debe traer servicios EXPO"
        sid = expo[0]
        s = env.engine.svc_by_id[sid]
        antes = (s.camion, s.re_pivotes, s.ventana, dict(env.engine.bloqueos))
        accion = env.indice_accion(sid, env.camion_ids[0])
        _obs, reward, done, info = env.step(accion)
        assert info["rechazo"] == {"origen": "env", "motivo": "EXPO_INMUTABLE"}
        assert info["recompensa_cruda"] == 0.0
        assert reward == 0.0
        assert (s.camion, s.re_pivotes, s.ventana, dict(env.engine.bloqueos)) == antes
        assert not done
    finally:
        env.cerrar()


def test_cooldown_rechaza_el_segundo_movimiento_del_mismo_servicio(datos_sinteticos, coords):
    env = _nuevo(datos_sinteticos, coords)
    try:
        obs = env.reset(dia=0)
        servicio, destinos = _buscar_servicio_movible(env, obs)
        assert servicio is not None, "no hay servicio movil en este dia"
        a1 = env.indice_accion(servicio.id, destinos[0])
        _obs, _r, _done, info1 = env.step(a1)
        assert info1["rechazo"] is None, f"el primer movimiento debio aplicar: {info1['rechazo']}"
        assert servicio.re_pivotes == 1

        # mismo tick + 5 min: el cooldown (15 min) del mundo lo frena el env, no la recompensa
        otro = next(c for c in destinos[1:] if c != servicio.camion) if len(destinos) > 1 else None
        if otro is None:
            otro = next(c.id for c in env.engine.camiones
                        if c.estado != "ausente" and c.id != servicio.camion)
        a2 = env.indice_accion(servicio.id, otro)
        _obs, _r2, _done2, info2 = env.step(a2)
        assert info2["rechazo"] == {"origen": "env", "motivo": "COOLDOWN"}
        assert servicio.re_pivotes == 1, "el rechazo no puede aplicar el movimiento"
    finally:
        env.cerrar()


def test_accion_fuera_de_rango_se_invalida_sin_romper(datos_sinteticos, coords):
    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        _obs, reward, done, info = env.step(env.n_acciones + 7)
        assert info["rechazo"] == {"origen": "env", "motivo": "ACCION_INVALIDA"}
        assert reward == 0.0 and not done
    finally:
        env.cerrar()


# ---------------------------------------------------------------------------------------
# (c) recompensa: no-cero solo en la llegada al CD
# ---------------------------------------------------------------------------------------
def test_reward_no_cero_solo_en_llegada_y_coincide_con_el_evaluador(datos_sinteticos, coords):
    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        recompensas, llegadas, en_ventana = [], [], []
        done = False
        pasos = 0
        while not done:
            _obs, r, done, info = env.step(0)
            pasos += 1
            assert pasos < _MAX_PASOS
            recompensas.append(r)
            llegadas.append(info["llegadas"])
            en_ventana.append(info["llegadas_en_ventana"])
            assert info["muleta_shaping"] == 0.0  # shaping apagado por defecto
            assert r == pytest.approx(info["recompensa_cruda"])
            if info["llegadas"] == 0:
                assert r == 0.0, "reward no-cero sin llegada al CD"
        metricas = env.resultado["metricas"]
        assert metricas["n_llegadas"] > 0
        assert sum(llegadas) == metricas["n_llegadas"]
        assert sum(en_ventana) == metricas["n_en_ventana"]
        assert sum(recompensas) == pytest.approx(float(metricas["n_en_ventana"]))
        assert any(r > 0.0 for r in recompensas)
    finally:
        env.cerrar()


# ---------------------------------------------------------------------------------------
# (d) determinismo
# ---------------------------------------------------------------------------------------
def _trayectoria(datos, coords):
    env = _nuevo(datos, coords)
    try:
        obs = env.reset(dia=0)
        salida = []
        for paso in range(_MAX_PASOS):
            accion = 0 if paso % 4 == 0 else (paso * 37 + 11) % env.n_acciones
            obs, r, done, info = env.step(accion)
            huella = hashlib.sha256(
                json.dumps(dataclasses.asdict(obs), sort_keys=True).encode("utf-8")
            ).hexdigest()
            salida.append((round(info["t"], 6), round(r, 6), info["rechazo"], huella))
            if done:
                return salida
        raise AssertionError("el dia no cerro")
    finally:
        env.cerrar()


def test_misma_semilla_misma_trayectoria(datos_sinteticos, coords):
    a = _trayectoria(datos_sinteticos, coords)
    b = _trayectoria(datos_sinteticos, coords)
    assert a == b
    assert len(a) > 100


# ---------------------------------------------------------------------------------------
# (e) done solo al cerrar el dia
# ---------------------------------------------------------------------------------------
def test_done_solo_al_cerrar_el_dia(datos_sinteticos, coords):
    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        done = False
        pasos = 0
        while not done:
            _obs, _r, done, info = env.step(0)
            pasos += 1
            assert pasos < _MAX_PASOS
            assert info["t"] <= env.cfg.t_max + 1e-9
            if not done:
                assert info["t"] < env.cfg.t_max - 1e-9
        assert info["t"] == pytest.approx(env.cfg.t_max)
        assert pasos == int((env.cfg.t_max - env.cfg.t_plan) / env.paso_min)
        assert env.resultado is not None
        with pytest.raises(RuntimeError):
            env.step(0)
    finally:
        env.cerrar()


# ---------------------------------------------------------------------------------------
# Shaping opcional: potential-based estricto (Ng et al. 1999), apagado por defecto
# ---------------------------------------------------------------------------------------
def test_shaping_es_potential_based_y_no_cambia_la_ventana_cruda(datos_sinteticos, coords):
    env = _nuevo(datos_sinteticos, coords, shaping=True, gamma=0.99)
    try:
        obs = env.reset(dia=0)
        phi_prev = _phi(obs)
        done = False
        cruda = 0.0
        while not done:
            obs, r, done, info = env.step(0)
            phi_nuevo = 0.0 if done else _phi(obs)
            assert info["muleta_shaping"] == pytest.approx(0.99 * phi_nuevo - phi_prev)
            assert r == pytest.approx(info["recompensa_cruda"] + info["muleta_shaping"])
            cruda += info["recompensa_cruda"]
            phi_prev = phi_nuevo
        assert cruda == pytest.approx(float(env.resultado["metricas"]["n_en_ventana"]))
    finally:
        env.cerrar()