"""Micro-paradas dentro de un tramo: la **estructura** de tiempo que observe el radar.

POR QUE EXISTE. El gate R-0 midio que un camion real para **~72 veces por dia con mediana de 31-45
segundos** (semforos, atascos, maniobras), mientras el simulador solo conocia las paradas largas de
servicio (4,6 con mediana de 165 min). La duracion TOTAL del tramo ya estaba calibrada (M1/M2
pasan): lo que faltaba era como esa duracion esta **repartida** en el tiempo.

QUE ES y QUE NO ES.
* ES un perfil de intervalos de parada dentro de una fase de movimiento, muestreado de la
  distribucion REAL (`reportes/micro_paradas.md`, `campo_v1_work/10_micro_paradas.py`).
* NO cambia la duracion del tramo, ni las ventanas, ni la llegada al CD, ni la permanencia en
  geocerca (`TruthModel.dwell`, que esta calibrada y es otra cosa). El tiempo de parada se
  **recorta dentro** del tramo: le saca minutos al movimiento, no los suma.
* Consecuencia coherente: un camion que el radar ve detenido en un semforo sigue llegando a la hora
  que el motor ya prometio. La observacion es mas fiel, el mundo no se mueve.

DETERMINISMO. Cada perfil es funcion PURA de `(seed, clave del tramo, duracion, metros)` sobre una
tabla fija. `KeyedRNG` no tiene flujo secuencial, asi que motor y radar pueden derivar el mismo
perfil sin hablarse. Misma semilla -> mismas paradas en el mismo lugar.

APAGADA EN UN REPO SIN DATOS, ENCENDIDA EN EL MUNDO DE ENTRENAMIENTO. `cargar_desde_entorno()`
deuelve `None` si no hay tabla en ningun sitio (repo recien clonado, CI sin datos), y el radar
entonces se comporta exactamente como antes. Con `SOPTRALOC_MICRO_PARADAS` se apunta una ruta
explicita; sin esa variable, se toma `micro_paradas_sim.json` del directorio privado de campo
(`SOPTRALOC_CAMPO_DIR`). Eso es lo que pidio Safari el 20-12: en nuestras corridas de entrenamiento
la feature va ENCENDIDA, y el JSON sigue viviendo **fuera del repo publico** (los pools vienen de
datos privados anonimizados, igual que las coordenadas del radar). Encenderla muta el mundo
compartido: el encendido fue una decision anunciada del dueno del carril, no un accidente.

TABLA (una fila de metadatos + tres pools):
    duraciones_min      duracion observada de cada micro-parada (min)
    n_micro_por_pierna  cuantas micro-paradas tuvo cada pierna real
    km_por_pierna       kilometros de esa misma pierna  (los dos pools van pareados)
El conteo se muestrea buscando la pierna real de kilometraje mas parecido y reescalando por
km: conserva la sobredispersion real (hay piernas de 0 paradas y piernas de 9).
"""

from __future__ import annotations

import bisect
import json
import math
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import anon_bridge
from .rng import KeyedRNG

__all__ = ["MicroParadas", "cargar_desde_entorno", "avance_movimiento", "ENV_MICRO"]

ENV_MICRO = "SOPTRALOC_MICRO_PARADAS"
ARCHIVO = "micro_paradas_sim.json"

# Limites fisicos del perfil. Declarados y MEDIDOS en `reportes/micro_paradas.md`, no inventados:
# la realidad observada jamas pasa de aqui.
KM_MINIMO = 0.15            # por debajo de 150 m es maniobra de patio, no trayecto con semaforos
FRACCION_PARADA_MAX = 0.414  # p95 REAL de tiempo parado dentro de una pierna (mediana: 0,112)
N_MAX = 40                  # tope por tramo (la cola observada no llega: maximo real 33)

# --- limites de SANIDAD de la tabla (no del mundo): acotan basura, no datos reales -----------
# Escritos a partir de la muestra observada (duraciones 0,25-2,99 min; cuentas 0-33; condicion
# (a) de Safari, 20-12: "un test falle fuerte si la env es invilida"). Amplios a proposito: si un
# perfil legitimo futuro los roza, el fallo debe ser un aviso honesto, no un silenciamiento.
DURACION_MIN_MIN = 0.02      # 1,2 s: por debajo no es una parada, es ruido del GPS
DURACION_MAX_MIN = 30.0      # una micro-parada de media hora ya es dwell, y dwell tiene su via
CUENTA_MAX = 200             # el maximo real por pierna es 33
VENTANA_MAX_MIN = 600.0      # 10 h: una "pierna" mas larga que la jornada no es una pierna
_CACHE: Dict[str, Optional["MicroParadas"]] = {}


class MicroParadas:
    """Pools empiricos + muestreo puro de un perfil de paradas para un tramo."""

    __slots__ = ("duraciones", "cuentas", "ventanas", "kms", "fuente", "muestra", "cortes",
                 "cadencia_s", "fraccion_max", "version", "fuente_datos")

    def __init__(self, datos: dict, fuente: str) -> None:
        dur = [float(x) for x in datos.get("duraciones_min") or []]
        cue = [int(x) for x in datos.get("n_micro_por_pierna") or []]
        ven = [float(x) for x in datos.get("ventana_por_pierna") or []]
        kms = [float(x) for x in datos.get("km_por_pierna") or []]
        if not dur or not cue or not (len(cue) == len(ven) == len(kms)):
            raise ValueError(
                f"tabla de micro-paradas incompleta en {fuente}: "
                f"{len(dur)} duraciones, {len(cue)} cuentas, {len(ven)} ventanas, {len(kms)} km")
        self.duraciones: Tuple[float, ...] = tuple(sorted(dur))
        orden = sorted(range(len(ven)), key=lambda i: ven[i])
        self.ventanas: Tuple[float, ...] = tuple(ven[i] for i in orden)
        self.cuentas: Tuple[int, ...] = tuple(cue[i] for i in orden)
        self.kms: Tuple[float, ...] = tuple(kms[i] for i in orden)
        self.fuente = fuente
        self.muestra = dict(datos.get("muestra") or {})
        self.cortes = dict(datos.get("cortes") or {})
        self.cadencia_s = datos.get("cadencia_mediana_s")
        # `version` y `fuente_de_datos` van al JSON para que el perfil declare de que pool salio.
        # La version es un contrato: el default-ON solo acepta >= 2 (ver `cargar_desde_entorno`).
        self.version = int(datos.get("version") or 1)
        self.fuente_datos = str(datos.get("fuente") or "")
        # p95 ausente o no positivo: 0.0 = pool construido sin tiempo de parada (defecto del generador,
        # diag_quietud 22-12 §3.3). El `or` lo tapaba en silencio; ahora queda explicito y avisado. Se usa
        # el tope de presentacion FRACCION_PARADA_MAX: NO se eliminan las micro-paradas (corregir el pool
        # sigue pendiente, ver cambios_r17_F6_quietud.md).
        _p95 = datos.get("fraccion_parado_p95")
        if _p95 is None or float(_p95) <= 0.0:
            if _p95 is not None:
                print(f"AVISO MICRO_PARADAS fraccion_parado_p95={_p95} no valido en {fuente}: "
                      f"uso FRACCION_PARADA_MAX={FRACCION_PARADA_MAX} (pool a regenerar)", file=sys.stderr)
            self.fraccion_max = FRACCION_PARADA_MAX
        else:
            self.fraccion_max = float(_p95)
        self._validar()

    def fuente_de_datos(self) -> str:
        """De donde salio el perfil (el `fuente` del JSON), distinto del archivo que lo lee."""
        return self.fuente_datos or "(sin declarar)"

    def _validar(self) -> None:
        """Rechaza tablas absurdas o corruptas. Falla DURO: nunca silencia la feature.

        El criterio del evaluador es que una env invalida NO puede degradar el mundo a "sin
        micro-paradas" en silencio: si el JSON existe pero esta mal, el simulador no arranca.
        Los limites son de sanidad (ver constantes), no del mundo: estan muy por encima de lo
        observado (0,25-2,99 min, 0-33 paradas) para no rechazar jamais un perfil legitimo.
        """
        r = self.fuente
        for x in self.duraciones:
            if not x == x:
                raise ValueError(f"tabla de micro-paradas con duracion NaN en {r}")
            if not DURACION_MIN_MIN <= x <= DURACION_MAX_MIN:
                raise ValueError(
                    f"duracion de micro-parada fuera de sanidad en {r}: {x:.4f} min "
                    f"(esperado entre {DURACION_MIN_MIN} y {DURACION_MAX_MIN})")
        for n in self.cuentas:
            if not 0 <= n <= CUENTA_MAX:
                raise ValueError(
                    f"cantidad de micro-paradas fuera de sanidad en {r}: {n} "
                    f"(esperado entre 0 y {CUENTA_MAX})")
        for v in self.ventanas:
            if not 0.0 < v <= VENTANA_MAX_MIN:
                raise ValueError(
                    f"ventana de pierna fuera de sanidad en {r}: {v:.2f} min "
                    f"(esperado entre 0 y {VENTANA_MAX_MIN})")
        for k in self.kms:
            if k < 0.0:
                raise ValueError(f"kilometraje negativo en la tabla de micro-paradas de {r}: {k}")
        if not 0.0 < self.fraccion_max <= 1.0:
            raise ValueError(
                f"fraccion_parado_p95 fuera de (0, 1] en {r}: {self.fraccion_max}")
        if self.cadencia_s is not None:
            c = float(self.cadencia_s)
            if not 0.0 < c <= 3600.0:
                raise ValueError(f"cadencia_mediana_s fuera de sanidad en {r}: {c}")

    def __repr__(self) -> str:  # pragma: no cover - conveniencia de log
        return (f"MicroParadas(n_micro={len(self.duraciones)}, piernas={len(self.ventanas)}, "
                f"camiones={self.muestra.get('camiones')}, fuente={os.path.basename(self.fuente)})")

    # ------------------------------------------------------------------ muestreo
    def _pierna_gemela(self, duracion_min: float) -> int:
        """Cuantas micro-paradas tuvo una pierna REAL de duracion parecida a esta.

        Se empareja por DURACION y no por kilometraje, y sin reescalar: el conteo observado ya trae
        la correlacion real (pierna corta => pocas paradas). La primera version emparejaba por km y
        reescalaba por la razon, y con piernas de referencia muy cortas el factor explotaba: el sim
        se llenaba de semaforos en tramos de 3 minutos (M2 se fue a 92,9 % de puntos quietos).
        """
        i = bisect.bisect_left(self.ventanas, float(duracion_min))
        mejores = [j for j in (i - 1, i, i + 1) if 0 <= j < len(self.ventanas)]
        return self.cuentas[min(mejores, key=lambda k: abs(self.ventanas[k] - duracion_min))]

    def perfil(self, rng: KeyedRNG, clave: Tuple, duracion_min: float,
               metros: float, *,
               banda_tf: Optional[dict] = None,
               banda_min_min: float = 1.0) -> Tuple[Tuple[float, float], ...]:
        """Intervalos `[inicio, fin)` en minutos **relativos al inicio del tramo**.

        Vacio si el tramo es demasiado corto o no cabe. La suma de paradas de la pool-B nunca supera
        `FRACCION_PARADA_MAX` de la duracion: si la muestra pide mas, se sueltan paradas desde el
        final (se conserva la estructura del principio del tramo).

        BANDA 1-30' (banda_tf distinto de None, r22 decision #49): las rachas de la banda se
        materializan AQUI como paradas visibles (mismo instrumento que el costo de pieza 6 en
        timemodel.banda_tramite; ver `banda_rachas`); los micros >= banda_min_min salen de la pool-B
        (pasa a la banda, misma exclusion de la pieza 4 con banda ON). El tope de presentacion
        (`fraccion_max` segun p95 del pool-B) se aplica SOLO a la pool-B: la banda es otra clase
        medida (sus propias duraciones/tasa del artefacto, decision #5: distribuciones medidas,
        nunca constantes nuevas). Guarda fisica final: las pausas de la posicion nunca pasan del
        95 % de D (si cae mas, se sueltan desde el final).
        """
        km = float(metros) / 1000.0
        if duracion_min <= 0.0 or km < KM_MINIMO:
            return ()
        n = max(0, min(self._pierna_gemela(duracion_min), N_MAX,
                       int(duracion_min / self.duraciones[0])))
        tope = self.fraccion_max * float(duracion_min)
        durs: List[float] = []
        acum = 0.0
        for i in range(n):
            d = self.duraciones[int(rng.u(*clave, "dm", i) * len(self.duraciones))]
            if banda_tf is not None and d >= banda_min_min:
                continue  # anti-doble-computo pieza 4(banda ON): >= min_min pasa a la banda (pieza 6)
            if acum + d > tope:
                break
            durs.append(d)
            acum += d
        durs_b = list(banda_rachas(rng, clave, float(duracion_min), banda_tf)) if banda_tf else []
        durs.extend(durs_b)
        acum += sum(durs_b)
        tope_final = 0.95 * float(duracion_min)
        while durs and acum > tope_final:
            quitado = durs.pop()
            acum -= quitado
        if not durs:
            return ()
        # huecos de conduccion entre paradas: el tiempo que NO es parada se reparte con ruido real
        sueltos = [rng.u(*clave, "hueco", i) for i in range(len(durs) + 1)]
        total = sum(sueltos) or 1.0
        conduccion = max(float(duracion_min) - acum, 0.0)
        perfil: List[Tuple[float, float]] = []
        t = 0.0
        for i, d in enumerate(durs):
            t += conduccion * (sueltos[i] / total)
            perfil.append((t, t + d))
            t += d
        return tuple(perfil)


    def costos_pausas(self, rng: KeyedRNG, clave: Tuple, duracion_min: float) -> Tuple[float, ...]:
        """Duraciones (min) de las micro-paradas de una pierna, para el COSTO del timemodel.

        Mismo conteo (`_pierna_gemela`) y mismas duraciones que `perfil` = un solo instrumento; SIN
        el reparto de huecos (la posición es asunto del radar) y SIN el tope `FRACCION_PARADA_MAX`:
        ese tope es de presentación del observador y recortar el COSTO seria truncado silencioso de
        tiempo. La guarda fisica (no caben mas paradas que `duracion_min / duraciones[0]`) y `N_MAX`
        se conservan. El costo minuto de estas duraciones se suma SOLO en `TruthModel.tramo`.
        """
        if duracion_min <= 0.0 or not self.duraciones:
            return ()
        n = max(0, min(self._pierna_gemela(float(duracion_min)), N_MAX,
                       int(float(duracion_min) / self.duraciones[0])))
        if n == 0:
            return ()
        return tuple(self.duraciones[int(rng.u(*clave, "dm", i) * len(self.duraciones))]
                     for i in range(n))


def banda_rachas(rng: KeyedRNG, clave: Tuple, min_base: float,
                 tf: Optional[dict]) -> Tuple[float, ...]:
    """Duraciones (min) de las rachas de la banda 1-30' de UN tramo: **un solo instrumento**.

    Mismo Poisson(`tasa_rachas_por_hora_movimiento` x min_base/60) y mismo pool `duraciones_min`
    que consume `timemodel.ParadasModel.banda_tramite` (el costo de la pieza 6). Esta funcion las
    pide para que la CAPA DE POSICION (radar, via `perfil`) materialice sus paradas visibles: con
    la misma distribucion (claveada aparte por capa, mismo trato que la pieza 4/5). Anti-doble-
    computo: los MINUTOS se suman una sola vez en el tiempo (timemodel) y la posición solo LOS
    CONGELA dentro de D (decision #49 r22: la banda existia solo como tiempo y no la veia la cinta).
    Sin regimen largo. En modo det se devuelve vacio: la capa de costo usa la esperanza directa.
    """
    if not tf or min_base <= 0.0:
        return ()
    pool = [float(x) for x in tf["duraciones_min"]]
    if not pool:
        return ()
    lam = float(tf["tasa_rachas_por_hora_movimiento"]) * float(min_base) / 60.0
    u = rng.u(*clave, "bn")
    p = math.exp(-lam)
    acum, n = p, 0
    while u > acum and n < 500:          # inversa de Poisson, cota dura
        n += 1
        p *= lam / n
        acum += p
    return tuple(pool[min(int(rng.u(*clave, "bd", i) * len(pool)), len(pool) - 1)] for i in range(n))


def avance_movimiento(tau: float, perfil: Tuple[Tuple[float, float], ...]) -> Tuple[float, bool]:
    """(minutos efectivamente conducidos en `tau`, esta_parado_ahora).

    Dentro de una parada el tiempo conducido no avanza: la posicion se congela ahi y, con ella, la
    velocidad que reporta el radar.
    """
    if not perfil:
        return float(tau), False
    mov, previo = 0.0, 0.0
    for ini, fin in perfil:
        if tau <= ini:
            return mov + (tau - previo), False
        if tau <= fin:
            return mov + (ini - previo), True
        mov += ini - previo
        previo = fin
    return mov + (tau - previo), False


def avance_reescalado(tau: float, perfil: Tuple[Tuple[float, float], ...],
                      duracion: float) -> Tuple[float, bool]:
    """(tau en el calendario de distancias del tramo, esta_parado_ahora) con el tramo RECOMPLETO.

    Por que existe: `avance_movimiento` devuelve minutos conducidos, que son MENOS que los
    transcurridos (la diferencia es la parada). Si eso se usa directo como `tau` de la geometria, el
    camion se queda corto: medido con la feature encendida, a un tramo le faltaban **8,85 km** para
    el destino en el minuto de llegada y el salto al punto de dwell era de **1,46 km** (4 tests de
    `sim/tests/test_radar.py` lo agarraron: continuidad ruta<->dwell y reescalado exacto a la
    duracion del motor).

    Acá los minutos conducidos se reescalan al tiempo de movimiento disponible
    (`duracion - parado_dentro_del_tramo`). Con eso:
      * `tau_eff(0) = 0` y `tau_eff(duracion) = duracion` exacto -> se llega al destino en el minuto
        prometido: la duracion del viaje y la hora de llegada del motor NO cambian.
      * dentro de una parada `tau_eff` no avanza -> la posicion se congela ahi (velocidad 0).
      * monotono y acotado: `0 <= tau_eff <= duracion`.
    O sea: la parada se paga con velocidad de movimiento mas alta, no con retraso.
    """
    dur = float(duracion)
    if dur <= 0.0:
        return 0.0, False
    if not perfil:
        return min(max(float(tau), 0.0), dur), False
    mov, parado = avance_movimiento(tau, perfil)
    parado_total = sum(max(min(fin, dur) - min(ini, dur), 0.0) for ini, fin in perfil if ini < dur)
    mov_total = max(dur - parado_total, 1e-9)
    return min(max(mov * (dur / mov_total), 0.0), dur), parado


def _leer(path: Path) -> Optional[MicroParadas]:
    clave = str(path)
    if clave in _CACHE:
        return _CACHE[clave]
    tabla: Optional[MicroParadas] = None
    if path.is_file():
        tabla = MicroParadas(json.loads(path.read_text(encoding="utf-8")), str(path))
    _CACHE[clave] = tabla
    return tabla


def cargar_desde_entorno() -> Optional[MicroParadas]:
    """Perfil de micro-paradas, SIEMPRE desde un directorio fuera del repo publico.

    Orden de resolucion (2 cambios autorizados por Safari el 20-12, "SOPTRALOC_MICRO_PARADAS POR
    DEFECTO: SI, encendilo", con la condicion pactada de que el JSON viva fuera del repo y de que
    una env invalida haga reventar):

    1. `SOPTRALOC_MICRO_PARADAS` con una ruta explicita. Manda sobre todo lo demas, y una ruta
       invalida es un error duro (inexistente, dentro del repo, JSON podrido, tabla absurda).
    2. Si la variable no esta: se busca `micro_paradas_sim.json` dentro de
       `SOPTRALOC_CAMPO_DIR` (el directorio privado que ya usa `sim.campo`, y que ya verifica que
       no este dentro del repo). Ahi es donde vive el perfil bueno, asi que el mundo de
       entrenamiento corre con la feature ENCENDIDA sin que nadie tenga que exportar nada: la
       decision de encenderla fue del dueno del carril, anunciada, no un accidente de entorno.
    3. Sin variable y sin directorio de campo (o sin archivo ahi): `None`, o sea apagado. Es el
       caso de CI limpio y del repo recien clonado, y sigue siendo un resultado licito.

    Lo que NO se hace en ningun caso: degradar en silencio una tabla invalida a "sin micro-paradas".
    Si el archivo existe y esta mal, esto revienta (ver `TestEnvInvalidaFallaFuerte`).
    """
    ruta = (os.environ.get(ENV_MICRO) or "").strip()
    if ruta:
        path = Path(ruta).expanduser().resolve()
        if anon_bridge.dentro_del_repo(path):
            raise RuntimeError(f"{ENV_MICRO} no puede apuntar dentro del repo publico: {path}")
        if not path.is_file():
            raise FileNotFoundError(f"{ENV_MICRO} apunta a un archivo que no existe: {path}")
        tabla = _leer(path)
        # Safari (21-12, dictamen 15 punto 4a): la regla es UNICA para los dos caminos. Un perfil
        # explicito sigue siendo valido con version != 2 (es un experimento declarado, y el dueno
        # eligio la ruta), pero NO puede pasar sin aviso: el pool v1 es el MIXTO que rechazo el
        # carril, y una corrida con el tiene que ser greppable en el log. Antes el aviso solo
        # existia en el camino default, que es justamente el que la pausa ya cubre.
        if tabla is not None and tabla.version != 2:
            print(f"AVISO MICRO_VERSION: perfil explicito en version {tabla.version} "
                  f"(esperada 2), archivo {path.name}, fuente {tabla.fuente_de_datos()}; "
                  f"se carga igual porque la ruta la pidio quien la pidio, pero la corrida queda "
                  f"etiquetada como perfil fuera del contrato v2.", file=sys.stderr)
        return tabla

    from .campo import ENV_CAMPO_DIR
    campo = (os.environ.get(ENV_CAMPO_DIR) or "").strip()
    if campo:
        carpeta = Path(campo).expanduser().resolve()
        if anon_bridge.dentro_del_repo(carpeta):
            raise RuntimeError(f"{ENV_CAMPO_DIR} no puede apuntar dentro del repo publico: {carpeta}")
        por_defecto = carpeta / ARCHIVO
        if por_defecto.is_file():
            tabla = _leer(por_defecto)
            # Safari (20-12 22:16, punto 8 de su buzon): el default-ON queda **pausado** mientras el
            # perfil del campo sea version 1, generado del pool MIXTO (muestra_real_despachada) en
            # lugar del pool B. Un `SOPTRALOC_MICRO_PARADAS` explicito SI carga la v1 (sigue siendo
            # valido para un experimento declarado); lo que no puede pasar es que el mundo de
            # entrenamiento se encienda con un pool que el dueno del carril rechazo.
            if tabla is not None and tabla.version < 2:
                print(f"micro_paradas: perfil por defecto en version {tabla.version} "
                      f"(fuente: {tabla.fuente_de_datos()}); default-ON PAUSADO hasta la version 2 "
                      f"desde pool B. La feature queda APAGADA para esta corrida.", file=sys.stderr)
                return None
            return tabla
    return None
