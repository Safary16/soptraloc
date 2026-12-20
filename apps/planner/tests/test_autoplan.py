"""Tests del motor autoplan (CP-SAT): EXPO duro, cadena 2 tramos, no-asignados,
guarda de estado con INFEASIBLE, costo de cambio y determinismo. Solo datos sinteticos.
Safary16
"""

from __future__ import annotations

from apps.planner.autoplan import ParametrosPlanner, planificar
from apps.planner.model import Camion, Servicio, Tramo
from apps.planner.sintetico import MundoSintetico, TimeModelSintetico, generar_instancia

PP = ParametrosPlanner(limite_seg=8.0, workers=2, seed=7)


def _tiny() -> tuple:
    m = MundoSintetico(seed=1, n_terminales=2, n_cd=1, L=10.0, escala_km=1.0)
    tm = TimeModelSintetico(m, vel_kmh=40.0, base_min=10.0, transbordo=(15.0, 25.0), seed=1)
    return m, tm


# ---------------------------------------------------------------------------------------
def test_expo_nunca_atrasa():
    """EXPO con ventana dura: atraso P50 == 0 para toda EXPO asignada."""
    svcs, camiones, _m, tm = generar_instancia(seed=11, n_servicios=40, n_camiones=20, frac_expo=0.3)
    plan = planificar(svcs, camiones, tm, PP)
    assert plan.factible
    expo = [s for s in svcs if s.es_expo]
    for s in expo:
        a = plan.asignacion_de(s.id, s.entrega_tramo)
        if a is not None:  # asignada -> dentro de ventana (P90 hard => P50 <= P90 <= fin)
            assert a.fin <= s.ventana_fin + 1e-6, f"EXPO {s.id} atrasada (arrival {a.fin} > {s.ventana_fin})"


def test_expo_ventana_imposible_queda_sin_asignar_no_atrasada():
    """EXPO imposible de cumplir en horario -> SIN ASIGNAR (escalar), nunca atrasada."""
    m, tm = _tiny()
    camiones = [Camion("T00", disponible_desde=600.0, posicion="T01", conductor="DRV-0")]
    expo = Servicio("E00", "expo", ventana_ini=480.0, ventana_fin=510.0,
                    tramos=(Tramo("E00#carry", "T01", "C01"),))
    plan = planificar([expo], camiones, tm, PP)
    assert plan.factible
    assert expo.id in plan.no_asignados
    assert plan.asignacion_de("E00") is None


def test_cadena_dos_tramos_transbordo():
    """Si un servicio de 2 tramos queda completo, el tramo 2 parte tras tramo 1 + transbordo."""
    svcs, camiones, _m, tm = generar_instancia(seed=3, n_servicios=15, n_camiones=10, frac_2_tramos=1.0)
    plan = planificar(svcs, camiones, tm, PP)
    assert plan.factible
    tb50, _ = tm.transbordo()
    verificados = 0
    for s in svcs:
        if len(s.tramos) == 2:
            a1 = plan.asignacion_de(s.id, 0)
            a2 = plan.asignacion_de(s.id, 1)
            if a1 is not None and a2 is not None:
                assert a2.inicio >= a1.fin + tb50 - 1e-6, f"{s.id}: tramo2 {a2.inicio} < tramo1 fin {a1.fin} + tb"
                verificados += 1
    assert verificados >= 3  # al menos unos cuantos completos


def test_no_asignados_con_capacidad_insuficiente():
    """Con mas servicios que capacidad, algunos quedan sin asignar (penalidad), no infra factible."""
    m, tm = _tiny()
    camiones = [Camion("T00", 540.0, "T01"), Camion("T01", 600.0, "T02")]
    svcs = [
        Servicio(f"S{i:02d}", "imp", 600.0, 700.0,
                 tramos=(Tramo(f"S{i:02d}#carry", "T01", "C01"),), ready=540.0)
        for i in range(20)
    ]
    # dos servicios cuya liberacion llega DESPUES del cierre de ventana: imposibles
    for i in (20, 21):
        svcs.append(Servicio(f"S{i:02d}", "imp", 600.0, 700.0,
                             tramos=(Tramo(f"S{i:02d}#carry", "T01", "C01"),), ready=1300.0))
    plan = planificar(svcs, camiones, tm, PP)
    assert plan.factible
    assert "S20" in plan.no_asignados and "S21" in plan.no_asignados
    assert len(plan.no_asignados) >= 2
    # los no asignados no generan atraso
    for sid in plan.no_asignados:
        assert sid not in [a.servicio_id for a in plan.asignaciones]


def test_guard_infeasible_no_lee_valores():
    """Guard de estado: con INFEASIBLE, objetivo None y asignaciones vacias (sin crashear)."""
    m, tm = _tiny()
    camiones = [Camion("T00", 540.0, "T01")]
    svcs = [
        Servicio("A", "imp", 500.0, 900.0, tramos=(Tramo("A#carry", "T01", "C01"),), ready=500.0),
        Servicio("B", "imp", 500.0, 900.0, tramos=(Tramo("B#carry", "T01", "C01"),), ready=500.0),
    ]
    from apps.planner.autoplan import resolver

    # dos servicios fijos al MISMO camion con intervalos que se solapan -> NoOverlap infeasible
    plan = resolver(svcs, camiones, tm, PP, fijos={(0, 0): (0, 500.0), (1, 0): (0, 505.0)})
    assert plan.estado == "INFEASIBLE"
    assert not plan.factible
    assert plan.objetivo is None
    assert plan.cota is None
    assert plan.asignaciones == ()
    assert len(plan.no_asignados) == 2  # informe defensivo: todo sin asignar


def test_costo_cambio_reduce_reasignaciones():
    """La perilla de costo de cambio (20 min de atraso por reasignacion) reduce los cambios.

    Escenario: 4 servicios apurados (ventana [520, 580]) y 2 camiones. Un hint que mete
    los 4 en un solo camion los atrasa ~20-40 min. Sin costo de cambio el solver reparte
    (2 reasignaciones); con costo de cambio > atraso ahorrado, se queda con el hint.
    """
    m = MundoSintetico(seed=1, n_terminales=2, n_cd=1, L=10.0, escala_km=1.0)
    m.nodes["T01"] = (0.0, 0.0)
    m.nodes["T02"] = (9.0, 9.0)
    m.nodes["C01"] = (5.0, 3.0)
    tm = TimeModelSintetico(m, vel_kmh=40.0, base_min=10.0, transbordo=(15.0, 25.0), seed=1)
    camiones = [Camion("T0", 540.0, "T01"), Camion("T1", 540.0, "T01")]
    svcs = [
        Servicio(f"S{i}", "imp", 520.0, 580.0,
                 tramos=(Tramo(f"S{i}#carry", "T01", "C01"),), ready=540.0)
        for i in range(4)
    ]
    from apps.planner.autoplan import resolver

    # duracion real P50 del tramo (redondeada como en el solver)
    d_i = int(round(tm.tramo(svcs[0].tramos[0], camiones[0], 0.0)[0]))
    hint_todo_en_T0 = {(i, 0): 0 for i in range(4)}
    w0 = resolver(svcs, camiones, tm, PP, hint=hint_todo_en_T0, w_cambio=0.0)
    # costo de cambio entre 'dejar al 2do atrasado (d min)' y 'mover al 3ro (2d min)'
    wc = resolver(svcs, camiones, tm, PP, hint=hint_todo_en_T0, w_cambio=15 * d_i)
    assert w0.factible and wc.factible
    # sin costo: reparte en 2 camiones (>= 2 cambios) y cura casi todo el atraso
    assert w0.reasignaciones >= 2
    # con costo de cambio (15*d_i entre d_i y 2*d_i): solo mueve lo que paga la pena
    assert wc.reasignaciones < w0.reasignaciones
    assert wc.reasignaciones <= 1


def test_determinismo_seed_1_worker():
    """Mismo seed + 1 worker => plan identico (mismo camion y mismo inicio)."""
    svcs, camiones, _m, tm = generar_instancia(seed=42, n_servicios=25, n_camiones=12)
    q = ParametrosPlanner(limite_seg=6.0, workers=1, seed=123)
    p1 = planificar(svcs, camiones, tm, q)
    p2 = planificar(svcs, camiones, tm, q)
    assert p1.factible and p1.estado == p2.estado
    d1 = {(a.servicio_id, a.tramo_idx): (a.camion_id, a.inicio) for a in p1.asignaciones}
    d2 = {(a.servicio_id, a.tramo_idx): (a.camion_id, a.inicio) for a in p2.asignaciones}
    assert d1 == d2


def test_entregado_no_se_replanifica():
    """(sanity) un plan factible trae asignaciones que respetan disponibilidad y ventana de inicio."""
    svcs, camiones, _m, tm = generar_instancia(seed=9, n_servicios=20, n_camiones=25)
    plan = planificar(svcs, camiones, tm, PP)
    assert plan.factible
    for s in svcs:
        a = plan.asignacion_de(s.id)
        if a is None:
            continue
        assert a.inicio >= s.ready - 1e-6
        assert a.fin <= s.ventana_fin + 1e-6 or s.tipo != "expo"