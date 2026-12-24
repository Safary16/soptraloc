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
import textwrap
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

import cerebro.politica as cp
from cerebro.entrenar import _fuera_del_repo, _rangos_centrados, aptitud_dia
from sim import anon_bridge
from sim.config import SimConfig
from sim.engine import Engine
from sim.interfaces import Alerta, Estado
from sim.planning import Proy, cola_de, estado_libre, p_ok, proyectar_cola
from sim.policies import GreedyBaselinePolicy, crear_politica
from sim.predictors import TablaMedianasPredictor
from sim.scenarios import generar_mundo

from .dobles import correr

ESTRATOS = ("normal", "moderado", "extremo", "cisne_negro")


@pytest.fixture(scope="module")
def pred(datos_sinteticos):
    return TablaMedianasPredictor(datos_sinteticos)


# ------------------------------------------------------------------ sin reglas en el puntaje
def _arbol(func) -> ast.AST:
    return ast.parse(textwrap.dedent(inspect.getsource(func)))


def test_puntaje_es_la_red_sin_ramas_ni_comparaciones():
    prohibidos = (ast.If, ast.IfExp, ast.For, ast.While, ast.Compare, ast.BoolOp, ast.Match)
    for func in (cp.puntuar, cp.desempacar):
        hallados = [type(n).__name__ for n in ast.walk(_arbol(func)) if isinstance(n, prohibidos)]
        assert not hallados, f"{func.__name__} tiene logica de decision escrita a mano: {hallados}"


def test_codificacion_del_candidato_es_aritmetica():
    prohibidos = (ast.If, ast.IfExp, ast.For, ast.While, ast.Match)
    for func in (cp._estaticas, cp._recorte, cp._globales, cp._exceso_esperado, cp._perdida, cp._perdidas,
                 cp._cita, cp._p_citas):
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
    # el prior puntua exactamente el valor esperado del folio (v2.1, anclado en la hora programada):
    # llegadas a la hora esperadas del sistema menos la perdida esperada por atraso desde la cita
    esperado = (X[:, cp._I["p_cita"]] + X[:, cp._I["d_cola_cita"]] + X[:, cp._I["ganancia_origen_cita"]]
                - X[:, cp._I["perdida"]] - X[:, cp._I["d_cola_perdida"]] + X[:, cp._I["ganancia_origen_perdida"]])
    assert np.allclose(q, esperado)
    # p_ok (cierre de la ventana simulada) queda como entrada y mascara del motor, con peso 0 al partir
    _, _, _, w, _ = cp.desempacar(cp.prior())
    assert w[cp._I["p_ok"]] == 0.0 and w[cp._I["d_cola"]] == 0.0 and w[cp._I["ganancia_origen"]] == 0.0


def test_la_seleccion_no_compara_el_estado_contra_numeros_escritos_a_mano():
    """En la seleccion solo hay mascara del mundo (umbrales de `cfg`) y comparacion de puntajes."""
    permitidos = {0, 0.0, 1, 1.0, 1e-12, 1e-9}
    for func in (cp.CerebroPolicy._candidatos, cp.CerebroPolicy.assign, cp.CerebroPolicy.repivot,
                 cp._Tentativo._arrancar):
        for nodo in ast.walk(_arbol(func)):
            if isinstance(nodo, ast.Compare):
                for sub in ast.walk(nodo):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, (int, float)) and not isinstance(sub.value, bool):
                        assert sub.value in permitidos, f"{func.__name__}: umbral escrito a mano {sub.value}"


def test_de_la_config_solo_lee_los_umbrales_del_mundo():
    arbol = ast.parse(Path(cp.__file__).read_text())
    leidos = set()
    for n in ast.walk(arbol):
        if isinstance(n, ast.Attribute):
            v = n.value
            if (isinstance(v, ast.Name) and v.id == "cfg") or (isinstance(v, ast.Attribute) and v.attr == "cfg"):
                leidos.add(n.attr)
    # umbral_rechazo_min = regla del CD (1 h tarde = rechazado): limite del mundo, como las confianzas
    assert leidos <= {"conf_asignar", "conf_pivot", "max_re_pivotes", "umbral_rechazo_min"}, sorted(leidos)


def test_orden_de_las_entradas_estaticas(datos_sinteticos, pred):
    capt = {}

    class _Captura(GreedyBaselinePolicy):
        def assign(self, estado):
            if "e" not in capt and estado.pendientes() and estado.disponibles():
                capt["e"] = estado
            return super().assign(estado)

    correr(datos_sinteticos, _Captura(), "normal", 7700, predictor=pred)
    e = capt["e"]
    s, c = e.pendientes()[0], e.disponibles()[0]
    pr = Proy(s.id, e.ahora + 60.0, s.ventana[1] - 30.0, 20.0, 0.123, e.ahora + 300.0, 25.0)
    est = cp._estaticas(e, s, c, 1, 3, pr, -0.5, 0.7, 1.0, (0.1, 0.2, 0.3),
                        perdida=0.4, d_cola_perdida=0.9, ganancia_origen_perdida=-0.2,
                        p_cita=0.31, d_cola_cita=-0.6, ganancia_origen_cita=0.25)
    assert est.shape == (cp.N_ESTATICAS,)
    assert est[cp._I["perdida"]] == 0.4
    assert est[cp._I["d_cola_perdida"]] == 0.9
    assert est[cp._I["ganancia_origen_perdida"]] == -0.2
    assert est[cp._I["p_cita"]] == 0.31
    assert est[cp._I["d_cola_cita"]] == -0.6
    assert est[cp._I["ganancia_origen_cita"]] == 0.25
    assert est[cp._I["p_ok"]] == 0.123
    assert est[cp._I["holgura_h"]] == pytest.approx(0.25)
    assert est[cp._I["espera_inicio_h"]] == pytest.approx(0.25)
    assert est[cp._I["d_cola"]] == -0.5
    assert est[cp._I["ganancia_origen"]] == 0.7
    assert est[cp._I["largo_cola"]] == 1.0
    assert est[cp._I["al_final"]] == 0.0
    assert est[cp._I["es_actual"]] == 1.0
    assert (est[cp._I["hora_sin"]], est[cp._I["hora_cos"]], est[cp._I["libres"]]) == (0.1, 0.2, 0.3)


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


class _MotorVerifica(Engine):
    """Motor que, tras aplicar lo que emite el cerebro, compara sus colas REALES con las esperadas."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.verificaciones = 0
        self.con_arranque = 0
        self.confianzas = []

    def _verificar(self):
        esperadas = self.policy.colas_esperadas
        for c in self.camiones:
            if c.id in esperadas:
                real = tuple(self.servicios[i].id for i in c.cola)
                assert real == esperadas[c.id], (self.t, c.id, real, esperadas[c.id])
        actuales = {c.actual.id for c in self.camiones if c.actual is not None}
        assert set(self.policy.arranques_esperados) <= actuales
        self.con_arranque += bool(self.policy.arranques_esperados)
        self.verificaciones += 1

    def _h_asignar(self):
        if not any(s.estado == "pendiente" and s.conocido and s.parent is None for s in self.servicios):
            return
        salida = self.policy.assign(self._snapshot())
        for a in salida:
            self._aplicar_asignacion(a)
        self.confianzas.extend(a.confianza for a in salida)
        if salida:
            self._verificar()

    def _detectar_y_pivotear(self):
        estado = self._snapshot()
        alertas = self.detector.evaluar(estado)
        if not alertas:
            return
        indice = {a.servicio_id: a for a in alertas}
        cambios = self.policy.repivot(estado, alertas)
        for ch in cambios:
            self._procesar_cambio(ch, indice)
        if cambios:
            self._verificar()


def test_colas_tentativas_coinciden_con_el_motor_y_confianza_honesta(datos_sinteticos, pred):
    """H1 + H3: tras cada tanda, colas del motor == colas esperadas; confianza final >= umbral."""
    cfg = SimConfig().con(modo_pivote="active")
    total, con_arranque = 0, 0
    pesos = [cp.prior()] + [cp.prior() + np.random.default_rng(300 + k).normal(0, 0.5, cp.n_parametros()) for k in range(2)]
    for kp, th in enumerate(pesos):
        for j, estrato in enumerate(ESTRATOS):
            mundo = generar_mundo(datos_sinteticos, 7800 + 10 * kp + j, estrato, cfg)
            eng = _MotorVerifica(mundo, cp.CerebroPolicy(theta=th), pred, cfg=cfg)
            res = eng.run()
            assert res["metricas"]["n_asig_bajo_umbral"] == 0
            assert all(x >= cfg.conf_asignar - 1e-12 for x in eng.confianzas)
            total += eng.verificaciones
            con_arranque += eng.con_arranque
    assert total > 20, "pocas tandas verificadas: el test no prueba nada"
    assert con_arranque > 0, "ninguna tanda con arranque inmediato: no ejercita el hallazgo H1"


@pytest.mark.parametrize("k", range(4))
def test_fuzz_pesos_al_azar_respetan_los_limites(datos_sinteticos, pred, k):
    th = cp.prior() + np.random.default_rng(100 + k).normal(0, 0.5, cp.n_parametros())
    for j, estrato in enumerate(ESTRATOS):
        res = correr(datos_sinteticos, cp.CerebroPolicy(theta=th), estrato, 7600 + 10 * k + j, predictor=pred)["resultado"]
        m, b = res["metricas"], res["bloqueos"]
        assert m["n_asig_invalidas"] == 0 and m["n_asig_bajo_umbral"] == 0
        for motivo in ("CONFIANZA_BAJA", "ANTI_LOOP_ABA", "EXPO_INMUTABLE", "NO_PIVOTABLE_TIPO", "CAMBIO_INVALIDO",
                       "CAMION_NO_DISPONIBLE"):
            assert b.get(motivo, 0) == 0, f"theta {k}, {estrato}: intento fuera de limites {motivo}"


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


def test_recompensas():
    m = {"n_en_ventana": 20.0, "atraso_medio_min": 30.0, "n_llegadas": 24.0, "perdida_atraso_eq": 3.5,
         "n_en_hora": 14.0, "perdida_cita_eq": 6.25}
    # vigente (Seba 23-12 09:39): a la hora programada - perdida por atraso desde la cita (1 h = rechazado)
    assert aptitud_dia(m) == pytest.approx(14.0 - 6.25)
    assert aptitud_dia(m, recompensa="cita") == pytest.approx(7.75)
    # v2: desde el cierre de la ventana simulada, reproducible
    assert aptitud_dia(m, recompensa="rechazo") == pytest.approx(16.5)
    # mision v1 binaria y experimento r01, reproducibles
    assert aptitud_dia(m, recompensa="ventana") == 20.0
    assert aptitud_dia(m, 0.5, recompensa="ventana") == pytest.approx(20.0 - 0.5 * 12.0)  # 30 min x 24 = 12 h
    with pytest.raises(ValueError):
        aptitud_dia(m, recompensa="otra")


# ------------------------------------------------------------------ regla del CD (v2)
@pytest.mark.parametrize("eta,sigma,fin", [(500.0, 20.0, 600.0), (590.0, 25.0, 600.0), (630.0, 30.0, 600.0),
                                           (655.0, 10.0, 600.0), (800.0, 40.0, 600.0), (600.0, 0.0, 600.0)])
def test_perdida_esperada_cuadra_con_montecarlo(eta, sigma, fin):
    u = 60.0
    t = eta + sigma * np.random.default_rng(1).standard_normal(400_000)
    mc = float(np.mean(np.minimum(np.maximum(t - fin, 0.0), u)) / u)
    assert cp._perdida(eta, sigma, fin, u) == pytest.approx(mc, abs=2e-3)
    assert 0.0 <= cp._perdida(eta, sigma, fin, u) <= 1.0


def test_perdida_esperada_extremos():
    assert cp._perdida(300.0, 15.0, 600.0, 60.0) == pytest.approx(0.0, abs=1e-9)   # llega muy temprano
    assert cp._perdida(900.0, 15.0, 600.0, 60.0) == pytest.approx(1.0, abs=1e-9)   # 5 h tarde = rechazado
    assert cp._perdida(630.0, 1e-9, 600.0, 60.0) == pytest.approx(0.5, abs=1e-6)  # 30 min tarde seguro


def test_metricas_de_rechazo_cuadran_servicio_por_servicio(datos_sinteticos, pred):
    """n_rechazados / n_perdidos / perdida_atraso_eq del motor == recalculo directo desde cada servicio."""
    vistos_rech, vistos_tarde = 0, 0
    for k, estrato in enumerate(ESTRATOS):
        for umbral in (60.0, 20.0):
            cfg = SimConfig().con(umbral_rechazo_min=umbral)
            r = correr(datos_sinteticos, GreedyBaselinePolicy(), estrato, 7900 + k, predictor=pred, cfg=cfg)
            m = r["resultado"]["metricas"]
            servs = r["engine"].resumen_servicios()
            atrasos = [max(0.0, x["llegada_cd"] - x["ventana_original"][1]) for x in servs if x["llegada_cd"] is not None]
            no_ent = sum(1 for x in servs if x["llegada_cd"] is None)
            n_rech = sum(1 for a in atrasos if a >= umbral - 1e-6)
            assert len(servs) == m["n_servicios"] and no_ent == m["n_no_entregados"]
            assert m["n_rechazados"] == n_rech
            assert m["n_perdidos"] == n_rech + no_ent
            assert m["perdida_atraso_eq"] == pytest.approx(sum(min(a, umbral) for a in atrasos) / umbral + no_ent)
            vistos_rech += n_rech
            vistos_tarde += sum(1 for a in atrasos if 0.0 < a < umbral)
    assert vistos_rech > 0 and vistos_tarde > 0, "el test no vio rechazos ni tardios bajo el umbral"


def test_entradas_de_perdida_cuadran_con_recalculo_directo(datos_sinteticos, pred):
    """`perdida`, `d_cola_perdida`, `p_cita` y `d_cola_cita` de cada candidato == recalculo desde cero sobre
    la cola tentativa, con la CITA (inicio de la ventana original) como ancla."""
    capt = []

    class _Captura(GreedyBaselinePolicy):
        def assign(self, estado):
            if estado.pendientes() and estado.disponibles():
                capt.append(estado)
            return super().assign(estado)

    for k, estrato in enumerate(("moderado", "extremo", "cisne_negro")):
        correr(datos_sinteticos, _Captura(), estrato, 7950 + k, predictor=pred)
    revisados, con_perdida = 0, 0
    for e in capt[:: max(1, len(capt) // 12)]:
        disp = sorted(e.disponibles(), key=lambda c: c.id)
        tent = cp._Tentativo(e, disp)
        u = e.cfg.umbral_rechazo_min
        glob = cp._globales(e, disp)
        for s in e.pendientes()[:4]:
            for c in disp[:6]:
                for k in cp.CerebroPolicy._candidatos(e, s, c, tent, 0.0, glob, {}):
                    cola = tent.cola[c.id]
                    lista = cola[: k.pos] + [s] + cola[k.pos :]
                    proy = cp._proyectar_desde(e, c, tent.libre[c.id], lista)
                    base = cp._proyectar_desde(e, c, tent.libre[c.id], cola)
                    perd = [cp._perdida(p.eta_cd, p.sigma_cd, x.ventana_original[0], u) for p, x in zip(proy, lista)]
                    perd0 = [cp._perdida(p.eta_cd, p.sigma_cd, x.ventana_original[0], u) for p, x in zip(base, cola)]
                    assert k.estaticas[cp._I["perdida"]] == pytest.approx(perd[k.pos])
                    d = sum(perd) - perd[k.pos] - sum(perd0)
                    assert k.estaticas[cp._I["d_cola_perdida"]] == pytest.approx(min(3.0, max(-1.0, d)))
                    pc = [p_ok(p.eta_cd, p.sigma_cd, x.ventana_original[0]) for p, x in zip(proy, lista)]
                    pc0 = [p_ok(p.eta_cd, p.sigma_cd, x.ventana_original[0]) for p, x in zip(base, cola)]
                    assert k.estaticas[cp._I["p_cita"]] == pytest.approx(pc[k.pos])
                    dh = sum(pc) - pc[k.pos] - sum(pc0)
                    assert k.estaticas[cp._I["d_cola_cita"]] == pytest.approx(min(1.0, max(-3.0, dh)))
                    # la cita es mas exigente que el cierre de la ventana simulada
                    assert pc[k.pos] <= k.pr.p_ok + 1e-12
                    revisados += 1
                    con_perdida += (perd[k.pos] > 0.01) or (abs(d) > 0.01)
    assert revisados > 20, "pocos candidatos revisados: el test no prueba nada"
    assert con_perdida > 0, "ningun candidato con perdida esperada: el test no ejercita la regla del CD"


def _valor_cola(tent, cid, cola):
    """Valor esperado del folio de una cola (v2.1), recalculado desde cero: sum p_cita - sum perdida."""
    proy = cp._proyectar_desde(tent.estado, tent.cam[cid], tent.libre[cid], cola)
    return sum(p_ok(p.eta_cd, p.sigma_cd, x.ventana_original[0]) for p, x in zip(proy, cola)) - sum(
        cp._perdidas(proy, cola, tent.umbral))


def test_repivot_el_prior_puntua_el_cambio_de_valor_esperado_del_sistema(datos_sinteticos, pred, monkeypatch):
    """H1 (review v2): con el prior, puntaje(mover) - puntaje(quedarse) == cambio del valor esperado de la
    mision en las DOS colas tocadas, recalculado desde cero sobre movimientos del juego real. La cobertura
    de `ganancia_origen_perdida` y `ganancia_origen_cita` no depende de la demografia del mundo: una cola
    sintetica [mover, siguiente], con predictor fijo y la cita de `siguiente` entre sus ETA con/sin `mover`,
    garantiza que sacar el primero adelanta al segundo. La sonda ejercita `repivot` y la misma igualdad,
    sin pasar por `Engine`; no pretende probar que el juego produzca esos regimenes espontaneamente."""
    tents = []

    class _TentEspia(cp._Tentativo):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            tents.append(self)

    th = cp.prior()
    acotadas = {"d_cola_cita": (-3.0, 1.0), "ganancia_origen_cita": (-1.0, 3.0), "d_cola_perdida": (-1.0, 3.0),
                "ganancia_origen_perdida": (-1.0, 3.0)}
    stats = {"pares": 0, "con_alivio": 0, "con_cita": 0, "recortados": 0}
    matriz_orig = cp._matriz

    def _matriz_espia(grupos, orden, presion):
        X, refs = matriz_orig(grupos, orden, presion)
        tent = tents[-1]
        q = cp.puntuar(X, th)
        for sid in grupos:
            idx = [i for i, k in enumerate(refs) if k.servicio.id == sid]
            quedarse = [i for i in idx if refs[i].estaticas[cp._I["es_actual"]] == 1.0]
            if not quedarse:
                continue  # assign: no hay opcion "quedarse"
            i0 = quedarse[0]
            cur = refs[i0].camion.id
            cola_cur = tent.cola[cur]
            sin_s = [x for x in cola_cur if x.id != sid]
            for i in idx:
                k = refs[i]
                if i == i0:
                    continue
                if any(k.estaticas[cp._I[n]] in lim for n, lim in acotadas.items()):
                    stats["recortados"] += 1
                    continue
                d = k.camion.id
                cola_d = tent.cola[d]
                con_s = cola_d[: k.pos] + [k.servicio] + cola_d[k.pos :]
                antes = _valor_cola(tent, cur, cola_cur) + _valor_cola(tent, d, cola_d)
                despues = _valor_cola(tent, cur, sin_s) + _valor_cola(tent, d, con_s)
                assert q[i] - q[i0] == pytest.approx(despues - antes, abs=1e-9)
                stats["pares"] += 1
                stats["con_alivio"] += abs(k.estaticas[cp._I["ganancia_origen_perdida"]]) > 1e-3
                stats["con_cita"] += abs(k.estaticas[cp._I["ganancia_origen_cita"]]) > 1e-3
        return X, refs

    monkeypatch.setattr(cp, "_Tentativo", _TentEspia)
    monkeypatch.setattr(cp, "_matriz", _matriz_espia)
    for k, estrato in enumerate(("extremo", "cisne_negro", "extremo", "cisne_negro")):
        correr(datos_sinteticos, cp.CerebroPrior(), estrato, 7970 + k, predictor=pred)
    assert stats["pares"] > 20, f"pocos movimientos verificados: {stats}"

    # Cobertura por construccion: dos camiones ocupados y una cola origen [mover, siguiente].
    # Las vistas conservan la estructura de Estado/Cola que consume la politica, pero los tiempos
    # son fijos: este caso es deliberadamente independiente de las corridas anteriores.
    base = next(t for t in tents if len(t.cam) >= 2 and t.estado.servicios)
    molde = base.estado.servicios[0]
    cam0, cam1 = [base.cam[cid] for cid in sorted(base.cam)[:2]]
    ahora = float(base.estado.ahora)

    class _PredFijo:
        def predict_dist(self, features):
            return 30.0, 5.0

    def _servicio(sid, estado_s, camion, cita):
        return replace(molde, id=sid, tipo_mov="imp", creado_t=ahora - 60.0, ready_t=ahora,
                       ventana=(cita, cita + 6000.0), ventana_original=(cita, cita + 6000.0),
                       estado=estado_s, camion=camion, re_pivotes=0, ultimo_pivote_t=None,
                       camiones_previos=(), reprogramado=False, pendiente_desde=None, llegada_cd=None)

    act0 = _servicio("H1-ACT-ORIGEN", "en_curso", cam0.id, ahora - 1000.0)
    act1 = _servicio("H1-ACT-DESTINO", "en_curso", cam1.id, ahora - 1000.0)
    mover = _servicio("H1-MOVER", "asignado", cam0.id, ahora - 1000.0)
    siguiente = _servicio("H1-SIGUIENTE", "asignado", cam0.id, ahora)
    origen = replace(cam0, ubicacion=act0.retorno, estado="en_servicio", en_falla=False, falla_desde=None,
                     servicio_actual=act0.id, fase="dwell_R", fase_inicio=ahora,
                     fase_origen=act0.retorno, fase_destino=act0.retorno, cola=(mover.id, siguiente.id))
    destino = replace(cam1, ubicacion=act1.retorno, estado="en_servicio", en_falla=False, falla_desde=None,
                      servicio_actual=act1.id, fase="dwell_R", fase_inicio=ahora,
                      fase_origen=act1.retorno, fase_destino=act1.retorno, cola=())

    def _estado(sig):
        return Estado(ahora=ahora, dow=base.estado.dow, camiones=(origen, destino),
                      servicios=(act0, act1, mover, sig), cfg=base.estado.cfg, predictor=_PredFijo())

    e0 = _estado(siguiente)
    c0 = e0.camion(origen.id)
    libre0 = estado_libre(e0, c0)
    eta_con = cp._proyectar_desde(e0, c0, libre0, [mover, siguiente])[-1].eta_cd
    eta_sin = cp._proyectar_desde(e0, c0, libre0, [siguiente])[0].eta_cd
    assert eta_sin < eta_con, "el fixture no construyo una cola origen con demora retirable"
    siguiente = _servicio(siguiente.id, "asignado", origen.id, (eta_con + eta_sin) / 2.0)
    estado = _estado(siguiente)
    antes_construido = dict(stats)
    alerta = Alerta(servicio_id=mover.id, camion_id=origen.id, eta_cd_min=eta_con,
                    ventana_fin=mover.ventana[1], delta_min=0.0, p_ok=1.0, sigma_min=5.0,
                    severidad="media", pivotable=True, bloqueo=None, re_pivotes=0)
    cp.CerebroPrior().repivot(estado, [alerta])
    assert stats["pares"] > antes_construido["pares"], "la sonda determinista no genero comparaciones"
    assert stats["con_alivio"] > antes_construido["con_alivio"], (
        f"la sonda no produjo alivio de perdida en la cola origen: {stats}")
    assert stats["con_cita"] > antes_construido["con_cita"], (
        f"la sonda no cambio llegadas a la hora en la cola origen: {stats}")


def test_bases_de_la_cola_tentativa_se_refrescan_tras_poner_y_sacar(datos_sinteticos, pred):
    """H1b (review v2): tras poner/sacar (con arranque inmediato), base y base_perdida == recalculo."""
    capt = []

    class _Captura(GreedyBaselinePolicy):
        def assign(self, estado):
            if estado.pendientes() and estado.disponibles():
                capt.append(estado)
            return super().assign(estado)

    for k, estrato in enumerate(("moderado", "extremo", "cisne_negro")):
        correr(datos_sinteticos, _Captura(), estrato, 7980 + k, predictor=pred)

    def _cuadra(tent, cid):
        proy = cp._proyectar_desde(tent.estado, tent.cam[cid], tent.libre[cid], tent.cola[cid])
        assert tent.base[cid] == pytest.approx(sum(p.p_ok for p in proy))
        assert tent.base_perdida[cid] == pytest.approx(sum(cp._perdidas(proy, tent.cola[cid], tent.umbral)))
        assert tent.base_cita[cid] == pytest.approx(sum(cp._p_citas(proy, tent.cola[cid])))

    revisados, arranques, movidas = 0, 0, 0
    for e in capt:
        if revisados > 60 and arranques > 3:
            break
        disp = sorted(e.disponibles(), key=lambda c: c.id)
        tent = cp._Tentativo(e, disp)
        # primero camion libre + servicio listo (dispara el arranque inmediato), despues cualquiera
        libres = [c for c in disp if c.servicio_actual is None]
        listos = [s for s in e.pendientes() if s.ready_t <= e.ahora + 1e-9]
        pares, usados = [], set()
        for s, c in list(zip(listos, libres)) + list(zip(e.pendientes(), disp)):
            if s.id in usados or c.id in usados:
                continue
            usados.update((s.id, c.id))
            pares.append((s, c))
        for s, c in pares[:5]:
            antes, n_arr = tent.base_perdida[c.id], len(tent.arrancados)
            tent.poner(c.id, s, 0)
            arranques += len(tent.arrancados) - n_arr
            movidas += abs(tent.base_perdida[c.id] - antes) > 1e-6
            _cuadra(tent, c.id)
            revisados += 1
            if tent.cola[c.id]:
                tent.sacar(c.id, tent.cola[c.id][-1].id)
                _cuadra(tent, c.id)
                revisados += 1
    assert revisados > 10, "pocas colas revisadas: el test no prueba nada"
    assert arranques > 0, "ningun arranque inmediato: no ejercita _arrancar"
    assert movidas > 0, "base_perdida nunca cambio: el test no distingue una base vieja"


def test_sin_flag_demo_revienta(monkeypatch):
    """Condicion #58 (PR #115): sin SOPTRALOC_CEREBRO_DEMO=on la politica no arranca."""
    monkeypatch.delenv(cp.ENV_DEMO, raising=False)
    with pytest.raises(RuntimeError, match=cp.ENV_DEMO):
        cp.CerebroPolicy(theta=cp.prior())


def test_rangos_centrados_con_empates():
    r = _rangos_centrados(np.array([3.0, 1.0, 3.0, 2.0]))
    assert r.min() >= -0.5 and r.max() <= 0.5
    assert r[0] == r[2] and r[1] < r[3] < r[0]
