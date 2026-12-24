"""Guarda DEMOSTRACION: los caminos reales de examen y entreno tambien fallan sin el flag."""

from __future__ import annotations

import pytest

import cerebro.politica as cp
from cerebro import entrenar
from sim import eval_runner
from sim.config import SimConfig
from sim.predictors import TablaMedianasPredictor


def test_examen_y_entreno_sin_flag_revientan(monkeypatch, sint, datos_sinteticos):
    """Sin import auto-apertura externa, ambos workers mueren al construir la politica."""
    monkeypatch.delenv(cp.ENV_DEMO, raising=False)

    # Examen: mismo inicializador y misma tarea por rollout que ejecuta `sim.eval_runner`.
    eval_runner._init_worker({
        "data_dir": str(sint["dir"]),
        "predictor": "tabla",
        "model": None,
        "policy": "cerebro.politica:CerebroPrior",
        "cfg": eval_runner._cfg_dict_a_config(SimConfig()),
        "seed": 123,
        "randomize_predictor": False,
    })
    with pytest.raises(RuntimeError, match=cp.ENV_DEMO):
        eval_runner._tarea((0, "normal", 456))

    # Entreno: `_jugar` es el mismo worker usado para cada dia; no se abre un proceso real.
    entrenar._CTX.clear()
    entrenar._CTX.update({
        "datos": datos_sinteticos,
        "predictor": TablaMedianasPredictor(datos_sinteticos),
        "cfg": SimConfig(),
    })
    with pytest.raises(RuntimeError, match=cp.ENV_DEMO):
        entrenar._jugar(("aprendido", cp.prior(), (0, "normal", 456)))
