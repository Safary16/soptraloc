from __future__ import annotations

from math import exp, log

import numpy as np

from sim.engine import Engine
from sim.interfaces import Asignacion, Cambio
from sim.rng import KeyedRNG
from sim.world import CamionSpec, Mundo, ServicioSpec
from apps.planner.rollout.delta_sim import (
    Accion, DeltaSimulator, Pierna, _factor_dia, _muestra, evaluar_mejora,
)
from apps.planner.rollout.tests.toys import (
    PredictorJuguete, camion, estado, servicio, topologia_vacia,
)


def test_crn_mismas_uniformes_mismos_futuros_entre_candidatos():
    s = servicio()
    e = estado([camion("T01"), camion("T02")], [s])
    base = Accion("base", (Asignacion(s.id, "T01", 1.0),))
    alternativa = Accion("alternativa", (Asignacion(s.id, "T02", 1.0),))
    sim = DeltaSimulator()
    resultado = sim.evaluar(e, (base, alternativa), f=500, seed=31)

    np.testing.assert_array_equal(resultado.costos[0], resultado.costos[1])
    otra_vez_base = sim.simular(e, base, f=500, uniformes=resultado.uniformes)
    np.testing.assert_array_equal(resultado.costos[0], otra_vez_base)


def test_una_accion_no_propaga_colas_de_camiones_intactos():
    servicios = [
        servicio("S01", estado="asignado", camion="T01"),
        servicio("S02", estado="asignado", camion="T02"),
        servicio("S03", estado="asignado", camion="T03"),
    ]
    e = estado([
        camion("T01", cola=("S01",)), camion("T02", cola=("S02",)),
        camion("T03", cola=("S03",)),
    ], servicios)
    accion = Accion(cambios=(Cambio("S01", "reasignar", 1.0, camion_id="T02"),))
    resultado = DeltaSimulator().evaluar(e, (accion,), f=20)
    assert resultado.camiones_simulados == ("T01", "T02")


def test_inversion_cdf_lognormal_matching_de_momentos():
    u = np.array([0.5])
    var_log = log(1.0 + (20.0 / 50.0) ** 2)
    mediana_esperada = exp(log(50.0) - 0.5 * var_log)
    np.testing.assert_allclose(_muestra(Pierna("x", 50.0, 20.0), u), [mediana_esperada])
    rng = np.random.default_rng(7)
    muestras = _muestra(Pierna("x", 50.0, 20.0), rng.random(30000))
    assert abs(float(muestras.mean()) - 50.0) < 0.8
    np.testing.assert_array_equal(_muestra(Pierna("x", 7.0, 0.0), u), [7.0])


def test_factor_dia_lognormal_media_uno_y_valor_central():
    sigma = 0.10
    np.testing.assert_allclose(_factor_dia(np.array([0.5]), sigma), [exp(-0.5 * sigma ** 2)])
    muestras = _factor_dia(np.random.default_rng(19).random(50000), sigma)
    assert abs(float(muestras.mean()) - 1.0) < 0.002


def test_riesgo_base_agrega_eventos_aunque_la_config_del_estado_los_desactive():
    """Las tasas base no dependen del multiplicador efectivo ni del estrato."""

    predictor = PredictorJuguete({
        leg: (10.0, 0.0) for leg in
        ("deadhead", "dwell_P", "carry", "dwell_D", "retorno", "dwell_R")
    })
    e = estado([camion("T01")], [servicio("S01", ventana=(0.0, 25.0))], predictor=predictor)
    accion = Accion("base", (Asignacion("S01", "T01", 1.0),))
    nominal = DeltaSimulator(seed=17).evaluar(e, (accion,), f=20000)
    riesgo = DeltaSimulator(seed=17, riesgo_base=True, sigma_dia=0.0).evaluar(
        e, (accion,), f=20000,
    )

    np.testing.assert_array_equal(nominal.costos, np.zeros((1, 20000)))
    np.testing.assert_array_equal(nominal.fuera_ventana, np.zeros((1, 20000)))
    media_extra = float(riesgo.costos.mean())
    tasa_tardios = float((riesgo.fuera_ventana > 0.0).mean())
    # Esperanza aproximada: .05*15 + .02*(1/2)*120 + .10*(1/3)*25.
    assert 2.0 < media_extra < 4.5
    assert 0.07 < tasa_tardios < 0.11


def test_gate_delta_estrictamente_mayor_que_dos_se_pareado():
    assert evaluar_mejora([10.0, 10.0, 10.0], [8.0, 8.0, 8.0]).adopta
    empate = evaluar_mejora([10.0, 10.0, 10.0], [9.0, 9.0, 9.0], costo_alternativa=1.0)
    assert empate.delta == 0.0 and empate.se == 0.0 and not empate.adopta
    ruido = evaluar_mejora([20.0, 0.0, 20.0, 0.0], [9.0, 9.0, 9.0, 9.0])
    assert ruido.delta > 0.0 and ruido.se > 0.0 and not ruido.adopta


class _VerdadLognormal:
    def __init__(self, rng):
        self.rng = rng

    def tramo(self, a, b, t, key):
        media, sd = ((40.0, 12.0) if key[-1] == "carry" else (30.0, 6.0))
        return self.rng.lognormal_mean_sd(media, sd, *key)

    def dwell(self, nodo, t, key):
        media, sd = {
            "dwell_P": (5.0, 1.0), "dwell_D": (8.0, 2.0), "dwell_R": (4.0, 1.0),
        }[key[-1]]
        return self.rng.lognormal_mean_sd(media, sd, *key)


class _DosAsignaciones:
    def assign(self, e):
        return [Asignacion(s.id, "T01", 1.0) for s in e.pendientes()]

    def repivot(self, e, alertas):
        return []


def _motor_juguete(seed, p):
    cfg = estado([], [], predictor=p).cfg
    rng = KeyedRNG(seed)
    specs = [
        ServicioSpec("S01", "CNT-1", "imp", "HUB", "C01", "HUB", 0.0, 0.0, (0.0, 50.0)),
        ServicioSpec("S02", "CNT-2", "imp", "HUB", "C01", "HUB", 0.0, 0.0, (0.0, 120.0)),
    ]
    mundo = Mundo(
        seed=seed, estrato="normal", dow=0, cfg=cfg, topo=topologia_vacia(),
        camiones=[CamionSpec("T01", "PT-X", "DRV-X", 1.0)], servicios=specs,
        plan={"S01": "T01", "S02": "T01"}, shocks=[],
        probs={"no_llega": 0.0, "camion_falla": 0.0, "atasco": 0.0},
        sev_atasco=1.0, rng=rng, truth=_VerdadLognormal(rng),
    )
    return Engine(mundo, _DosAsignaciones(), p).run()


def test_coherencia_media_delta_con_motor_tolerancia_08_min():
    """Dos servicios encadenados, sin eventos ni factores: tolerancia absoluta 0,8 min/servicio.

    La tolerancia cubre error Monte Carlo; ambos modelos usan aqui las mismas
    lognormales marginales e independencia por pierna. No es tolerancia sim2real.
    """
    dist = {
        "carry": (40.0, 12.0), "retorno": (30.0, 6.0), "dwell_P": (5.0, 1.0),
        "dwell_D": (8.0, 2.0), "dwell_R": (4.0, 1.0), "deadhead": (0.0, 0.0),
    }
    p = PredictorJuguete(dist)
    servicios = [servicio("S01", ventana=(0.0, 50.0)), servicio("S02", ventana=(0.0, 120.0))]
    e = estado([camion()], servicios, predictor=p)
    accion = Accion("dos", tuple(Asignacion(s.id, "T01", 1.0) for s in servicios))
    costos = DeltaSimulator(seed=99).simular(e, accion, f=10000)
    media_delta_por_servicio = float(costos.mean()) / 2.0
    medias_motor = [_motor_juguete(1000 + i, p)["metricas"]["atraso_medio_min"] for i in range(600)]
    media_motor = float(np.mean(medias_motor))
    assert abs(media_delta_por_servicio - media_motor) <= 0.8
