"""Tests del modelo de paradas (4 piezas, dictamen 23) — uno por pieza real + partición.

Piezas: (1) dwell_principal (primera+última, estrato conservado `cola_larga_predio`, mezcla
`porton_corta`) · (2) interiores · (4) micro_densa_tramite · (5) espera_larga_tramite.
Todo corre sobre parámetros IN-LINE (CI no tiene los artefactos privados) y dobles de perfil:
el artefacto real se prueba por su contrato (sha256_body / AVISO) con archivos temporales.

Unidades: duraciones en min; las participaciones son % de min o de rachas (declaradas en el
artefacto). Tolerancias de test fijadas ANTES de correr; no son umbrales del gate.
"""
from __future__ import annotations

import json
from typing import Tuple

import numpy as np
import pytest

from sim.config import ESCENARIOS, SimConfig
from sim.rng import KeyedRNG
from sim.timemodel import (ParadasModel, TruthModel, cargar_paradas_modelo,
                           clasificar_racha, minutos_por_estado)

SEED = 20261221


def _params(p5: float = 0.0) -> dict:
    return {
        "version": 1,
        "piezas": {
            "dwell_principal.primera": {"pool_min": [5.0] * 7 + [3.8, 45.0, 60.0],
                                        "pool_estrato": ["operativo"] * 7
                                        + ["porton_corta", "cola_larga_predio", "cola_larga_predio"]},
            "dwell_principal.ultima": {"pool_min": [4.0] * 8 + [50.0],
                                       "pool_estrato": ["operativo"] * 8 + ["cola_larga_predio"]},
            "interiores": {"pool_min": [1.5, 2.0, 3.0],
                           "pool_estrato": ["operativo"] * 3,
                           "dist_n_por_visita": {"0": 7, "1": 2, "2": 1}},
            "micro_densa_tramite": {},
            "espera_larga_tramite": {"p_espera_larga_por_racha": p5,
                                     "pool_semilla_min": [40.0, 55.0]},
        },
    }


class _PerfilDoble:
    """Doble del instrumento de micro-paradas: dos paradas fijas por pierna (0,5 + 2,0 min)."""

    def costos_pausas(self, rng, clave, duracion_min) -> Tuple[float, ...]:
        if duracion_min < 5.0:
            return ()
        return (0.5, 2.0)


def _modelo(p5: float = 0.0, seed: int = SEED, det: bool = False) -> ParadasModel:
    return ParadasModel(KeyedRNG(seed), _params(p5), deterministic=det, perfil_micro=_PerfilDoble())


# ------------------------------------------------------------------ pieza 1: dwell_principal
def test_pieza1_dwell_principal_sin_truncado_y_estrato():
    m = _modelo()
    vistos = set()
    for i in range(3000):
        total, det = m.estadia_en_predio("N1", ("k", i))
        assert det["min_dwell_principal"] + det["min_interiores"] == pytest.approx(total)
        # solo valores del pool: nada inventado y NADA truncado (el máx del pool tiene que salir)
        vistos.add(det["min_dwell_principal"])
        # estrato = regla declarada: >30 min exactamente cuando toca
        assert (det["n_cola_larga_predio"] > 0) == (det["min_cola_larga_predio"] > 0)
    assert max(v for v in vistos if v > 30.0) == pytest.approx(110.0)  # 60 (primera) + 50 (última)
    assert any(v > 30.0 for v in vistos)        # el estrato cola_larga_predio EXISTE y se conserva
    # matriz (pieza, estrato) del dictamen 24: el estrato se reporta aparte en resumen()
    res = m.resumen()
    assert res["min_porton_corta"] > 0.0
    assert res["min_estrato_dwell_principal.cola_larga_predio"] > 0.0


# ------------------------------------------------------------------- pieza 2: interiores
def test_pieza2_interiores_distribucion_y_duracion():
    m = _modelo()
    n_visitas, con_interior = 10000, 0
    for i in range(n_visitas):
        total, det = m.estadia_en_predio("N1", ("k", i))
        if det["n_interiores"] >= 1:
            con_interior += 1
        assert det["min_interiores"] >= 0.0
    # dist in-line {0:7, 1:2, 2:1} => P(>=1 interior) = 30 % ±3 pp (tolerancia pre-fijada)
    assert abs(con_interior / n_visitas - 0.30) <= 0.03
    m2 = _modelo(det=True)
    _, det_det = m2.estadia_en_predio("N1", ("k", 1))
    # en determinista el n sale de la MEDIA: (0*7 + 1*2 + 2*1)/10 = 0,4 => 0 interiores
    assert det_det["n_interiores"] == 0
    assert det_det["min_interiores"] == 0.0


# ------------------------------------------ test de PARTICIÓN sin-solape (regla dictamen 23)
def test_particion_sin_solape_clasificar_racha():
    casos = [
        # (posicion, banda, min) -> (pieza, estrato) exactamente UNO
        (("primera", "50-100", 9.16), ("dwell_principal", "operativo")),
        (("primera", "0-25", 3.8), ("dwell_principal", "porton_corta")),
        (("primera", "50-100", 57.87), ("dwell_principal", "cola_larga_predio")),
        (("ultima", "0-25", 45.0), ("dwell_principal", "cola_larga_predio")),   # la cola gana
        (("interior", "0-25", 1.75), ("interiores", "operativo")),              # banda no aplica
        (("interior", "50-100", 42.0), ("interiores", "cola_larga_predio")),
    ]
    for entrada, esperado in casos:
        assert clasificar_racha(*entrada) == esperado
    # conservación: N rachas arbitrarias se reparten 1:1, sin duplicados ni pérdidas
    filas = [(p, b, float(n)) for p in ("primera", "interior", "ultima")
             for b in ("0-25", "50-100") for n in (1.0, 25.0, 45.0)]
    etiquetas = [clasificar_racha(*f) for f in filas]
    assert len(etiquetas) == len(set(zip(filas, etiquetas))) == len(filas)
    for (pieza, estrato) in etiquetas:
        assert pieza in ("dwell_principal", "interiores")
        assert estrato in ("operativo", "porton_corta", "cola_larga_predio")


# ------------------------------------------------------ pieza 4: micro_densa (costo en tramo)
def test_pieza4_costo_minuto_solo_en_tramo():
    m = _modelo(p5=0.0)
    extra, det = m.pausas_tramite(60.0, ("leg", 1))
    assert extra == pytest.approx(2.5)            # 0,5 + 2,0 del doble, cero remezcla
    assert det["pieza4_min"] == pytest.approx(2.5) and det["pieza5_min"] == 0.0
    extra_corta, _ = m.pausas_tramite(3.0, ("leg", 2))
    assert extra_corta == 0.0                     # guarda física: pierna corta no admite paradas
    resumen = m.resumen()
    assert resumen["min_micro_densa_tramite"] == pytest.approx(2.5)
    assert resumen["min_espera_larga_tramite"] == 0.0
    assert resumen["min_dwell_principal"] == 0.0  # QC anti-doble-cómputo: piezas separadas


# ------------------------------------- pieza 5: espera_larga (mezcla; SIN truncado por magnitud)
def test_pieza5_mezcla_espera_larga_regimen():
    m = _modelo(p5=1.0)
    extra, det = m.pausas_tramite(60.0, ("leg", 3))
    assert det["pieza5_min"] == pytest.approx(extra)
    assert det["pieza4_min"] == 0.0
    # duraciones SOLO de la semilla (40,0 / 55,0) — valores crudos, jamás recortados por magnitud
    for i in range(50):
        e2, _ = m.pausas_tramite(60.0, ("leg", 3, "bis", i))
        assert e2 in (80.0, 95.0, 110.0)   # exacto: 2 semillas por pierna (40+40 / 40+55 / 55+55)
        # (este assert era un supersete flojo; endurecido por el dictamen 24 P3-3)
    m0 = _modelo(p5=0.0)
    e0, det0 = m0.pausas_tramite(60.0, ("leg", 4))
    assert det0["pieza5_min"] == 0.0 and e0 == pytest.approx(2.5)


# ----------------------------------------------- OFF byte-idéntico (arquitectura, dictamen 22)
def test_off_es_byte_identico_y_switch_por_env(monkeypatch):
    monkeypatch.delenv("SOPTRALOC_PARADAS_MODEL", raising=False)
    cfg = SimConfig()
    assert cfg.paradas_model is False               # default OFF en el repo
    monkeypatch.setenv("SOPTRALOC_PARADAS_MODEL", "on")
    assert SimConfig().paradas_model is True


def test_off_wrapper_no_suma_nada(datos_sinteticos):
    cfg = SimConfig(paradas_model=False)
    truth = TruthModel(datos_sinteticos.topologia, cfg, KeyedRNG(SEED).child("truth"),
                       ESCENARIOS["normal"], deterministic=True)
    assert truth.paradas is None
    nodos = [n for n in truth.topo.nodos if n != "HUB"]
    pares = [("HUB", nodos[0])] + ([(nodos[0], nodos[1])] if len(nodos) > 1 else [])
    for i, (a, b) in enumerate(pares):
        k = ("t", i)
        assert truth.tramo(a, b, 400.0, k) == truth._tramo_sin_paradas(a, b, 400.0, k)


# --------------------------------------------------------------------- determinismo (mismo seed)
def test_determinismo_mismo_seed():
    m1, m2 = _modelo(), _modelo()
    for i in range(200):
        assert m1.estadia_en_predio("N1", ("k", i)) == m2.estadia_en_predio("N1", ("k", i))
        assert m1.pausas_tramite(60.0, ("leg", i)) == m2.pausas_tramite(60.0, ("leg", i))
    assert m1.resumen() == m2.resumen()


# ------------------------------------------ contrato del artefacto (sha256_body + AVISO regla única)
def test_cargador_sha_y_aviso(tmp_path, monkeypatch, capsys):
    cuerpo = {"version": 1, "piezas": {}}
    import hashlib
    sha = hashlib.sha256(json.dumps(cuerpo, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    ruta = tmp_path / "paradas_modelo_v1.json"
    ruta.write_text(json.dumps({**cuerpo, "sha256_body": sha}), encoding="utf-8")
    monkeypatch.setenv("SOPTRALOC_PARADAS_MODELO", str(ruta))
    datos = cargar_paradas_modelo()
    assert datos["sha256_body"] == sha
    assert datos["_fuente"] == ruta.name        # basename, jamás ruta absoluta (dictamen 24 P3-2)
    assert "AVISO PARADAS_VERSION" not in capsys.readouterr().err
    # version fuera de contrato => AVISO greppable pero carga (regla unificada dictamen 15/17)
    cuerpo2 = {"version": 2, "piezas": {}}
    sha2 = hashlib.sha256(json.dumps(cuerpo2, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    ruta.write_text(json.dumps({**cuerpo2, "sha256_body": sha2}), encoding="utf-8")
    cargar_paradas_modelo()
    assert "AVISO PARADAS_VERSION" in capsys.readouterr().err
    # sha adulterado => error duro, nada de degradar en silencio
    ruta.write_text(json.dumps({**cuerpo, "sha256_body": "muerta"}), encoding="utf-8")
    with pytest.raises(RuntimeError):
        cargar_paradas_modelo()


# ============================================ coherencia tramo_min / tramo_mov_min (dictamen 28/29)
def _topo_stub(fuente: str = "tramo_min"):
    class _T:
        pass
    t = _T()
    t.fuente_tiempo_base = fuente
    t.tramo_pool_media_min = 100.0
    t.ruta = lambda nodo: None
    t.nodos = {}
    t.franja_global = {}
    return t


def _artefacto_valido(tmp_path):
    import hashlib
    cuerpo = _params()
    sha = hashlib.sha256(json.dumps(cuerpo, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    ruta = tmp_path / "paradas_modelo_v1.json"
    ruta.write_text(json.dumps({**cuerpo, "sha256_body": sha}), encoding="utf-8")
    return ruta


def _truth(fuente: str, paradas: bool) -> TruthModel:
    return TruthModel(_topo_stub(fuente), SimConfig(paradas_model=paradas),
                      KeyedRNG(SEED), ESCENARIOS["normal"], deterministic=True)


def test_matriz_coherencia(monkeypatch, tmp_path):
    # 2 combinaciones sanas ...
    _truth("tramo_min", False)
    monkeypatch.setenv("SOPTRALOC_PARADAS_MODELO", str(_artefacto_valido(tmp_path)))
    _truth("tramo_mov_min", True)
    # ... y 2 errores duros (las de la matriz del dictamen 29)
    with pytest.raises(RuntimeError, match="demasiado rapido|mundo demasiado"):
        _truth("tramo_mov_min", False)
    with pytest.raises(RuntimeError, match="dos veces"):
        _truth("tramo_min", True)


def test_minutos_por_estado_corte_unico():
    ts = np.array([0.0, 60, 120, 180, 240, 300, 360, 420])
    vel = np.array([10.0, 5, 0, 0, 8, 0, 12, 9])
    assert minutos_por_estado(ts, vel, 0, 420, "movimiento") == pytest.approx(2.0)
    assert minutos_por_estado(ts, vel, 0, 420, "quieto") == pytest.approx(1.0)
    # dt cap 120 s anti-hueco: 5 min entre dos quietos cuentan como 2
    ts2 = np.array([0.0, 300])
    vel2 = np.array([0.0, 0])
    assert minutos_por_estado(ts2, vel2, 0, 300, "quieto") == pytest.approx(2.0)


def test_reconstruccion_aviso(capsys):
    truth = _truth("tramo_min", False)
    truth._recons.update(n=1, suma_base=200.0, suma_pausas=0.0)   # ref = 100 => delta +1,0
    res = truth.resumen_paradas()
    assert res["reconstruccion_tramo_delta"] == pytest.approx(1.0)
    assert "AVISO RECONSTRUCCION_TRAMO" in capsys.readouterr().err
    truth2 = _truth("tramo_min", False)
    truth2._recons.update(n=1, suma_base=105.0, suma_pausas=0.0)  # delta 0,05 dentro de 0,10
    r2 = truth2.resumen_paradas()
    assert r2["reconstruccion_tramo_delta"] == pytest.approx(0.05)
    assert "AVISO RECONSTRUCCION_TRAMO" not in capsys.readouterr().err


def test_mov_sin_medida_no_se_rellena(tmp_path):
    from sim.data import _leer_pools_csv
    p = tmp_path / "viajes.csv"
    p.write_text("ruta,tramo_min,tramo_mov_min,permanencia_min,salida_origen\n"
                 "R1,100,90,50,2026-12-02 08:00:00\n"
                 "R1,120,,60,2026-12-03 08:00:00\n"
                 "R1,200,180,70,2026-11-20 08:00:00\n", encoding="utf-8")
    pools, n_filas, info = _leer_pools_csv(p, {"R1": ""}, 30,
                                          col_tramo="tramo_mov_min", filtro_dev=True)
    assert n_filas == 3
    assert info["sin_medida"] == 1          # la vacía: hueco declarado, jamás imputada
    assert info["en_ventana_dev"] == 2      # filas de dev (antes del descuento de vacías)
    assert pools["R1"][0] == [90.0]         # la de noviembre NO entra: vaso 2 manda
    # AJUSTE dictamen 31: la ref del centinela se acumula DESPUÉS de los filtros (misma población
    # que los pools) — solo la fila 1 pasó todos los filtros:
    assert info["tramo_min_media"] == pytest.approx(100.0)
    assert info["tramo_min_media_columna"] == pytest.approx((100 + 120 + 200) / 3)  # externa


def test_off_byte_identico_de_pools(tmp_path):
    from sim.data import _leer_pools_csv
    p = tmp_path / "viajes.csv"
    p.write_text("ruta,tramo_min,tramo_mov_min,permanencia_min,salida_origen\n"
                 "R1,100,90,50,2026-12-02 08:00:00\n"
                 "R1,200,180,70,2026-11-20 08:00:00\n", encoding="utf-8")
    pools, _n, info = _leer_pools_csv(p, {"R1": ""}, 30)
    assert pools["R1"][0] == [100.0, 200.0]   # columna clásica, sin filtro, sin cortes nuevos
    assert info["sin_medida"] == 0
    assert info["tramo_min_media"] == pytest.approx(150.0)   # ref post-filtros = misma población
