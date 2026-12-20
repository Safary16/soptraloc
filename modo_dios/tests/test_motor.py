"""Motor modo Dios: falla inyectada a las 14:30, determinismo y caos basico."""

from __future__ import annotations

import json

from sim.config import SimConfig
from sim.policies import crear_politica
from sim.predictors import TablaMedianasPredictor
from sim.scenarios import generar_mundo

from modo_dios.motor import EngineDios, fmt_hora, parse_hora, renombrar_camiones


def _motor(datos, seed=3, estrato="normal", cfg=None):
    cfg = cfg or SimConfig()
    mundo = renombrar_camiones(generar_mundo(datos, seed, estrato, cfg))
    pred = TablaMedianasPredictor(datos)
    return EngineDios(mundo, crear_politica("greedy", mundo), pred, cfg=cfg)


def test_parse_hora():
    assert parse_hora("14:30") == 870.0
    assert fmt_hora(870) == "14:30"
    assert fmt_hora(300) == "05:00"


def test_falla_c07_1430_indisponible_y_cola_reasignada(datos_sint):
    eng = _motor(datos_sint, seed=3)
    eng.run_until("14:30")
    c7 = eng.cam_by_id["C07"]
    assert c7.actual is not None and c7.actual.parent is None, "C07 debe estar en servicio a las 14:30"
    servicio = c7.actual.id

    ev = eng.inyectar_falla("C07", 120)
    eng.run_until(870)  # drena la reasignacion del mismo instante

    assert c7.bloqueado and c7.en_falla
    assert eng.snapshot()["camiones"][eng.cam_by_id["C07"].idx]["estado"] == "falla"
    sv = eng.svc_by_id[servicio]
    assert sv.camion is not None and sv.camion != "C07", "el servicio de C07 debe reasignarse con greedy"
    assert eng.reaccion_a_evento(ev) == 870.0
    eventos = eng.snapshot()["eventos"]
    assert eventos[-1] == {"t_min": 870, "tipo": "falla", "objetivo": "C07", "origen": "inyectado"}

    eng.run_until(870 + 121)
    assert not c7.bloqueado and not c7.en_falla, "la falla debe expirar tras la duracion"


def test_determinismo_misma_seed_mismos_eventos(datos_sint):
    def correr():
        eng = _motor(datos_sint, seed=3)
        eng.run_until("14:30")
        eng.inyectar_falla("C07", 120)
        eng.run_until(870)
        eng.inyectar_atasco("C39", 40)
        eng.run_until(1000)
        return json.dumps(eng.snapshot(), sort_keys=True)

    assert correr() == correr()


def test_otras_inyecciones_basicas(datos_sint):
    eng = _motor(datos_sint, seed=3)
    eng.run_until(360)
    cd = datos_sint.topologia.cd_servicio
    n0 = len(eng._principales())
    ev_u = eng.inyectar_urgente(cd, 60)
    eng.run_until(360)
    assert ev_u["tipo"] == "urgente" and len(eng._principales()) == n0 + 1
    snap = eng.snapshot()
    assert any(s["id"] == ev_u["servicio_nuevo"] for s in snap["servicios"])

    eng.inyectar_cierre(cd, 30)
    eng.inyectar_atasco(cd + ">HUB", 15)
    eng.inyectar_huelga(["C01"])
    eng.inyectar_corte(60, 0.4)
    eng.run_until(430)
    tipos = [e["tipo"] for e in eng.snapshot()["eventos"]]
    for t in ("urgente", "cierre", "atasco", "huelga", "corte"):
        assert t in tipos
    assert eng.snapshot()["camiones"][0]["id"] == "C01"
