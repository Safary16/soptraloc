"""Regresiones acotadas para asignación del segundo tramo y selección segura del CD."""

from __future__ import annotations

import copy
import json

import pytest

from sim import data
from sim.config import SimConfig
from sim.engine import Engine
from sim.eval_runner import evaluar
from sim.policies import PlanNominalPolicy
from sim.predictors import TablaMedianasPredictor
from sim.scenarios import generar_mundo
from sim.synthetic import escribir_datos_sinteticos


def test_servicio_bitramo_y_sus_tiempos_pertenecen_a_t2(datos_sinteticos):
    original = next(
        svc
        for servicios in datos_sinteticos.dias.values()
        for svc in servicios
        if svc.par_t2 is not None and svc.par_t2 != svc.par_t1
    )
    datos = copy.deepcopy(datos_sinteticos)
    datos.dias = {original.fecha: [original]}
    datos.pool_pares = [original.par_t1, original.par_t2]
    cfg = SimConfig().con(
        min_servicios_dia=1,
        reserva_min=0,
        reserva_frac=0.0,
        expo_frac=0.0,
        frac_dinamicos=0.0,
        modo_pivote="off",
    )

    mundo = generar_mundo(datos, 20261219, "normal", cfg, determinista=True)
    assert len(mundo.camiones) == 1
    camion_t2 = mundo.camiones[0]
    assert (camion_t2.patente, camion_t2.conductor) == original.par_t2
    assert (camion_t2.patente, camion_t2.conductor) != original.par_t1
    assert len(mundo.servicios) == 1
    assert mundo.plan == {mundo.servicios[0].id: camion_t2.id}

    engine = Engine(
        mundo,
        PlanNominalPolicy(mundo.plan),
        TablaMedianasPredictor(datos),
        cfg=cfg,
        trace=True,
    )
    resultado = engine.run()
    servicio = engine.resumen_servicios()[0]
    llegada = next(e for e in resultado["traza"] if e["evento"] == "llegada_cd")
    assert servicio["camion"] == camion_t2.id
    assert servicio["llegada_cd"] is not None
    assert llegada["camion"] == camion_t2.id
    assert llegada["t"] == pytest.approx(servicio["llegada_cd"])


def _datos_con_cd_sin_match(tmp_path):
    sint = escribir_datos_sinteticos(tmp_path / "datos")
    servicios = json.loads(sint["servicios"].read_text(encoding="utf-8"))
    destino = "ZXQ-DESTINO-SIN-COINCIDENCIA"
    for servicio in servicios:
        servicio["destino"] = destino
    sint["servicios"].write_text(json.dumps(servicios), encoding="utf-8")
    return sint, destino


def test_cd_operativo_sin_match_falla_cerrado_y_bloquea_rollouts(tmp_path):
    sint, destino = _datos_con_cd_sin_match(tmp_path)
    with pytest.raises(ValueError, match="CD operativo") as exc:
        data.cargar_datos(sint["dir"])
    assert destino not in str(exc.value)

    with pytest.raises(ValueError, match="CD operativo"):
        evaluar(data_dir=str(sint["dir"]), n_rollouts=1, seed=19, bootstrap=10)
    with pytest.raises(ValueError, match="CD operativo"):
        data.cargar_datos(sint["dir"], permitir_fallback_cd=True)


def test_fallback_cd_solo_explicito_y_con_un_candidato(tmp_path):
    sint, _ = _datos_con_cd_sin_match(tmp_path)
    rutas = json.loads(sint["rutas"].read_text(encoding="utf-8"))
    cds = [key for key, value in rutas.items() if value.get("tipo_destino") == "cd_cliente"]
    for key in cds[1:]:
        del rutas[key]
    sint["rutas"].write_text(json.dumps(rutas), encoding="utf-8")

    with pytest.raises(ValueError, match="CD operativo"):
        data.cargar_datos(sint["dir"])
    datos = data.cargar_datos(sint["dir"], permitir_fallback_cd=True)
    assert len(datos.topologia.cds) == 1
    assert datos.topologia.cd_servicio == datos.topologia.cds[0]
    assert datos.meta["cd_servicio_emparejado"] is False
    assert datos.meta["cd_servicio_fallback"] is True
