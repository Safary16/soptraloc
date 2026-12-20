"""Carga y sanidad de los 5 escenarios tipo examen."""

from __future__ import annotations

from sim.config import ESCENARIOS

from modo_dios.escenarios import (
    ORDEN_ESCENARIOS,
    cargar_escenario,
    eventos_norm,
    listar_escenarios,
    preparar_motor,
)
from modo_dios.estado import TIPOS_EVENTO
from modo_dios.motor import parse_hora


def test_carga_de_los_5_escenarios():
    nombres = listar_escenarios()
    assert set(ORDEN_ESCENARIOS) <= set(nombres)
    for nombre in ORDEN_ESCENARIOS:
        esc = cargar_escenario(nombre)
        assert esc["nombre"] == nombre
        assert isinstance(esc["seed"], int)
        assert esc["estrato"] in ESCENARIOS
        assert esc.get("descripcion") and len(esc["descripcion"]) > 40
        assert parse_hora(esc["hasta"]) > 600
        evs = eventos_norm(esc)
        for ev in evs:
            assert ev["tipo"] in TIPOS_EVENTO, ev
            assert 300 <= ev["t_min"] <= 1500, ev
        assert evs == sorted(evs, key=lambda e: e["t_min"])


def test_los_escenarios_de_caos_tienen_eventos():
    con_eventos = [n for n in ORDEN_ESCENARIOS if eventos_norm(cargar_escenario(n))]
    assert len(con_eventos) == 4
    assert "dia_normal" not in con_eventos


def test_escenario_prepara_motor_con_datos_sinteticos(datos_sint):
    esc = cargar_escenario("dia_normal")
    eng = preparar_motor(esc, "greedy", datos=datos_sint)
    assert eng.t == eng.cfg.t_inicio
    assert all(c.id.startswith("C") for c in eng.camiones)
    snap = eng.snapshot()
    assert snap["t_min"] == eng.cfg.t_inicio
