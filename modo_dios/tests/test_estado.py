"""El exportador de estado cumple el esquema EXACTO y las coordenadas del CSV privado."""

from __future__ import annotations

import json

import pytest

from modo_dios.escenarios import cargar_escenario, ejecutar
from modo_dios.estado import (
    Coordenadas,
    exportar_snapshots,
    validar_estado,
    ENV_COORDS,
)
from modo_dios.motor import EngineDios, renombrar_camiones
from sim.config import SimConfig
from sim.policies import crear_politica
from sim.predictors import TablaMedianasPredictor
from sim.scenarios import generar_mundo


KEYS_TOP = {"t_min", "hora", "camiones", "servicios", "eventos", "pivotes"}
KEYS_CAMION = {"id", "lat", "lng", "estado", "servicio", "factor"}
KEYS_SERVICIO = {"id", "destino", "lat", "lng", "ventana", "eta_min", "estado",
                 "critico", "expo", "camion"}
KEYS_EVENTO = {"t_min", "tipo", "objetivo", "origen"}
KEYS_PIVOTE = {"t_min", "servicio", "de", "a"}


def test_exportador_cumple_esquema_exacto(datos_sint):
    esc = cargar_escenario("dia_normal")
    res = ejecutar(esc, "greedy", hasta="10:00", snapshots=True, paso=30, datos=datos_sint)
    for snap in res["snapshots"]:
        assert set(snap.keys()) == KEYS_TOP
        assert validar_estado(snap) == []
        assert isinstance(snap["t_min"], (int, float)) and ":" in snap["hora"]
        for c in snap["camiones"]:
            assert set(c.keys()) == KEYS_CAMION
            assert c["estado"] in ("en_ruta", "en_cd", "libre", "falla")
            assert isinstance(c["factor"], (int, float))
        for s in snap["servicios"]:
            assert set(s.keys()) == KEYS_SERVICIO
            assert s["estado"] in ("programado", "asignado", "en_ruta", "entregado", "atrasado")
            assert isinstance(s["critico"], bool) and isinstance(s["expo"], bool)
            assert len(s["ventana"]) == 2
        for e in snap["eventos"]:
            assert set(e.keys()) == KEYS_EVENTO
        for p in snap["pivotes"]:
            assert set(p.keys()) == KEYS_PIVOTE


def test_coordenadas_csv_privado_e_interpolacion(datos_sint, coords_csv, monkeypatch):
    monkeypatch.setenv(ENV_COORDS, str(coords_csv))
    coords = Coordenadas.desde_entorno()
    assert len(coords) > 0

    cfg = SimConfig()
    mundo = renombrar_camiones(generar_mundo(datos_sint, 3, "normal", cfg))
    eng = EngineDios(mundo, crear_politica("greedy", mundo), TablaMedianasPredictor(datos_sint),
                     cfg=cfg, coords=coords)
    eng.run_until("10:00")
    snap = eng.snapshot()
    assert validar_estado(snap) == []
    con_lat = [c for c in snap["camiones"] if c["lat"] is not None]
    assert con_lat, "con CSV de coordenadas los camiones deben traer lat/lng"
    en_ruta = [c for c in snap["camiones"] if c["estado"] == "en_ruta"]
    for c in en_ruta:
        if c["lat"] is not None:
            assert -90 <= c["lat"] <= 90 and -180 <= c["lng"] <= 180
    serv = [s for s in snap["servicios"] if s["lat"] is not None]
    assert serv, "los servicios deben traer coordenadas de su destino"


def test_sin_coordenadas_van_null(datos_sint):
    esc = cargar_escenario("dia_normal")
    res = ejecutar(esc, "greedy", hasta="10:00", snapshots=True, paso=60, datos=datos_sint)
    snap = res["snapshots"][0]
    assert all(c["lat"] is None and c["lng"] is None for c in snap["camiones"])
    assert all(s["lat"] is None and s["lng"] is None for s in snap["servicios"])


def test_exportar_un_json_por_snapshot_y_rechaza_repo(datos_sint, tmp_path):
    esc = cargar_escenario("dia_normal")
    res = ejecutar(esc, "greedy", hasta="08:00", snapshots=True, paso=30, datos=datos_sint)
    out = tmp_path / "estado_out"
    rutas = exportar_snapshots(res["snapshots"], out, prefijo="demo")
    assert len(rutas) == len(res["snapshots"])
    primero = json.loads(rutas[0].read_text(encoding="utf-8"))
    assert set(primero.keys()) == KEYS_TOP
    assert validar_estado(primero) == []

    from modo_dios.estado import REPO_ROOT
    with pytest.raises(ValueError):
        exportar_snapshots(res["snapshots"][:1], REPO_ROOT / "no_permitido")
