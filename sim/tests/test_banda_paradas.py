"""Tests de la pieza 6 (banda 1-30 min observada) de ParadasModel — r18, 22-12-2026.

Decision Safari #5: la banda se calibra desde la distribucion OBSERVADA (artefacto versionado), sin
constantes nuevas. Contratos probados:
  (a) flag OFF (banda=None): resumen() sin claves nuevas y pieza 4 sin filtro (camino byte-identico).
  (b) flag ON: la pieza 4 descarta micro-paradas >= borde inferior de la banda (anti-doble-computo).
  (c) det: la pieza 6 entrega la esperanza r_banda x min_base (sin azar).
  (d) estocastico: el promedio sobre muchas piernas converge a r_banda x min_base (tolerancia 10 %,
      fijada ANTES de correr).
  (e) cargar_banda_1_30 rechaza un artefacto con sha256_body alterado.

Todo en parametros IN-LINE: CI no tiene los artefactos privados.
"""
from __future__ import annotations

import hashlib
import json
from typing import Tuple

import pytest

from sim.rng import KeyedRNG
from sim.timemodel import ParadasModel, cargar_banda_1_30

SEED = 20261222
TOL_RELATIVA_ESTOCASTICA = 0.10


def _params() -> dict:
    return {"version": 1,
            "piezas": {"dwell_principal.primera": {"pool_min": [5.0]},
                       "dwell_principal.ultima": {"pool_min": [5.0]},
                       "interiores": {"pool_min": [1.0], "dist_n_por_visita": {"0": 1}},
                       "espera_larga_tramite": {"p_espera_larga_por_racha": 0.0,
                                                "pool_semilla_min": [40.0]}}}


def _banda_fixture() -> dict:
    """Artefacto minimo con la forma de banda_paradas_1_30_v1 (duraciones 1.5 y 3.0 min)."""
    pool = [1.5, 3.0]
    tasa_h = 6.0                                   # rachas por hora de movimiento
    r = tasa_h * (sum(pool) / len(pool)) / 60.0    # min banda por min movimiento (consistente)
    cuerpo = {"esquema": "soptraloc.banda_paradas_1_30/v1",
              "banda": {"min_min": 1.0, "max_min": 30.0},
              "tramo_fuera_predio": {"r_banda_por_min_movimiento": r,
                                     "tasa_rachas_por_hora_movimiento": tasa_h,
                                     "duraciones_min": pool}}
    return cuerpo


class _PerfilDoble:
    """Doble del instrumento de micro-paradas: 0,5 min (se conserva) y 2,0 min (>= 1, va a pieza 6)."""

    def costos_pausas(self, rng, clave, duracion_min) -> Tuple[float, ...]:
        return (0.5, 2.0) if duracion_min >= 5.0 else ()


def _modelo(banda=None, det: bool = False, seed: int = SEED) -> ParadasModel:
    return ParadasModel(KeyedRNG(seed), _params(), deterministic=det,
                        perfil_micro=_PerfilDoble(), banda=banda)


def _con_sha(cuerpo: dict) -> dict:
    cuerpo = dict(cuerpo)
    cuerpo["sha256_body"] = hashlib.sha256(
        json.dumps(cuerpo, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return cuerpo


# (a) OFF ---------------------------------------------------------------------------------------
def test_a_off_sin_claves_nuevas_y_sin_filtro():
    m = _modelo(banda=None)
    tot, _ = m.pausas_tramite(30.0, ("k", 1))
    assert tot == pytest.approx(2.5)               # 0,5 + 2,0: pieza 4 intacta con flag OFF
    res = m.resumen()
    assert not any("banda" in k for k in res)
    assert "min_banda_1_30_tramite" not in res


# (b) ON: anti-doble-computo -------------------------------------------------------------------
def test_b_on_pieza4_excluye_los_mayores_o_iguales_al_borde():
    m = _modelo(banda=_banda_fixture())
    tot, det = m.pausas_tramite(30.0, ("k", 1))
    assert tot == pytest.approx(0.5)               # solo queda la micro-parada < 1 min
    assert m.resumen()["n_excluidas_pieza4_por_banda"] == 1.0


# (b2) BORDE: micro > max_min no es banda y NO se pierde (fix Flaco 22-12) -----------------------
def test_b2_micro_fuera_de_banda_va_a_pieza5_con_su_duracion():
    class _Perfil3:
        def costos_pausas(self, rng, clave, duracion_min) -> Tuple[float, ...]:
            return (0.5, 2.0, 45.0)

    m = ParadasModel(KeyedRNG(SEED), _params(), deterministic=True,
                     perfil_micro=_Perfil3(), banda=_banda_fixture())
    tot, det = m.pausas_tramite(30.0, ("k", 3))
    assert det["pieza4_min"] == pytest.approx(0.5)      # la micro < 1 min se conserva en pieza 4
    assert det["pieza5_min"] == pytest.approx(45.0)     # la de 45 min: espera larga, sin truncar
    assert tot == pytest.approx(45.5)
    res = m.resumen()
    assert res["n_excluidas_pieza4_por_banda"] == 1.0   # solo la de 2 min (dentro de [1,30])
    assert res["n_fuera_banda_pieza5"] == 1.0           # la de 45 min contada aparte


# (c) det: esperanza ----------------------------------------------------------------------------
def test_c_det_pieza6_es_la_esperanza_r_por_min_base():
    b = _banda_fixture()
    m = _modelo(banda=b, det=True)
    val, det = m.banda_tramite(40.0, ("k", 2))
    r = b["tramo_fuera_predio"]["r_banda_por_min_movimiento"]
    assert val == pytest.approx(r * 40.0)
    assert det["n"] == 0


# (d) estocastico: converge a r x min_base ------------------------------------------------------
def test_d_estocastico_converge_a_r_banda():
    b = _banda_fixture()
    r = b["tramo_fuera_predio"]["r_banda_por_min_movimiento"]
    m = _modelo(banda=b, det=False)
    min_base, n = 30.0, 4000
    suma = sum(m.banda_tramite(min_base, ("pierna", i))[0] for i in range(n))
    media = suma / n
    assert media == pytest.approx(r * min_base, rel=TOL_RELATIVA_ESTOCASTICA)


# (e) sha alterado -> rechazo -------------------------------------------------------------------
def test_e_artefacto_con_sha_alterado_se_rechaza(tmp_path, monkeypatch):
    art = _con_sha(_banda_fixture())
    art["tramo_fuera_predio"]["r_banda_por_min_movimiento"] = 0.99   # alteracion sin recalcular sha
    p = tmp_path / "banda.json"
    p.write_text(json.dumps(art))
    monkeypatch.setenv("SOPTRALOC_BANDA_PARADAS_JSON", str(p))
    with pytest.raises(RuntimeError, match="sha256_body"):
        cargar_banda_1_30()


def test_e_artefacto_valido_se_acepta(tmp_path, monkeypatch):
    p = tmp_path / "banda_ok.json"
    p.write_text(json.dumps(_con_sha(_banda_fixture())))
    monkeypatch.setenv("SOPTRALOC_BANDA_PARADAS_JSON", str(p))
    datos = cargar_banda_1_30()
    assert datos["esquema"] == "soptraloc.banda_paradas_1_30/v1"
    assert datos["_fuente"] == "banda_ok.json"
