"""Tests del prior del operador (`sim/prior_operador.py`).

Lo que se prueba acá es el **contrato del regularizador**, no su eficacia: que suma poco, que no puede
sumar mucho, que no decide por ramas y que no toca el mundo. La eficacia es otra historia y vive en
`reportes/pre_reward_model_v0_20261222.md` (con su n, su crítico y su veredicto INDETERMINADO).

Como son fixtures: acá SÍ se pueden forzar casos extremos para ejercitar el código (regla de los
fixtures). Un artefacto certificado jamás se fuerza.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from sim import prior_operador as po

FUENTE = Path(inspect.getsourcefile(po)).read_text(encoding="utf-8")


def _f(**cambios) -> dict:
    """Dupla típica de plan: el adelantado prometido 30 min más tarde, mismo sector, 2 puestos."""
    base = {"dificultad_plan_menos_adelantado": 120.0, "promesa_sep_min": 30.0,
            "orden_sep": 2.0, "mismo_sector": 1.0}
    base.update(cambios)
    return base


# ------------------------------------------------------------------ el default no mueve nada

def test_default_no_toca_los_logits():
    logits = [1.0, -0.5, 3.25, 0.0]
    assert po.aplicar_prior(logits, [0.9, 0.9, 0.9, 0.9]) == logits
    assert po.PESO_POR_DEFECTO == 0.0


def test_peso_negativo_tambien_es_valido():
    out = po.aplicar_prior([1.0], [1.0], peso=-po.PESO_MAXIMO)
    assert out == pytest.approx([1.0 - po.PESO_MAXIMO])


def test_peso_maximo_declarado_es_un_decimo():
    assert po.PESO_MAXIMO == pytest.approx(0.10)


# ------------------------------------------------------------------ el techo es duro

@pytest.mark.parametrize("peso", [0.11, 1.0, -0.5, 99.0])
def test_peso_fuera_del_techo_rechaza(peso):
    with pytest.raises(po.PriorInvalido):
        po.aplicar_prior([0.0], [1.0], peso=peso)


def test_peso_en_el_limite_exacto_pasa():
    assert po.aplicar_prior([0.0], [1.0], peso=po.PESO_MAXIMO) == pytest.approx([po.PESO_MAXIMO])


@pytest.mark.parametrize("peso", [float("nan"), float("inf")])
def test_peso_no_finito_rechaza(peso):
    with pytest.raises(po.PriorInvalido):
        po.aplicar_prior([0.0], [1.0], peso=peso)


def test_longitudes_distintas_rechaza():
    with pytest.raises(po.PriorInvalido):
        po.aplicar_prior([0.0, 1.0], [0.5], peso=0.1)


# ------------------------------------------------------------------ entrada inválida: grita, no adivina

def test_feature_faltante_rechaza():
    f = _f()
    del f["orden_sep"]
    with pytest.raises(po.PriorInvalido, match="orden_sep"):
        po.prior_operador(f)


@pytest.mark.parametrize("valor", ["treinta", None, [], object()])
def test_feature_no_numerica_rechaza(valor):
    with pytest.raises(po.PriorInvalido):
        po.prior_operador(_f(orden_sep=valor))


@pytest.mark.parametrize("valor", [float("nan"), float("inf"), float("-inf")])
def test_feature_no_finita_rechaza(valor):
    with pytest.raises(po.PriorInvalido):
        po.prior_operador(_f(promesa_sep_min=valor))


def test_la_clase_de_error_es_un_value_error():
    assert issubclass(po.PriorInvalido, ValueError)


# ------------------------------------------------------------------ forma del modelo: monótono y acotado

def test_monotono_creciente_en_promesa_sep():
    a = po.prior_operador(_f(promesa_sep_min=-90.0))
    b = po.prior_operador(_f(promesa_sep_min=90.0))
    assert b > a                      # el peso ajustado de esa feature es positivo


def test_monotono_decreciente_en_dificultad():
    a = po.prior_operador(_f(dificultad_plan_menos_adelantado=-200.0))
    b = po.prior_operador(_f(dificultad_plan_menos_adelantado=400.0))
    assert b < a                      # su peso ajustado es negativo


@pytest.mark.parametrize("extremo", [1e9, -1e9])
def test_acotado_entre_menos_uno_y_uno_aunque_grite(extremo):
    v = po.prior_operador(_f(promesa_sep_min=extremo, dificultad_plan_menos_adelantado=extremo))
    assert -1.0 <= v <= 1.0


def test_determinismo_puro():
    f = _f()
    assert po.prior_operador(f) == po.prior_operador(f)
    assert po.puntuar(f) == po.puntuar(f)


def test_el_score_comprime_por_grande_que_sea():
    """Con features absurdas el empujón sigue valiendo ~1, no 1e9: el techo del peso sigue mandando."""
    e = po.prior_operador(_f(promesa_sep_min=1e12))
    assert abs(e) <= 1.0
    assert po.aplicar_prior([0.0], [e], peso=po.PESO_MAXIMO)[0] <= po.PESO_MAXIMO + 1e-9


# ------------------------------------------------------------------ anti-árbol: la puntuación no tiene ramas

def _arbol(func) -> ast.FunctionDef:
    return ast.parse(inspect.getsource(func)).body[0]


@pytest.mark.parametrize("nombre", ["puntuar", "prior_operador"])
def test_la_puntuacion_no_tiene_condiciones(nombre):
    """`puntuar`/`prior_operador` puntúan con aritmética. Un `if` acá sería el árbol prohibido."""
    nodo = _arbol(getattr(po, nombre))
    prohibidos = (ast.If, ast.IfExp, ast.For, ast.While, ast.Compare)
    found = [type(n).__name__ for n in ast.walk(nodo) if isinstance(n, prohibidos)]
    assert not found, f"{nombre} contiene control de flujo: {found}"


def test_ningun_literal_de_dominio_en_el_modulo():
    """El módulo no compara contra minutos/km-h del mundo: solo contra su propio techo numérico."""
    arbol = ast.parse(FUENTE)
    literales = set()
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.Compare):
            for c in [nodo.left, *nodo.comparators]:
                if isinstance(c, ast.Constant) and isinstance(c.value, (int, float)):
                    literales.add(c.value)
    assert literales <= {0.10, 1e-12, 1, 0}, literales


# ------------------------------------------------------------------ el contrato de datos

def test_features_declaradas_y_fijas():
    assert po.FEATURES == ("dificultad_plan_menos_adelantado", "promesa_sep_min",
                           "orden_sep", "mismo_sector")


def test_el_orden_de_features_importa():
    """Los pesos van casados con el orden: si alguien reordena FEATURES, el score cambia (y el test cae)."""
    f = _f()
    antes = po.puntuar(f)
    original = po.FEATURES
    try:
        po.FEATURES = (original[1], original[0], original[2], original[3])
        assert po.puntuar(f) != antes
    finally:
        po.FEATURES = original


def test_normalizacion_es_valida():
    assert len(po._MU) == len(po._SD) == len(po._PESOS_Z) == len(po.FEATURES)
    assert all(s > 0 for s in po._SD)
    assert all(abs(p) < 10 for p in po._PESOS_Z)


# ------------------------------------------------------------------ cero IO, cero red

def test_el_modulo_no_lee_archivos_ni_red():
    for veda in ("open(", "urllib", "requests", "socket", "subprocess", "read_parquet"):
        assert veda not in FUENTE, f"el prior no debe tocar {veda}"


def test_clave_de_esquema_presente():
    assert po.CLAVE_ESQUEMA == "soptraloc.prior_operador/v1"
