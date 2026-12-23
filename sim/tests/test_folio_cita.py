"""Folio anclado en la CITA (hora programada por el cliente), regla de Seba 23-12-2026.

"1 hora atrasado es servicio rechazado" + "desde la hora de programacion": el atraso se mide desde la
hora que programo el cliente (en el simulador, el INICIO de la ventana ORIGINAL; antes no se
descarga), no desde el cierre de la ventana simulada (supuesto del simulador que no existe en la
operacion). Las metricas `_cita` se recalculan aqui servicio por servicio desde `resumen_servicios()`.
"""

from __future__ import annotations

import pytest

from sim.config import SimConfig
from sim.policies import GreedyBaselinePolicy
from sim.predictors import TablaMedianasPredictor

from .dobles import correr

ESTRATOS = ("normal", "moderado", "extremo", "cisne_negro")


@pytest.fixture(scope="module")
def pred(datos_sinteticos):
    return TablaMedianasPredictor(datos_sinteticos)


def test_metricas_cita_cuadran_servicio_por_servicio(datos_sinteticos, pred):
    vistos = {"en_hora": 0, "tarde_30": 0, "rech": 0, "solo_cita": 0}
    for k, estrato in enumerate(ESTRATOS):
        for umbral in (60.0, 20.0):
            cfg = SimConfig().con(umbral_rechazo_min=umbral)
            r = correr(datos_sinteticos, GreedyBaselinePolicy(), estrato, 8100 + k, predictor=pred, cfg=cfg)
            m = r["resultado"]["metricas"]
            servs = r["engine"].resumen_servicios()
            lleg = [x for x in servs if x["llegada_cd"] is not None]
            no_ent = sum(1 for x in servs if x["llegada_cd"] is None)
            a_cita = [max(0.0, x["llegada_cd"] - x["ventana_original"][0]) for x in lleg]
            a_cierre = [max(0.0, x["llegada_cd"] - x["ventana_original"][1]) for x in lleg]
            en_hora = sum(1 for a in a_cita if a <= 1e-9)
            tarde_30 = sum(1 for a in a_cita if 1e-9 < a <= 30.0 + 1e-9)
            rech = sum(1 for a in a_cita if a >= umbral - 1e-6)
            assert m["n_en_hora"] == en_hora
            assert m["n_tarde_30_cita"] == tarde_30
            assert m["n_rechazados_cita"] == rech
            assert m["n_perdidos_cita"] == rech + no_ent
            assert m["perdida_cita_eq"] == pytest.approx(sum(min(a, umbral) for a in a_cita) / umbral + no_ent)
            assert m["atraso_cita_medio_min"] == pytest.approx(sum(a_cita) / len(a_cita))
            # las metricas anteriores no cambian de significado (cierre de la ventana original)
            assert m["n_en_ventana"] == sum(1 for a in a_cierre if a <= 1e-9)
            assert m["n_rechazados"] == sum(1 for a in a_cierre if a >= umbral - 1e-6)
            # la cita es mas exigente que el cierre: nadie puede estar a la hora y fuera de la ventana
            assert m["n_en_hora"] <= m["n_en_ventana"] and m["n_rechazados_cita"] >= m["n_rechazados"]
            vistos["en_hora"] += en_hora
            vistos["tarde_30"] += tarde_30
            vistos["rech"] += rech
            vistos["solo_cita"] += rech - m["n_rechazados"]
    # cobertura: el test tiene que ver servicios a la hora, tardios tolerables y rechazos que SOLO la cita detecta
    assert all(v > 0 for v in vistos.values()), vistos
