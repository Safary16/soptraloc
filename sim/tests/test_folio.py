"""Tests del FOLIO CONTRAFÁCTICO (`sim/folio.py`) — el hito H0 de EL CORAZÓN.

Lo que se cobra acá es la promesa que hace auditable todo lo que viene: **un folio que no reproduce es un
folio inválido**. No se prueba la calidad de la decisión (todavía no hay red ni juez afinado); se prueba
el registro: identidad, semillas derivadas, distribución como salida, verificación byte a byte, y que la
PII no pasa a disco.

Los tests que juegan mundos de verdad usan los datos SINTÉTICOS del conftest (cero PII, cero `~/.config`)
y semilla fija. Los tests de `elegir` son de unidad sobre resúmenes armados a mano: ahí sí se pueden
forzar casos porque son entradas para ejercitar el agregador, no artefactos medidos.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from sim import folio as fo
from sim.config import SimConfig
from sim.env import TorreEnv

SEED = 20261220
REPO = Path(__file__).resolve().parents[2]
ID_OK = fo.decision_id(0, 300.0, 1)


def _grilla_coords(topo) -> dict:
    return {
        info.pseudo: (-33.0 - 0.05 * k, -70.6 + 0.017 * k)
        for k, (_nodo, info) in enumerate(sorted(topo.nodos.items()))
    }


@pytest.fixture()
def coords(datos_sinteticos):
    return _grilla_coords(datos_sinteticos.topologia)


def _fabrica(datos, coords, semilla_base=SEED):
    """`fabrica(semilla)` -> TorreEnv con el día generado con ESE semilla de mundo.

    Se pasa el semilla por el mapping de `reset` (no por `seed + dia`) para que cada partida sea un mundo
    distinto de forma explícita: la semilla del juego ES la semilla del mundo.
    """
    def abrir(semilla: int) -> TorreEnv:
        env = TorreEnv(datos=datos, cfg=SimConfig(), seed=int(semilla), coords=coords)
        env.reset({"seed": int(semilla), "estrato": "normal"})
        return env
    return abrir


def _movible(env: TorreEnv):
    """(servicio, [camiones destino]) movibles ahora — mismo criterio que los tests del env."""
    obs = env._obs
    for sid in env.servicio_ids:
        s = env.engine.svc_by_id[sid]
        if s.tipo_mov != "imp" or s.estado != "asignado" or not s.camion:
            continue
        if obs.t >= s.ready_t - env.congelado_min:
            continue
        destinos = [c.id for c in env.engine.camiones
                    if c.estado != "ausente" and c.id != s.camion and c.id not in s.camiones_previos]
        if destinos:
            return s, destinos
    return None, []


def _buscar_accion_movible(datos, coords):
    """Avanza el día (no-op) hasta encontrar una acción que el mundo deja aplicar, y devuelve (env, historia, accion)."""
    env = TorreEnv(datos=datos, cfg=SimConfig(), seed=SEED, coords=coords)
    env.reset({"seed": SEED, "estrato": "normal"})
    historia: list[int] = []
    for _ in range(240):
        s, destinos = _movible(env)
        if s is not None and not env.done:
            accion = env.indice_accion(s.id, destinos[0])
            if accion:
                return env, historia, int(accion)
        if env.done:
            break
        _o, _r, done, _i = env.step(fo.NO_OP)
        historia.append(fo.NO_OP)
        if done:
            break
    env.cerrar()
    raise AssertionError("el mundo sintetico no ofrecio ninguna accion movible")


def _folio_jugado(datos, coords, n_partidas=2, lambda_cola=0.0):
    """Un folio real, verificado, con su historia: la pieza común de los tests de integración."""
    env, historia, accion = _buscar_accion_movible(datos, coords)
    id_dec = fo.decision_id(0, env._t, 1)
    candidatos = [fo.NO_OP, accion]
    resumenes = fo.evaluar_candidatos(_fabrica(datos, coords), historia, id_dec, candidatos,
                                      n_partidas=n_partidas)
    elegida, puntajes = fo.elegir(resumenes, lambda_cola)
    f = fo.Folio.construir(
        env=env, id_decision=id_dec, dia=0,
        estado_que_empujo={"servicio": env.descripcion_accion(accion).split("->")[0],
                          "camiones_libres": len(_movible(env)[1]),
                          "re_pivotes": int(getattr(_movible(env)[0], "re_pivotes", 0))},
        resumenes=resumenes, elegida=elegida, puntajes=puntajes, lambda_cola=lambda_cola,
        n_partidas=n_partidas, limites_duros={"CONGELADO": 1}, n_acciones=env.n_acciones)
    env.cerrar()
    # el helper verifica de verdad: si la reproducibilidad se rompe, este assert falla y no los tests
    assert f.verificar(_fabrica(datos, coords), historia,
                       muestra_candidatos=len(f.candidatos), muestra_mundos=n_partidas), \
        "el folio no reprodujo: no hay evidencia que registrar"
    return f, historia


# ------------------------------------------------------------------ identidad y semillas (unidad)
def test_semillas_son_estables_y_dependen_del_id():
    a = fo.semillas_juego("dia0:t100:1:deadbeef", 5)
    b = fo.semillas_juego("dia0:t100:1:deadbeef", 5)
    c = fo.semillas_juego("dia0:t100:2:deadbeef", 5)
    assert a == b, "mismo id debe dar los mismos mundos: es la base de la reproducibilidad"
    assert a != c, "otra secuencia es otro punto de decision: otros mundos"
    assert len(set(a)) == len(a), "semillas repetidas reducirian el muestreo sin decirlo"
    assert all(0 <= s < 2 ** 40 for s in a)


def test_decision_id_es_determinista_y_no_revela_la_semilla():
    a = fo.decision_id(0, 100.0, 1)
    assert a == fo.decision_id(0, 100.0, 1)
    assert a != fo.decision_id(0, 100.0, 2)
    assert a != fo.decision_id(0, 101.0, 1)
    assert "20261220" not in a and len(a.split(":")) == 4


def test_semillas_no_dependen_de_estado_global():
    """Otro proceso, mismo id -> mismas semillas. Si esto se rompe, el folio no es reencauchable."""
    codigo = ("import json; from sim.folio import semillas_juego;"
              "print(json.dumps(list(semillas_juego('dia0:t100:1:deadbeef', 4))))")
    salida = subprocess.run([sys.executable, "-c", codigo], cwd=str(REPO), capture_output=True,
                            text=True, timeout=180)
    assert salida.returncode == 0, salida.stderr[-400:]
    assert json.loads(salida.stdout) == list(fo.semillas_juego("dia0:t100:1:deadbeef", 4))


# -------------------------------------------------------------------------- el juez: argmax declarado
def _res(punto, p10, techo):
    return {"entrega_media": punto, "entrega_p10": p10, "entrega_min": p10, "entrega_max": techo,
            "riesgo_gap_medio": 0.0, "media_gap_min": None, "semillas": [], "pasos_medios": 1.0,
            "n": 2, "n_cerrados": 2}


def test_con_lambda_cero_manda_la_media():
    res = {0: _res(8.0, 8.0, 8), 7: _res(8.5, 8.5, 9)}
    elegida, puntajes = fo.elegir(res, lambda_cola=0.0)
    assert elegida == 7
    assert puntajes[7] > puntajes[0]


def test_lambda_alto_puede_preferir_la_cola_aun_perdiendo_media():
    # 0: mejor media con cola desastrosa; 1: media menor pero sin cola
    res = {0: _res(8.0, 2.0, 8), 1: _res(7.6, 7.5, 8)}
    con_aversidad, p1 = fo.elegir(res, lambda_cola=1.0)
    sin_aversidad, _p0 = fo.elegir(res, lambda_cola=0.0)
    assert sin_aversidad == 0 and con_aversidad == 1, "lambda debe poder voltear la eleccion"
    assert p1[1] > p1[0]


def test_lambda_invalido_se_rechaza_en_vez_de_inventarse():
    res = {0: _res(8.0, 8.0, 8)}
    for malo in (-0.1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            fo.elegir(res, lambda_cola=malo)
    with pytest.raises(ValueError):
        fo.elegir({}, lambda_cola=0.5)


def test_desempate_es_determinista():
    res = {9: _res(7.0, 7.0, 7), 3: _res(7.0, 7.0, 7)}
    assert fo.elegir(res, 0.0)[0] == 3 == fo.elegir(res, 0.0)[0]


# ------------------------------------------------------------------------------ partidas y resumen
def test_resumen_devuelve_distribucion_no_un_punto():
    partidas = [fo.Partida(semilla=s, cerrado=True, en_ventana=v, total_main=10, media_gap_min=1.0,
                           peor_gap_min=2.0, riesgo_gap=0.1, umbral_gap_min=30.0, pasos=100)
                for s, v in zip(range(4), (5, 6, 6, 9))]
    r = fo.resumen_partidas(partidas)
    assert r["n"] == 4 and r["entrega_min"] == 5 and r["entrega_max"] == 9
    assert r["entrega_p10"] == 5 != r["entrega_media"], "la cola debe poder diferenciarse de la media"
    assert r["semillas"] == [0, 1, 2, 3]
    with pytest.raises(ValueError):
        fo.resumen_partidas([])


def test_partida_declara_si_el_dia_no_cerro(datos_sinteticos, coords):
    """Cortar por tope de pasos NO debe disfrazarse de día completo: se ve en `cerrado`."""
    f = fo.jugar_partida(_fabrica(datos_sinteticos, coords), [], fo.NO_OP, SEED, tope_pasos=5)
    assert f.pasos == 5 and f.cerrado is False
    g = fo.jugar_partida(_fabrica(datos_sinteticos, coords), [], fo.NO_OP, SEED, tope_pasos=5000)
    assert g.cerrado is True and g.pasos > 5


def test_la_verificacion_re_juga_con_el_tope_de_pasos_del_folio(datos_sinteticos, coords):
    """El `tope_pasos` viaja en el folio: sin el, la verificacion re-jugaria otro mundo y diria
    "no reproduce" siendo falso (o daría por bueno un folio jugado a medias)."""
    env, historia, accion = _buscar_accion_movible(datos_sinteticos, coords)
    id_dec = fo.decision_id(0, env._t, 1)
    tope = 40
    res = fo.evaluar_candidatos(_fabrica(datos_sinteticos, coords), historia, id_dec,
                                [fo.NO_OP, accion], n_partidas=1, tope_pasos=tope)
    assert all(r["n_cerrados"] == 0 for r in res.values()), "con tope corto nadie cierra el dia"
    elegida, punt = fo.elegir(res, 0.0)
    f = fo.Folio.construir(env=env, id_decision=id_dec, dia=0, estado_que_empujo={"servicio": "S001"},
                           resumenes=res, elegida=elegida, puntajes=punt, lambda_cola=0.0,
                           n_partidas=1, tope_pasos=tope)
    env.cerrar()
    assert f.a_dict()["criterio"]["tope_pasos"] == tope
    assert f.verificar(_fabrica(datos_sinteticos, coords), historia), "el tope debe viajar en el folio"
    # con el tope cambiado a mano el mundo cierra distinto: verificar debe negarse, no fingir
    f.tope_pasos = 5000
    assert f.verificar(_fabrica(datos_sinteticos, coords), historia) is False


# ------------------------------------------------------------------------ integración con el mundo real
def test_folio_reproduce_byte_a_byte_en_dos_construcciones(datos_sinteticos, coords):
    """El test gordo: dos jugadas independientes del mismo evento dan el MISMO JSON."""
    f1, hist1 = _folio_jugado(datos_sinteticos, coords)
    f2, hist2 = _folio_jugado(datos_sinteticos, coords)
    assert hist1 == hist2
    assert f1.verificada and f2.verificada
    assert f1.json_canonico() == f2.json_canonico(), "dos procesos, mismo evento, mismo folio"


def test_verificar_vuelve_a_jugar_y_coincide(datos_sinteticos, coords):
    f, hist = _folio_jugado(datos_sinteticos, coords)
    assert f.verificar(_fabrica(datos_sinteticos, coords), hist,
                       muestra_candidatos=len(f.candidatos), muestra_mundos=f.n_partidas)
    assert f.verificacion["coincide"] is True
    assert all(p["coincide"] for p in f.verificacion["muestra"])
    # la verificacion no puede estar usando las semillas guardadas: se re-derivan del id
    esperadas = set(fo.semillas_juego(f.id_decision, f.n_partidas))
    reportadas = [p["semilla"] for p in f.verificacion["muestra"]]
    assert set(reportadas) == esperadas
    assert len(reportadas) == len(f.candidatos) * f.n_partidas


def test_escribir_sin_verificar_es_error_duro(datos_sinteticos, coords, tmp_path):
    f, _hist = _folio_jugado(datos_sinteticos, coords)
    f.verificada = False
    with pytest.raises(fo.FolioInvalido):
        f.escribir(tmp_path / "folio.json")
    assert not (tmp_path / "folio.json").exists(), "nada en disco sin verificación"


def test_un_folio_manipulado_no_pasa_la_verificacion(datos_sinteticos, coords):
    """Si alguien mueve un número del folio (o el mundo cambió), verificar lo ve y escribir lo rechaza."""
    f, hist = _folio_jugado(datos_sinteticos, coords)
    candidato = sorted(f.candidatos)[0]
    f.candidatos[candidato]["partidas"][0]["en_ventana"] += 1     # mano en la evidencia
    assert f.verificar(_fabrica(datos_sinteticos, coords), hist) is False
    assert f.verificacion["coincide"] is False
    with pytest.raises(fo.FolioInvalido):
        f.escribir(Path("/home/shonores/tmp/no_debe_escribirse_folio.json"))


def test_folio_trae_las_partidas_como_evidencia_y_no_un_numero_sueltos(datos_sinteticos, coords):
    f, _hist = _folio_jugado(datos_sinteticos, coords, n_partidas=2)
    b = f.a_dict()
    assert b["esquema"] == fo.CLAVE_ESQUEMA
    assert b["reproducible"] is True
    for accion, c in b["candidatos"].items():
        assert len(c["partidas"]) == f.n_partidas
        assert {"entrega_media", "entrega_p10", "entrega_min", "entrega_max"} <= set(c)
        assert all(p["cerrado"] for p in c["partidas"]), "una partida cortada no juzga un candidato"
        assert len({p["semilla"] for p in c["partidas"]}) == f.n_partidas, "mundo repetido"
    assert b["criterio"]["lambda_cola"] == f.lambda_cola
    assert b["semillas_juego"] == list(fo.semillas_juego(f.id_decision, f.n_partidas))
    assert b["limites_duros_que_aplicaron"] == {"CONGELADO": 1}
    assert b["descartada_con_evidencia"], "sin contrafáctico no hay folio, hay recibo"


def test_el_contrafactico_nombre_a_la_descartada(datos_sinteticos, coords):
    """El contrafáctico es estructurado (números, no frases): el panel lo renderiza, el registro no opina."""
    f, _hist = _folio_jugado(datos_sinteticos, coords)
    d = f.descarte
    assert d is not None and d["candidato"] != f.elegida
    assert d["candidato"] in f.candidatos
    assert d["diferencia_media"] == round(d["entrega_media_elegida"] - d["entrega_media_descartada"], 4)
    assert {"entrega_p10_elegida", "entrega_p10_descartada", "riesgo_gap_elegida"} <= set(d)
    # con lambda=0 gana la media, asi que la elegida no puede perder contra el segundo por media
    assert d["diferencia_media"] >= 0.0


def test_escribir_deja_json_estable_y_legible(datos_sinteticos, coords, tmp_path):
    f, _hist = _folio_jugado(datos_sinteticos, coords)
    ruta = f.escribir(tmp_path / "sub" / "folio_001.json")
    assert ruta.exists()
    releido = json.loads(ruta.read_text(encoding="utf-8"))
    assert releido == f.a_dict()
    assert ruta.read_text(encoding="utf-8") == f.json_canonico() + "\n", "orden estable de claves"
    # reescribir es idempotente: mismo bytes
    ruta2 = f.escribir(ruta)
    assert ruta2.read_bytes() == ruta.read_bytes()


# -------------------------------------------------------------------------------- PII: fail-closed
def test_un_nombre_propio_en_el_folio_revuelve_antes_de_escribir(datos_sinteticos, coords, tmp_path):
    f, _hist = _folio_jugado(datos_sinteticos, coords)
    f.estado_que_empujo = {"servicio": "S001", "conductor": "Fulano Tal Cual"}
    with pytest.raises(fo.FolioInvalido) as err:
        f.escribir(tmp_path / "folio_pii.json")
    assert "Fulano" not in str(err.value) and "Cual" not in str(err.value), \
        "el mensaje de error tampoco puede filtrar la PII"
    assert not (tmp_path / "folio_pii.json").exists()


def test_una_patente_o_direccion_tambien_revuelve(datos_sinteticos, coords, tmp_path):
    f, _hist = _folio_jugado(datos_sinteticos, coords)
    for sucio in ({"destino": "Avenida Falsa Novecientos"}, {"camion": "ABCD123"},
                  {"servicio": "servicio de fulano"}):
        g, _ = _folio_jugado(datos_sinteticos, coords)
        g.estado_que_empujo = dict(sucio)
        with pytest.raises(fo.FolioInvalido):
            g.escribir(tmp_path / "x.json")


def test_el_vocabulario_de_seudonimos_acepta_lo_del_mundo_y_rechaza_lo_demas():
    """Formatos MEDIDOS: S012 / T03 / CD-hash / LUG-hash pasan; nombre, patente y dirección no."""
    ok = {"servicio": "S001", "camion": "T03", "destino": "CD-eb066138e278", "origen": "LUG-482bf3",
          "corredor": "eb066138e278", "restante_min": -12.5, "reloj": 640, "n_rechazos_previos": None}
    assert fo._revisar_estado(ok)["restante_min"] == -12.5
    for sucio in ({"servicio": "Nombrepropio"}, {"camion": "ABCD123"}, {"destino": "Avenida Falsa"},
                  {"servicio": "S001 de fulano"}, {"camion": "t01"}):
        with pytest.raises(fo.FolioInvalido):
            fo._revisar_estado(sucio)


def test_un_identificador_inventado_no_es_un_decision_id():
    """La forma del id es contrato: el prefijo es indice/fecha/seudonimo, no un nombre cualquiera."""
    for bueno in (fo.decision_id(0, 300.0, 1), fo.decision_id("2026-12-05", 300.0, 2),
                  fo.decision_id("S001", 300.0, 3)):
        assert fo._revisar_id(bueno) == bueno
    for malo in ("x", "Nombrepropio:t300:1:deadbeef", "0:t300:1", "0:t300:1:ZZZZZZZZ",
                 "0:x300:1:deadbeef", ""):
        with pytest.raises(fo.FolioInvalido):
            fo._revisar_id(malo)


def test_campos_de_estado_fuera_del_vocabulario_se_rechazan_en_construir(datos_sinteticos, coords):
    """El vocabulario es contrato: mirar una cosa nueva obliga a declararla, no a colarla."""
    env = TorreEnv(datos=datos_sinteticos, cfg=SimConfig(), seed=SEED, coords=coords)
    env.reset({"seed": SEED, "estrato": "normal"})
    try:
        with pytest.raises(fo.FolioInvalido) as err:
            fo.Folio.construir(
                env=env, id_decision=ID_OK, dia=0, estado_que_empujo={"humor_operador": 3},
                resumenes={0: _res(1, 1, 1)}, elegida=0, puntajes={0: 1.0}, lambda_cola=0.0,
                n_partidas=1)
        assert "humor" in str(err.value)
        with pytest.raises(fo.FolioInvalido):
            fo.Folio.construir(
                env=env, id_decision=ID_OK, dia=0, estado_que_empujo={},
                resumenes={0: _res(1, 1, 1)}, elegida=0, puntajes={0: 1.0}, lambda_cola=0.0,
                n_partidas=1)
    finally:
        env.cerrar()


def test_prosa_en_cualquier_valor_detiene_la_escritura(datos_sinteticos, coords, tmp_path):
    """La guarda mira VALORES en todo el árbol, no solo el estado: una frase en cualquier campo no pasa."""
    g, _ = _folio_jugado(datos_sinteticos, coords)
    g.politica_rollout = "la politica que mas entrega"
    with pytest.raises(fo.FolioInvalido) as err:
        g.escribir(tmp_path / "y.json")
    assert "politica que mas" not in str(err.value)
    assert not (tmp_path / "y.json").exists()


def test_un_dia_con_fecha_iso_es_legitimo(datos_sinteticos, coords, tmp_path):
    """Un dia del corpus puede venir como "2026-12-05": una fecha no es PII y no puede reventar la guarda."""
    g, _ = _folio_jugado(datos_sinteticos, coords)
    g.dia = "2026-12-05"
    ruta = g.escribir(tmp_path / "fecha.json")
    assert json.loads(ruta.read_text(encoding="utf-8"))["dia"] == "2026-12-05"


def test_motivos_de_limite_fuera_del_vocabulario_se_rechazan(datos_sinteticos, coords):
    env = TorreEnv(datos=datos_sinteticos, cfg=SimConfig(), seed=SEED, coords=coords)
    env.reset({"seed": SEED, "estrato": "normal"})
    try:
        with pytest.raises(fo.FolioInvalido):
            fo.Folio.construir(
                env=env, id_decision=ID_OK, dia=0, estado_que_empujo={"servicio": "S001"},
                resumenes={0: _res(1, 1, 1)}, elegida=0, puntajes={0: 1.0}, lambda_cola=0.0,
                n_partidas=1, limites_duros={"el camion estaba lejos": 3})
    finally:
        env.cerrar()


def test_el_folio_limpio_pasa_la_guarda_sin_darse_vuelta(datos_sinteticos, coords):
    """La guarda no puede rechazar el contenido legítimo: si esto falla, el vocabulario está mal."""
    f, _hist = _folio_jugado(datos_sinteticos, coords)
    fo._sin_pii(f.json_canonico())            # no debe lanzar
    assert set(f.a_dict()["estado_que_empujo"]) <= fo.CAMPOS_ESTADO


# ------------------------------------------------------------------- guardas estructurales (anti-árbol)
def test_el_folio_no_conoce_magnitudes_ni_umbrales_del_dominio():
    """Guarda ESTRUCTURAL anti-árbol: el registro no puede volverse criterio.

    Un folio que compara gap contra un umbral, o que lee `SimConfig`, empieza a decidir y deja de ser
    evidencia. Lo que se cobra es sintáctico y por eso no se discute en el review: cero referencias a
    configuracion del mundo y cero comparaciones contra literales de minutos en el modulo.
    """
    fuente = (REPO / "sim" / "folio.py").read_text(encoding="utf-8")
    cuerpo = "\n".join(l for l in fuente.splitlines() if not l.lstrip().startswith("#"))
    assert "SimConfig" not in cuerpo, "el folio no puede conocer los umbrales del mundo"
    assert "min(ventana" not in cuerpo and "ready_t" not in cuerpo
    sin_docstrings = re.sub(r'""".*?"""', "", cuerpo, flags=re.S)
    # comparar contra 0 o 1 es control de aridad; comparar contra cualquier otro literal es una magnitud
    # de dominio disfrazada de registro (y ahi es donde nace un arbol)
    assert not re.search(r"[<>]=?\s*(?!0(?:\.0+)?\b|1(?:\.0+)?\b)\d", sin_docstrings), \
        "el folio no compara contra magnitudes de dominio: ahi es donde se cuela un arbol"


def test_la_unica_regla_de_eleccion_es_el_argmax_declarado():
    """`elegir` no tiene ramas sobre el estado: un argmax y su lambda. Si aparece un if sobre candidatos, es árbol."""
    import inspect
    cuerpo = inspect.getsource(fo.elegir)
    ramas = [l.strip() for l in cuerpo.splitlines()
             if re.match(r"\s*(if|elif)\b", l) and "__" not in l and "raise" not in l]
    assert ramas, "lambda invalido debe validarse"
    for r in ramas:
        assert "resumenes[" not in r and "entrega" not in r and "puntajes[" not in r, \
            f"rama sobre el estado en la regla de eleccion: {r}"


def test_un_candidato_no_puede_ver_el_futuro_del_mundo(datos_sinteticos, coords, monkeypatch):
    """Si el juicio de un candidato pudiera leer el cierre del día, el experimento está podrido.

    El candado es REAL: se vendea `Engine._resultado` (la medida del cierre) y se juega con tope corto
    para que el día no cerre solo. La política de rollout honesta pasa; una que lo lee revuelve.
    """
    from sim.engine import Engine      # el motor que el env usa por paso

    def prohibido(self):
        raise AssertionError("un candidato leyo el cierre del dia")

    monkeypatch.setattr(Engine, "_resultado", prohibido)

    def rollout_honesto(e):
        return fo.NO_OP

    def rollout_voyeur(e):
        e.engine._resultado()               # leer el desenlace desde una decision en mitad del dia
        return fo.NO_OP

    env, historia, accion = _buscar_accion_movible(datos_sinteticos, coords)
    try:
        p = fo.jugar_partida(_fabrica(datos_sinteticos, coords), historia, accion, SEED,
                             tope_pasos=60, politica_rollout=rollout_honesto)
        assert p.pasos > 0 and p.cerrado is False
        with pytest.raises(AssertionError, match="cierre del dia"):
            fo.jugar_partida(_fabrica(datos_sinteticos, coords), historia, accion, SEED,
                             tope_pasos=60, politica_rollout=rollout_voyeur)
    finally:
        env.cerrar()


# ---------------------------------------------------------------------------- construcción sin trampa
def test_folio_sin_candidatos_o_con_elegida_fuera_no_existe(datos_sinteticos, coords):
    env = TorreEnv(datos=datos_sinteticos, cfg=SimConfig(), seed=SEED, coords=coords)
    env.reset({"seed": SEED, "estrato": "normal"})
    try:
        kw = dict(env=env, id_decision=ID_OK, dia=0, estado_que_empujo={"servicio": "S001"},
                  lambda_cola=0.0, n_partidas=1)
        with pytest.raises(fo.FolioInvalido):
            fo.Folio.construir(resumenes={}, elegida=0, puntajes={}, **kw)
        with pytest.raises(fo.FolioInvalido):
            fo.Folio.construir(resumenes={1: _res(1, 1, 1)}, elegida=2, puntajes={}, **kw)
    finally:
        env.cerrar()
