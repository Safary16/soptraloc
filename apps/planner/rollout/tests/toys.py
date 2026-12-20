"""Objetos minimos sinteticos compartidos por los tests del rollout."""
from __future__ import annotations

from sim.config import SimConfig
from sim.data import Topologia
from sim.interfaces import CamionView, Estado, ServicioView


class PredictorJuguete:
    def __init__(self, dist=None):
        self.dist = dist or {}

    def predict_dist(self, f):
        leg = f["leg"]
        return self.dist.get(leg, (40.0, 12.0) if leg == "carry" else (5.0, 1.0))

    def predict(self, f):
        return self.predict_dist(f)[0]


def camion(cid="T01", ubicacion="HUB", **kw):
    valores = dict(
        id=cid, conductor="DRV-X", patente="PT-X", ubicacion=ubicacion,
        estado="libre", en_falla=False, falla_desde=None, servicio_actual=None,
        fase=None, fase_inicio=None, fase_origen=None, fase_destino=None,
        cola=(), n_servicios=0,
    )
    valores.update(kw)
    return CamionView(**valores)


def servicio(sid="S01", tipo="imp", ventana=(0.0, 120.0), **kw):
    valores = dict(
        id=sid, contenedor="CNT-X", tipo_mov=tipo, origen="HUB", destino="C01",
        retorno="HUB", creado_t=0.0, ready_t=0.0, ventana=ventana,
        ventana_original=ventana, estado="pendiente", camion=None,
        re_pivotes=0, ultimo_pivote_t=None, camiones_previos=(),
        reprogramado=False, pendiente_desde=0.0, llegada_cd=None,
    )
    valores.update(kw)
    return ServicioView(**valores)


def estado(camiones, servicios, predictor=None, cfg=None, ahora=0.0):
    return Estado(
        ahora=ahora, dow=0, camiones=tuple(camiones), servicios=tuple(servicios),
        cfg=cfg or SimConfig(t_plan=0.0, t_inicio=0.0, t_max=2000.0,
                             conf_asignar=0.0, conf_pivot=0.0,
                             eventos={"no_llega": 0.0, "camion_falla": 0.0, "atasco": 0.0}),
        predictor=predictor or PredictorJuguete(),
    )


def topologia_vacia():
    return Topologia(nodos={}, terminales=(), cds=(), cd_servicio="", franja_global={})
