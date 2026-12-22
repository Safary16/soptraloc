"""MESA DE RESTRICCIONES DURAS DE P4/D2: una fila de la mesa = un test.

Fuente de la mesa: `reportes/p4_d2_diseno_v0_20261221.md` §3 (dictamen 39: la mesa va con NOMBRE,
codigo de motivo y dueno declarados). La copia ejecutable vive en `sim.env.RESTRICCIONES_P4`; este
archivo es su contra-prueba: si una fila cambia de codigo, de dueno o desaparece, algo de aqui
revienta.

Lo que se prueba y por que importa (encuadre cerrado por Seba, 16:02 del 20-12):
  * Los limites del MUNDO los aplica el mundo (env o motor), nunca la recompensa y nunca una regla
    si-entonces dentro de la politica. Cada test afirma el MOTIVO de rechazo y que el mundo NO se
    movio cuando el mundo dijo que no.
  * La mascara (`acciones_validas` / `motivo_rechazo_accion`) es INFORMATIVA y es CONSULTA: reusa el
    mismo instrumento que `step` (`_motivo_limite`) y no escribe nada. El espacio de accion NO se
    poda: el agente aprende los limites intentando.
  * `costo_cambio_20min` sigue siendo un HUECO DECLARADO: el test fija el comportamiento de hoy para
    que nadie lo declare aplicado en silencio (y para que quien lo implemente tenga que re-baselinear
    las huellas y tocar la mesa a la vez).

Deterministas (semilla fija) y sobre datos SINTETICOS. Donde hace falta un caso que el dia sintetico
no produce solo (p. ej. un camion puesto en transito por el mismo corredor), se FUERZA EL FIXTURE:
anexos de test pueden forzar casos; los artefactos certificados jamas (doctrina 21-12).
"""

from __future__ import annotations

import hashlib
import json
from typing import List, Optional, Tuple

import pytest

from sim import data_gps as dg
from sim.config import SimConfig
from sim.env import (FRANJA_SATURACION_MIN, K_SATURACION_MEDIDO, MOTIVOS_INFORMATIVOS, NO_OP,
                     RESTRICCIONES_P4, TorreEnv)

SEED = 20261220
_MAX_PASOS = 2000

#: nombre de la mesa -> test que la cubre. `test_cada_nombre_de_la_mesa_tiene_su_test` la verifica.
PRUEBAS_POR_RESTRICCION = {
    "una_OS_activa": "test_una_OS_activa_nunca_dos_tramos_vivos_por_camion",
    "no_doble_viaje": "test_no_doble_viaje_un_servicio_un_solo_camion",
    "no_retroceso": "test_no_retroceso_tope_de_re_pivotes_y_anti_loop",
    "congelado_45min": "test_congelado_rechaza_dentro_de_la_ventana_previa_a_la_salida",
    "expo_intocable": "test_expo_intocable_mascara_y_paso_usan_el_mismo_camino",
    "cooldown_15min": "test_cooldown_15min_entre_pivotes_del_mismo_servicio",
    "costo_cambio_20min": "test_costo_cambio_20min_sigue_si_hueco_declarado",
    "solo_programados_asignados": "test_solo_se_pivotea_lo_que_esta_asignado",
    "cero_geometria_relleno": "test_cero_geometria_relleno_sin_traza_no_hay_recta",
    "no_saturar_par_franja": "test_no_saturar_par_franja_muerde_con_K_medido",
}


# --------------------------------------------------------------------------------------- helpers
def _grilla_coords(topo) -> dict:
    """Grilla sintetica pseudo -> (lat, lng) para TODOS los nodos (sin PII)."""
    return {
        info.pseudo: (-33.0 - 0.05 * k, -70.6 + 0.017 * k)
        for k, (_nodo, info) in enumerate(sorted(topo.nodos.items()))
    }


@pytest.fixture()
def coords(datos_sinteticos):
    return _grilla_coords(datos_sinteticos.topologia)


def _nuevo(datos, coords, **kwargs) -> TorreEnv:
    return TorreEnv(datos=datos, cfg=SimConfig(), seed=SEED, coords=coords, **kwargs)


def _sello_mundo(env: TorreEnv) -> str:
    """Huella canonica del MUNDO FISICO del dia (sin los contadores de bloqueo del motor).

    Los contadores van aparte (`_contadores`) porque el motor los mueve al CONTER una propuesta
    bloqueada: no son estado del mundo, son la metrica con la que el evaluador reporta bloqueos.
    Separarlos deja dos afirmaciones distintas y fuertes: la mascara no toca nada, y un rechazo del
    ENV no llega siquiera al motor.
    """
    eng = env.engine
    assert eng is not None
    cuerpo = {
        "t": eng.t,
        "servicios": [
            [s.id, s.estado, s.camion, s.re_pivotes, list(s.ventana), list(s.ventana_original),
             s.ultimo_pivote_t, s.llegada_cd, list(s.camiones_previos)]
            for s in eng.servicios
        ],
        "camiones": [
            [c.id, c.estado, c.fase, c.loc, c.n_servicios, list(c.cola), c.fase_inicio,
             c.fase_origen, c.fase_destino]
            for c in eng.camiones
        ],
    }
    crudo = json.dumps(cuerpo, sort_keys=True, default=str)
    return hashlib.sha256(crudo.encode("utf-8")).hexdigest()


def _contadores(env: TorreEnv) -> dict:
    """Contadores de bloqueo del motor (metricas de reporte, no estado del mundo)."""
    return dict(env.engine.bloqueos)


def _poner_en_transito(cam, origen: str, destino: str, ahora: float) -> tuple:
    """FIXTURE: deja `cam` cruzando el corredor origen->destino. Devuelve el estado a restaurar."""
    previo = (cam.fase, cam.fase_inicio, cam.fase_origen, cam.fase_destino)
    cam.fase, cam.fase_inicio = "carry", ahora
    cam.fase_origen, cam.fase_destino = origen, destino
    return previo


def _restaurar(cam, previo: tuple) -> None:
    cam.fase, cam.fase_inicio, cam.fase_origen, cam.fase_destino = previo


def _movible(env: TorreEnv, *, propio: bool = False) -> Tuple[Optional[str], Optional[str]]:
    """(servicio, camion) que el mundo deja mover AHORA. `propio=True` devuelve su camion actual.

    Replica el filtro de `test_env._buscar_servicio_movible`, pero devolviendo tambien el propio
    camion cuando se busca el caso `no_doble_viaje`.
    """
    for sid in env.servicio_ids:
        s = env.engine.svc_by_id[sid]
        if s.tipo_mov != "imp" or s.estado != "asignado" or not s.camion:
            continue
        if env._t >= s.ready_t - env.congelado_min:
            continue
        if s.ultimo_pivote_t is not None and (env._t - s.ultimo_pivote_t) < env.cfg.cooldown_min:
            continue
        if propio:
            return sid, s.camion
        destinos = [
            c.id for c in env.engine.camiones
            if c.estado != "ausente" and c.id != s.camion and c.id not in s.camiones_previos
        ]
        if destinos:
            return sid, destinos[0]
    return None, None


def _avanzar_hasta_movible(env: TorreEnv, limite: int = 120) -> Tuple[Optional[str], Optional[str]]:
    """No-ops hasta que exista un servicio pivoteable (los primeros ticks todo esta congelado)."""
    for _ in range(limite):
        sid, cid = _movible(env)
        if sid is not None:
            return sid, cid
        _obs, _r, done, _info = env.step(NO_OP)
        if done:
            break
    return None, None


def _en_curso_por_camion(env: TorreEnv) -> dict:
    """# de tramos VIVOS (en_curso) por camion: la cantidad que `una_OS_activa` mantiene en 1."""
    conteo: dict = {}
    for s in env.engine.servicios:
        if s.estado == "en_curso" and s.camion:
            conteo[s.camion] = conteo.get(s.camion, 0) + 1
    return conteo


# ----------------------------------------------------------------------------------- mesa / meta
def test_la_mesa_existe_con_nombres_y_duenos_fijos():
    """La mesa es la lista canonica: nombres, codigo que devuelve el mundo y quien lo aplica."""
    nombres = [fila[0] for fila in RESTRICCIONES_P4]
    assert nombres == list(PRUEBAS_POR_RESTRICCION), (
        "la mesa de restricciones duras cambio de nombres: hay que discutir la mesa antes de "
        "tocar el codigo (y re-baselinear si el mundo cambio)"
    )
    assert len(set(nombres)) == len(nombres), "dos filas con el mismo nombre"
    for nombre, codigo, aplica, descripcion in RESTRICCIONES_P4:
        assert codigo, f"{nombre}: sin codigo de motivo no es verificable"
        assert aplica in {"env", "motor", "mundo_gps"}, f"{nombre}: dueno '{aplica}' desconocido"
        assert len(descripcion.strip()) > 20, f"{nombre}: descripcion demasiado vaga para auditar"
    duenos = dict((f[0], f[2]) for f in RESTRICCIONES_P4)
    assert duenos["una_OS_activa"] == "motor", "la serializacion la hace el motor, no el env"
    assert duenos["no_saturar_par_franja"] == "env", "la saturacion medida la aplica el env"


def test_cada_nombre_de_la_mesa_tiene_su_test():
    """Un nombre sin test NO entra a la mesa (es la condicion que pidio Safari en la revision)."""
    for nombre, test_nombre in PRUEBAS_POR_RESTRICCION.items():
        assert callable(globals().get(test_nombre)), f"{nombre}: no existe el test {test_nombre}"


def test_los_motivos_informativos_tambien_estan_en_la_mesa():
    """Nadie inventa un 'aviso' fuera de la mesa: todo motivo informativo es un nombre declarado."""
    assert MOTIVOS_INFORMATIVOS <= {f[1] for f in RESTRICCIONES_P4}
    assert "SATURACION_PAR_FRANJA" not in MOTIVOS_INFORMATIVOS, "la saturacion medida es limite DURO"
    assert "CONGELADO" not in MOTIVOS_INFORMATIVOS and "COOLDOWN" not in MOTIVOS_INFORMATIVOS


def test_K_de_saturacion_es_el_medido_y_no_un_umbral_a_ojo():
    """`no_saturar_par_franja` usa K y franja MEDIDOS, con fuente citada en el modulo.

    Fuente (reportes/pre_poder_concurrencia_20261221.md, instrumento campo_v1_work/43_):
    730 travesias / 334 corredores / 1.679 slots de 30 min, media 1,014, p50=p90=p95=1,
    p99 = maximo = 2, 1,43 % de slots con >= 2, 0 % con >= 3.
    """
    assert K_SATURACION_MEDIDO == 2
    assert FRANJA_SATURACION_MIN == 30.0
    fila = dict((f[0], f) for f in RESTRICCIONES_P4)["no_saturar_par_franja"]
    assert "K medido" in fila[3] or "K=2" in fila[3], "la fila no cita el K medido"


# ------------------------------------------------------------------------------ 1. una_OS_activa
def test_una_OS_activa_nunca_dos_tramos_vivos_por_camion(datos_sinteticos, coords):
    """Invariante del motor: un camion nunca tiene DOS servicios en_curso a la vez.

    Ademas: cuando la mascara avisa `UNA_OS_ACTIVA` (informativa), intentar la accion NO produce un
    segundo tramo vivo. El limite lo sostiene el mundo, no la politica.
    """
    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        for paso in range(_MAX_PASOS):
            assert all(v <= 1 for v in _en_curso_por_camion(env).values()), (
                f"paso {paso}: un camion con dos tramos vivos"
            )
            accion = NO_OP
            if paso % 7 == 3:
                sid, cid = _movible(env)
                if sid is not None:
                    accion = env.indice_accion(sid, cid)
            _obs, reward, done, info = env.step(accion)
            assert reward >= 0.0
            assert all(v <= 1 for v in _en_curso_por_camion(env).values()), (
                f"paso {paso}: la accion {env.descripcion_accion(accion)} genero dos tramos vivos"
            )
            if done:
                break
        assert all(v <= 1 for v in _en_curso_por_camion(env).values())
        assert env.done, "el episodio debe cerrar el dia completo"
    finally:
        env.cerrar()


def test_la_mascara_avisa_una_OS_activa_sin_podar_la_accion(datos_sinteticos, coords):
    """La mascara INFORMA el solapamiento: no poda el espacio de accion y no decide por el agente.

    FIXTURE: se toma un camion en movimiento con fin comprometido y se le planta un servicio que
    deberia salir antes de ese fin. La mascara lo etiqueta `UNA_OS_ACTIVA` (informativo), pero la
    accion SE ACEPTA: el motor serializa la segunda pierna. Hacerla dura seria prohibir los dias de
    varias piernas por camion, que son la norma medida (~6 piernas/camion) y el limite fisico nunca
    se rompe: sigue sin haber dos tramos VIVOS a la vez.
    """
    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        env.congelado_min = 0.0                 # se prueba OTRA rama: el congelado tiene su propio test
        ocupado = None
        for _ in range(60):
            for cam in env.engine.camiones:
                if cam.fase in ("deadhead", "carry", "retorno") and env.radar._fin_programado(cam.idx):
                    ocupado = cam
                    break
            if ocupado is not None:
                break
            _obs, _r, done, _info = env.step(NO_OP)
            if done:
                break
        assert ocupado is not None, "el dia necesita un camion en transito para probar el solapamiento"
        fin = float(env.radar._fin_programado(ocupado.idx))

        en_curso = {c.actual.id for c in env.engine.camiones if c.actual is not None}
        sid = next(s for s in env.servicio_ids
                   if env.engine.svc_by_id[s].tipo_mov == "imp" and s not in en_curso)
        s = env.engine.svc_by_id[sid]
        otro = next(c for c in env.camion_ids if c != ocupado.id)
        s.estado, s.camion = "asignado", otro
        s.ready_t, s.ultimo_pivote_t, s.re_pivotes = fin - 10.0, None, 0
        s.camiones_previos = []
        assert s.ready_t < fin, "el fixture necesita que el servicio salga antes del fin del tramo"

        accion = env.indice_accion(sid, ocupado.id)
        assert accion is not None and 0 < accion < env.n_acciones, "la accion existe: no se poda nada"
        esperado = {"origen": "env", "motivo": "UNA_OS_ACTIVA"}
        assert esperado["motivo"] in MOTIVOS_INFORMATIVOS
        assert env.motivo_rechazo_accion(accion) == esperado, "la mascara debe informar el solapamiento"
        # PERO no es un limite duro: el camino de rechazos duros NO lo lleva y el paso se ACEPTA.
        assert env._motivo_limite(s, ocupado, env._t) is None, "una_OS_activa no puede ser dura"
        assert env._aplicar_accion(accion, env._t) is None, "la mascara no puede podar el mundo"
        assert s.camion == ocupado.id and s.re_pivotes == 1, "la re-asignacion tenia que pasar"
        # y el limite fisico lo sostiene el motor: siguen sin haber DOS tramos vivos por camion
        assert all(v <= 1 for v in _en_curso_por_camion(env).values()), "dos tramos vivos en un camion"
    finally:
        env.cerrar()


# --------------------------------------------------------------------------- 2. no_doble_viaje
def test_no_doble_viaje_un_servicio_un_solo_camion(datos_sinteticos, coords):
    """Un servicio ya asignado NO se puede asignar a un segundo camion, y en el mundo tiene UNO solo."""
    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        sid, cid = _avanzar_hasta_movible(env)
        assert sid is not None, "el dia sintetico no dejo nada pivoteable (no se puede probar)"
        s = env.engine.svc_by_id[sid]
        propio = s.camion
        accion = env.indice_accion(sid, propio)
        rechazo = env.motivo_rechazo_accion(accion)
        assert rechazo == {"origen": "motor", "motivo": "CAMION_NO_DISPONIBLE"}, rechazo
        antes = _sello_mundo(env)
        cont_antes = _contadores(env)
        assert env._aplicar_accion(accion, env._t) == rechazo, "el paso diverge de la mascara"
        assert _sello_mundo(env) == antes, "un rechazo escribio el mundo fisico"
        # un rechazo del MOTOR si se concta (esa es la metrica de bloqueo del evaluador): +1 exacto
        assert {k: v - cont_antes.get(k, 0) for k, v in _contadores(env).items()
                if v != cont_antes.get(k, 0)} == {"CAMION_NO_DISPONIBLE": 1}
    finally:
        env.cerrar()

    # Invariante en el dia completo: ningun servicio termina con dos camiones vivos.
    env2 = _nuevo(datos_sinteticos, coords)
    try:
        env2.reset(dia=0)
        for _ in range(_MAX_PASOS):
            _obs, _r, done, _info = env2.step(NO_OP)
            if done:
                break
        for s in env2.engine.servicios:
            vivos = [c.id for c in env2.engine.camiones
                     if c.actual is not None and c.actual.id == s.id]
            assert len(vivos) <= 1, f"{s.id} en dos camiones a la vez"
    finally:
        env2.cerrar()


# ----------------------------------------------------------------------------- 3. no_retroceso
def test_no_retroceso_tope_de_re_pivotes_y_anti_loop(datos_sinteticos, coords):
    """`no_retroceso` = MAX_RE_PIVOTES (tope) + ANTI_LOOP_ABA (no volver al camion de atras)."""
    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        sid, cid = _avanzar_hasta_movible(env)
        assert sid is not None
        s = env.engine.svc_by_id[sid]

        # tope: fixture que fuerza el tope alcanzado (un fixture PUEDE forzar el caso)
        s.re_pivotes = env.cfg.max_re_pivotes
        accion = env.indice_accion(sid, cid)
        assert env.motivo_rechazo_accion(accion) == {"origen": "motor", "motivo": "MAX_RE_PIVOTES"}
        s.re_pivotes = 0

        # anti A->B->A: el camion de origen aparece en camiones_previos => el mundo lo niega
        if s.camiones_previos:
            origen_previo = s.camiones_previos[0]
            accion_aba = env.indice_accion(sid, origen_previo)
            if accion_aba is not None:
                rechazo = env.motivo_rechazo_accion(accion_aba)
                assert rechazo is not None and rechazo["motivo"] in {"ANTI_LOOP_ABA",
                                                                    "CAMION_NO_DISPONIBLE"}, rechazo
        # invariante en el dia completo: jamas se supera el tope
        for _ in range(_MAX_PASOS):
            _obs, _r, done, _info = env.step(NO_OP)
            if done:
                break
        for serv in env.engine.servicios:
            assert serv.re_pivotes <= env.cfg.max_re_pivotes, f"{serv.id} con {serv.re_pivotes} pivotes"
    finally:
        env.cerrar()


# -------------------------------------------------------------------------- 4. congelado_45min
def test_congelado_rechaza_dentro_de_la_ventana_previa_a_la_salida(datos_sinteticos, coords):
    """Dentro de los 45 min previos a `ready_t` no se mueve nada; afuera, el env no es el que dice no."""
    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        sid, cid = _avanzar_hasta_movible(env)
        assert sid is not None
        s = env.engine.svc_by_id[sid]
        accion = env.indice_accion(sid, cid)
        real = float(s.ready_t)

        s.ready_t = env._t + 30.0                       # dentro de la ventana congelada
        assert env.motivo_rechazo_accion(accion) == {"origen": "env", "motivo": "CONGELADO"}
        assert _sello_mundo_cambiado_por_consulta(env, accion) is False
        s.ready_t = env._t + 90.0                       # fuera: el env ya no es el motivo
        rechazo = env.motivo_rechazo_accion(accion)
        assert rechazo is None or rechazo["motivo"] != "CONGELADO", rechazo
        s.ready_t = real
    finally:
        env.cerrar()


def _sello_mundo_cambiado_por_consulta(env: TorreEnv, accion: int) -> bool:
    """True si preguntar por el motivo de una accion escribio algo (mundo O contadores).

    Debe ser siempre False: la mascara llama a `guard.validar_cambio` (puro), no a
    `_procesar_cambio`, asi que ni siquiera concta el bloqueo.
    """
    antes, cont_antes = _sello_mundo(env), _contadores(env)
    env.motivo_rechazo_accion(accion)
    env.acciones_validas()
    return _sello_mundo(env) != antes or _contadores(env) != cont_antes


# ---------------------------------------------------------------------------- 5. expo_intocable
def test_expo_intocable_mascara_y_paso_usan_el_mismo_camino(datos_sinteticos, coords):
    """EXPO no se mueve nunca, y la mascara no reimplementa el filtro: mismo motivo en las dos vias."""
    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        expo = [sid for sid in env.servicio_ids if env.engine.svc_by_id[sid].tipo_mov == "expo"]
        assert expo, "el mundo sintetico debe traer servicios EXPO"
        for sid in expo[:3]:
            for cid in env.camion_ids[:3]:
                accion = env.indice_accion(sid, cid)
                esperado = {"origen": "env", "motivo": "EXPO_INMUTABLE"}
                assert env.motivo_rechazo_accion(accion) == esperado
                antes, cont_antes = _sello_mundo(env), _contadores(env)
                assert env._aplicar_accion(accion, env._t) == esperado
                assert _sello_mundo(env) == antes, "el rechazo EXPO movio el mundo"
                assert _contadores(env) == cont_antes, "el env rechazo antes de llegar al motor"
        assert env.motivo_rechazo_accion(NO_OP) is None, "el no-op es siempre legal"
    finally:
        env.cerrar()


# --------------------------------------------------------------------------- 6. cooldown_15min
def test_cooldown_15min_entre_pivotes_del_mismo_servicio(datos_sinteticos, coords):
    """Entre dos cambios del mismo servicio tienen que pasar >= `cooldown_min` (15 min)."""
    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        assert env.cfg.cooldown_min == 15.0
        sid, cid = _avanzar_hasta_movible(env)
        assert sid is not None
        s = env.engine.svc_by_id[sid]
        accion = env.indice_accion(sid, cid)

        s.ultimo_pivote_t = env._t - 5.0
        assert env.motivo_rechazo_accion(accion) == {"origen": "env", "motivo": "COOLDOWN"}
        s.ultimo_pivote_t = env._t - 25.0
        rechazo = env.motivo_rechazo_accion(accion)
        assert rechazo is None or rechazo["motivo"] != "COOLDOWN", rechazo
        s.ultimo_pivote_t = None
    finally:
        env.cerrar()


# ------------------------------------------------------------------- 7. costo_cambio_20min (hueco)
def test_costo_cambio_20min_sigue_si_hueco_declarado(datos_sinteticos, coords):
    """HUECO DECLARADO: el costo de 20 min por re-asignacion NO esta implementado.

    El test fija la verdad de hoy (no existe el parametro, la ventana no se mueve por el pivote)
    para que nadie la declare aplicada en silencio. Si alguien lo implementa: este test revienta, y
    hay que (i) editar la mesa, (ii) re-baselinear las huellas del gate, (iii) pasar por review.
    """
    fila = dict((f[0], f) for f in RESTRICCIONES_P4)["costo_cambio_20min"]
    assert fila[1] == "HUECO_DECLARADO"
    assert "NO IMPLEMENTADA" in fila[3]
    campos = {f for f in dir(SimConfig) if not f.startswith("_")}
    assert not [f for f in campos if "costo_pivote" in f or "costo_cambio" in f], (
        "aparecio un parametro de costo: la mesa sigue diciendo HUECO_DECLARADO"
    )

    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        sid, cid = _avanzar_hasta_movible(env)
        assert sid is not None
        s = env.engine.svc_by_id[sid]
        accion = env.indice_accion(sid, cid)
        if env.motivo_rechazo_accion(accion) is None:
            ventana_antes = tuple(s.ventana)
            _obs, _r, _done, info = env.step(accion)
            assert info["rechazo"] is None, info["rechazo"]
            assert tuple(s.ventana) == ventana_antes == tuple(s.ventana_original), (
                "el pivote movio la ventana: ya no es un hueco declarado"
            )
            assert s.re_pivotes == 1
    finally:
        env.cerrar()


# ------------------------------------------------------------- 8. solo_programados_asignados
def test_solo_se_pivotea_lo_que_esta_asignado(datos_sinteticos, coords):
    """Lo que no esta en `asignado` no se pivotea: el motor lo niega con NO_PIVOTABLE_ESTADO."""
    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        imp = [sid for sid in env.servicio_ids if env.engine.svc_by_id[sid].tipo_mov == "imp"]
        assert imp
        sid = imp[0]
        s = env.engine.svc_by_id[sid]
        real_estado, real_camion = s.estado, s.camion
        s.estado, s.camion = "futuro", None
        accion = env.indice_accion(sid, env.camion_ids[0])
        assert env.motivo_rechazo_accion(accion) == {"origen": "motor", "motivo": "NO_PIVOTABLE_ESTADO"}
        s.estado, s.camion = "pendiente", None
        assert env.motivo_rechazo_accion(accion) == {"origen": "motor", "motivo": "NO_PIVOTABLE_ESTADO"}
        s.estado, s.camion = real_estado, real_camion
    finally:
        env.cerrar()


# ------------------------------------------------------------------ 9. cero_geometria_relleno
def test_cero_geometria_relleno_sin_traza_no_hay_recta(datos_sinteticos):
    """Mover exige tramo MEDIDO: sin traza el mundo GPS revienta, no dibuja una recta (ley 21-12).

    Aqui se prueba con un mundo SIN ninguna arista observada (fixture): cualquier par pedido es hueco.
    El runtime con el mundo GPS real vive en `test_data_gps.py` (necesita los artefactos privados).
    """
    vacio = dg.MundoGPS(
        topologia=datos_sinteticos.topologia, dias={}, pool_pares=[], aristas={},
        meta={"fuente_test": "sin aristas"},
    )
    nodos = sorted(vacio.topologia.nodos)
    a, b = nodos[0], nodos[1]
    with pytest.raises(dg.MundoGPSInvalido, match="no tiene traza observada"):
        vacio.geometria(a, b)
    with pytest.raises(dg.MundoGPSInvalido, match="sin celdas materializadas"):
        vacio.celdas_de(a, b)
    assert issubclass(dg.MundoGPSInvalido, ValueError), "el hueco revienta, no se advierte"


# ------------------------------------------------------------------ 10. no_saturar_par_franja
def test_no_saturar_par_franja_muerde_con_K_medido(datos_sinteticos, coords):
    """Apagada por defecto; encendida con el K medido (2) rechaza por corredor saturado, sin tocar nada."""
    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        assert env.saturacion_par_franja is False, "debe venir APAGADA por defecto"
        assert env.k_saturacion == K_SATURACION_MEDIDO == 2
        sid, cid = _avanzar_hasta_movible(env)
        assert sid is not None
        s = env.engine.svc_by_id[sid]
        accion = env.indice_accion(sid, cid)
        assert env.motivo_rechazo_accion(accion) is None, "buscaba un par legal y la mascara dice no"
        corredor = TorreEnv._corredor(s.origen, s.destino)
        assert corredor is not None, "el servicio de prueba necesita un corredor real"

        antes, cont_antes = _sello_mundo(env), _contadores(env)
        # 1) apagada: NO muerde (el mundo de las huellas certificadas no cambia un segundo)
        assert env.motivo_rechazo_accion(accion) is None, "con la feature apagada no debe morder"

        # FIXTURE: camiones ajenos cruzando el corredor del servicio (el dia sintetico no los pone).
        terceros = [c for c in env.engine.camiones
                    if c.id not in (s.camion, cid) and c.estado != "ausente"]
        assert len(terceros) >= 2, "hacen falta dos camiones para probar el K medido"
        previos = [_poner_en_transito(c, s.origen, s.destino, env._t) for c in terceros[:2]]
        assert env.unidades_en_corredor(corredor) == 2
        # sello del mundo CON el fixture puesto: a partir de aqui nada lo puede mover
        con_fixture, cont_antes = _sello_mundo(env), _contadores(env)

        # 2) encendida con el K medido: dos unidades en el corredor = una mas NO entra
        env.saturacion_par_franja = True
        rechazo = {"origen": "env", "motivo": "SATURACION_PAR_FRANJA"}
        assert env.motivo_rechazo_accion(accion) == rechazo
        assert env._aplicar_accion(accion, env._t) == rechazo, "el paso diverge de la mascara"
        assert _sello_mundo(env) == con_fixture, "la saturacion escribio el mundo"
        assert _contadores(env) == cont_antes, "el env rechaza antes de llegar al motor"

        # 3) el K es el MEDIDO, no un numero al ojo: con una unidad debajo del tope si entra
        _restaurar(terceros[1], previos[1])
        assert env.unidades_en_corredor(corredor) == 1
        assert env.motivo_rechazo_accion(accion) is None, "K=2 debe dejar pasar con 1 unidad"

        # 4) y con K=1 (aro apretado) la misma foto ya satura => el parametro hace lo que dice
        env.k_saturacion = 1
        assert env.motivo_rechazo_accion(accion) == rechazo

        # 5) apagar la feature y devolver el fixture deja el mundo exactamente como estaba
        env.k_saturacion = K_SATURACION_MEDIDO
        env.saturacion_par_franja = False
        assert env.motivo_rechazo_accion(accion) is None
        for camion, previo in zip(terceros[:2], previos):
            _restaurar(camion, previo)
        assert _sello_mundo(env) == antes, "restaurado el fixture, el mundo debe quedar como estaba"
    finally:
        env.cerrar()


def test_la_mascara_no_escribe_el_mundo_y_es_completa(datos_sinteticos, coords):
    """`acciones_validas` es CONSULTA: mismo largo que el espacio de accion, mismo sello del mundo."""
    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        env.step(NO_OP)
        antes, cont_antes = _sello_mundo(env), _contadores(env)
        t_antes = env._t
        mascara: List[Optional[str]] = list(env.acciones_validas())
        assert len(mascara) == env.n_acciones == 1 + env.n_servicios * env.n_camiones
        assert mascara[NO_OP] is None, "el no-op nunca se poda"
        assert _sello_mundo(env) == antes, "la mascara escribio el mundo"
        assert _contadores(env) == cont_antes, "la mascara conct bloqueos que no ocurrieron"
        assert env._t == t_antes, "la mascara movio el reloj"
        motivos = {m for m in mascara if m is not None}
        assert motivos <= {f[1] for f in RESTRICCIONES_P4} | {"ACCION_INVALIDA"}, (
            f"motivos fuera de la mesa: {sorted(motivos - ({f[1] for f in RESTRICCIONES_P4} | {'ACCION_INVALIDA'}))}"
        )
    finally:
        env.cerrar()


def test_mascara_y_paso_comparten_el_mismo_instrumento(datos_sinteticos, coords):
    """Cero re-implementacion: todo rechazo de origen `env` sale igual por `step` y por la mascara."""
    env = _nuevo(datos_sinteticos, coords)
    try:
        env.reset(dia=0)
        env.step(NO_OP)
        mostrados = 0
        for accion in range(1, env.n_acciones):
            rechazo = env.motivo_rechazo_accion(accion)
            if rechazo is None:
                continue
            if rechazo["motivo"] in MOTIVOS_INFORMATIVOS:
                # informativo = el mundo lo hace igual: el paso NO debe rechazarlo
                assert env._motivo_limite(env.engine.svc_by_id[env.descripcion_accion(accion).split("->")[0]],
                                          env.engine.cam_by_id[env.descripcion_accion(accion).split("->")[1]],
                                          env._t) is None, "un motivo informativo se volvio duro"
                continue
            if rechazo["origen"] != "env":
                continue
            antes, cont_antes = _sello_mundo(env), _contadores(env)
            assert env._aplicar_accion(accion, env._t) == rechazo, (
                f"paso != mascara en {env.descripcion_accion(accion)}"
            )
            assert _sello_mundo(env) == antes, "el paso de una accion rechazada escribio el mundo"
            assert _contadores(env) == cont_antes, "un rechazo del env llego hasta el motor"
            mostrados += 1
            if mostrados >= 40:
                break
        assert mostrados > 0, "sin rechazos duros de env no hay nada que comparar"
    finally:
        env.cerrar()
