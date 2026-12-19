"""Determinismo: misma seed -> mismo hash de resultados (en proceso, entre procesos y con workers)."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from sim import anon_bridge
from sim.config import SimConfig
from sim.engine import Engine
from sim.eval_runner import evaluar
from sim.metrics import hash_canonico
from sim.policies import GreedyBaselinePolicy
from sim.predictors import TablaMedianasPredictor
from sim.scenarios import generar_mundo

N = 12
KW = dict(n_rollouts=N, seed=11, bootstrap=100)


def test_misma_seed_mismo_hash(sint):
    a = evaluar(data_dir=str(sint["dir"]), **KW)
    b = evaluar(data_dir=str(sint["dir"]), **KW)
    assert a["meta"]["hash_resultados"] == b["meta"]["hash_resultados"]
    assert a["rollouts"] == b["rollouts"]
    c = evaluar(data_dir=str(sint["dir"]), **{**KW, "seed": 12})
    assert c["meta"]["hash_resultados"] != a["meta"]["hash_resultados"]


def test_hash_se_puede_recomputar_desde_el_json(sint):
    res = json.loads(json.dumps(evaluar(data_dir=str(sint["dir"]), **KW)))  # ida y vuelta por JSON
    nucleo = {k: res[k] for k in ("rollouts", "resumen", "calibracion", "bloqueos")}
    assert hash_canonico(nucleo) == res["meta"]["hash_resultados"]


def test_rollout_repetible_en_el_motor(datos_sinteticos):
    pred = TablaMedianasPredictor(datos_sinteticos)
    cfg = SimConfig()
    salidas = []
    for _ in range(2):
        m = generar_mundo(datos_sinteticos, 4242, "extremo", cfg)
        salidas.append(Engine(m, GreedyBaselinePolicy(), pred, cfg=cfg, trace=True).run())
    assert salidas[0]["metricas"] == salidas[1]["metricas"]
    assert salidas[0]["traza"] == salidas[1]["traza"]
    assert salidas[0]["calib"] == salidas[1]["calib"]


def test_workers_no_cambian_el_resultado(sint):
    a = evaluar(data_dir=str(sint["dir"]), workers=1, **KW)
    b = evaluar(data_dir=str(sint["dir"]), workers=2, **KW)
    assert a["meta"]["hash_resultados"] == b["meta"]["hash_resultados"]


def _cli(sint, tmp_path, nombre: str, hashseed: str) -> dict:
    """Corre el CLI en un proceso NUEVO con PYTHONHASHSEED y clave de TEST propios."""
    out = tmp_path / f"{nombre}.json"
    env = dict(os.environ)
    env["PYTHONHASHSEED"] = hashseed
    env[anon_bridge.ENV_PRIVATE_DIR] = str(tmp_path / f"priv_{nombre}")
    env[anon_bridge.ENV_SECRET] = f"clave-test-proceso-{nombre}"
    cmd = [sys.executable, "-m", "sim.eval_runner", "--rollouts", str(N), "--seed", "11", "--bootstrap", "100",
           "--data-dir", str(sint["dir"]), "--out", str(out), "--quiet"]
    p = subprocess.run(cmd, cwd=anon_bridge.REPO_ROOT, env=env, capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stderr[-2000:]
    return json.loads(out.read_text())


def test_hash_identico_entre_procesos_hashseed_y_claves_distintas(sint, tmp_path):
    r1 = _cli(sint, tmp_path, "a", "1")
    r2 = _cli(sint, tmp_path, "b", "999")
    ref = evaluar(data_dir=str(sint["dir"]), **KW)
    h = {r1["meta"]["hash_resultados"], r2["meta"]["hash_resultados"], ref["meta"]["hash_resultados"]}
    assert len(h) == 1, "el resultado depende de PYTHONHASHSEED o de los VALORES de los pseudonimos"


def test_determinismo_datos_reales(entorno_real):
    a = evaluar(data_dir=str(entorno_real), n_rollouts=8, seed=20261219, bootstrap=100)
    b = evaluar(data_dir=str(entorno_real), n_rollouts=8, seed=20261219, bootstrap=100)
    assert a["meta"]["hash_resultados"] == b["meta"]["hash_resultados"]
