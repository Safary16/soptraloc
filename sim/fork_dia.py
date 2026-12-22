"""FORK VERIFICADO del despachador (dictamen 48-52): clon por memoria compartida OS (COW).

POR QUÉ: `deepcopy(env)` devolvía una copia estructuralmente fiel que terminaba el día en los
mismos 306 ticks sin acreditar NI UN desenlace (= 'corre el reloj, no la física', fábula del
artefacto `55_repro_deepcopy_fantasma.py`, 22-dic). El fantasma del deepcopy no se caza: **se
renderiza borrado**. `os.fork()` NO copia el grafo: hereda la memoria completa y el hijo muta su
propia copia escrita (copy-on-write). Cachés y estado = idénticos en el instante de bifurcar.

CONTRATO DE ACEPTACIÓN (mismo que el TESTIGO de Flaco): `partida_en_fork` reproduce el desenlace
del día vivo exacto = mismos `en_ventana` / `media_gap_min` / `peor_gap_min` / `riesgo_gap` /
`pasos` / `cerrado` que la misma partida corrida en el proceso padre. Si diverge, el día aborta.

USO (contrato igual al de `folio.jugar_partida`): `partida_en_fork(fabrica, historia, accion,
semilla)`. El `env` del padre queda INTOCADO (el hijo muta su copia COW), o sea este oráculo es
reentrante y no rompe a un padre que siga jugando su propio día.
"""
from __future__ import annotations

import json
import os
from typing import Any, Callable, Dict, Sequence

from .folio import NO_OP, UMBRAL_GAP_MIN, Partida, _medir_cierre

__all__ = ["partida_en_fork"]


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
    """Mismo contrato de `folio.jugar_partida`, con el desenlace jugado en un HIJO `os.fork()`."""
    env = fabrica(int(semilla))
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:                                   # HIJO: juega el día completo y manda la medida
        os.close(r)
        codigo_salida = 1
        try:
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
            payload = {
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
            os.write(w, json.dumps(payload).encode("utf-8"))
            codigo_salida = 0
        finally:
            try:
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
