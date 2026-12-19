"""Anti-loop: re_pivotes <= 2 por servicio, cooldown de 15 min, sin A->B->A."""

from __future__ import annotations

import pytest

from sim.config import SimConfig
from sim.predictors import TablaMedianasPredictor

from .dobles import PingPong, PivotaTodo, correr

ESTRATOS = ("moderado", "extremo", "cisne_negro")


@pytest.fixture(scope="module")
def pred(datos_sinteticos):
    return TablaMedianasPredictor(datos_sinteticos)


def _servicios(datos, pred, politica, modo="active", n=12):
    for estrato in ESTRATOS:
        for k in range(n):
            c = correr(datos, politica(), estrato, 5000 + k, predictor=pred, modo=modo)
            yield c["resultado"], c["engine"].resumen_servicios()


@pytest.mark.parametrize("modo", ["active", "shadow"])
def test_re_pivotes_nunca_supera_2(datos_sinteticos, pred, modo):
    tope, hubo_tres = 0, 0
    for res, svcs in _servicios(datos_sinteticos, pred, PivotaTodo, modo):
        for s in svcs:
            tope = max(tope, s["re_pivotes"])
            assert s["re_pivotes"] <= 2
        assert res["metricas"]["max_re_pivotes_servicio"] <= 2
        hubo_tres += res["bloqueos"].get("MAX_RE_PIVOTES", 0)
    assert tope == 2, "la politica adversarial debio llegar al tope (si no, el test no prueba nada)"
    assert hubo_tres > 0, "el tercer intento debe quedar registrado como bloqueo MAX_RE_PIVOTES"


def test_cooldown_de_15_minutos_entre_pivotes(datos_sinteticos, pred):
    cfg = SimConfig()
    pares = 0
    for _, svcs in _servicios(datos_sinteticos, pred, PivotaTodo):
        for s in svcs:
            ts = s["pivot_ts"]
            for a, b in zip(ts, ts[1:]):
                pares += 1
                assert b - a >= cfg.cooldown_min - 1e-9, f"pivotes a {b - a:.2f} min (< cooldown)"
    assert pares > 0


def test_cooldown_bloquea_intentos_repetidos(datos_sinteticos, pred):
    total = 0
    for res, _ in _servicios(datos_sinteticos, pred, PivotaTodo):
        total += res["bloqueos"].get("COOLDOWN", 0)
    assert total > 0


def test_sin_ida_y_vuelta_a_b_a(datos_sinteticos, pred):
    aba = 0
    for res, svcs in _servicios(datos_sinteticos, pred, PingPong):
        aba += res["bloqueos"].get("ANTI_LOOP_ABA", 0)
        for s in svcs:
            # La regla es sobre PIVOTES. Un no-show puede dejar al camion destino ausente y el
            # operador puede recuperar despues con un camion previo: eso no es un pivote A->B->A.
            usados = set()
            for p in s["pivot_log"]:
                if p["tipo"] != "reasignar":
                    continue
                assert p["a"] not in usados, "un pivote volvio a un camion del que ya habia salido"
                if p["de"] is not None:
                    usados.add(p["de"])
    assert aba > 0, "PingPong debio intentar volver al camion anterior"


def test_re_pivotes_se_cuentan_en_metricas(datos_sinteticos, pred):
    for res, svcs in _servicios(datos_sinteticos, pred, PivotaTodo, n=6):
        m = res["metricas"]
        pivoteados = sum(1 for s in svcs if s["re_pivotes"] > 0)
        assert m["n_servicios_pivoteados"] == pivoteados
        assert m["n_pivotes"] == sum(s["re_pivotes"] for s in svcs)
        assert m["n_re_pivotes"] == m["n_pivotes"] - pivoteados


def test_re_pivotes_en_datos_reales(entorno_real, datos_reales):
    pred = TablaMedianasPredictor(datos_reales)
    for k in range(10):
        c = correr(datos_reales, PivotaTodo(), "cisne_negro", 3000 + k, predictor=pred)
        for s in c["engine"].resumen_servicios():
            assert s["re_pivotes"] <= 2
            # Un no-show puede devolver el servicio al pool y el operador puede recuperarlo
            # con un camion previo. La prohibicion A->B->A se verifica sobre pivotes reales.
            usados = set()
            for p in s["pivot_log"]:
                if p["tipo"] != "reasignar":
                    continue
                assert p["a"] not in usados
                if p["de"] is not None:
                    usados.add(p["de"])
            for a, b in zip(s["pivot_ts"], s["pivot_ts"][1:]):
                assert b - a >= 15.0 - 1e-9
