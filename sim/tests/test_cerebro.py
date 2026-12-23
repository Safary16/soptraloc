"""Contratos del cerebro v1 (`cerebro/`): la capa de decision aprendida.

Lo que estos tests fijan (y por que):
* El PUNTAJE no tiene reglas: `puntuar` es la red sin una sola rama ni comparacion, y la
  codificacion del candidato es aritmetica (sin if). Una regresion a "arbol de decision" revienta aca.
* El cerebro NO ve el mundo por dentro: solo importa `sim.interfaces` y `sim.planning` (lo que el
  motor entrega a CUALQUIER politica). Nada de motor, verdad, escenarios ni semillas.
* El espejo de proyeccion es identico a `sim.planning.proyectar_cola`.
* Juega dentro de los limites del mundo: 0 asignaciones invalidas o bajo umbral, 0 cambios con
  confianza baja, 0 A->B->A, 0 intentos sobre EXPO.
* Determinista (mismo dia -> mismo resultado) y sin pesos revienta (no cae en silencio al greedy).
* Explica: con `registrar=True` cada decision deja el elegido y sus alternativas con puntaje.
"""

from __future__ import annotations

import ast
import inspect
import json
import os
from pathlib import Path

import numpy as np
import pytest

import cerebro.politica as cp
from cerebro.entrenar import _fuera_del_repo, _rangos_centrados
from sim import anon_bridge
from sim.planning import cola_de, estado_libre, proyectar_cola
from sim.policies import GreedyBaselinePolicy, crear_politica
from sim.predictors import TablaMedianasPredictor

from .dobles import correr

ESTRATOS = ("normal", "moderado", "extremo", "cisne_negro")


@pytest.fixture(scope="module")
def pred(datos_sinteticos):
    return TablaMedianasPredictor(datos_sinteticos)


# ------------------------------------------------------------------ sin reglas en el puntaje
def _arbol(func) -> ast.AST:
    return ast.parse(inspect.getsource(func).lstrip())


def test_puntaje_es_la_red_sin_ramas_ni_comparaciones():
    prohibidos = (ast.If, ast.IfExp, ast.For, ast.While, ast.Compare, ast.BoolOp, ast.Match)
    for func in (cp.puntuar, cp.desempacar):
        hallados = [type(n).__name__ for n in ast.walk(_arbol(func)) if isinstance(n, prohibidos)]
        assert not hallados, f"{func.__name__} tiene logica de decision escrita a mano: {hallados}"


def test_codificacion_del_candidato_es_aritmetica():
    prohibidos = (ast.If, ast.IfExp, ast.For, ast.While, ast.Match)
    for func in (cp._estaticas, cp._recorte, cp._globales):
        hallados = [type(n).__name__ for n in ast.walk(_arbol(func)) if isinstance(n, prohibidos)]
        assert not hallados, f"{func.__name__} ramifica sobre el estado: {hallados}"


def test_el_cerebro_no_importa_el_mundo_por_dentro():
    permitidos = {"sim.interfaces", "sim.planning"}
    arbol = ast.parse(Path(cp.__file__).read_text())
    usados = {n.module for n in ast.walk(arbol) if isinstance(n, ast.ImportFrom) and n.module and n.module.startswith("sim")}
    usados |= {a.name for n in ast.walk(arbol) if isinstance(n, ast.Import) for a in n.names if a.name.startswith("sim")}
    assert usados <= permitidos, f"el cerebro mira dentro del mundo: {sorted(usados - permitidos)}"


def test_entradas_y_arquitectura_cuadran():
    assert len(cp.ENTRADAS) == cp.N_ENTRADAS == len(set(cp.ENTRADAS))
    assert cp.prior().shape == (cp.n_parametros(),)
    X = np.random.default_rng(0).normal(size=(7, cp.N_ENTRADAS))
    q = cp.puntuar(X, cp.prior())
    assert q.shape == (7,)
    # el prior puntua exactamente las llegadas en ventana esperadas del sistema
    esperado = X[:, cp._I["p_ok"]] + X[:, cp._I["d_cola"]] + X[:, cp._I["ganancia_origen"]]
    assert np.allclose(q, esperado)


# ------------------------------------------------------------------ espejo de proyeccion
class _Espia(GreedyBaselinePolicy):
    """Greedy que, en cada llamada, compara el espejo del cerebro con `proyectar_cola`."""

    def __init__(self):
        super().__init__()
        self.chequeos = 0

    def _chequear(self, estado):
        for c in estado.disponibles():
            cola = cola_de(estado, c)
            for extra in [[]] + [[s] for s in estado.pendientes()[:2]]:
                a = proyectar_cola(estado, c, cola + extra)
                b = cp._proyectar_desde(estado, c, estado_libre(estado, c), cola + extra)
                assert a == b
                self.chequeos += 1

    def assign(self, estado):
        self._chequear(estado)
        return super().assign(estado)

    def repivot(self, estado, alertas):
        self._chequear(estado)
        return super().repivot(estado, alertas)


def test_espejo_de_proyeccion_identico_al_planificador(datos_sinteticos, pred):
    espia = _Espia()
    for k, estrato in enumerate(ESTRATOS):
        correr(datos_sinteticos, espia, estrato, 7100 + k, predictor=pred)
    assert espia.chequeos > 100, "el espia no vio suficientes estados para probar algo"


# ------------------------------------------------------------------ dentro de los limites del mundo
def test_juega_dentro_de_los_limites_del_mundo(datos_sinteticos, pred):
    hubo_pivotes = 0
    for k, estrato in enumerate(ESTRATOS * 2):
        res = correr(datos_sinteticos, cp.CerebroPrior(), estrato, 7200 + k, predictor=pred)["resultado"]
        m, b = res["metricas"], res["bloqueos"]
        assert m["n_asig_invalidas"] == 0
        assert m["n_asig_bajo_umbral"] == 0, "el cerebro no debe proponer lo que el motor rechaza por confianza"
        for motivo in ("CONFIANZA_BAJA", "ANTI_LOOP_ABA", "EXPO_INMUTABLE", "NO_PIVOTABLE_TIPO", "CAMBIO_INVALIDO"):
            assert b.get(motivo, 0) == 0, f"intento fuera de limites: {motivo}"
        assert m["max_re_pivotes_servicio"] <= 2
        hubo_pivotes += m["n_pivotes"]
    assert hubo_pivotes > 0, "ningun pivote en 8 dias duros: el test no ejercita repivot"


def test_determinista_mismo_dia_mismo_resultado(datos_sinteticos, pred):
    a = correr(datos_sinteticos, cp.CerebroPrior(), "extremo", 7300, predictor=pred)["resultado"]
    b = correr(datos_sinteticos, cp.CerebroPrior(), "extremo", 7300, predictor=pred)["resultado"]
    assert a["metricas"] == b["metricas"]
    assert a["bloqueos"] == b["bloqueos"]


def test_explica_cada_decision(datos_sinteticos, pred):
    pol = cp.CerebroPolicy(theta=cp.prior(), registrar=True)
    correr(datos_sinteticos, pol, "moderado", 7400, predictor=pred)
    assert pol.bitacora, "sin bitacora no hay 'por que' para el panel"
    for e in pol.bitacora:
        assert e["accion"] in ("asignar", "mover")
        assert e["pesos"] == pol.sha16
        for alt in e["alternativas"]:
            assert alt["puntaje"] <= e["elegido"]["puntaje"] + 1e-9


# ------------------------------------------------------------------ pesos
def test_sin_pesos_revienta(monkeypatch):
    monkeypatch.delenv(cp.ENV_PESOS, raising=False)
    with pytest.raises(RuntimeError, match=cp.ENV_PESOS):
        cp.CerebroPolicy()


def test_pesos_ida_y_vuelta_y_alteracion(tmp_path):
    th = cp.prior() + 0.01
    ruta = tmp_path / "p.json"
    doc = cp.guardar_pesos(ruta, th, {"gen": 3})
    assert oct(os.stat(ruta).st_mode & 0o777) == "0o600"
    assert np.allclose(cp.cargar_pesos(ruta), th)
    assert doc["sha16"] == cp.huella(th)
    malo = json.loads(ruta.read_text())
    malo["theta"][0] += 1.0
    ruta.write_text(json.dumps(malo))
    with pytest.raises(ValueError, match="alterados"):
        cp.cargar_pesos(ruta)
    malo["entradas"] = malo["entradas"][:-1]
    ruta.write_text(json.dumps(malo))
    with pytest.raises(ValueError, match="arquitectura"):
        cp.cargar_pesos(ruta)


def test_enchufe_del_evaluador(datos_sinteticos, pred, tmp_path, monkeypatch):
    ruta = tmp_path / "pesos.json"
    cp.guardar_pesos(ruta, cp.prior())
    monkeypatch.setenv(cp.ENV_PESOS, str(ruta))
    for spec in ("cerebro.politica:CerebroPolicy", "cerebro.politica:CerebroPrior"):
        pol = crear_politica(spec, None)
        assert hasattr(pol, "assign") and hasattr(pol, "repivot")
        res = correr(datos_sinteticos, pol, "normal", 7500, predictor=pred)["resultado"]
        assert res["metricas"]["n_servicios"] > 0


# ------------------------------------------------------------------ entrenador
def test_entrenador_no_escribe_dentro_del_repo():
    with pytest.raises(SystemExit):
        _fuera_del_repo(Path(anon_bridge.REPO_ROOT) / "cerebro" / "salida")


def test_rangos_centrados_con_empates():
    r = _rangos_centrados(np.array([3.0, 1.0, 3.0, 2.0]))
    assert r.min() >= -0.5 and r.max() <= 0.5
    assert r[0] == r[2] and r[1] < r[3] < r[0]
