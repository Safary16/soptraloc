"""Entorno de APRENDIZAJE POR REFUERZO (Fase 1) sobre el motor de un dia de SOPTRALOC.

QUE ES: un envoltorio gym-like del motor existente (`sim.engine.Engine`) y del observador
(`sim.radar.RadarDelDia`). NO reimplementa el mundo, NO decide y NO puntua con criterios
propios: el mundo lo pone el motor (verdad, eventos, guardrails) y la observacion la pone el
radar. Lo unico que agrega este modulo es el RELOJ de decision (tick de cadencia explicita),
el espacio de accion y la traduccion accion -> mensaje del protocolo `Policy`.

ALCANCE FASE 1 (mision unica): LLEGAR AL CD DENTRO DE LA VENTANA.
* Un conductor, un servicio. Nada de combinacion de viajes (vacio/expo/full): eso es Fase 2.
* `reward`: +1 por cada servicio principal que llega al CD dentro de `ventana_original` y 0
  por cada uno que llega tarde; 0 en cualquier otro instante. Es la MISMA definicion de exito
  que usa el evaluador (`Engine._resultado` -> `n_en_ventana`): el env no tiene un criterio
  propio. La recompensa es NO-CERO solo en la llegada al CD.
* Episodio = DIA COMPLETO: `done=True` recien cuando el reloj llega a `cfg.t_max`.

LIMITES DEL MUNDO (constraints, NUNCA terminos de recompensa):
* EXPO inmutable, congelado 45 min antes de la salida (`ready_t`) y cooldown entre pivotes
  los aplica ESTE ENV: la accion se rechaza/invalida y se reporta en `info["rechazo"]`.
* El resto de los limites del mundo (estado, tope de re-pivotes, anti A->B->A, roster,
  camion ausente) los aplica el motor via `sim.detector.GuardRails`; el env solo reporta el
  bloqueo. La recompensa no se entera de ninguno de estos rechazos.

ESPACIO DE ACCION (discreto, pequeno y fijo por dia):
    0                         -> no hacer nada
    1 + i * n_camiones + j    -> proponer mover el servicio `servicios[i]` al camion
                                 `camiones[j]` (re-pivote de asignacion)
`i`/`j` indexan ids ORDENADOS, asi que el mismo indice significa lo mismo durante todo el dia.
Las acciones que el mundo no permite NO se podan del espacio: se intentan y se rechazan (asi
el agente aprende los limites sin que el env decida por el). `n_acciones = 1 + S*C` (en un dia
sintetico tipico, unos pocos cientos).

OBSERVACION: `sim.radar.Observacion` (t, puntos de TODA la flota, promesas con time-to-promise
`ventana[0] - t`). El radar se consulta EN VIVO: `_RadarVivo` reusa la geometria y el muestreo
de `radar.py` sin modificarlo, completando las fases en curso con el fin ya comprometido por el
motor (evento E_FIN del heap). El RNG es por claves, asi que observar no altera el mundo.

SHAPING (opcional y APAGADO por defecto): `shaping=True` agrega
    F = gamma * Phi(s') - Phi(s),   Phi(s) = -(# promesas activas con ventana ya vencida)
Potential-based estricto (Phi es funcion del estado, no de la accion): Ng, Harada & Sutton
(1999), "Policy Invariance Under Reward Transformations: Theory and Application to
Reward Shaping", ICML. No cambia la politica optima. El VEREDICTO de una politica se toma
SIEMPRE con `shaping=False` (ventana cruda), como esta pactado.

COMO SE ENCHUFA A eval_runner.py: el env usa un `Policy` base solo para `assign` (por defecto
`GreedyBaselinePolicy`) y la accion del agente reemplaza a `repivot`. Una politica aprendida se
evalua en el runner implementando `sim.interfaces.Policy`: `assign` delega en la MISMA base y
`repivot(estado, alertas)` traduce el indice que eligio la red a `Cambio(servicio, "reasignar",
confianza, camion_id=...)`. Asi compite por el mismo enchufe que `greedy` y `plan_nominal`.
"""

from __future__ import annotations

import bisect
import heapq
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from .config import SimConfig
from .engine import (
    E_ASIGNAR,
    E_FIN,
    E_FALLA,
    E_KICK,
    E_LLEGADA,
    E_NOSHOW,
    E_SHOCK,
    E_TICK,
    Engine,
    _EPS,
)
from .interfaces import Asignacion, Cambio
from .policies import GreedyBaselinePolicy
from .predictors import TablaMedianasPredictor
from .radar import FASES_MOVIMIENTO, Observacion, RadarDelDia, _Intervalo
from .scenarios import generar_mundo
from .world import Mundo

__all__ = ["TorreEnv", "RESTRICCIONES_P4", "K_SATURACION_MEDIDO", "FRANJA_SATURACION_MIN",
           "MOTIVOS_INFORMATIVOS"]

NO_OP = 0

# --------------------------------------------------------------------------- tabla de restricciones (P4/D2 §3)
# Una fila = un NOMBRE de la mesa declarada en `reportes/p4_d2_diseno_v0_20261221.md` §3 y = un TEST
# en `sim/tests/test_restricciones_p4.py`. `codigo` es lo que devuelve el mundo (env o motor);
# `aplica` dice QUIEN la aplica (el env, el motor `GuardRails`, o el cargador del mundo GPS).
# Son LIMITES DEL MUNDO: nunca entran a la recompensa (dictamen de encuadre).
RESTRICCIONES_P4: Tuple[Tuple[str, str, str, str], ...] = (
    ("una_OS_activa", "UNA_OS_ACTIVA", "motor",
     "un camion no tiene dos tramos VIVOS a la vez: el motor SERIALIZA las piernas. La mascara lo "
     "avisa (informativo, ver MOTIVOS_INFORMATIVOS) pero nunca bloquea: prohibirlo borrar los dias "
     "de varias piernas por camion, que son la norma medida (~6 piernas/camion)"),
    ("no_doble_viaje", "CAMION_NO_DISPONIBLE", "motor",
     "un servicio no se asigna a dos camiones a la vez: `s.camion` es un slot unico y proponer "
     "el mismo camion devuelve CAMION_NO_DISPONIBLE"),
    ("no_retroceso", "MAX_RE_PIVOTES", "motor",
     "tope de re-pivotes por servicio (`max_re_pivotes=2`) + anti A->B->A (`ANTI_LOOP_ABA`)"),
    ("congelado_45min", "CONGELADO", "env",
     "dentro de los 45 min previos a `ready_t` no se mueve nada"),
    ("expo_intocable", "EXPO_INMUTABLE", "env",
     "los servicios EXPO jamas se mueven"),
    ("cooldown_15min", "COOLDOWN", "env",
     "minimo `cooldown_min` (15) entre cambios del mismo servicio"),
    ("costo_cambio_20min", "HUECO_DECLARADO", "motor",
     "NO IMPLEMENTADA: el costo de 20 min por re-asignacion no esta en el motor. Encenderlo es "
     "decision con re-baseline (cambia el mundo). El test fija el comportamiento de hoy para que "
     "nadie lo declare aplicado en silencio."),
    ("solo_programados_asignados", "NO_PIVOTABLE_ESTADO", "motor",
     "solo se pivotea lo que esta en `asignado` (y tipo `imp`: `NO_PIVOTABLE_TIPO`)"),
    ("cero_geometria_relleno", "ValueError", "mundo_gps",
     "mover exige tramo con geometria medida: `MundoGPS.geometria()` revienta si no hay traza "
     "(ley del dictamen 12); jamas se rellena con recta"),
    ("no_saturar_par_franja", "SATURACION_PAR_FRANJA", "env",
     "unidad no entra en (corredor sin direccion, franja de 30 min) si ya hay K unidades en "
     "trnsito. K medido en el corpus de desarrollo = 2 (p99 = max de 1.679 slots). Apagada por "
     "defecto: encenderla cambia el mundo y pide re-baseline."),
)

#: Motivos que la mascara devuelve PARA INFORMAR pero que `step` NO bloquea. Duro = el mundo no lo
#: deja pasar; informativo = el mundo lo hace igual (el motor serializa) y conviene que el agente lo
#: vea con sus consecuencias. Sin esta distincion la mascara seria un arbol si-entonces disfrazado.
MOTIVOS_INFORMATIVOS: frozenset = frozenset({"UNA_OS_ACTIVA"})

#: Tope medido de `no_saturar_par_franja`. Fuente: reportes/pre_poder_concurrencia_20261221.md
#: (instrumento campo_v1_work/43_): 730 travesias, 334 corredores, 1.679 slots, media 1,014,
#: p50/p90/p95 = 1, p99 = maximo = 2, solo 1,43 % de slots con >= 2 camiones.
K_SATURACION_MEDIDO = 2
FRANJA_SATURACION_MIN = 30.0


# ---------------------------------------------------------------------------------------
# Motor con reloj controlable (mismos handlers y heap que Engine.run; no se toca el motor)
# ---------------------------------------------------------------------------------------
class _MotorPaso(Engine):
    """`Engine` que avanza hasta un instante. La logica de eventos es la del motor."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._arrancado = False

    def _arrancar(self) -> None:
        """Misma inicializacion que `Engine.run` (sin ejecutar el lazo)."""
        if self._arrancado:
            return
        self._arrancado = True
        self._corrido = True  # bloquea Engine.run: este motor se maneja con avanzar_hasta
        cfg = self.cfg
        for s in self.servicios:
            if s.creado_t <= cfg.t_plan + _EPS:
                s.conocido = True
                s.estado = "pendiente"
                s.pendiente_desde = cfg.t_plan
            else:
                self._push(s.creado_t, E_LLEGADA, s.idx)
        self._pedir_asignar(cfg.t_plan)
        for k, sh in enumerate(self.m.shocks):
            if sh.tipo == "huelga":
                self._push(sh.t_ini, E_SHOCK, k)
        self._push(cfg.t_inicio, E_TICK)

    def avanzar_hasta(self, t_obj: float) -> None:
        """Procesa todos los eventos con t <= t_obj (tope `cfg.t_max`) y deja el reloj ahi."""
        self._arrancar()
        t_obj = min(float(t_obj), float(self.cfg.t_max))
        heap = self._heap
        while heap and heap[0][0] <= t_obj + _EPS:
            t, kind, _seq, a, b = heapq.heappop(heap)
            if t > self.cfg.t_max:
                break
            self.t = t
            self._despachar(kind, a, b)
        if t_obj > self.t:
            self.t = t_obj

    def _despachar(self, kind: int, a: int, b: int) -> None:
        if kind == E_FIN:
            self._h_fin(a, b)
        elif kind == E_FALLA:
            self._h_falla(a, b)
        elif kind == E_SHOCK:
            self._h_huelga(a)
        elif kind == E_NOSHOW:
            self._h_noshow(a, b)
        elif kind == E_LLEGADA:
            self._h_llegada(a)
        elif kind == E_KICK:
            self._kick(self.camiones[a])
        elif kind == E_ASIGNAR:
            self._asig_pedidos.discard(self.t)
            self._h_asignar()
        elif kind == E_TICK:
            self._h_tick()
        else:  # pragma: no cover - el motor no emite otros tipos
            raise ValueError(f"tipo de evento desconocido: {kind}")


class _SoloAsignacion:
    """Adaptador: el `assign` lo pone la politica base; el `repivot` lo pone el agente."""

    def __init__(self, base: Any) -> None:
        self.base = base

    def assign(self, estado: Any) -> Sequence[Asignacion]:
        return self.base.assign(estado)

    def repivot(self, estado: Any, alertas: Sequence[Any]) -> Sequence[Cambio]:
        return ()


# ---------------------------------------------------------------------------------------
# Radar EN VIVO (subclase: no modifica sim/radar.py)
# ---------------------------------------------------------------------------------------
class _RadarVivo(RadarDelDia):
    """`RadarDelDia` consultable a mitad de corrida.

    `RadarDelDia.en()` cierra el dia (`_finalizar`) para reconstruir las fases ya terminadas.
    Aca se reconstruyen los intervalos en cada consulta y la fase EN CURSO se cierra con el
    E_FIN que el motor ya comprometio en el heap (misma duracion que vera el motor). Asi la
    posicion de un camion en movimiento es la que corresponde al instante observado, no una
    interpolacion truncada. No se escribe ningun archivo del radar: solo se reusan sus piezas.
    """

    def _fin_programado(self, camion_idx: int) -> Optional[float]:
        token = self._engine.camiones[camion_idx].token
        fin: Optional[float] = None
        for t, kind, _seq, a, b in self._engine._heap:
            if kind == E_FIN and a == camion_idx and b == token:
                if fin is None or t < fin:
                    fin = t
        return fin

    def _intervalos_en_vivo(self) -> list:
        intervalos: list = []
        previo: Dict[int, tuple] = {}
        for t, cams, _servs in self._historia:
            for i, cam in enumerate(cams):
                key = cam[:4]  # (fase, fase_inicio, fase_origen, fase_destino)
                if previo.get(i) == key:
                    continue
                prev = previo.get(i)
                if prev is not None and prev[0] in FASES_MOVIMIENTO and (i, prev[1]) not in self._fantasmas:
                    intervalos.append(
                        _Intervalo(i, self._ids[i], prev[0], prev[2], prev[3], prev[1], t)
                    )
                previo[i] = key
        for i, prev in previo.items():
            if prev[0] in FASES_MOVIMIENTO and (i, prev[1]) not in self._fantasmas:
                fin = self._fin_programado(i)
                if fin is None:
                    fin = self._historia[-1][0] if self._historia else 0.0
                intervalos.append(
                    _Intervalo(i, self._ids[i], prev[0], prev[2], prev[3], prev[1], fin)
                )
        return intervalos

    def instantaneo(self, t_min: float) -> Observacion:
        """Foto de TODA la flota en `t_min` con el motor todavia corriendo."""
        self._grabar()  # idempotente (deduplica): cubre el caso de llamarse dentro de un handler
        self._t_historia = [e[0] for e in self._historia]
        self._intervalos = self._intervalos_en_vivo()
        t = float(t_min)
        puntos = []
        for i, cid in enumerate(self._ids):
            grilla = getattr(self, "_grilla", None)
            fijos = grilla.get(cid) if grilla else None
            if fijos:
                j = bisect.bisect_right(fijos, t + _EPS) - 1
                t_fijo = fijos[j] if j >= 0 else 0.0
            else:
                cad = self._cadencia[cid]
                n_fijo = int(t / cad + _EPS)
                t_fijo = min(max(n_fijo * cad, 0.0), max(t, 0.0))
            puntos.append(self._punto(i, t_fijo))
        return Observacion(t=t, puntos=tuple(puntos), promesas=self._promesas(t))


# ---------------------------------------------------------------------------------------
# Entorno
# ---------------------------------------------------------------------------------------
class TorreEnv:
    """Un dia de SOPTRALOC como MDP de mision unica (llegar al CD en ventana).

    Parametros:
        datos: `sim.data.Datos` (sinteticos o reales ya anonimizados).
        cfg: `SimConfig`; el env fuerza `modo_pivote="active"` en el motor porque la accion
             del agente ES el pivote.
        seed / estrato: definen el dia; `reset(dia)` usa `seed + dia` como semilla.
        paso_min: cadencia del tick de decision (minutos). NO es el tick de eventos del motor.
        cadencia_s: cadencia de los fijos de radar por camion (segundos).
        congelado_min: limite del mundo "no se mueve dentro de los N min previos a la salida".
        shaping / gamma: muleta potential-based OPCIONAL (apagada por defecto).
        saturacion_par_franja: aplica `no_saturar_par_franja` (K medido = 2) como limite duro del
             env. **Apagada por defecto**: encenderla cambia el mundo y exige re-baseline de las
             huellas. `franja` = bloque de 30 min del reloj del dia (minutos desde medianoche).
        k_saturacion: tope K (default `K_SATURACION_MEDIDO`).
        predictor: `TimePredictor` para el motor (default `TablaMedianasPredictor`).
        coords: pseudo -> (lat, lng) para el radar cuando no hay anclas de campo.
        politica_base: `Policy` (o fabrica `mundo -> Policy`) que pone el `assign`.
                       Default `GreedyBaselinePolicy`; su `repivot` NO se usa (lo pone el agente).
    """

    def __init__(self, *, datos: Any, cfg: Optional[SimConfig] = None, seed: int = 20261220,
                 estrato: str = "normal", paso_min: float = 5.0, cadencia_s: int = 60,
                 congelado_min: float = 45.0, shaping: bool = False, gamma: float = 0.99,
                 predictor: Any = None, coords: Optional[Dict[str, Tuple[float, float]]] = None,
                 politica_base: Any = None, saturacion_par_franja: bool = False,
                 k_saturacion: int = K_SATURACION_MEDIDO) -> None:
        if float(paso_min) <= 0.0:
            raise ValueError("paso_min debe ser positivo")
        if int(cadencia_s) <= 0:
            raise ValueError("cadencia_s debe ser positivo")
        self.datos = datos
        self.cfg = cfg or SimConfig()
        self.seed = int(seed)
        self.estrato = str(estrato)
        self.paso_min = float(paso_min)
        self.cadencia_s = int(cadencia_s)
        self.congelado_min = float(congelado_min)
        self.shaping = bool(shaping)
        self.gamma = float(gamma)
        self.coords = coords
        # Limite del mundo medido (dictamen 40): se aplica SOLO si se enciende explicitamente.
        # Apagada por defecto = el mundo de las huellas certificadas no cambia un segundo.
        self.saturacion_par_franja = bool(saturacion_par_franja)
        self.k_saturacion = int(k_saturacion)
        if self.k_saturacion < 1:
            raise ValueError("k_saturacion debe ser >= 1")
        self._predictor = predictor
        self._politica_base = politica_base

        self.engine: Optional[_MotorPaso] = None
        self.radar: Optional[_RadarVivo] = None
        self.servicio_ids: Tuple[str, ...] = ()
        self.camion_ids: Tuple[str, ...] = ()
        self.n_acciones: int = 1
        self._t = 0.0
        self._obs: Optional[Observacion] = None
        self._contados: set = set()
        self._n_ok_acum = 0
        self._phi_prev = 0.0
        self._done = False
        self._resultado: Optional[Dict[str, Any]] = None

    # ------------------------------------------------------------------ espacio de accion
    @property
    def n_servicios(self) -> int:
        return len(self.servicio_ids)

    @property
    def n_camiones(self) -> int:
        return len(self.camion_ids)

    def indice_accion(self, servicio_id: str, camion_id: str) -> Optional[int]:
        """Indice de `reasignar(servicio, camion)`; None si el id no existe en este dia."""
        try:
            i = self.servicio_ids.index(servicio_id)
            j = self.camion_ids.index(camion_id)
        except ValueError:
            return None
        return 1 + i * self.n_camiones + j

    def descripcion_accion(self, accion: int) -> Optional[str]:
        a = int(accion)
        if a == NO_OP:
            return "no-op"
        if a < 0 or a >= self.n_acciones:
            return None
        i, j = divmod(a - 1, self.n_camiones)
        return f"{self.servicio_ids[i]}->{self.camion_ids[j]}"

    # ------------------------------------------------------------------ ciclo de vida
    def reset(self, dia: Any = 0) -> Observacion:
        """Prepara el dia y devuelve `obs_0` (radar de toda la flota + promesas).

        `dia` puede ser un indice (semilla efectiva = `seed + dia`), una `Mundo` ya generada,
        o un mapping con `seed` / `estrato` / `cfg` / `determinista`.
        """
        self.cerrar()
        cfg = self.cfg
        if isinstance(dia, Mundo):
            mundo = dia
        elif isinstance(dia, Mapping):
            mundo = generar_mundo(
                self.datos,
                int(dia.get("seed", self.seed)),
                str(dia.get("estrato", self.estrato)),
                dia.get("cfg", cfg),
                determinista=bool(dia.get("determinista", False)),
            )
        else:
            mundo = generar_mundo(self.datos, self.seed + int(dia), self.estrato, cfg)

        predictor = self._predictor if self._predictor is not None else TablaMedianasPredictor(self.datos)
        base = self._politica_base
        if base is None:
            base = GreedyBaselinePolicy()
        elif callable(base) and not (hasattr(base, "assign") and hasattr(base, "repivot")):
            base = base(mundo)
        if not (hasattr(base, "assign") and hasattr(base, "repivot")):
            raise TypeError("politica_base debe implementar assign y repivot (o ser una fabrica)")

        cfg_motor = cfg.con(modo_pivote="active")
        self.engine = _MotorPaso(mundo, _SoloAsignacion(base), predictor, cfg=cfg_motor)
        self.radar = _RadarVivo(
            self.engine, cadencia_por_camion=None, paso_s=self.cadencia_s, coords=self.coords
        )
        self.servicio_ids = tuple(sorted(s.id for s in mundo.servicios))
        self.camion_ids = tuple(sorted(c.id for c in mundo.camiones))
        self.n_acciones = 1 + self.n_servicios * self.n_camiones

        self._contados = set()
        self._n_ok_acum = 0
        self._done = False
        self._resultado = None
        self._t = float(cfg.t_plan)
        self.engine._arrancar()
        self.engine.avanzar_hasta(self._t)
        self._obs = self.radar.instantaneo(self._t)
        self._phi_prev = self._phi(self._obs)
        return self._obs

    def cerrar(self) -> None:
        """Restituye los metodos que el radar envolvio en el motor (higiene)."""
        if self.radar is not None:
            try:
                self.radar.desmontar()
            except Exception:
                pass
        self.radar = None
        self.engine = None
        self._obs = None

    @property
    def resultado(self) -> Optional[Dict[str, Any]]:
        """Resultado de `Engine._resultado()` cuando el dia cerro (misma verdad del evaluador)."""
        return self._resultado

    @property
    def done(self) -> bool:
        return self._done

    # ------------------------------------------------------------------ mundo -> constraints
    def _rechazo_env(self, servicio: Any, ahora: float) -> Optional[str]:
        """Limites del mundo que aplica el ENV. None = la accion puede pasar al motor."""
        if servicio.tipo_mov == "expo":
            return "EXPO_INMUTABLE"
        if servicio.estado == "en_curso":
            return "CONGELADO"
        if servicio.estado == "asignado" and ahora >= servicio.ready_t - self.congelado_min - _EPS:
            return "CONGELADO"
        if servicio.ultimo_pivote_t is not None and (
            ahora - servicio.ultimo_pivote_t
        ) < self.cfg.cooldown_min - _EPS:
            return "COOLDOWN"
        return None

    # --------------------------------------------------- corredor/franja (limite medido, K=2)
    @staticmethod
    def _corredor(origen: Optional[str], destino: Optional[str]) -> Optional[Tuple[str, str]]:
        """Corredor SIN direccion: los dos sentidos comparten la calzada (la congestion es fisica)."""
        if not origen or not destino or origen == destino:
            return None
        return (origen, destino) if origen <= destino else (destino, origen)

    def franja_actual(self) -> float:
        """Inicio de la franja de 30 min del reloj del dia (minutos desde medianoche)."""
        return float(int(self._t // FRANJA_SATURACION_MIN) * int(FRANJA_SATURACION_MIN))

    def unidades_en_corredor(self, corredor: Tuple[str, str], *, excepto: Optional[str] = None) -> int:
        """Camiones EN TRANSITO por ese corredor en el instante observado (verdad del motor)."""
        eng = self.engine
        assert eng is not None
        n = 0
        for cam in eng.camiones:
            if excepto is not None and cam.id == excepto:
                continue
            if cam.fase not in FASES_MOVIMIENTO:
                continue
            if self._corredor(cam.fase_origen, cam.fase_destino) == corredor:
                n += 1
        return n

    def _motivo_saturacion(self, servicio: Any, camion: Any) -> Optional[str]:
        corredor = self._corredor(servicio.origen, servicio.destino)
        if corredor is None:                     # tramo sobre si mismo: no hay corredor que saturar
            return None
        if self.unidades_en_corredor(corredor, excepto=getattr(camion, "id", None)) >= self.k_saturacion:
            return "SATURACION_PAR_FRANJA"
        return None

    def _motivo_limite(self, servicio: Any, camion: Any, ahora: float) -> Optional[str]:
        """Limites duros del env sobre (servicio, camion, ahora). Camino UNICO para step y mascara."""
        motivo = self._rechazo_env(servicio, ahora)
        if motivo is not None:
            return motivo
        if self.saturacion_par_franja:
            return self._motivo_saturacion(servicio, camion)
        return None

    # --------------------------------------------------------------- mascara (consulta sin mutar)
    def motivo_rechazo_accion(self, accion: int) -> Optional[Dict[str, str]]:
        """Por que el mundo rechazaria `accion` en el instante actual. None = pasaria.

        ES UNA CONSULTA: no escribe el mundo, no avanza el reloj y no cuenta re-pivotes. Reusa los
        MISMOS instrumentos que `step` (`_motivo_limite` y `GuardRails.validar_cambio`; cero
        re-implementacion). La mascara es INFORMATIVA: el espacio de accion NO se poda, para que el
        agente aprenda los limites intentandolos (nota de diseno del modulo).
        """
        if self.engine is None or self._obs is None:
            raise RuntimeError("motivo_rechazo_accion sin reset()")
        a = int(accion)
        if a == NO_OP:
            return None
        if a < 0 or a >= self.n_acciones:
            return {"origen": "env", "motivo": "ACCION_INVALIDA"}
        i, j = divmod(a - 1, self.n_camiones)
        sid, cid = self.servicio_ids[i], self.camion_ids[j]
        eng = self.engine
        servicio, camion = eng.svc_by_id.get(sid), eng.cam_by_id.get(cid)
        if servicio is None or camion is None:
            return {"origen": "env", "motivo": "ACCION_INVALIDA"}
        motivo = self._motivo_limite(servicio, camion, self._t)
        if motivo is not None:
            return {"origen": "env", "motivo": motivo}
        ch = Cambio(sid, "reasignar", 1.0, camion_id=cid)
        motivo_motor = eng.guard.validar_cambio(servicio, ch, camion, self._t)
        if motivo_motor is not None:
            return {"origen": "motor", "motivo": motivo_motor}
        # Los duros mandan sobre los informativos: si el mundo lo deja pasar, se avisa lo que viene.
        # `una_OS_activa`: el camion tiene un tramo vivo que termina despues de que el servicio este
        # listo. El motor lo SERIALIZA (no es un rechazo): ver `MOTIVOS_INFORMATIVOS`.
        if self.radar is not None and camion.fase in FASES_MOVIMIENTO:
            fin = self.radar._fin_programado(camion.idx)
            if fin is not None and float(servicio.ready_t) < float(fin) - _EPS:
                return {"origen": "env", "motivo": "UNA_OS_ACTIVA"}
        return None

    def acciones_validas(self) -> Tuple[Optional[str], ...]:
        """Mascara del dia en el instante actual: un motivo por indice de accion (None = legal).

        Longitud = `n_acciones`. El indice 0 (no-op) siempre es legal. Puede traer motivos
        INFORMATIVOS (`MOTIVOS_INFORMATIVOS`), que no impiden intentar la accion.
        """
        salida: list = [None]
        for a in range(1, self.n_acciones):
            rechazo = self.motivo_rechazo_accion(a)
            salida.append(None if rechazo is None else str(rechazo["motivo"]))
        return tuple(salida)

    def _aplicar_accion(self, accion: int, ahora: float) -> Optional[Dict[str, str]]:
        """Traduce el indice a un `Cambio` y lo somete al mundo. Devuelve el rechazo (o None)."""
        if accion == NO_OP:
            return None
        if accion < 0 or accion >= self.n_acciones:
            return {"origen": "env", "motivo": "ACCION_INVALIDA"}
        i, j = divmod(accion - 1, self.n_camiones)
        sid, cid = self.servicio_ids[i], self.camion_ids[j]
        eng = self.engine
        assert eng is not None
        servicio = eng.svc_by_id.get(sid)
        camion = eng.cam_by_id.get(cid)
        if servicio is None or camion is None:
            return {"origen": "env", "motivo": "ACCION_INVALIDA"}
        motivo = self._motivo_limite(servicio, camion, ahora)
        if motivo is not None:
            return {"origen": "env", "motivo": motivo}

        antes_bloqueos = dict(eng.bloqueos)
        antes = (servicio.camion, servicio.re_pivotes)
        eng._procesar_cambio(Cambio(sid, "reasignar", 1.0, camion_id=cid), {})
        if (servicio.camion, servicio.re_pivotes) == antes:
            nuevos = {
                k: v - antes_bloqueos.get(k, 0)
                for k, v in eng.bloqueos.items()
                if v - antes_bloqueos.get(k, 0) > 0
            }
            return {"origen": "motor", "motivo": next(iter(sorted(nuevos)), "RECHAZADA")}
        return None

    # ------------------------------------------------------------------ recompensa
    def _recompensas_nuevas(self) -> Tuple[int, int]:
        """(llegadas, en_ventana) de servicios principales desde la consulta anterior."""
        eng = self.engine
        assert eng is not None
        n_llegadas = n_ok = 0
        for s in eng.servicios[: eng.n_main]:
            if s.llegada_cd is None or s.id in self._contados:
                continue
            self._contados.add(s.id)
            n_llegadas += 1
            if s.llegada_cd <= s.ventana_original[1] + _EPS:
                n_ok += 1
        return n_llegadas, n_ok

    def _phi(self, obs: Optional[Observacion]) -> float:
        """Potencial de estado (solo shaping): promesas activas con la ventana ya vencida."""
        if obs is None:
            return 0.0
        return -float(sum(1 for _sid, _restante, ventana in obs.promesas if obs.t > ventana[1]))

    # ------------------------------------------------------------------ step
    def step(self, accion: int) -> Tuple[Observacion, float, bool, Dict[str, Any]]:
        """Aplica `accion` en el tick actual, avanza `paso_min` y devuelve (obs, reward, done, info)."""
        if self._done:
            raise RuntimeError("el dia ya cerro: hace falta reset()")
        if self.engine is None or self._obs is None:
            raise RuntimeError("TorreEnv.step sin reset()")

        accion = int(accion)
        phi_prev = self._phi_prev
        rechazo = self._aplicar_accion(accion, self._t)

        self.engine.avanzar_hasta(min(self._t + self.paso_min, float(self.cfg.t_max)))
        self._t = float(self.engine.t)
        n_llegadas, n_ok = self._recompensas_nuevas()
        self._n_ok_acum += n_ok

        done = self._t >= float(self.cfg.t_max) - _EPS
        if done:
            self._done = True
            self._resultado = self.engine._resultado()

        obs = self.radar.instantaneo(self._t) if self.radar is not None else None
        assert obs is not None
        self._obs = obs

        recompensa_cruda = float(n_ok)
        phi_nuevo = 0.0 if done else self._phi(obs)
        muleta = (self.gamma * phi_nuevo - phi_prev) if self.shaping else 0.0
        self._phi_prev = phi_nuevo
        reward = recompensa_cruda + muleta

        info: Dict[str, Any] = {
            "t": self._t,
            "accion": accion,
            "propuesta": self.descripcion_accion(accion),
            "rechazo": rechazo,
            "llegadas": n_llegadas,
            "llegadas_en_ventana": n_ok,
            "recompensa_cruda": recompensa_cruda,
            "muleta_shaping": muleta,
            "n_en_ventana_acumulado": self._n_ok_acum,
        }
        if done:
            info["metricas"] = (self._resultado or {}).get("metricas", {})
        return obs, float(reward), bool(done), info