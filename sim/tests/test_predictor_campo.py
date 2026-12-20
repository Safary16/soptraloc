"""Pruebas del predictor opt-in que lee el campo posterior sin muestrear la verdad."""

from __future__ import annotations

import pytest

from sim.campo import ENV_CAMPO_CAL
from sim.data import HUB
from sim.eval_runner import crear_predictor, evaluar
from sim.predictors import CampoPosteriorPredictor, ENV_PREDICTOR, TablaMedianasPredictor
from sim.tests.test_campo import _write_field


@pytest.fixture()
def predictor_campo(tmp_path, monkeypatch, datos_sinteticos):
    directory = tmp_path / "campo_predictor_falso"
    _write_field(directory, datos_sinteticos.topologia)
    monkeypatch.setenv("SOPTRALOC_CAMPO_DIR", str(directory))
    # Si el predictor heredara esta calibracion inexistente, la construccion fallaria.
    monkeypatch.setenv(ENV_CAMPO_CAL, str(directory / "calibracion_verdad_inexistente.json"))
    monkeypatch.setenv(ENV_PREDICTOR, "campo")
    base = TablaMedianasPredictor(datos_sinteticos)
    return CampoPosteriorPredictor(base, datos_sinteticos)


def _features(leg="carry", origen=HUB, destino="T02", nodo=None):
    return {
        "leg": leg, "origen": origen, "destino": destino, "nodo": nodo,
        "hora": 8.0, "franja": "punta_am_06-10", "dow": 2,
        "servicio_id": "S001", "tipo_mov": "imp", "conductor": "DRV-X",
        "patente": "PT-X", "elapsed": 0.0,
    }


def test_default_y_selector_tabla_no_cargan_campo(monkeypatch, datos_sinteticos):
    monkeypatch.delenv(ENV_PREDICTOR, raising=False)
    assert type(crear_predictor("tabla", datos_sinteticos)) is TablaMedianasPredictor
    monkeypatch.setenv(ENV_PREDICTOR, "tabla")
    assert type(crear_predictor("tabla", datos_sinteticos)) is TablaMedianasPredictor
    monkeypatch.setenv(ENV_PREDICTOR, "invalido")
    with pytest.raises(ValueError, match=ENV_PREDICTOR):
        crear_predictor("tabla", datos_sinteticos)


def test_env_campo_y_conflicto_explicito(predictor_campo, datos_sinteticos):
    assert type(crear_predictor("tabla", datos_sinteticos)) is CampoPosteriorPredictor
    with pytest.raises(ValueError, match="no puede combinarse"):
        crear_predictor("lightgbm", datos_sinteticos)


def test_componente_posterior_y_no_usa_calibracion_ni_muestreo(predictor_campo, monkeypatch):
    assert predictor_campo.campo.calibration is None

    def prohibido(*args, **kwargs):
        raise AssertionError("el predictor no puede invocar el muestreador de la verdad")

    monkeypatch.setattr(predictor_campo.campo, "sample_route", prohibido)
    f = _features()
    mu, sigma = predictor_campo.predict_dist(f)
    mu_f, var_f, cobertura, distancia = predictor_campo._componente_campo("T02", 8.0, 2)
    assert distancia > 0.0
    assert cobertura == 1.0
    assert mu == pytest.approx(mu_f)
    assert sigma == pytest.approx(var_f ** 0.5)
    assert predictor_campo.predict_dist(f) == (mu, sigma)


def test_fallback_ruta_ausente_permanencia_y_sentido_inverso(predictor_campo):
    base = predictor_campo.fallback
    assert predictor_campo.predict_dist(_features(origen=HUB, destino="T04")) == base.predict_dist(
        _features(origen=HUB, destino="T04")
    )
    dwell = _features(leg="dwell_P", origen=None, destino=None, nodo="T02")
    assert predictor_campo.predict_dist(dwell) == base.predict_dist(dwell)
    assert predictor_campo.predict_dist(_features(origen=HUB, destino="T02")) == predictor_campo.predict_dist(
        _features(origen="T02", destino=HUB)
    )


def test_no_hub_mezcla_cada_componente(predictor_campo):
    f = _features(origen="T02", destino="T04")
    mu, sigma = predictor_campo.predict_dist(f)
    campo_mu, _, _, _ = predictor_campo._componente_campo("T02", 8.0, 2)
    tabla_mu, tabla_sd = predictor_campo.fallback.nominal.tramo(HUB, "T04", f["franja"], "med")
    # La componente T02 usa campo y T04 conserva la tabla; la incertidumbre se suma en varianza.
    campo_sigma = predictor_campo._componente("T02", f["franja"], 8.0, 2)[1]
    factor = predictor_campo.fallback.nominal.detour
    assert mu == pytest.approx(factor * (campo_mu + tabla_mu))
    assert sigma == pytest.approx(factor * (campo_sigma ** 2 + tabla_sd ** 2) ** 0.5)
    assert tabla_sd >= 0.0


def test_eval_runner_reporta_predictor_efectivo(predictor_campo, sint):
    result = evaluar(
        data_dir=str(sint["dir"]), n_rollouts=1, seed=933, bootstrap=0, quiet=True,
    )
    assert result["meta"]["predictor"]["spec"] == "campo"
    assert result["meta"]["predictor"]["nombre"] == "campo_posterior"
    assert result["meta"]["predictor"]["cargado"] is True
    assert result["meta"]["predictor"]["diagnostico"]["calibracion_verdad_usada"] is False
