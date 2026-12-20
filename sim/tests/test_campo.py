"""Pruebas de verdad=campo con un posterior y geometrias 100 % sinteticos."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pandas as pd
import pytest

from sim.campo import ENV_CAMPO_CAL, ENV_CAMPO_DIR
from sim.config import ESCENARIOS, SimConfig
from sim.data import HUB
from sim.eval_runner import evaluar
from sim.rng import KeyedRNG
from sim.timemodel import TruthModel
from sim.ventanas_cd import ENV_VENTANAS_CD


def _write_field(directory: Path, topo) -> None:
    """Crea el minimo esquema de campo: dos celdas y dos rutas hub->nodo."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "field_config.json").write_text(json.dumps({
        "format_version": 1,
        "k": {"fine": 5.0, "15min": 10.0, "60min": 20.0, "cell": 30.0},
    }), encoding="utf-8")
    pd.DataFrame([{"slot": 32, "dow": 2, "w_n": 10.0, "stat_mean": 50.0, "stat_var": 200.0}]).to_parquet(
        directory / "prior_global_time.parquet", index=False
    )
    pd.DataFrame([
        {"h3": "cell-fast", "w_n": 20.0, "stat_mean": 60.0, "stat_var": 100.0},
        {"h3": "cell-slow", "w_n": 20.0, "stat_mean": 30.0, "stat_var": 25.0},
    ]).to_parquet(directory / "prior_cell.parquet", index=False)
    rows_dir = [
        {"h3": "cell-fast", "dir": 1, "w_n": 20.0, "stat_mean": 60.0, "stat_var": 100.0},
        {"h3": "cell-slow", "dir": 1, "w_n": 20.0, "stat_mean": 30.0, "stat_var": 25.0},
    ]
    pd.DataFrame(rows_dir).to_parquet(directory / "prior_cell_dir.parquet", index=False)
    pd.DataFrame([
        {**row, "hour": 8, "dow_type": 0} for row in rows_dir
    ]).to_parquet(directory / "prior_60min.parquet", index=False)
    pd.DataFrame([
        {**row, "slot": 32, "dow_type": 0} for row in rows_dir
    ]).to_parquet(directory / "prior_15min.parquet", index=False)
    pd.DataFrame([
        {**row, "slot": 32, "dow": 2, "w_n": 5.0} for row in rows_dir
    ]).to_parquet(directory / "observed_15min.parquet", index=False)

    hub = topo.nodos[HUB].pseudo
    rows = []
    # Dos nodos comparten exactamente el mismo supersegmento y celda.
    for route, node, ss, cell in (
        ("ROUTE_TEST_A", "T02", "SS_SHARED_TEST", "cell-fast"),
        ("ROUTE_TEST_B", "T03", "SS_SHARED_TEST", "cell-fast"),
    ):
        rows.append({
            "route_key": route, "origen_pseudo": hub,
            "destino_pseudo": topo.nodos[node].pseudo, "segment_seq": 0,
            "supersegment_id": ss, "h3": cell, "dir": 1, "distance_m": 6000.0,
        })
    pd.DataFrame(rows).to_parquet(directory / "route_cells.parquet", index=False)


@pytest.fixture()
def campo_sintetico(tmp_path, monkeypatch, datos_sinteticos):
    directory = tmp_path / "campo_falso"
    _write_field(directory, datos_sinteticos.topologia)
    monkeypatch.setenv(ENV_CAMPO_DIR, str(directory))
    return directory


def _truth(datos_sinteticos, *, deterministic=False):
    return TruthModel(
        datos_sinteticos.topologia, SimConfig(truth="campo"), KeyedRNG(7123),
        ESCENARIOS["normal"], deterministic=deterministic, dow=2,
    )


def test_default_pools_y_falla_cerrada_sin_directorio(monkeypatch):
    assert SimConfig().truth == "pools"
    monkeypatch.delenv(ENV_CAMPO_DIR, raising=False)
    with pytest.raises(RuntimeError, match="SOPTRALOC_CAMPO_DIR"):
        from sim.campo import cargar_campo_desde_entorno

        cargar_campo_desde_entorno()


def test_suma_supersegmentos_fallback_y_cobertura(campo_sintetico, datos_sinteticos):
    topo = datos_sinteticos.topologia
    truth = _truth(datos_sinteticos, deterministic=True)
    # Posterior: 5*60 km/h + prior, antes del shrink exacto queda sobre 59 km/h.
    minutos = truth.tramo(HUB, "T02", 8 * 60.0, ("svc-a",))
    assert 5.5 < minutos < 6.5
    fallback = truth.tramo(HUB, "T04", 8 * 60.0, ("svc-b",))
    assert fallback > 0.0
    report = truth.cobertura_ejecutada()
    assert report["campo_nodos_cubiertos"] == 2.0
    assert report["campo_nodos_total"] == float(len(topo.nodos) - 1)
    assert report["campo_tramos_total"] == 2.0
    assert report["campo_cobertura_tramos_pct"] == 50.0
    assert report["campo_tramos_fallback"] == 1.0


def test_latente_compartido_por_supersegmento_y_franja(campo_sintetico, datos_sinteticos):
    truth = _truth(datos_sinteticos)
    rng = truth.rng
    slot, dow = truth.campo.latent_key_slot(8 * 60.0, 2)
    a = truth.campo.latente_supersegmento("SS_SHARED_TEST", slot, dow, rng)
    b = truth.campo.latente_supersegmento("SS_SHARED_TEST", slot, dow, rng)
    otra_franja = truth.campo.latente_supersegmento("SS_SHARED_TEST", slot + 1, dow, rng)
    assert a == b
    assert a != otra_franja


def test_predictor_no_cambia_y_misma_seed_mismo_hash(campo_sintetico, sint):
    kw = dict(
        data_dir=str(sint["dir"]), n_rollouts=4, seed=933, bootstrap=20,
        cfg=SimConfig(truth="campo"), predictor="tabla", quiet=True,
    )
    a = evaluar(**kw)
    b = evaluar(**kw)
    assert a["meta"]["hash_resultados"] == b["meta"]["hash_resultados"]
    assert a["meta"]["predictor"]["spec"] == "tabla"
    assert a["meta"]["config"]["truth"] == "campo"
    coverage = [r["mundo"]["campo_cobertura_nodos_pct"] for r in a["rollouts"]]
    assert all(value > 0.0 for value in coverage)


def test_calibracion_emos_opcional_y_sin_env_intacta(campo_sintetico, datos_sinteticos, monkeypatch):
    monkeypatch.delenv(ENV_CAMPO_CAL, raising=False)
    original = _truth(datos_sinteticos, deterministic=True).campo
    base = original.sample_route(
        "ROUTE_TEST_A", 8 * 60.0, 2, ("svc",), KeyedRNG(19), deterministic=True,
    )
    path = campo_sintetico / "calibracion_sintetica.json"
    path.write_text(json.dumps({
        "format_version": 1, "variant": "emos_armonico_v1", "b_log_t0": 1.0,
        "franjas": {
            name: {"intercept": 0.0, "residual_log": [-0.1, 0.0, 0.1]}
            for name in ("punta", "valle", "extremo_horario")
        },
    }), encoding="utf-8")
    monkeypatch.setenv(ENV_CAMPO_CAL, str(path))
    calibrado = _truth(datos_sinteticos, deterministic=True).campo
    centro = calibrado.sample_route(
        "ROUTE_TEST_A", 8 * 60.0, 2, ("svc",), KeyedRNG(19), deterministic=True,
    )
    assert centro == pytest.approx(base)
    muestras = [
        calibrado.sample_route("ROUTE_TEST_A", 8 * 60.0, 2, ("svc", draw), KeyedRNG(19))
        for draw in range(12)
    ]
    assert len(set(muestras)) > 1
    assert min(muestras) >= base * math.exp(-0.1)
    assert max(muestras) <= base * math.exp(0.1)
    assert calibrado.summary()["campo_calibrada"] == 1.0

    monkeypatch.delenv(ENV_CAMPO_CAL)
    restaurado = _truth(datos_sinteticos, deterministic=True).campo
    repetido = restaurado.sample_route(
        "ROUTE_TEST_A", 8 * 60.0, 2, ("svc",), KeyedRNG(19), deterministic=True,
    )
    assert repetido == base
    assert "campo_calibrada" not in restaurado.summary()


def test_cli_acepta_truth_campo(campo_sintetico, sint, tmp_path):
    from sim.eval_runner import main

    out = tmp_path / "resultado_campo.json"
    assert main([
        "--rollouts", "2", "--seed", "17", "--bootstrap", "10",
        "--data-dir", str(sint["dir"]), "--truth", "campo",
        "--out", str(out), "--quiet",
    ]) == 0
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["meta"]["config"]["truth"] == "campo"


def test_ventana_pernocta_opcional(tmp_path, monkeypatch, datos_sinteticos):
    topo = datos_sinteticos.topologia
    nodo = "T01"
    path = tmp_path / "ventanas_falsas.json"
    payload = {
        topo.nodos[nodo].pseudo: {
            "apertura_min": 600, "cierre_min": 900,
            "residuo_q": {"0.1": 20.0, "0.9": 40.0}, "tasa_pernocta": 1.0,
        }
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv(ENV_VENTANAS_CD, str(path))
    truth = TruthModel(
        topo, SimConfig(), KeyedRNG(19), ESCENARIOS["normal"], deterministic=True,
        dow=2,
    )
    nominal = truth.nominal.dwell(nodo, "med")[0]
    assert truth.dwell(nodo, 700.0, ("svc", "dwell_D")) == nominal
    # 16:00 -> 10:00 del dia siguiente = 18 h; mas la mediana del residuo (30 min).
    assert truth.dwell(nodo, 960.0, ("svc", "dwell_D")) == 1110.0
    # 08:00 -> 10:00 = 120 min + residuo mediano 30 min.
    assert truth.dwell(nodo, 480.0, ("svc", "dwell_D")) == 150.0

    payload[topo.nodos[nodo].pseudo]["tasa_pernocta"] = 0.0
    path.write_text(json.dumps(payload), encoding="utf-8")
    sin_pernocta = TruthModel(
        topo, SimConfig(), KeyedRNG(19), ESCENARIOS["normal"], deterministic=True,
        dow=2,
    )
    assert sin_pernocta.dwell(nodo, 480.0, ("svc", "dwell_D")) == nominal
