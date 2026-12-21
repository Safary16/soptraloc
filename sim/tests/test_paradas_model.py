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

import pytest

from sim.config import ESCENARIOS, SimConfig
from sim.rng import KeyedRNG
from sim.timemodel import (ParadasModel, TruthModel, cargar_paradas_modelo,
                           clasificar_racha)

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
