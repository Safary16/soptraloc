"""Pruebas del aprendizaje online NowcastPredictor y de sus hooks en Engine."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from sim.engine import Engine
from sim.nowcast import NowcastPredictor


class BaseFija:
    nombre = "base_fija"
    cargado = True

    def predict(self, features):
        return 100.0

    def predict_dist(self, features):
        return 100.0, 12.0

    def predict_std(self, features):
        return 12.0


def feat(*, leg="dwell_P", hora=8.0, nodo="T01", conductor="DRV-X"):
    if leg in ("deadhead", "carry", "retorno"):
        extra = {"origen": "HUB", "destino": nodo}
    else:
        extra = {"nodo": nodo}
    return {
        "leg": leg,
        "hora": hora,
        "franja": "punta",
        "dow": 0,
        "conductor": conductor,
        "patente": "PT-X",
        "tipo_mov": "imp",
        **extra,
    }


def test_aprende_factor_de_dia_en_pocas_observaciones_y_conserva_metadatos():
    p = NowcastPredictor(BaseFija(), k=3.0, vida_media_min=None)
    f = feat()
    assert p.nombre == "base_fija"
    assert p.cargado is True
    for i in range(12):
        p.observar(f, real_min=130.0, t=480.0 + 10.0 * i)
    assert p.predict(f) == pytest.approx(130.0, rel=0.03)
    assert p.n_observaciones == 12


def test_shrinkage_con_n_chico():
    p = NowcastPredictor(BaseFija(), k=8.0)
    f = feat()
    p.observar(f, real_min=130.0, t=480.0)
    pred = p.predict(f)
    assert 100.0 < pred < 110.0
    assert pred < 100.0 * 1.3


def test_outlier_se_recorta_en_log_ratio():
    comun = dict(k=3.0)
    p_out = NowcastPredictor(BaseFija(), **comun)
    p_cap = NowcastPredictor(BaseFija(), **comun)
    f = feat(leg="carry", conductor="DRV-X")
    p_out.observar(f, real_min=1e9, t=500.0)
    p_cap.observar(f, real_min=100.0 * math.exp(0.7), t=500.0)
    assert p_out.predict(f) == pytest.approx(p_cap.predict(f))
    assert p_out.predict(f) < 300.0


def test_no_observa_espera():
    p = NowcastPredictor(BaseFija())
    p.observar(feat(leg="espera"), real_min=90.0, t=500.0)
    assert p.n_observaciones == 0
    assert p.n_omitidas == 1
    assert p.predict(feat()) == pytest.approx(100.0)


class ObservadorEspia(BaseFija):
    def __init__(self):
        self.llamadas = []

    def observar(self, features, *, real_min, t):
        self.llamadas.append((features, real_min, t))


def _motor_para_fase(fase, *, en_falla=False):
    eng = Engine.__new__(Engine)
    espia = ObservadorEspia()
    eng.predictor = espia
    eng.t = 520.0
    eng.m = SimpleNamespace(dow=2)
    s = SimpleNamespace(
        id="S001", tipo_mov="imp", origen="T01", destino="C01",
        retorno="T01", llegada_cd=None,
    )
    c = SimpleNamespace(
        token=7, actual=s, fase=fase, fase_inicio=480.0,
        fase_origen="HUB" if fase in ("deadhead", "carry", "retorno") else "T01",
        fase_destino="T01" if fase == "deadhead" else "C01",
        en_falla=en_falla, falla_desde=500.0 if en_falla else None,
        conductor="DRV-X", patente="PT-X", loc="HUB",
    )
    eng.camiones = [c]
    eng._comenzar_fase = lambda *args: None
    eng._log = lambda *args, **kwargs: None
    return eng, c, s, espia


def test_hook_no_observa_espera_ni_fase_con_falla():
    eng, _c, _s, espia = _motor_para_fase("espera")
    eng._h_fin(0, 7)
    eng, _c, _s, espia_falla = _motor_para_fase("deadhead", en_falla=True)
    eng._h_fin(0, 7)
    assert espia.llamadas == []
    assert espia_falla.llamadas == []


def test_hook_observa_al_terminar_con_hora_de_inicio():
    eng, _c, _s, espia = _motor_para_fase("deadhead")
    eng._h_fin(0, 7)
    assert len(espia.llamadas) == 1
    f, real, t = espia.llamadas[0]
    assert (f["hora"], f["leg"], real, t) == (8.0, "deadhead", 40.0, 520.0)


def test_default_no_envuelve_predictor(datos_sinteticos, monkeypatch):
    from sim.policies import GreedyBaselinePolicy
    from sim.scenarios import generar_mundo

    monkeypatch.delenv("SOPTRALOC_SIM_NOWCAST", raising=False)
    cfg = datos_sinteticos.cfg if hasattr(datos_sinteticos, "cfg") else None
    mundo = generar_mundo(datos_sinteticos, 17, "normal", cfg=cfg, determinista=True)
    base = BaseFija()
    eng = Engine(mundo, GreedyBaselinePolicy(), base, cfg=mundo.cfg)
    assert eng.predictor is base
    assert "creencia" not in mundo.info


def test_determinismo_nowcast_workers_y_marca(sint, monkeypatch, tmp_path):
    monkeypatch.setenv("SOPTRALOC_SIM_NOWCAST", "on")
    resultados = []
    for workers in (1, 4):
        out = tmp_path / f"nowcast_w{workers}.json"
        # Procesos CLI independientes: un forkserver reutilizado dentro de pytest
        # conserva el entorno de una prueba anterior y no prueba el contrato real.
        subprocess.run(
            [sys.executable, "-m", "sim.eval_runner", "--rollouts", "8",
             "--seed", "20261222", "--policy", "greedy", "--workers", str(workers),
             "--bootstrap", "0", "--quiet", "--data-dir", str(sint["dir"]),
             "--out", str(out)],
            check=True, capture_output=True, env=os.environ.copy(),
        )
        resultados.append(json.loads(out.read_text()))
    a, b = resultados
    assert a["meta"]["hash_resultados"] == b["meta"]["hash_resultados"]
    for res in resultados:
        assert all(r["mundo"]["creencia"] == "nowcast" for r in res["rollouts"])
