"""EXPO nunca es reprogramable ni reasignable; el retorno de vacio es automatico."""

from __future__ import annotations

import pytest

from sim.predictors import TablaMedianasPredictor

from .dobles import PivotaTodo, correr

ESTRATOS = ("normal", "moderado", "extremo", "cisne_negro")


@pytest.fixture(scope="module")
def pred(datos_sinteticos):
    return TablaMedianasPredictor(datos_sinteticos)


def _corridas(datos, pred, n=10):
    for estrato in ESTRATOS:
        for k in range(n):
            yield correr(datos, PivotaTodo(), estrato, 9000 + k, predictor=pred, modo="active")


def test_expo_jamas_reprogramada_ni_reasignada_aunque_la_politica_lo_intente(datos_sinteticos, pred):
    n_expo = bloqueos_expo = 0
    for c in _corridas(datos_sinteticos, pred):
        eng, res = c["engine"], c["resultado"]
        bloqueos_expo += res["bloqueos"].get("EXPO_INMUTABLE", 0)
        for s in eng.resumen_servicios():
            if s["tipo_mov"] != "expo":
                continue
            n_expo += 1
            assert s["re_pivotes"] == 0
            assert s["reprogramado"] is False
            assert s["ventana"] == s["ventana_original"], "la ventana de un EXPO es fija"
            assert s["camiones_previos"] == [] and s["pivot_log"] == [] and s["pivot_ts"] == []
    assert n_expo > 0, "el mundo debe generar EXPO"
    assert bloqueos_expo > 0, "la politica adversarial debio intentarlo y el motor bloquearlo"


def test_imp_si_se_puede_pivotear_cuando_cumple_las_reglas(datos_sinteticos, pred):
    # el guardrail no es un "bloquear todo": los imp asignados SI pivotean (sin esto el test EXPO seria vacuo)
    total = sum(c["resultado"]["metricas"]["n_pivotes"] for c in _corridas(datos_sinteticos, pred, n=6))
    assert total > 0


def test_expo_en_shadow_tampoco_recibe_sugerencias(datos_sinteticos, pred):
    for estrato in ESTRATOS:
        for k in range(6):
            c = correr(datos_sinteticos, PivotaTodo(), estrato, 700 + k, predictor=pred, modo="shadow")
            assert all(s["tipo_mov"] != "expo" or s["re_pivotes"] == 0 for s in c["engine"].resumen_servicios())
            assert all(sg["servicio"] not in {s["id"] for s in c["engine"].resumen_servicios() if s["tipo_mov"] == "expo"}
                       for sg in c["resultado"]["sugerencias"])


def test_expo_que_pierde_la_ventana_es_fallo_no_reprogramacion(datos_sinteticos, pred):
    for k in range(20):
        c = correr(datos_sinteticos, PivotaTodo(), "cisne_negro", 300 + k, predictor=pred)
        m = c["resultado"]["metricas"]
        assert m["expo_fallidos"] == m["expo_n"] - m["expo_en_ventana"]
        assert m["n_reprogramados"] == sum(1 for s in c["engine"].resumen_servicios() if s["reprogramado"])


def test_entrega_genera_retorno_de_vacio_automatico(datos_sinteticos, pred):
    vistos = {"imp": 0, "expo": 0}
    for k in range(8):
        c = correr(datos_sinteticos, PivotaTodo(), "normal", 100 + k, predictor=pred, trace=True)
        eng = c["engine"]
        hijos = [s for s in eng.servicios[eng.n_main:]]
        assert all(h.tipo_mov == "retorno_vacio" and h.parent is not None for h in hijos)
        for s in eng.resumen_servicios():
            entregado = s["estado"] == "entregado"
            if entregado:
                assert s["tiene_retorno"], "toda entrega debe generar su retorno de vacio"
                vistos[s["tipo_mov"]] += 1
        # los retornos son automaticos: nunca pasan por assign ni por pivote
        assert all(h.modo_asig is None and h.re_pivotes == 0 for h in hijos)
    assert vistos["imp"] > 0 and vistos["expo"] > 0


def test_retorno_de_vacio_no_es_pivotable(datos_sinteticos, pred):
    bloq = 0
    for k in range(6):
        c = correr(datos_sinteticos, PivotaTodo(), "extremo", 50 + k, predictor=pred)
        bloq += c["resultado"]["bloqueos"].get("NO_PIVOTABLE_TIPO", 0)
        eng = c["engine"]
        assert all(h.re_pivotes == 0 and not h.reprogramado for h in eng.servicios[eng.n_main:])
    assert bloq > 0


def test_expo_en_datos_reales(entorno_real, datos_reales):
    pred = TablaMedianasPredictor(datos_reales)
    n = 0
    for k in range(10):
        c = correr(datos_reales, PivotaTodo(), "extremo", 2000 + k, predictor=pred)
        for s in c["engine"].resumen_servicios():
            if s["tipo_mov"] == "expo":
                n += 1
                assert s["re_pivotes"] == 0 and s["ventana"] == s["ventana_original"] and not s["reprogramado"]
    assert n > 0
