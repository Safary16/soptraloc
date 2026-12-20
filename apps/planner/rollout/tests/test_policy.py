from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from sim.interfaces import Alerta, Cambio
from sim.policies import GreedyBaselinePolicy, crear_politica
from apps.planner.rollout.delta_sim import Accion, DeltaSimulator
from apps.planner.rollout.policy import RolloutPolicy
from apps.planner.rollout.tests.toys import PredictorJuguete, camion, estado, servicio


def test_constructor_vacio_compatible_con_cargador():
    p = crear_politica("apps.planner.rollout.policy:RolloutPolicy", None)
    assert isinstance(p, RolloutPolicy)
    assert p.k == 10 and p.f == 300 and p.costo_cambio_min == 20.0
    assert p.penalizacion_ventana_min == 60.0
    assert p.riesgo_base and p.gate_ventana and p.sigma_dia == 0.10


def test_sin_mejora_significativa_devuelve_exactamente_greedy_y_cap_k():
    predictor = PredictorJuguete({leg: (10.0, 0.0) for leg in
                                  ("deadhead", "dwell_P", "carry", "dwell_D", "retorno", "dwell_R")})
    servicios = [servicio(f"S{i:02d}", ventana=(0.0, 200.0 + i)) for i in range(4)]
    e = estado([camion(f"T{i:02d}") for i in range(4)], servicios, predictor=predictor)
    esperado = tuple(GreedyBaselinePolicy().assign(e))
    p = RolloutPolicy(k=30, f=40, seed=4, penalizacion_ventana_min=0.0, riesgo_base=False)
    obtenido = tuple(p.assign(e))
    assert len(p.historial[-1]["tipo"]) > 0
    assert p.historial[-1]["k"] <= 10 and p.historial[-1]["f"] == 40
    assert obtenido == esperado


def test_expo_no_genera_alternativas_ni_acepta_repivot_aunque_alerta_mala():
    expo = servicio("S01", tipo="expo", ventana=(0.0, 80.0))
    e = estado([camion("T01"), camion("T02")], [expo])
    esperado = tuple(GreedyBaselinePolicy().assign(e))
    p = RolloutPolicy(k=5, f=40)
    assert tuple(p.assign(e)) == esperado

    asignada = servicio("S01", tipo="expo", estado="asignado", camion="T01", ventana=(0.0, 80.0))
    ep = estado(
        [camion("T01", cola=("S01",)), camion("T02")], [asignada],
    )
    alerta_invalida = Alerta(
        servicio_id="S01", camion_id="T01", eta_cd_min=100.0, ventana_fin=80.0,
        delta_min=20.0, p_ok=0.1, sigma_min=10.0, severidad="alta",
        pivotable=True, bloqueo=None, re_pivotes=0,
    )
    assert p.repivot(ep, [alerta_invalida]) == []
    with pytest.raises(ValueError, match="EXPO"):
        DeltaSimulator().simular(
            ep, Accion(cambios=(Cambio("S01", "reasignar", 1.0, camion_id="T02"),)), f=10,
        )


def test_no_adopta_sin_evidencia_en_repivot_y_respeta_anti_aba():
    s = servicio("S01", estado="asignado", camion="T01", camiones_previos=("T02",))
    e = estado([camion("T01", cola=("S01",)), camion("T02"), camion("T03")], [s])
    a = Alerta(
        servicio_id="S01", camion_id="T01", eta_cd_min=140.0, ventana_fin=120.0,
        delta_min=20.0, p_ok=0.2, sigma_min=20.0, severidad="alta",
        pivotable=True, bloqueo=None, re_pivotes=0,
    )
    p = RolloutPolicy(k=10, f=60)
    cambios = p.repivot(e, [a])
    assert all(ch.camion_id != "T02" for ch in cambios)
    assert all(ch.servicio_id != "S01" or ch.camion_id != "T01" for ch in cambios)


class _ResultadoFijo:
    def __init__(self, tardios_alternativa):
        self.costos = np.array([[100.0] * 4, [0.0] * 4])
        self.fuera_ventana = np.array([[2.0] * 4, [tardios_alternativa] * 4])
        self.segundos = 0.001
        self.camiones_simulados = ()


def test_gate_conservador_exige_mejora_significativa_en_tardios():
    p = RolloutPolicy(k=2, f=4, gate_ventana=True)
    acciones = (Accion("base"), Accion("alternativa"))
    e = estado([], [])

    p.sim = SimpleNamespace(evaluar=lambda *args, **kwargs: _ResultadoFijo(2.0))
    assert p._elige(e, acciones, "assign", 0.0).nombre == "base"

    p.sim = SimpleNamespace(evaluar=lambda *args, **kwargs: _ResultadoFijo(1.0))
    assert p._elige(e, acciones, "assign", 0.0).nombre == "alternativa"
