"""Tests del autopivot: congelado (en_ruta / salida < 45 min / cooldown / tope de
re-pivotes), EXPO inmutable (nunca se mueve), diff auditable y limites de la politica
de pivote del plan V4. Solo datos sinteticos.  Safary16
"""

from __future__ import annotations

import random

from apps.planner.autoplan import ParametrosPlanner
from apps.planner.autopivot import ParametrosPivote, repivotar
from apps.planner.model import (
    AsignacionTramo,
    Camion,
    EstadoServicio,
    PlanResult,
    Servicio,
    Snapshot,
    Tramo,
)
from apps.planner.sintetico import MundoSintetico, TimeModelSintetico, nuevo_servicio

PP = ParametrosPlanner(limite_seg=8.0, workers=2, seed=7)
PV = ParametrosPivote(freeze_horizon_min=45.0, cooldown_min=15.0, max_re_pivotes=2,
                      costo_cambio_min=20.0, min_mejora_min=10.0)


def _mundo() -> tuple:
    m = MundoSintetico(seed=2, n_terminales=2, n_cd=1, L=10.0, escala_km=1.0)
    tm = TimeModelSintetico(m, vel_kmh=40.0, base_min=10.0, transbordo=(15.0, 25.0), seed=2)
    return m, tm


def _plan_manual(asignaciones) -> PlanResult:
    return PlanResult(estado="FEASIBLE", objetivo=0.0, cota=0.0, segundos=0.0,
                      variables_bool=0, asignaciones=tuple(asignaciones))


def _escenario_congelado():
    """Dia con 4 servicios, 3 camiones (ver cada test para los detalles del snapshot)."""
    m, tm = _mundo()
    camiones = [
        Camion("T00", 540.0, "T01", "DRV-0"),
        Camion("T01", 540.0, "T02", "DRV-1"),
        Camion("T02", 540.0, "T01", "DRV-2"),
    ]
    svcs = [
        Servicio("S00", "imp", 600.0, 900.0, tramos=(Tramo("S00#carry", "T01", "C01"),), ready=500.0),
        Servicio("S01", "imp", 700.0, 950.0, tramos=(Tramo("S01#carry", "T01", "C01"),), ready=600.0),
        Servicio("S02", "imp", 850.0, 1050.0, tramos=(Tramo("S02#carry", "T02", "C01"),), ready=700.0),
        Servicio("S03", "imp", 900.0, 1150.0, tramos=(Tramo("S03#carry", "T01", "C01"),), ready=700.0),
    ]
    prev = _plan_manual([
        AsignacionTramo("S00", 0, "T00", 500.0, 500.0 + 60.0, 60.0, 80.0),
        AsignacionTramo("S01", 0, "T00", 640.0, 640.0 + 60.0, 60.0, 80.0),
        AsignacionTramo("S02", 0, "T01", 800.0, 800.0 + 60.0, 60.0, 80.0),
        AsignacionTramo("S03", 0, "T02", 850.0, 850.0 + 60.0, 60.0, 80.0),
    ])
    return svcs, camiones, tm, prev


def test_congelado_45min_y_en_ruta_se_respeta():
    """Lo iniciado y lo que sale en < 45 min no cambian de camion ni de inicio."""
    svcs, camiones, tm, prev = _escenario_congelado()
    snap = Snapshot(
        ahora=600.0,
        estado_servicio={"S00": EstadoServicio.EN_RUTA, "S01": EstadoServicio.ASIGNADO,
                         "S02": EstadoServicio.ASIGNADO, "S03": EstadoServicio.ASIGNADO},
        inicio_real={"S00": 500.0},
        salida_programada={"S01": 640.0, "S02": 800.0, "S03": 850.0},
        camion={"S00": "T00", "S01": "T00", "S02": "T01", "S03": "T02"},
        re_pivotes={}, ultimo_pivote={},
        camiones_fuera=("T02",),  # S03 pierde su camion (reasignacion obligada)
    )
    nuevo = nuevo_servicio(random.Random(4), 0, _mundo()[0])
    plan, diff, _resumen = repivotar(svcs + [nuevo], camiones, tm, snap, prev, PP, PV)

    assert plan.factible, plan.estado
    # S00 (en_ruta): congelado, mismo camion y mismo inicio
    a0 = plan.asignacion_de("S00")
    assert a0 is not None and a0.camion_id == "T00" and abs(a0.inicio - 500.0) < 1e-6
    # S01 (sale en 40 min < 45): congelado
    a1 = plan.asignacion_de("S01")
    assert a1 is not None and a1.camion_id == "T00" and abs(a1.inicio - 640.0) < 1e-6
    # S03 (camion caido) sI se mueve: reasignar obligado, motivo registrado
    d = {c.servicio_id: c for c in diff}
    assert d["S00"].tipo == "congelar" and "en_ruta" in d["S00"].motivo
    assert d["S01"].tipo == "congelar" and "45" in d["S01"].motivo
    assert d["S03"].tipo == "reasignar" and "camion caido" in d["S03"].motivo
    assert d["S03"].camion_despues != "T02"
    assert d[nuevo.id].tipo == "asignar"


def test_expo_nunca_se_mueve():
    """EXPO asignada no se reasigna ni por caida de OTRO camion ni por mejora."""
    svcs, camiones, tm, prev = _escenario_congelado()
    expo = Servicio("E00", "expo", 600.0, 660.0,
                    tramos=(Tramo("E00#carry", "T01", "C01"),), ready=540.0)
    prev_a = list(prev.asignaciones) + [AsignacionTramo("E00", 0, "T01", 620.0, 680.0, 60.0, 80.0)]
    prev2 = _plan_manual(prev_a)
    snap = Snapshot(
        ahora=500.0,
        estado_servicio={"S00": EstadoServicio.ASIGNADO, "S01": EstadoServicio.ASIGNADO,
                         "S02": EstadoServicio.ASIGNADO, "S03": EstadoServicio.ASIGNADO,
                         "E00": EstadoServicio.ASIGNADO},
        salida_programada={"S00": 600.0, "S01": 700.0, "S02": 800.0, "S03": 850.0, "E00": 620.0},
        camion={"S00": "T00", "S01": "T00", "S02": "T01", "S03": "T02", "E00": "T01"},
        re_pivotes={}, ultimo_pivote={},
        camiones_fuera=("T02",),  # cae otro camion: el EXPO NO se mueve
    )
    nuevo = nuevo_servicio(random.Random(5), 0, _mundo()[0])
    plan, diff, resumen = repivotar(svcs + [expo] + [nuevo], camiones, tm, snap, prev2, PP, PV)

    assert plan.factible
    ae = plan.asignacion_de("E00")
    assert ae is not None and ae.camion_id == "T01"  # mismo camion
    de = next(c for c in diff if c.servicio_id == "E00")
    assert de.tipo == "congelar" and "EXPO" in de.motivo
    assert ae.fin <= expo.ventana_fin + 1e-6  # y sin atraso


def test_expo_con_camion_caido_no_se_mueve_escala():
    """Si cae el camion de un EXPO, NO se reasigna: queda sin servir y se escala."""
    svcs, camiones, tm, prev = _escenario_congelado()
    expo = Servicio("E00", "expo", 600.0, 660.0,
                    tramos=(Tramo("E00#carry", "T01", "C01"),), ready=540.0)
    prev2 = _plan_manual(list(prev.asignaciones) +
                         [AsignacionTramo("E00", 0, "T02", 620.0, 680.0, 60.0, 80.0)])
    snap = Snapshot(
        ahora=500.0,
        estado_servicio={"S00": EstadoServicio.ASIGNADO, "S01": EstadoServicio.ASIGNADO,
                         "S02": EstadoServicio.ASIGNADO, "S03": EstadoServicio.ASIGNADO,
                         "E00": EstadoServicio.ASIGNADO},
        salida_programada={"S00": 700.0, "S01": 800.0, "S02": 850.0, "S03": 900.0, "E00": 620.0},
        camion={"S00": "T00", "S01": "T00", "S02": "T01", "S03": "T02", "E00": "T02"},
        re_pivotes={}, ultimo_pivote={},
        camiones_fuera=("T02",),  # cae JUSTO el camion del EXPO
    )
    plan, diff, resumen = repivotar(svcs + [expo], camiones, tm, snap, prev2, PP, PV)

    assert plan.factible
    assert plan.asignacion_de("E00") is None  # no se reasigna
    assert expo.id in plan.no_asignados
    de = next(c for c in diff if c.servicio_id == "E00")
    assert de.tipo == "expo_inmutable" and "escalar" in de.motivo
    # nadie mas recibio el EXPO
    for c in diff:
        assert not (c.tipo == "reasignar" and c.servicio_id == "E00")


def test_tope_de_repivotes_y_cooldown_congelan():
    """Con 2 re-pivotes (tope) o cooldown activo, el servicio no se mueve.

    Sin camiones caidos: el congelado por tope/cooldown es lo que se verifica
    (si el camion cae, el move por necesidad es legitimo y no cuenta como pivote).
    """
    svcs, camiones, tm, prev = _escenario_congelado()
    snap = Snapshot(
        ahora=600.0,
        estado_servicio={s.id: EstadoServicio.ASIGNADO for s in svcs},
        salida_programada={"S00": 800.0, "S01": 850.0, "S02": 800.0, "S03": 850.0},
        camion={"S00": "T00", "S01": "T00", "S02": "T01", "S03": "T02"},
        re_pivotes={"S02": 2, "S03": 1},       # S02 al tope
        ultimo_pivote={"S03": 590.0},           # S03 en cooldown (10 min < 15)
        camiones_fuera=(),
    )
    nuevo = nuevo_servicio(random.Random(6), 0, _mundo()[0])
    plan, diff, _r = repivotar(svcs + [nuevo], camiones, tm, snap, prev, PP, PV)

    assert plan.factible
    d = {c.servicio_id: c for c in diff}
    assert d["S02"].tipo == "congelar" and "tope" in d["S02"].motivo
    assert d["S03"].tipo == "congelar" and "cooldown" in d["S03"].motivo
    assert plan.asignacion_de("S02").camion_id == "T01"
    assert plan.asignacion_de("S03").camion_id == "T02"
    assert d["S00"].tipo != "congelar"  # libre: no lo congela ninguna regla


def test_diff_auditable_tiene_motivo():
    """Todo cambio del diff trae motivo; los que no cambian se marcan 'mantener'."""
    svcs, camiones, tm, prev = _escenario_congelado()
    snap = Snapshot(
        ahora=500.0,
        estado_servicio={s.id: EstadoServicio.ASIGNADO for s in svcs},
        salida_programada={"S00": 800.0, "S01": 850.0, "S02": 800.0, "S03": 850.0},
        camion={"S00": "T00", "S01": "T00", "S02": "T01", "S03": "T02"},
        re_pivotes={}, ultimo_pivote={}, camiones_fuera=(),
    )
    plan, diff, resumen = repivotar(svcs, camiones, tm, snap, prev, PP, PV)
    assert plan.factible
    for c in diff:
        assert c.motivo, f"{c.servicio_id} sin motivo"
    tipos = {c.tipo for c in diff}
    assert "mantener" in tipos  # nadie se mueve sin necesidad -> conservador


def test_guard_infeasible_en_repivot_no_crashea():
    """Si el re-plan es INFEASIBLE (fijos en conflicto) devuelve estado y diff de congelados."""
    svcs, camiones, tm, prev = _escenario_congelado()
    # forzamos un conflicto: S01 fijado al mismo camion T00 con solape sobre S00
    snap = Snapshot(
        ahora=550.0,
        estado_servicio={"S00": EstadoServicio.EN_RUTA, "S01": EstadoServicio.EN_RUTA,
                         "S02": EstadoServicio.ASIGNADO, "S03": EstadoServicio.ASIGNADO},
        inicio_real={"S00": 500.0, "S01": 510.0},  # solapan en T00 -> NoOverlap roto
        salida_programada={"S02": 800.0, "S03": 850.0},
        camion={"S00": "T00", "S01": "T00", "S02": "T01", "S03": "T02"},
        re_pivotes={}, ultimo_pivote={}, camiones_fuera=(),
    )
    prev2 = _plan_manual(list(prev.asignaciones))
    plan, diff, resumen = repivotar(svcs, camiones, tm, snap, prev2, PP, PV)
    assert plan.estado == "INFEASIBLE"
    assert plan.objetivo is None
    assert resumen["decision"] == "SIN SOLUCION (cand y ref infeasible)"