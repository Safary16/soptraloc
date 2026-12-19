"""Contratos consolidados del gimnasio: EvalRunner + randomization + GuardRails."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from sim.config import SimConfig, asignar_estratos
from sim.detector import GuardRails
from sim.eval_runner import evaluar, plan_rollouts
from sim.interfaces import Cambio
from sim.randomization import DomainRandomizer, RandomizedPredictor


def test_estratos_40_30_20_10_y_plan_estable():
    assert asignar_estratos(1000) == {
        "normal": 400,
        "moderado": 300,
        "extremo": 200,
        "cisne_negro": 100,
    }
    plan = plan_rollouts(10, 20261219)
    assert [i for i, _h, _seed in plan] == list(range(10))
    assert plan == plan_rollouts(10, 20261219)


def test_domain_randomizer_varia_por_indice_y_es_reproducible():
    a = DomainRandomizer(seed=20261219)
    b = DomainRandomizer(seed=20261219)
    valores = [a.perturbar_tiempo("S001", "carry", 60.0, i) for i in range(10)]
    assert len(set(valores)) > 1
    assert valores == [b.perturbar_tiempo("S001", "carry", 60.0, i) for i in range(10)]
    # Dentro de un rollout, repetir la misma fase no consume aleatoriedad.
    assert a.perturbar_tiempo("S001", "carry", 60.0, 3) == valores[3]
    with pytest.raises(ValueError):
        a.perturbar_tiempo("S001", "carry", 60.0, -1)


def test_domain_randomizer_ventanas_validas_y_expo_menor_desplazamiento():
    dr = DomainRandomizer(seed=44, sigma_tolerancia=0.10)
    imp = dr.perturbar_ventana("S001", (480.0, 600.0), "imp", 7)
    expo = dr.perturbar_ventana("S001", (480.0, 600.0), "expo", 7)
    assert imp[1] > imp[0] and expo[1] > expo[0]
    assert abs(expo[0] - 480.0) <= abs(imp[0] - 480.0)
    assert abs(expo[1] - 600.0) <= abs(imp[1] - 600.0)


class _BasePredictor:
    def predict_dist(self, features):
        return 60.0, 12.0

    def predict(self, features):
        return 60.0


def test_predictor_indexa_rollout_y_mantiene_desviacion_no_negativa():
    pred = RandomizedPredictor(_BasePredictor(), DomainRandomizer(seed=9))
    pred.set_indice_rollout(2)
    a = pred.predict_dist({"servicio_id": "S002", "leg": "carry"})
    assert a == pred.predict_dist({"servicio_id": "S002", "leg": "carry"})
    pred.set_indice_rollout(3)
    b = pred.predict_dist({"servicio_id": "S002", "leg": "carry"})
    assert a != b and b[0] >= 0.5 and b[1] >= 0.0


def test_restriccion_dura_de_ventana_por_destino_anonimo():
    cfg = SimConfig(ventana_fin_max_por_destino={"C01": 900.0})
    servicio = SimpleNamespace(
        tipo_mov="imp", estado="asignado", re_pivotes=0, ultimo_pivote_t=None,
        reprogramado=False, ventana=(700.0, 800.0), ventana_original=(700.0, 800.0), destino="C01",
    )
    guard = GuardRails(cfg)
    aceptada = Cambio("S001", "reprogramar", 0.9, nueva_ventana=(710.0, 900.0))
    rechazada = Cambio("S001", "reprogramar", 0.9, nueva_ventana=(710.0, 920.0))
    assert guard.validar_cambio(servicio, aceptada, None, 500.0) is None
    assert guard.validar_cambio(servicio, rechazada, None, 500.0) == "VENTANA_DESTINO_EXCEDE"


def test_randomizacion_es_identica_con_uno_o_dos_workers(sint):
    kw = dict(
        data_dir=str(sint["dir"]), n_rollouts=8, seed=37, bootstrap=40,
        randomize_predictor=True,
    )
    a = evaluar(workers=1, **kw)
    b = evaluar(workers=2, **kw)
    assert a["meta"]["hash_resultados"] == b["meta"]["hash_resultados"]
    assert a["meta"]["randomizacion_predictor"] == {
        "activada": True, "indexada_por_rollout": True,
    }
