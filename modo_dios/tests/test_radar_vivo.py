"""Cable vivo al RADAR y explicaciones derivadas, siempre con datos sinteticos."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from modo_dios.escenarios import cargar_escenario, ejecutar
from modo_dios.estado import REPO_ROOT, validar_estado
from modo_dios.explicacion import enriquecer_snapshot
from modo_dios.motor import EngineDios, renombrar_camiones
from modo_dios.radar import EscritorRadar
from sim.config import SimConfig
from sim.policies import GreedyBaselinePolicy
from sim.predictors import TablaMedianasPredictor
from sim.scenarios import generar_mundo


KEYS_TOP = {"t_min", "hora", "camiones", "servicios", "eventos", "pivotes"}


def test_estado_vivo_atomico_con_top_k_y_descartes(datos_sint, tmp_path):
    ruta = tmp_path / "privado" / "estado.json"
    escritor = EscritorRadar(ruta)
    res = ejecutar(
        cargar_escenario("dia_normal"), "greedy", hasta="08:00", snapshots=True,
        paso=30, datos=datos_sint, al_snapshot=escritor.publicar,
    )

    assert escritor.publicaciones == len(res["snapshots"])
    assert ruta.exists() and not ruta.with_name(ruta.name + ".parcial").exists()
    assert oct(ruta.stat().st_mode & 0o777) == "0o600"
    doc = json.loads(ruta.read_text(encoding="utf-8"))
    base = {clave: doc[clave] for clave in KEYS_TOP}
    assert base == res["snapshots"][-1]
    assert set(doc) == KEYS_TOP | {"decisiones", "restricciones"}
    assert validar_estado(base) == []

    decision = next(d for d in doc["decisiones"] if len(d["candidatos"]) > 1)
    assert 1 < len(decision["candidatos"]) <= 4
    assert decision["candidatos"][0]["elegido"] is True
    assert all(not c["elegido"] for c in decision["candidatos"][1:])
    assert decision["por_que_no_otros"]
    assert "costo_cambio" in decision and "restricciones_aplicadas" in decision
    assert doc["restricciones"]["expo_inmutable"] is True
    assert doc["restricciones"]["cooldown_min"] == 15.0
    assert doc["restricciones"]["max_re_pivotes"] == 2


def test_registrar_no_cambia_las_decisiones(datos_sint):
    def jugar(registrar):
        cfg = SimConfig()
        mundo = renombrar_camiones(generar_mundo(datos_sint, 3, "normal", cfg))
        policy = GreedyBaselinePolicy(registrar=registrar)
        eng = EngineDios(mundo, policy, TablaMedianasPredictor(datos_sint), cfg=cfg)
        eng.run_until("12:00")
        return eng.snapshot(), policy

    sin, _ = jugar(False)
    con, policy = jugar(True)
    assert con == sin
    assert policy.bitacora
    assert all("candidatos" not in entrada for entrada in policy.bitacora)


def test_formato_bitacora_cerebro_se_expone_sin_recalcular(datos_sint):
    cfg = SimConfig()
    mundo = renombrar_camiones(generar_mundo(datos_sint, 3, "normal", cfg))
    policy = GreedyBaselinePolicy()
    eng = EngineDios(mundo, policy, TablaMedianasPredictor(datos_sint), cfg=cfg)
    eng.run_until("08:00")
    sid = eng._principales()[0].id
    bitacora = [{
        "t": 480, "accion": "asignar", "servicio": sid,
        "elegido": {"camion": "C02", "pos": 0, "puntaje": 1.25, "p_ok": 0.9},
        "alternativas": [{"camion": "C01", "pos": 0, "puntaje": 0.75, "p_ok": 0.8}],
        "pesos": "0123456789abcdef",
    }]
    eng.policy = SimpleNamespace(nombre="cerebro-demo", bitacora=bitacora)
    doc = enriquecer_snapshot(eng.snapshot(), eng)
    decision = doc["decisiones"][0]
    assert decision["fuente"] == "cerebro"
    assert decision["pesos"] == "0123456789abcdef"
    assert "puntaje 0.7500 < 1.2500" in decision["por_que_no_otros"][0]
    assert decision["costo_cambio"]["min"] == 0.0


def test_descarte_con_puntajes_empatados_por_redondeo_no_inventa_diferencia(datos_sint):
    cfg = SimConfig()
    mundo = renombrar_camiones(generar_mundo(datos_sint, 3, "normal", cfg))
    eng = EngineDios(mundo, GreedyBaselinePolicy(), TablaMedianasPredictor(datos_sint), cfg=cfg)
    sid = eng._principales()[0].id
    eng.policy = SimpleNamespace(nombre="cerebro-demo", bitacora=[{
        "t": 300, "accion": "asignar", "servicio": sid,
        "elegido": {"camion": "C02", "puntaje": 0.9935},
        "alternativas": [{"camion": "C01", "puntaje": 0.9935}],
        "pesos": "0123456789abcdef",
    }])
    decision = enriquecer_snapshot(eng.snapshot(), eng)["decisiones"][0]
    assert "no supera al elegido" in decision["por_que_no_otros"][0]
    assert "0.0000" not in decision["por_que_no_otros"][0]


def test_estado_vivo_rechaza_repo():
    with pytest.raises(ValueError, match="dentro del repo"):
        EscritorRadar(REPO_ROOT / "estado_no_permitido.json")
