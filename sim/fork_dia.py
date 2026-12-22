"""FORK VERIFICADO del despachador (dictamen 53-55): clon por memoria compartida OS (COW).

POR QUÉ: `deepcopy(env)` devolvía una copia estructuralmente fiel que terminaba el día en los
mismos 306 ticks sin acreditar NI UN desenlace (= 'corre el reloj, no la física', fábula del
artefacto `55_repro_deepcopy_fantasma.py`, 22-dic). El fantasma del deepcopy no se caza: **se
renderiza borrado**. `os.fork()` NO copia el grafo: hereda la memoria completa y el hijo muta su
propia copia escrita (copy-on-write). Cachés y estado = idénticos en el instante de bifurcar,
todo por igual — esto elimina TODOS los fantasmas de estado-fuera-del-grafo (incluyendo los
`lru_cache` colgados de métodos que ya se confirman como no-causa del 0/31).

CONTRATO DE ACEPTACIÓN (mismo que el TESTIGO de Flaco): `partida_en_fork` y
`partida_desde_env_vivo` reproducen el desenlace del día vivo exacto = mismos `en_ventana` /
`media_gap_min` / `peor_gap_min` / `riesgo_gap` / `pasos` / `cerrado` que la misma partida corrida
en el proceso padre. Si diverge, el día ABORTA (status != 0 del hijo ≙ excepción en el padre).

PARALELISMO (Flaco, dictamen 55-versión): el `env` se fabrica DENTRO del hijo ⇒ el trabajo de
fabricación va en PARALELO entre pool de forks (`os.fork` compartido bajo COW) = la misma ecuación
con ~4,8 min/decisión con 8 hijos, contra los ~35 min SERIALES si el padre fabricase cada env.
"""
from __future__ import annotations

import json
import os
from typing import Any, Callable, Dict, Sequence

from .folio import NO_OP, UMBRAL_GAP_MIN, Partida, _medir_cierre

__all__ = ["partida_en_fork", "partida_desde_env_vivo"]


def _jugar_y_medir(env: Any, historia: Sequence[int], accion: int, semilla: int, *, tope_pasos: int,
                   umbral_gap_min: float,
                   politica_rollout: Callable[[Any], int]) -> Dict[str, Any]:
    pasos = 0
    ultimo_info: Dict[str, Any] = {}
    for accion_pasada in historia:
        if env.done:
            break
        _obs, _r, _d, ultimo_info = env.step(int(accion_pasada))
        pasos += 1
    if not env.done:
        _obs, _r, _d, ultimo_info = env.step(int(accion))
        pasos += 1
    while not env.done and pasos < int(tope_pasos):
        _obs, _r, _d, ultimo_info = env.step(int(politica_rollout(env)))
        pasos += 1
    cerrado = bool(env.done)
    medida = _medir_cierre(env, ultimo_info, float(umbral_gap_min))
    return {
        "semilla": int(semilla),
        "cerrado": cerrado,
        "en_ventana": int(medida["en_ventana"]),
        "total_main": int(medida["total_main"]),
        "media_gap_min": (None if medida["media_gap_min"] is None
                          else float(medida["media_gap_min"])),
        "peor_gap_min": (None if medida["peor_gap_min"] is None
                         else float(medida["peor_gap_min"])),
        "riesgo_gap": float(medida["riesgo_gap"]),
        "umbral_gap_min": float(umbral_gap_min),
        "pasos": int(pasos),
    }


def _correr_en_hijo(dar_env: Callable[[], Any], historia: Sequence[int], accion: int, semilla: int,
                    tope_pasos: int, umbral_gap_min: float,
                    politica_rollout: Callable[[Any], int]) -> Partida:
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:                                   # HIJO: fabrica-SI-NECESITA (env ya heredado si existe) y juega
        os.close(r)
        codigo_salida = 1
        env: Any = None
        try:
            env = dar_env()                        # la fabricación va DENTRO del hijo = paralelizable en pool
            payload = _jugar_y_medir(env, historia, accion, semilla, tope_pasos=tope_pasos,
                                     umbral_gap_min=umbral_gap_min,
                                     politica_rollout=politica_rollout)
            os.write(w, json.dumps(payload).encode("utf-8"))
            codigo_salida = 0
        finally:
            try:
                if env is not None:
                    env.cerrar()
            except Exception:                      # higiene post-medida: la medida ya está lista
                pass
            os.close(w)
            os._exit(codigo_salida)                # nada de atexit/destructores del padre
    # PADRE: recolecta la medida del hijo
    os.close(w)
    datos = b""
    while True:
        blob = os.read(r, 65536)
        if not blob:
            break
        datos += blob
    os.close(r)
    _pid, status = os.waitpid(pid, 0)
    if status != 0 or not datos:
        raise RuntimeError(f"el hijo de fork terminó mal (status={status}): el día aborta")
    payload = json.loads(datos.decode("utf-8"))
    return Partida(**payload)


def partida_en_fork(
    fabrica: Callable[[int], Any],
    historia: Sequence[int],
    accion: int,
    semilla: int,
    *,
    tope_pasos: int = 5000,
    umbral_gap_min: float = UMBRAL_GAP_MIN,
    politica_rollout: Callable[[Any], int] = lambda env: NO_OP,
) -> Partida:
    """Mismo contrato de `folio.jugar_partida`, con todo (fabricación + día) jugado en un hijo."""
    return _correr_en_hijo(lambda: fabrica(int(semilla)), historia, accion, int(semilla),
                           tope_pasos, umbral_gap_min, politica_rollout)


def partida_desde_env_vivo(
    env_vivo: Any,
    accion: int,
    semilla: int,
    *,
    tope_pasos: int = 5000,
    umbral_gap_min: float = UMBRAL_GAP_MIN,
    politica_rollout: Callable[[Any], int] = lambda env: NO_OP,
) -> Partida:
    """Fork del día VIVO a mitad de jornada: la pieza que faltaba para juzgar x26.

    Clona (COW) el `env` Vivo y juega el RESTO del día (`accion` + rollout) en el hijo. El padre
    sigue su día como si nada (el hijo muta SU copia): la promesa 'el padre queda intacto y es
    reentrante' se ejerce ACÁ, en `partida_desde_env_vivo`. `historia` queda vacía porque el
    `env_vivo` la YA avanzado = es el estado a mitad de jornada la base del fork.
    """
    assert not getattr(env_vivo, "done", False), "no se puede bifurcar un día ya cerrado"
    return _correr_en_hijo(lambda: env_vivo, [], accion, int(semilla), tope_pasos,
                           umbral_gap_min, politica_rollout)
