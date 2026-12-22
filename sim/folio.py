"""FOLIO CONTRAFÁCTICO de EL CORAZÓN: el registro auditable de cada punto de decisión (H0).

POR QUÉ EXISTE (orden del dueño 21-12 22:07: "el corazón y alma del proyecto está acá, en cómo se
decide... debe ser más que un árbol"): una decisión que no se puede explicar con evidencia no es
auditable. El folio NO decide: registra qué estado empujó, qué candidatos se jugaron, con qué
consecuencia simulada, cuál se eligió y por qué no la otra.

LA REGLA DURÁ DEL MÓDULO (pacto con Safari, blueprint §4): **un folio que no reproduce es un folio
INVÁLIDO**, no "parcialmente válido". Por eso `escribir()` RECHIZA escribir si `verificar()` no pasó, y
`verificar()` vuelve a jugar las partidas con las MISMAS semillas derivadas del `decision_id`. Esto es
posible porque el mundo gemelo es determinista con huella certificada (`sim/gate_determinismo.py`; línea
base `13fcb3420b92dbb4`) y porque las semillas del juego se derivan por hash del identificador, nunca de
un contador global (que cambiaría si otro folio se intercala).

SEMÁNTICA DEL MONTE CARLO: las `N` partidas NO son el mismo mundo jugado dos veces. Son `N` **mundos**
(distintas semillas del generador del día), cada uno replayado con la MISMA historia de decisiones hasta
`t`, y desde ahí cada candidato jugado hasta el cierre del día con la misma política de rollout. Lo que
se compara entre candidatos es la distribución de consecuencias bajo la incertidumbre del mundo, no el
ruido de un solo día.

CERO POLÍTICA AQUÍ: no hay un solo `if` sobre una magnitud de dominio que elija una acción. La única
regla de elección (`elegir`) es un argmax DECLARADO sobre el agregado del juez, con `lambda_cola`
escrito en el folio. Los límites del mundo los aplica el entorno (`TorreEnv` con sus restricciones
duras); este módulo solo reporta cuántos candidatos murieron por cada límite, para que la auditoría vea
que el espacio de acción no estaba inflado.

DESPLOPADO SIN COPLA: este módulo NO depende de la mesa de restricciones del PR #110. Lee `franja` de
forma defensiva (`franja_actual` aparece cuando #110 entre a main) y todo lo demás es API del env que
ya está en main. Así la rama del folio no cabalga un PR sin mergear.

Unidades: `t_min` y gaps en MINUTOS desde medianoche del día simulado. `en_ventana` = CONTEO de
servicios principales en ventana original, con la misma definición del evaluador (se lee del acumulador
del env, que usa `ventana_original`: la misión es cumplir lo prometido). Probabilidades en [0,1].
PII: solo seudónimos del simulador (S###/T##/L##/C##/LUG-hash). `_sin_pii()` es la última barrera.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "NO_OP",
    "CLAVE_ESQUEMA",
    "UMBRAL_GAP_MIN",
    "CAMPOS_ESTADO",
    "VOCABULARIO_TEXTO",
    "FolioInvalido",
    "decision_id",
    "semillas_juego",
    "Partida",
    "jugar_partida",
    "resumen_partidas",
    "evaluar_candidatos",
    "elegir",
    "Folio",
    "jugar_hasta",
]

#: la acción "no mover nada" del espacio del env
NO_OP = 0

#: clave del esquema: cambia si cambia la forma del folio (un folio viejo no puede fingir ser nuevo)
CLAVE_ESQUEMA = "soptraloc.folio/v0"

#: un servicio se cuenta "en riesgo" si su atraso pasa de este umbral (MIN). Se declara en el folio;
#: es una métrica reportada, NUNCA un criterio de decisión.
UMBRAL_GAP_MIN = 30.0

#: vocabulario DECLARADO de "el estado que empujó". El folio no acepta campos sueltos: si cada campo es
#: un número o un seudónimo del simulador, la guarda de PII puede ser estricta sin rechazar contenido
#: legítimo (y el mismo vocabulario es el que va a consumir la policy net como tokens).
CAMPOS_ESTADO = frozenset({
    "servicio", "camion", "camion_actual", "origen", "destino", "corredor", "franja", "reloj",
    "restante_min", "promesa_min", "ventana_min", "camiones_libres", "camiones_en_corredor",
    "servicios_pendientes", "servicios_en_riesgo", "piernas_del_camion", "re_pivotes",
    "cooldown_restante_min", "congelado_restante_min", "quietud_min", "n_rechazos_previos",
})

#: EL FOLIO NO TIENE PROSA. Los únicos strings que admite un folio son seudónimos del mundo, fechas ISO y
#: estos cuatro códigos de control declarados. El criterio va como CÓDIGO ("media-menos-lambda-cola") y no
#: como frase: así la guarda de PII es estricta sin lista de palabras, y el texto legible lo genera el
#: panel a partir de estos campos (Fase 2), no el registro.
VOCABULARIO_TEXTO = frozenset({
    "soptraloc.folio/v0",       # esquema
    "no-op",                    # política de rollout del juez
    "media-menos-lambda-cola",  # fórmula del criterio, en código
    "rejugada-muestra",         # método de verificación, en código
})


class FolioInvalido(RuntimeError):
    """Un folio sin reproducibilidad verificada no se escribe. No se advierte: se rechaza."""


# ----------------------------------------------------------------------------- identidad y semillas
def decision_id(dia: Any, t_min: float, secuencia: int) -> str:
    """Identificador determinista de un punto de decisión: `dia:ttt:sec:hash8`.

    El truncado sha256 entra para que dos decisiones del mismo tick (p. ej. re-intento) no colisionen y
    para que el id no revele la semilla del mundo. La secuencia hace que la posición en el día sea parte
    de la identidad, no un contador suelto.
    """
    crudo = f"{dia}|{float(t_min):.3f}|{int(secuencia)}"
    return (f"{dia}:t{float(t_min):.0f}:{int(secuencia)}:"
            f"{hashlib.sha256(crudo.encode('utf-8')).hexdigest()[:8]}")


def semillas_juego(id_decision: str, n: int) -> Tuple[int, ...]:
    """Las `n` semillas de las partidas, DERIVADAS del `id_decision` (estables entre procesos).

    Se derivan de un hash encadenado (`id|k`) recortado a 40 bits (sobra para el generador del mundo y
    evita desbordes). No usan `random` ni contadores globales: dos procesos que reciben el mismo id
    juegan exactamente los mismos mundos. Esa es la propiedad que hace auditable el folio, y el test de
    reproducibilidad cross-process la cobra.
    """
    if int(n) <= 0:
        raise ValueError("el numero de partidas debe ser >= 1")
    salida: List[int] = []
    for k in range(int(n)):
        h = hashlib.sha256(f"{id_decision}|{k}".encode("utf-8")).digest()
        salida.append(int.from_bytes(h[:5], "big"))  # 40 bits
    return tuple(salida)


# --------------------------------------------------------------------------------------- partidas
@dataclass(frozen=True)
class Partida:
    """Consecuencia simulada de un candidato en UN mundo (una semilla), jugada hasta el cierre del día."""

    semilla: int
    cerrado: bool               # False = se cortó por tope de pasos: la medida es parcial, se ve
    en_ventana: int
    total_main: int
    media_gap_min: Optional[float]
    peor_gap_min: Optional[float]
    riesgo_gap: float           # fraccion de servicios principales con atraso > umbral_gap_min
    umbral_gap_min: float
    pasos: int

    def a_dict(self) -> Dict[str, Any]:
        return {
            "semilla": int(self.semilla),
            "cerrado": bool(self.cerrado),
            "en_ventana": int(self.en_ventana),
            "total_main": int(self.total_main),
            "media_gap_min": None if self.media_gap_min is None else round(self.media_gap_min, 3),
            "peor_gap_min": None if self.peor_gap_min is None else round(self.peor_gap_min, 3),
            "riesgo_gap": round(float(self.riesgo_gap), 4),
            "umbral_gap_min": float(self.umbral_gap_min),
            "pasos": int(self.pasos),
        }


def _medir_cierre(env: Any, ultimo_info: Dict[str, Any], umbral_gap: float) -> Dict[str, Any]:
    """Medida del día al cerrar, con la MISMA definición de éxito que el evaluador.

    `en_ventana` se lee del info del último `step()` (el acumulador del env, que cuenta contra
    `ventana_original`, la promesa con la que se comprometió el día). El atraso se recalcula sobre los
    servicios principales porque el info no lo trae, usando exactamente la fórmula del evaluador
    (`llegada_cd - ventana_original[1]`, piso en 0).
    """
    engine = env.engine
    main = list(engine.servicios[: engine.n_main])
    llegadas = [s for s in main if s.llegada_cd is not None]
    atrasos = [max(0.0, float(s.llegada_cd) - float(s.ventana_original[1])) for s in llegadas]
    return {
        "en_ventana": int(ultimo_info.get("n_en_ventana_acumulado", 0)),
        "total_main": len(main),
        "media_gap_min": (sum(atrasos) / len(atrasos)) if atrasos else None,
        "peor_gap_min": max(atrasos) if atrasos else None,
        "riesgo_gap": (sum(1 for a in atrasos if a > umbral_gap) / len(main)) if main else 0.0,
    }


def jugar_partida(fabrica: Callable[[int], Any], historia: Sequence[int], accion: int, semilla: int, *,
                  tope_pasos: int = 5000, umbral_gap_min: float = UMBRAL_GAP_MIN,
                  politica_rollout: Callable[[Any], int] = lambda env: NO_OP) -> Partida:
    """Juega UN mundo: replay de `historia` hasta el tick actual, aplica `accion`, sigue hasta cerrar.

    `fabrica(semilla)` debe devolver un `TorreEnv` ya `reset()` con ESE semilla de mundo. La historia se
    repite tal cual para que el estado en `t` sea el que vio el despachador (salvo el azar del mundo, que
    es justo lo que se quiere muestrear). Después de `accion` el día lo cierra `politica_rollout` (por
    defecto: no mover nada más), así el candidato se juzga por sus consecuencias hasta el cierre y no por
    su efecto inmediato.
    """
    env = fabrica(int(semilla))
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
    if not cerrado:
        # el mundo no cerró: la medida es parcial y debe decirlo, no disfrazarse de día completo
        medida["en_ventana"] = int(ultimo_info.get("n_en_ventana_acumulado", 0))
    try:
        env.cerrar()
    except Exception:      # higiene de cierre; la medida ya está tomada y `cerrado` declara el estado
        pass
    return Partida(semilla=int(semilla), cerrado=cerrado, umbral_gap_min=float(umbral_gap_min),
                   pasos=pasos, **medida)


def resumen_partidas(partidas: Sequence[Partida]) -> Dict[str, Any]:
    """Agregado DEL CANDIDATO: una distribución, no un punto. `entrega_p10` es la cola que mira el juez."""
    if not partidas:
        raise ValueError("sin partidas no hay resumen que reportar")
    entregas = sorted(float(p.en_ventana) for p in partidas)
    riesgos = [float(p.riesgo_gap) for p in partidas]
    gaps = [p.media_gap_min for p in partidas if p.media_gap_min is not None]
    i10 = min(len(entregas) - 1, int(math.floor(0.10 * (len(entregas) - 1))))
    return {
        "n": len(partidas),
        "n_cerrados": sum(1 for p in partidas if p.cerrado),
        "entrega_media": round(statistics.fmean(entregas), 4),
        "entrega_p10": round(entregas[i10], 4),
        "entrega_min": round(entregas[0], 4),
        "entrega_max": round(entregas[-1], 4),
        "riesgo_gap_medio": round(statistics.fmean(riesgos), 4),
        "media_gap_min": round(statistics.fmean(gaps), 3) if gaps else None,
        "semillas": [int(p.semilla) for p in partidas],
        "pasos_medios": round(statistics.fmean([p.pasos for p in partidas]), 1),
    }


def evaluar_candidatos(fabrica: Callable[[int], Any], historia: Sequence[int], id_decision: str,
                       acciones: Iterable[int], n_partidas: int, *, tope_pasos: int = 5000,
                       umbral_gap_min: float = UMBRAL_GAP_MIN,
                       politica_rollout: Callable[[Any], int] = lambda env: NO_OP) -> Dict[int, Dict]:
    """Juega cada candidato en los MISMOS N mundos (mismas semillas) y devuelve su distribución.

    Cada entrada trae el resumen MÁS la evidencia cruda (`partidas`): el folio sin las corridas sería una
    opinión con formato. Compara contra las mismas semillas para que la diferencia entre candidatos no
    sea ruido de muestreo.
    """
    semillas = semillas_juego(id_decision, int(n_partidas))
    salida: Dict[int, Dict[str, Any]] = {}
    for accion in acciones:
        partidas = [jugar_partida(fabrica, historia, int(accion), s, tope_pasos=tope_pasos,
                                  umbral_gap_min=umbral_gap_min, politica_rollout=politica_rollout)
                    for s in semillas]
        r = resumen_partidas(partidas)
        r["partidas"] = [p.a_dict() for p in partidas]
        salida[int(accion)] = r
    return salida


def elegir(resumenes: Dict[int, Dict[str, Any]], lambda_cola: float) -> Tuple[int, Dict[int, float]]:
    """Argmax DECLARADO del juez: `entrega_media - lambda_cola * (techo - entrega_p10)`.

    `lambda_cola` es la aversión a la cola y va escrito en el folio: sin él la elección no se reproduce ni
    se discute. Con `lambda_cola = 0` manda la media. Su valor se fija con una PRE propia, no mirando el
    resultado de esta corrida. El techo es el mejor `entrega_max` observado (escala comparable entre
    candidatos); el desempate es por menor índice de acción, determinista, si no el orden de un `set`
    cambiaría la decisión.
    """
    if not resumenes:
        raise ValueError("sin candidatos no hay elección posible")
    lam = float(lambda_cola)
    if not math.isfinite(lam) or lam < 0.0:
        raise ValueError("lambda_cola debe ser un numero finito >= 0 (se declara, no se inventa)")
    techo = max(float(r["entrega_max"]) for r in resumenes.values())
    puntajes = {
        int(a): float(r["entrega_media"]) - lam * max(0.0, techo - float(r["entrega_p10"]))
        for a, r in resumenes.items()
    }
    mejor = min(puntajes, key=lambda a: (-puntajes[a], a))
    return mejor, {a: round(v, 4) for a, v in puntajes.items()}


# ------------------------------------------------------------------------------------------- folio
@dataclass
class Folio:
    """Registro de un punto de decisión. `escribir()` exige `verificar()` previo: regla dura."""

    id_decision: str
    dia: Any
    t_min: float
    franja: Optional[float]
    estado_que_empujo: Dict[str, Any]
    candidatos: Dict[int, Dict[str, Any]]
    elegida: int
    puntajes: Dict[int, float]
    lambda_cola: float
    n_partidas: int
    umbral_gap_min: float
    politica_rollout: str
    tope_pasos: int = 5000
    n_acciones: int = 0
    limites_duros: Dict[str, int] = field(default_factory=dict)
    descarte: Optional[Dict[str, Any]] = None
    verificada: bool = False
    verificacion: Optional[Dict[str, Any]] = None

    # -- construcción ---------------------------------------------------------------
    @classmethod
    def construir(cls, *, env: Any, id_decision: str, dia: Any, estado_que_empujo: Dict[str, Any],
                  resumenes: Dict[int, Dict[str, Any]], elegida: int, puntajes: Dict[int, float],
                  lambda_cola: float, n_partidas: int,
                  limites_duros: Optional[Dict[str, int]] = None, n_acciones: int = 0,
                  tope_pasos: int = 5000) -> "Folio":
        """Arma el folio desde el env en el tick actual. Sin candidatos, o con una elegida que no fue
        jugada, no hay folio: revienta aquí y no a mitad de escritura."""
        if not resumenes:
            raise FolioInvalido("un folio sin candidatos jugados no es un folio: es una excusa")
        _revisar_id(id_decision)
        if int(elegida) not in {int(a) for a in resumenes}:
            raise FolioInvalido(f"la accion elegida {int(elegida)} no esta entre los candidatos jugados")
        if int(tope_pasos) < 1:
            raise FolioInvalido("tope_pasos debe ser >= 1")
        estado = _revisar_estado(estado_que_empujo)
        franja_obtenida: Optional[float]
        lector = getattr(env, "franja_actual", None)
        if callable(lector):
            try:
                franja_obtenida = float(lector())
            except Exception:
                franja_obtenida = None
        else:
            franja_obtenida = None      # main aún no tiene franja_actual: se llena cuando entre #110
        motivos = dict(limites_duros or {})
        sucios = sorted(str(k) for k in motivos if not _PATRON_MOTIVO.match(str(k)))
        if sucios:
            raise FolioInvalido(
                f"motivo(s) de limite duro fuera del vocabulario de codigos: {sucios}. Los motivos los "
                "define el entorno (CONGELADO, COOLDOWN, ...), no se inventan aca")
        return cls(
            id_decision=id_decision, dia=dia, t_min=float(env._t), franja=franja_obtenida,
            estado_que_empujo=estado,
            candidatos={int(a): dict(r) for a, r in resumenes.items()},
            elegida=int(elegida), puntajes={int(a): float(v) for a, v in puntajes.items()},
            lambda_cola=float(lambda_cola), n_partidas=int(n_partidas),
            umbral_gap_min=float(UMBRAL_GAP_MIN), politica_rollout="no-op",
            tope_pasos=int(tope_pasos),
            n_acciones=int(n_acciones), limites_duros=motivos,
            descarte=_mejor_descarte(resumenes, int(elegida)),
        )

    # -- serialización --------------------------------------------------------------
    def a_dict(self) -> Dict[str, Any]:
        return {
            "esquema": CLAVE_ESQUEMA,
            "decision_id": self.id_decision,
            "dia": self.dia if isinstance(self.dia, (int, str)) else str(self.dia),
            "t_min": round(float(self.t_min), 3),
            "franja": None if self.franja is None else round(float(self.franja), 1),
            "estado_que_empujo": dict(self.estado_que_empujo),
            "espacio_de_accion": {"n_acciones": int(self.n_acciones),
                                  "candidatos_jugados": sorted(int(a) for a in self.candidatos)},
            "limites_duros_que_aplicaron": dict(self.limites_duros),
            "candidatos": {str(a): self.candidatos[a] for a in sorted(self.candidatos)},
            "elegida": int(self.elegida),
            "puntajes": {str(a): round(float(self.puntajes[a]), 4) for a in sorted(self.puntajes)},
            "criterio": {"formula": "media-menos-lambda-cola",
                         "lambda_cola": round(float(self.lambda_cola), 4),
                         "n_partidas": int(self.n_partidas),
                         "umbral_gap_min": float(self.umbral_gap_min),
                         "politica_rollout": self.politica_rollout,
                         "tope_pasos": int(self.tope_pasos)},
            "descartada_con_evidencia": self.descarte,
            "semillas_juego": list(semillas_juego(self.id_decision, self.n_partidas)),
            "verificacion": self.verificacion,
            "reproducible": bool(self.verificada),
        }

    def json_canonico(self) -> str:
        """JSON estable (claves ordenadas): dos folios del mismo evento son byte a byte iguales."""
        return json.dumps(self.a_dict(), sort_keys=True, ensure_ascii=False, indent=1)

    # -- verificación y escritura ---------------------------------------------------
    def verificar(self, fabrica: Callable[[int], Any], historia: Sequence[int], *,
                  muestra_candidatos: int = 1, muestra_mundos: int = 1) -> bool:
        """Vuelve a jugar una MUESTRA de partidas y exige coincidencia EXACTA de cada métrica.

        Se re-derivan las semillas del `decision_id` (NO se leen las guardadas): si la derivada se rompió,
        acá se ve. Se empieza por la acción elegida porque es la que se ejecutó en el mundo real. Con
        `muestra_candidatos = n_partidas = todos` se verifica el folio completo. Devuelve False y marca el
        folio si algo difiere; `escribir` convierte ese False en error duro.
        """
        if int(muestra_candidatos) < 1 or int(muestra_mundos) < 1:
            raise ValueError("las muestras de verificacion deben ser >= 1")
        ordenados = sorted(self.candidatos, key=lambda a: (a != self.elegida, a))
        prueba: List[Dict[str, Any]] = []
        coincide = True
        for accion in ordenados[: int(muestra_candidatos)]:
            guardadas = self.candidatos[accion].get("partidas") or []
            if not guardadas:
                raise FolioInvalido(
                    f"el candidato {accion} no trae partidas: no hay evidencia que reproducir")
            for i in range(min(int(muestra_mundos), len(guardadas))):
                vuelta = jugar_partida(fabrica, historia, int(accion), int(guardadas[i]["semilla"]),
                                       tope_pasos=self.tope_pasos, umbral_gap_min=self.umbral_gap_min)
                igual = vuelta.a_dict() == guardadas[i]
                coincide = coincide and igual
                prueba.append({"candidato": int(accion), "indice": i, "semilla": int(guardadas[i]["semilla"]),
                               "coincide": bool(igual),
                               "diferencia": None if igual else _dif(guardadas[i], vuelta.a_dict())})
        self.verificada = bool(coincide)
        self.verificacion = {
            "metodo": "rejugada-muestra",
            "n_candidatos": len(prueba),
            "coincide": bool(coincide),
            "muestra": prueba,
        }
        return self.verificada

    def escribir(self, ruta: Path) -> Path:
        """Escribe el folio. REVIENTA si no fue verificado: la regla de Safari vive acá."""
        if not self.verificada:
            raise FolioInvalido(
                f"folio {self.id_decision} sin verificar: un folio que no reproduce es un folio invalido, "
                "no un folio a medias. Llame verificar(fabrica, historia) antes de escribir."
            )
        destino = Path(ruta)
        texto = self.json_canonico()
        _sin_pii(texto)                      # última barrera antes de tocar disco
        destino.parent.mkdir(parents=True, exist_ok=True)
        destino.write_text(texto + "\n", encoding="utf-8")
        return destino


def jugar_hasta(env: Any, acciones: Sequence[int]) -> List[int]:
    """Aplica `acciones` al env y devuelve la HISTORIA efectiva (lo que hay que repetir en cada rollout)."""
    historia: List[int] = []
    for a in acciones:
        if env.done:
            break
        env.step(int(a))
        historia.append(int(a))
    return historia


# --------------------------------------------------------------------------------------- internos
def _mejor_descarte(resumenes: Dict[int, Dict[str, Any]], elegida: int) -> Optional[Dict[str, Any]]:
    """El contrafáctico dicho con NÚMEROS (no con frases): cuál quedó segundo y cuánto perdió.

    Se elige el segundo por media porque es el rival que el juez miró primero; el folio guarda las dos
    magnitudes que el criterio usa (media y cola) para que otro pueda recalcular la elección.
    """
    otros = [a for a in resumenes if int(a) != elegida]
    if not otros:
        return None
    mejor = max(otros, key=lambda a: float(resumenes[a]["entrega_media"]))
    e, d = resumenes[elegida], resumenes[mejor]
    return {
        "candidato": int(mejor),
        "entrega_media_elegida": float(e["entrega_media"]),
        "entrega_media_descartada": float(d["entrega_media"]),
        "diferencia_media": round(float(e["entrega_media"]) - float(d["entrega_media"]), 4),
        "entrega_p10_elegida": float(e["entrega_p10"]),
        "entrega_p10_descartada": float(d["entrega_p10"]),
        "riesgo_gap_elegida": float(e["riesgo_gap_medio"]),
        "riesgo_gap_descartada": float(d["riesgo_gap_medio"]),
    }


def _dif(esperado: Dict[str, Any], obtenido: Dict[str, Any]) -> Dict[str, Any]:
    """Solo los campos que difieren: para que el fallo diga qué se rompió, no 20 líneas de JSON."""
    claves = set(esperado) | set(obtenido)
    return {k: {"esperado": esperado.get(k), "obtenido": obtenido.get(k)}
            for k in sorted(claves) if esperado.get(k) != obtenido.get(k)}


def _revisar_id(id_decision: str) -> str:
    """El `decision_id` debe tener la forma declarada. Un id con forma libre es un nombre colándose."""
    if not _PATRON_ID_DECISION.match(str(id_decision)):
        raise FolioInvalido(
            f"el decision_id no tiene la forma declarada (<dia>:t<min>:<sec>:<hash8>): {id_decision}")
    return str(id_decision)


def _revisar_estado(estado: Dict[str, Any]) -> Dict[str, Any]:
    """El estado que empujó entra solo con vocabulario declarado y valores numéricos o seudónimos.

    Es la primera de dos barreras (la segunda es `_sin_pii` sobre el JSON). Un campo fuera de
    `CAMPOS_ESTADO` o un valor de texto libre revuelve acá, donde el error dice el CAMPO (nunca el valor,
    para no filtrar en el traceback lo que intentaron meter).
    """
    if not isinstance(estado, Mapping) or not estado:
        raise FolioInvalido("el estado que empujo no puede estar vacio: sin estado no hay explicacion")
    fuera = sorted(str(k) for k in estado if str(k) not in CAMPOS_ESTADO)
    if fuera:
        raise FolioInvalido(
            f"campo(s) de estado fuera del vocabulario declarado: {fuera}. Si el despachador miró otra "
            "cosa, se declara en CAMPOS_ESTADO (y se revisa), no se cuela")
    limpio: Dict[str, Any] = {}
    for k, v in estado.items():
        if isinstance(v, bool) or isinstance(v, (int, float)) or v is None:
            limpio[str(k)] = round(float(v), 3) if isinstance(v, float) else v
        elif isinstance(v, str) and _PATRON_SEUDONIMO.match(v):
            limpio[str(k)] = v
        else:
            raise FolioInvalido(
                f"el campo '{k}' del estado trae un valor que no es numero ni seudonimo: aca no entran "
                "nombres, direcciones ni patentes")
    return limpio


#: pseudónimos del simulador y hashes: nunca nombres propios. Formatos medidos en el mundo sintético y
#: en el anonimizado: servicios `S012`, camiones `T03`, nodos/CD `CD-<hash12>`/`LUG-<hash10>`.
_PATRON_SEUDONIMO = re.compile(r"^(?:[STLC]\d{1,4}|[A-Z]{1,3}-[0-9a-f]{6,}|[0-9a-f]{6,})$")

#: fechas ISO admitidas como identificador de día (un día del corpus puede venir como "2026-12-05")
_PATRON_FECHA = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: los motivos de los límites duros son CÓDIGOS en mayúsculas (los del entorno), no texto
_PATRON_MOTIVO = re.compile(r"^[A-Z][A-Z0-9_]{2,29}$")

#: forma de `decision_id`: el prefijo (el día) solo admite índice, fecha ISO o seudónimo — así nadie puede
#: colar un nombre propio DENTRO del identificador.
_PATRON_ID_DECISION = re.compile(
    r"^(?:\d+|\d{4}-\d{2}-\d{2}|[STLC]\d{1,4}|[0-9a-f]{6,}):t\d{1,5}:\d{1,6}:[0-9a-f]{8}$")


def _sin_pii(texto: str) -> None:
    """Guarda fail-closed sobre los VALORES del folio: ningún string que no sea seudónimo, fecha ISO o
    código del vocabulario llega a disco.

    Escanea valores, no claves: las claves ya están fijadas por el esquema (`a_dict`) y por
    `CAMPOS_ESTADO`, y el riesgo real vive en los valores. Como el folio no tiene prosa, la regla es
    simple y no necesita lista de palabras: string que no es seudónimo/fecha/código -> no se escribe. El
    mensaje reporta la RUTA JSON del valor rechazado, nunca el valor (para no filtrar la PII en el log).
    """
    try:
        estructura = json.loads(texto)
    except json.JSONDecodeError as exc:
        raise FolioInvalido(f"el folio no es JSON valido: {exc}") from exc
    rutas: List[str] = []

    def caminar(x: Any, ruta: str) -> None:
        if isinstance(x, Mapping):
            for k, v in x.items():
                caminar(v, f"{ruta}.{k}")
        elif isinstance(x, (list, tuple)):
            for v in x:
                caminar(v, ruta)
        elif isinstance(x, str):
            if not (_PATRON_SEUDONIMO.match(x) or _PATRON_FECHA.match(x)
                    or _PATRON_ID_DECISION.match(x) or x in VOCABULARIO_TEXTO):
                rutas.append(ruta)

    caminar(estructura, "folio")
    if rutas:
        raise FolioInvalido(
            f"{len(rutas)} valor(es) de texto en el folio no son seudonimo, fecha ISO ni codigo declarado "
            f"(rutas: {rutas[:4]}). Nombres, direcciones y patentes no se escriben")
