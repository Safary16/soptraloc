"""Modelos de tiempo: NOMINAL (lo que sabe la tabla) y VERDAD (muestreo estocastico del entorno).

Geometria: hub-and-spoke. Los datos GPS son sobre todo viajes hub -> destino (4.384 de 6.347
observaciones). t(hub, x) viene de la ruta hub->x; entre dos nodos no-hub se aproxima
t(a, b) = detour * (t(hub, a) + t(hub, b)) (supuesto declarado; `SimConfig.detour`).

NOMINAL = medianas + desviaciones de la tabla (con factor de franja horaria). Lo usan el
`TablaMedianasPredictor` y el generador de mundos (para fabricar ventanas factibles).

VERDAD = lo que el entorno realmente "hace". NO es la tabla: se muestrea (media/desv de la tabla,
o el pool empirico del CSV real si hay >= n_min viajes de la ruta) y se perturba por rollout
(domain randomization, verdict V3.1): factor de trafico del dia, jitter por ruta, escala de
dispersion, jitter de franja. Asi el predictor tiene error REAL que medir (la permanencia en CD,
CV ~0,6, es la fuente de error grande; el tramo, CV ~0,2).
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .config import Escenario, SimConfig
from .data import HUB, RutaStats, Topologia, franja_de
from .rng import KeyedRNG

_MIN_TRAMO = 0.5  # minutos


def clasificar_racha(posicion: str, banda: str, minutos: float) -> Tuple[str, str]:
    """(pieza, estrato) EXCLUSIVO de una racha intra-predio (regla de partición del dictamen 23).

    Eje de pieza = posición (primera/interior/ultima); banda de distancia y cola larga son
    estratos INTERNOS, no piezas. Regla de estrato, en orden: cola_larga_predio si min > 30
    (conservada SIN truncado — directiva 07:16); else porton_corta si banda == '0-25'; else
    operativo. Instrumento único: lo importa también el generador de
    `paradas_modelo_v1.json` (`campo_v1_work/40_paradas_modelo_params.py`).
    """
    if posicion == "interior":
        return "interiores", ("cola_larga_predio" if minutos > 30.0 else "operativo")
    if minutos > 30.0:
        return "dwell_principal", "cola_larga_predio"
    return "dwell_principal", ("porton_corta" if banda == "0-25" else "operativo")


TOL_RECONSTRUCCION = 0.10   # dictamen 28: tolerancia del control de reconstrucción (pre-fijada)


def minutos_por_estado(ts, vel, t0: float, t1: float, estado: str) -> float:
    """Minutos de la ventana [t0, t1] en UN estado de racha — EL CORTE ÚNICO de la casa.

    Racha = intervalos consecutivos con AMBOS puntos en el estado (`quieto` = vel==0 /
    `movimiento` = vel>0), dt contado 0..120 s anti-hueco de emisión (misma regla que la medición
    del riesgo emp_tramo). Es el instrumento que comparten los diagnósticos 41_/42_ del carril de
    instrumentos (dictamen 28 regla 2: UNA sola definición de pierna). Unidades: min.
    """
    import numpy as np

    mask = (ts >= t0) & (ts <= t1)
    ts_v = np.asarray(ts)[mask]
    vv = np.asarray(vel, dtype=float)[mask]
    ok = (vv == 0.0) if estado == "quieto" else (vv > 0.0)
    total = 0.0
    for k in range(1, len(ts_v)):
        if ok[k] and ok[k - 1]:
            total += min(max(float(ts_v[k] - ts_v[k - 1]) / 60.0, 0.0), 2.0)   # 120 s = 2 min
    return total


class ParadasModel:
    """Modelo de paradas en 4 piezas (dictamen 23) — solo TIEMPO; la posición es del radar.

    (1) dwell_principal = rachas primera+ultima con estrato conservado `cola_larga_predio` y
        sub-clase `porton_corta` (MEZCLA interna, nunca minuto aparte);
    (2) interiores; (4) micro_densa_tramite (costo minuto en tramo(); MISMOS conteos/durs que la
        feature de posición via `MicroParadas`, un solo instrumento); (5) espera_larga_tramite
        (mezcla sobre cada racha del perfil, reemplaza la duración: régimen de cola con n=5).
    Determinista vía KeyedRNG. Unidades: min. Parámetros: `paradas_modelo_v1.json` (contrato v1,
    sha256_body verificado antes de aceptar). Anti-doble-cómputo: el costo minuto vive SOLO acá y
    solo se suma en `TruthModel.tramo`.
    """

    def __init__(self, rng, parametros: dict, *, deterministic: bool = False,
                 perfil_micro=None, banda=None) -> None:
        self.rng = rng
        self.det = bool(deterministic)
        self.p = parametros
        self.perfil_micro = perfil_micro
        if perfil_micro is None:
            from .micro_paradas import cargar_desde_entorno
            self.perfil_micro = cargar_desde_entorno()
        self._conteo = {"dwell_principal": 0.0, "interiores": 0.0,
                        "micro_densa_tramite": 0.0, "espera_larga_tramite": 0.0}
        # Matriz (pieza, estrato) para el QC de resumen() — dictamen 24: el estrato se reporta
        # APARTE en todo scoring, y resumen() ES el scoring hook.
        self._conteo_estratos: Dict[str, float] = {}
        self._n_paradas = 0
        self._min_base_pausas = 0.0
        self._min_base_banda = 0.0
        self._lam_banda = 0.0
        # Pieza 6 (banda 1-30 min OBSERVADA, SOPTRALOC_BANDA_PARADAS=on). None = OFF: sin filtro en la
        # pieza 4 y sin claves nuevas en resumen(), o sea, el camino OFF queda como estaba.
        self.banda = banda
        self._n_excl_banda = 0
        self._n_fuera_banda = 0
        self._n_paradas_banda = 0
        if banda is not None:
            self._conteo["banda_1_30_tramite"] = 0.0

    # --------------------------------------------------------------- util de muestreo
    def _draw2(self, pool: List[float], etiq: List[str], key: Tuple,
               etiqueta: str) -> Tuple[float, str]:
        if not pool:
            return 0.0, "vacio"
        if self.det:
            # Semantica det (declarada en el artefacto): SIN regimen largo — se toma el elemento
            # central del pool tal cual viene ordenado (estocastismo = 0; si el gate algun dia
            # necesita el regimen largo en det, se piensa aparte). Dictamen 24 P3-1.
            i = len(pool) // 2
        else:
            i = int(self.rng.u(*key, etiqueta) * len(pool))
        return float(pool[i]), etiq[i]

    def _anotar(self, pieza: str, estrato: str, minutos: float) -> None:
        clave = f"{pieza}.{estrato}"
        self._conteo_estratos[clave] = self._conteo_estratos.get(clave, 0.0) + minutos

    # --------------------------------------------------------------------- piezas 1 y 2
    def estadia_en_predio(self, nodo: str, key: Tuple) -> Tuple[float, dict]:
        """Piezas 1+2: total de la visita (min) + detalle por pieza/estrato (auditoría)."""
        piezas = self.p["piezas"]
        min_p1 = 0.0
        cola_min = 0.0
        n_cola = 0
        for nombre, etiqueta in (("dwell_principal.primera", "primera"),
                                 ("dwell_principal.ultima", "ultima")):
            pool = [float(x) for x in piezas[nombre]["pool_min"]]
            etq = [str(x) for x in piezas[nombre].get("pool_estrato") or ["operativo"] * len(pool)]
            d, estr = self._draw2(pool, etq, key, etiqueta)
            min_p1 += d
            self._anotar("dwell_principal", estr, d)
            if estr == "cola_larga_predio":
                n_cola += 1
                cola_min += d
        dist_n = {int(k): int(v) for k, v in piezas["interiores"]["dist_n_por_visita"].items()}
        if self.det:
            tot = sum(dist_n.values())
            n_int = int(round(sum(k * v for k, v in dist_n.items()) / max(tot, 1)))
        else:
            u = self.rng.u(*key, "n_int")
            acum, n_int = 0.0, 0
            tot = sum(dist_n.values())
            for k in sorted(dist_n):
                acum += dist_n[k] / max(tot, 1)
                if u <= acum:
                    n_int = k
                    break
        pool_int = [float(x) for x in piezas["interiores"]["pool_min"]]
        etq_int = [str(x) for x in piezas["interiores"].get("pool_estrato")
                   or ["operativo"] * len(pool_int)]
        min_p2 = 0.0
        for i in range(n_int):
            d, estr = self._draw2(pool_int, etq_int, key + ("int", i), "d")
            min_p2 += d
            self._anotar("interiores", estr, d)
            if estr == "cola_larga_predio":   # regla de estrato por RACHA (no por visita)
                n_cola += 1
                cola_min += d
        detalle = {"pieza": "dwell_principal+interiores", "min_dwell_principal": min_p1,
                   "min_interiores": min_p2, "n_interiores": n_int,
                   "min_cola_larga_predio": cola_min,
                   "n_cola_larga_predio": n_cola,
                   "unidades": "min"}
        self._conteo["dwell_principal"] += min_p1
        self._conteo["interiores"] += min_p2
        return min_p1 + min_p2, detalle

    # ------------------------------------------------------------------------- piezas 4 y 5
    def pausas_tramite(self, min_base: float, clave: Tuple) -> Tuple[float, dict]:
        """Piezas 4+5: minutos de paradas EN TRÁMITE dentro de una pierna (extra al base)."""
        self._min_base_pausas += float(min_base)
        if self.perfil_micro is None or min_base <= 0.0:
            return 0.0, {"pieza4_min": 0.0, "pieza5_min": 0.0, "n": 0, "unidades": "min"}
        durs = [float(d) for d in self.perfil_micro.costos_pausas(self.rng, clave, float(min_base))]
        fuera_banda: List[float] = []
        if self.banda is not None:
            # anti-doble-computo: micro-paradas EN la banda [min_min, max_min] pasan a la pieza 6.
            # BORDE (fix Flaco 22-12): una micro d > max_min NO es banda (1-30 min) y no puede
            # perderse en el filtro: cae en la pieza 5 (espera larga) conservando SU duracion
            # medida (cola larga sin truncar — directiva 07:16). Antes entraba al descarte junto
            # con la banda y sus minutos desaparecian del mundo (n=0 hoy en la pool 0.272, pero
            # la frontera es frágil a cualquier pool regenerado). Se cuenta aparte en resumen().
            umbral = float(self.banda["banda"]["min_min"])
            tope = float(self.banda["banda"].get("max_min", 30.0))
            self._n_excl_banda += sum(1 for d in durs if umbral <= d <= tope)
            fuera_banda = [d for d in durs if d > tope]
            self._n_fuera_banda += len(fuera_banda)
            durs = [d for d in durs if d < umbral]
        p5 = float(self.p["piezas"]["espera_larga_tramite"]["p_espera_larga_por_racha"])
        semillas = [float(x) for x in self.p["piezas"]["espera_larga_tramite"]["pool_semilla_min"]]
        p4 = p5t = 0.0
        for d in fuera_banda:
            p5t += d
            self._anotar("espera_larga_tramite", "micro_fuera_banda", d)
        for i, d in enumerate(durs):
            es_larga = (self.rng.u(*clave, "p5", i) < p5) if not self.det else False
            if es_larga:
                d = self._draw2(semillas, ["semilla"] * len(semillas), clave + ("p5d", i), "sem")[0]
                p5t += d
                self._anotar("espera_larga_tramite", "semilla", d)
            else:
                p4 += d
                self._anotar("micro_densa_tramite", "perfil", d)
        self._conteo["micro_densa_tramite"] += p4
        self._conteo["espera_larga_tramite"] += p5t
        self._n_paradas += len(durs) + len(fuera_banda)
        return p4 + p5t, {"pieza4_min": p4, "pieza5_min": p5t, "n": len(durs), "unidades": "min"}

    def banda_tramite(self, min_base: float, clave: Tuple) -> Tuple[float, dict]:
        """Pieza 6 (banda 1-30 min, observada): paradas cortas en tramo fuera de predio.

        Poisson(tasa_por_hora_movimiento x min_base/60) paradas, duraciones tomadas del pool medido en
        el artefacto. Esperanza = r_banda_por_min_movimiento x min_base, o sea la razon medida
        (minutos de banda / minutos de movimiento). Det: se usa la esperanza directa (sin regimen largo).
        R22 (decision #49): las rachas de aca son las MISMAS que materializa el radar en POSICION via
        `micro_paradas.banda_rachas` (un solo instrumento) — aca solo se cuentan MINUTOS (uno). Log de
        auditoria `min_base_total vs min_base_banda` + lam esperada en `_resumen_banda()` (#49 item 1).
        """
        self._min_base_banda += float(min_base)
        if self.banda is None or min_base <= 0.0:
            return 0.0, {"n": 0, "unidades": "min"}
        tf = self.banda["tramo_fuera_predio"]
        if self.det:
            m = float(tf["r_banda_por_min_movimiento"]) * float(min_base)
            self._anotar("banda_1_30_tramite", "esperanza_det", m)
            self._conteo["banda_1_30_tramite"] += m
            return m, {"n": 0, "unidades": "min"}
        from .micro_paradas import banda_rachas
        durs = banda_rachas(self.rng, clave, float(min_base), tf)
        lam = float(tf["tasa_rachas_por_hora_movimiento"]) * float(min_base) / 60.0
        self._lam_banda += lam
        total = 0.0
        for d in durs:
            total += d
            self._anotar("banda_1_30_tramite", "observada", d)
        self._conteo["banda_1_30_tramite"] += total
        self._n_paradas += len(durs)
        self._n_paradas_banda += len(durs)
        return total, {"n": len(durs), "unidades": "min"}

    def _resumen_banda(self) -> Dict[str, float]:
        if self.banda is None:
            return {}
        return {"n_excluidas_pieza4_por_banda": float(self._n_excl_banda),
                "n_fuera_banda_pieza5": float(self._n_fuera_banda),
                "n_paradas_pieza6_banda": float(self._n_paradas_banda),
                # AUDITORIA r22 (#49 item 1): cuadrar lambda*base — si min_base_banda !=
                # min_base_pausas, alguien filtro la base a la pieza 6; la raiz del deficit 3x/5.9x
                # de la r21 estaba justo ahi.
                "min_base_total_pieza45": round(float(self._min_base_pausas), 3),
                "min_base_banda_pieza6": round(float(self._min_base_banda), 3),
                "banda_rachas_esperadas_lam": round(float(self._lam_banda), 3)}

    def resumen(self) -> Dict[str, float]:
        """QC obligatorio: minutos POR PIEZA y POR (pieza, estrato) = auditoría anti-doble-cómputo
        viviente + la ley 'el estrato se reporta aparte en todo scoring' (dictámenes 22/24)."""
        cola = (self._conteo_estratos.get("dwell_principal.cola_larga_predio", 0.0)
                + self._conteo_estratos.get("interiores.cola_larga_predio", 0.0))
        return {**{f"min_{k}": round(v, 2) for k, v in self._conteo.items()},
                **{f"min_estrato_{k}": round(v, 2)
                   for k, v in sorted(self._conteo_estratos.items())},
                "min_cola_larga_predio": round(cola, 2),
                "min_porton_corta": round(
                    self._conteo_estratos.get("dwell_principal.porton_corta", 0.0), 2),
                "n_paradas_tramite": float(self._n_paradas),
                "unidades": 1.0,  # minutos salvo los conteos, que son unidades
                "version_parametros": float(self.p.get("version", 0)),
                **self._resumen_banda()}


def cargar_paradas_modelo() -> dict:
    """parametros del modelo de paradas. Resolución = la del perfil micro (instrumento único de
    paths): 1) `SOPTRALOC_PARADAS_MODELO` ruta explícita (reglas duras como el micro);
    2) `paradas_modelo_v1.json` dentro de `SOPTRALOC_CAMPO_DIR`; 3) nada = error si el modelo está
    activado (nunca 'degradar en silencio'). sha256_body verificado ANTES de aceptar; version
    distinta de 1 => AVISO PARADAS_VERSION greppable (regla unificada dictamen 15/17).
    """
    from . import anon_bridge

    ruta = (os.environ.get("SOPTRALOC_PARADAS_MODELO") or "").strip()
    if ruta:
        path = Path(ruta).expanduser().resolve()
        if anon_bridge.dentro_del_repo(path):
            raise RuntimeError(f"SOPTRALOC_PARADAS_MODELO no puede apuntar dentro del repo: {path}")
        if not path.is_file():
            raise FileNotFoundError(f"SOPTRALOC_PARADAS_MODELO apunta a un archivo inexistente: {path}")
    else:
        from .campo import ENV_CAMPO_DIR
        base = (os.environ.get(ENV_CAMPO_DIR) or "").strip()
        if not base:
            raise FileNotFoundError("modelo de paradas activado sin SOPTRALOC_PARADAS_MODELO ni "
                                    f"{ENV_CAMPO_DIR}: no se degrada en silencio")
        path = Path(base).expanduser().resolve() / "paradas_modelo_v1.json"
        if not path.is_file():
            raise FileNotFoundError(f"no existe {path} (modelo de paradas activado)")
    datos = json.loads(path.read_text(encoding="utf-8"))
    esperado = datos.pop("sha256_body", "")
    calculado = hashlib.sha256(
        json.dumps(datos, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    datos["sha256_body"] = esperado
    if esperado != calculado:
        raise RuntimeError(f"paradas_modelo: sha256_body {esperado[:16]} != recalculado "
                           f"{calculado[:16]} ({path})")
    if int(datos.get("version") or 0) != 1:
        print(f"AVISO PARADAS_VERSION: parametros en version {datos.get('version')} (esperada 1), "
              f"archivo {path.name}, sha256_body {esperado[:16]}; se carga igual pero la corrida "
              "queda etiquetada fuera del contrato paradas_modelo_v1.", file=sys.stderr)
    datos["_fuente"] = Path(path).name   # solo basename: la ruta absoluta jamás va a meta (24 P3-2)
    return datos


def cargar_banda_1_30() -> dict:
    """Calibracion de la pieza 6 (banda 1-30 min) desde el artefacto versionado. Solo se carga con
    SOPTRALOC_BANDA_PARADAS=on. Ruta: SOPTRALOC_BANDA_PARADAS_JSON (explicita) o
    banda_paradas_1_30_v1.json dentro de SOPTRALOC_CAMPO_DIR. sha256_body verificado ANTES de aceptar
    (misma convencion que cargar_paradas_modelo). Sin fallback silencioso.
    """
    from . import anon_bridge
    from .campo import ENV_CAMPO_DIR

    ruta = (os.environ.get("SOPTRALOC_BANDA_PARADAS_JSON") or "").strip()
    if ruta:
        path = Path(ruta).expanduser().resolve()
    else:
        base = (os.environ.get(ENV_CAMPO_DIR) or "").strip()
        if not base:
            raise FileNotFoundError("banda 1-30 activa sin SOPTRALOC_BANDA_PARADAS_JSON ni "
                                    f"{ENV_CAMPO_DIR}: no se degrada en silencio")
        path = Path(base).expanduser().resolve() / "banda_paradas_1_30_v1.json"
    if anon_bridge.dentro_del_repo(path):
        raise RuntimeError(f"banda 1-30: el artefacto no puede estar dentro del repo: {path}")
    if not path.is_file():
        raise FileNotFoundError(f"banda 1-30 activa y no existe el artefacto: {path}")
    datos = json.loads(path.read_text(encoding="utf-8"))
    esperado = datos.pop("sha256_body", "")
    calculado = hashlib.sha256(
        json.dumps(datos, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    datos["sha256_body"] = esperado
    if esperado != calculado:
        raise RuntimeError(f"banda 1-30: sha256_body {esperado[:16]} != recalculado {calculado[:16]}")
    if datos.get("esquema") != "soptraloc.banda_paradas_1_30/v1":
        raise RuntimeError(f"banda 1-30: esquema inesperado {datos.get('esquema')!r}")
    datos["_fuente"] = path.name
    return datos


class NominalModel:
    """Tiempos 'de tabla': mediana (o media) y desviacion por tramo/permanencia."""

    def __init__(self, topo: Topologia, detour: float = 0.75):
        self.topo = topo
        self.detour = detour
        self._cache: Dict[Tuple, Tuple[float, float]] = {}

    def _fr(self, r: RutaStats, franja: str) -> float:
        return r.franja_ratio.get(franja, self.topo.franja_global.get(franja, 1.0))

    def _hub_leg(self, nodo: str, franja: str, stat: str) -> Tuple[float, float]:
        r = self.topo.ruta(nodo)
        if r is None:
            return 0.0, 0.0
        f = self._fr(r, franja)
        mu = r.tramo_med if stat == "med" else r.tramo_mean
        return mu * f, r.tramo_sd * f

    def tramo(self, a: str, b: str, franja: str, stat: str = "med") -> Tuple[float, float]:
        """(mu, sd) en minutos del tramo a->b (conduciendo)."""
        if a == b:
            return 0.0, 0.0
        k = ("t", a, b, franja, stat)
        v = self._cache.get(k)
        if v is not None:
            return v
        if a == HUB:
            v = self._hub_leg(b, franja, stat)
        elif b == HUB:
            v = self._hub_leg(a, franja, stat)
        else:
            ma, sa = self._hub_leg(a, franja, stat)
            mb, sb = self._hub_leg(b, franja, stat)
            v = (self.detour * (ma + mb), self.detour * (sa * sa + sb * sb) ** 0.5)
        self._cache[k] = v
        return v

    def dwell(self, nodo: str, stat: str = "med") -> Tuple[float, float]:
        """(mu, sd) en minutos de la permanencia en el nodo (descarga / carga / gate)."""
        k = ("d", nodo, stat)
        v = self._cache.get(k)
        if v is not None:
            return v
        r = self.topo.ruta(nodo)
        v = (0.0, 0.0) if r is None else ((r.perm_med if stat == "med" else r.perm_mean), r.perm_sd)
        self._cache[k] = v
        return v


class TruthModel:
    """Muestreo estocastico de la verdad del entorno. Puro: cada variate = f(seed, clave)."""

    def __init__(
        self,
        topo: Topologia,
        cfg: SimConfig,
        rng: KeyedRNG,
        esc: Escenario,
        *,
        deterministic: bool = False,
        dow: int = 0,
    ):
        self.topo = topo
        self.cfg = cfg
        self.rng = rng
        self.esc = esc
        self.det = bool(deterministic)
        self.dow = int(dow) % 7
        self.nominal = NominalModel(topo, cfg.detour)
        if self.det:
            self.f_dia = 1.0
            self.f_dwell = 1.0
            self.cv_scale = 1.0
        else:
            self.f_dia = rng.lognormal_factor(esc.sigma_dia, "f_dia")
            self.f_dwell = rng.lognormal_factor(esc.sigma_dia * 1.2, "f_dwell")
            self.cv_scale = rng.uniform(esc.cv_scale[0], esc.cv_scale[1], "cv_scale")
        self._jt: Dict[str, float] = {}
        self._jp: Dict[str, float] = {}
        self._jf: Dict[Tuple[str, str], float] = {}
        # MODELO DE PARADAS (dictamen 23): costo minuto solo en tramo(), la posición es del radar.
        # Con OFF (default en el repo), tramo/dwell quedan byte-idénticos: el wrapper no suma nada.
        self._paradas_detalle: List[dict] = []
        # --- MATRIZ DE COHERENCIA (dictamen 29): 2 combinaciones sanas, 2 errores duros ---
        #   paradas OFF + tramo_min      = mundo byte-idéntico v8/v9          (OK)
        #   paradas ON  + tramo_mov_min  = mundo calibrado (base = conducción) (OK)
        #   paradas ON  + tramo_min      = ERROR (doble cómputo del tiempo quieto incrustado)
        #   paradas OFF + tramo_mov_min  = ERROR (mundo demasiado rápido: nadie dibuja las pausas)
        fuente = str(getattr(topo, "fuente_tiempo_base", "tramo_min"))
        if cfg.paradas_model and fuente != "tramo_mov_min":
            raise RuntimeError("paradas ON exige SOPTRALOC_TIEMPO_BASE=tramo_mov_min: con tramo_min "
                               "el tiempo quieto ya viene embebido y PA4/5 lo contaría dos veces")
        if not cfg.paradas_model and fuente == "tramo_mov_min":
            raise RuntimeError("tramo_mov_min con paradas OFF = mundo demasiado rápido: los modelos "
                               "de pausa no corren en ningún lado")
        self._recons = {"n": 0, "suma_base": 0.0, "suma_pausas": 0.0}
        # (después de la matriz: el artefacto solo se toca en una combinación sana)
        banda_on = os.environ.get("SOPTRALOC_BANDA_PARADAS", "") == "on"
        if banda_on and not cfg.paradas_model:
            raise RuntimeError("SOPTRALOC_BANDA_PARADAS=on exige paradas ON: la pieza 6 vive dentro de ParadasModel")
        self.paradas = (ParadasModel(rng, cargar_paradas_modelo(), deterministic=self.det,
                                     banda=cargar_banda_1_30() if banda_on else None)
                        if cfg.paradas_model else None)
        self.campo = None
        if cfg.truth == "campo":
            from .campo import cargar_campo_desde_entorno

            self.campo = cargar_campo_desde_entorno()
        elif cfg.truth != "pools":
            raise ValueError(f"truth desconocido: {cfg.truth!r} (pools | campo)")
        from .ventanas_cd import VentanasCD

        self.ventanas = VentanasCD.desde_entorno()
        self._tramos_total = 0
        self._tramos_campo = 0
        self._hub_total = 0
        self._hub_campo = 0

    # ----------------------------------------------------------- jitters por rollout
    def _jit_tramo(self, nodo: str) -> float:
        v = self._jt.get(nodo)
        if v is None:
            v = self.rng.lognormal_factor(self.esc.sigma_ruta, "jt", nodo)
            self._jt[nodo] = v
        return v

    def _jit_perm(self, nodo: str) -> float:
        v = self._jp.get(nodo)
        if v is None:
            v = self.rng.lognormal_factor(self.esc.sigma_ruta, "jp", nodo)
            self._jp[nodo] = v
        return v

    def _jit_franja(self, nodo: str, franja: str) -> float:
        k = (nodo, franja)
        v = self._jf.get(k)
        if v is None:
            v = self.rng.lognormal_factor(0.05, "jf", nodo, franja)
            self._jf[k] = v
        return v

    # ------------------------------------------------------------------ muestreo
    def _tramo_hub(self, nodo: str, franja: str, key: Tuple) -> float:
        r = self.topo.ruta(nodo)
        if r is None:
            return 0.0
        cs = self.cv_scale
        if r.emp_tramo:
            n = len(r.emp_tramo)
            x = r.emp_tramo[min(int(self.rng.u(*key, "ti") * n), n - 1)]
            x = r.tramo_mean + (x - r.tramo_mean) * cs
            x *= self.rng.lognormal_factor(self.cfg.sigma_kernel_empirico, *key, "tk")
        else:
            x = self.rng.lognormal_mean_sd(r.tramo_mean, r.tramo_sd * cs, *key, "tl")
        x = min(max(x, _MIN_TRAMO, 0.5 * r.tramo_min), 2.5 * max(r.tramo_max, 1.0))
        f = r.franja_ratio.get(franja, self.topo.franja_global.get(franja, 1.0))
        return x * f * self._jit_franja(nodo, franja) * self._jit_tramo(nodo)

    def _tramo_campo_hub(self, nodo: str, t_inicio: float, key: Tuple) -> Tuple[Optional[float], bool]:
        """Ruta dirigida hub->nodo; tambien sirve al retorno en la geometria hub-spoke."""
        if self.campo is None:
            return None, False
        origen = self.topo.nodos[HUB].pseudo
        destino = self.topo.nodos[nodo].pseudo
        muestra = self.campo.sample_between(
            origen, destino, t_inicio, self.dow, key, self.rng,
            cv_scale=self.cv_scale, deterministic=self.det,
        )
        self._hub_total += 1
        if muestra is not None:
            self._hub_campo += 1
        return muestra, muestra is not None

    def cobertura_estatica(self) -> Dict[str, float]:
        if self.campo is None:
            return {}
        hub = self.topo.nodos[HUB].pseudo
        nodos = [nid for nid in self.topo.nodos if nid != HUB]
        covered = sum(bool(self.campo.has_route(hub, self.topo.nodos[nid].pseudo)) for nid in nodos)
        return {
            "campo_nodos_total": float(len(nodos)),
            "campo_nodos_cubiertos": float(covered),
            "campo_cobertura_nodos_pct": 100.0 * covered / len(nodos) if nodos else 100.0,
            **self.campo.summary(),
        }

    def cobertura_ejecutada(self) -> Dict[str, float]:
        if self.campo is None:
            return {}
        total = self._tramos_total
        hub_total = self._hub_total
        return {
            "campo_tramos_total": float(total),
            "campo_tramos_muestreados": float(self._tramos_campo),
            "campo_tramos_fallback": float(total - self._tramos_campo),
            "campo_cobertura_tramos_pct": 100.0 * self._tramos_campo / total if total else 0.0,
            "campo_componentes_hub_total": float(hub_total),
            "campo_componentes_hub_campo": float(self._hub_campo),
            "campo_cobertura_componentes_pct": 100.0 * self._hub_campo / hub_total if hub_total else 0.0,
            **self.cobertura_estatica(),
        }

    def resumen_paradas(self) -> Dict[str, float]:
        """Minutos por pieza + control de reconstrucción (regla 3 del dictamen 28).

        `reconstruccion_tramo_delta` = (media(base+pausas) − media(tramo_min del pool)) /
        media(pool). Tolerancia pre-fijada `TOL_RECONSTRUCCION`; fuera de ella la corrida se marca
        con aviso greppable `AVISO RECONSTRUCCION_TRAMO` y se reporta con aviso.
        """
        res = self.paradas.resumen() if self.paradas is not None else {}
        n = self._recons["n"]
        ref = getattr(self.topo, "tramo_pool_media_min", None)
        if n and ref:
            delta = ((self._recons["suma_base"] + self._recons["suma_pausas"]) / n - ref) / ref
            res["reconstruccion_tramo_delta"] = round(float(delta), 4)
            if abs(delta) > TOL_RECONSTRUCCION:
                print(f"AVISO RECONSTRUCCION_TRAMO: delta {delta:+.3f} fuera de la tolerancia "
                      f"{TOL_RECONSTRUCCION} (media base+pausas vs media tramo_min del pool); "
                      "la corrida se reporta con aviso.", file=sys.stderr)
        return res

    def tramo(self, a: str, b: str, t_inicio: float, key: Tuple) -> float:
        """Min de conduccion a->b + piezas 4/5 si el modelo de paradas esta activo."""
        base = self._tramo_sin_paradas(a, b, t_inicio, key)
        extra = 0.0
        if self.paradas is not None and a != b and base > 0.0:
            extra, det = self.paradas.pausas_tramite(base, key + ("pa45",))
            if self.paradas.banda is not None:
                eb, det6 = self.paradas.banda_tramite(base, key + ("pa6",))
                extra += eb
                det = {**det, "pieza6_min": eb, "n6": det6["n"]}
            self._paradas_detalle.append(det)
        self._recons["n"] += 1
        self._recons["suma_base"] += base
        self._recons["suma_pausas"] += extra
        return base + extra

    def _tramo_sin_paradas(self, a: str, b: str, t_inicio: float, key: Tuple) -> float:
        """Minutos de conduccion a->b empezando en t_inicio (antes de factores del conductor/eventos)."""
        if a == b:
            return 0.0
        fr = franja_de(t_inicio / 60.0)
        self._tramos_total += 1
        if self.campo is not None:
            if a == HUB or b == HUB:
                nodo = b if a == HUB else a
                base_c, ok = self._tramo_campo_hub(nodo, t_inicio, key + ("h",))
                if ok:
                    self._tramos_campo += 1
                    return max(_MIN_TRAMO, float(base_c) * self.f_dia)
                base = self._tramo_hub(nodo, fr, key + ("h",)) if not self.det else self.nominal.tramo(a, b, fr, "med")[0]
            else:
                ca, oka = self._tramo_campo_hub(a, t_inicio, key + ("a",))
                cb, okb = self._tramo_campo_hub(b, t_inicio, key + ("b",))
                if oka and okb:
                    self._tramos_campo += 1
                    return max(_MIN_TRAMO, self.cfg.detour * (float(ca) + float(cb)) * self.f_dia)
                if self.det:
                    base = self.nominal.tramo(a, b, fr, "med")[0]
                else:
                    ta = float(ca) if oka else self._tramo_hub(a, fr, key + ("a",))
                    tb = float(cb) if okb else self._tramo_hub(b, fr, key + ("b",))
                    base = self.cfg.detour * (ta + tb)
            return max(_MIN_TRAMO, base * self.f_dia)
        if self.det:
            return max(_MIN_TRAMO, self.nominal.tramo(a, b, fr, "med")[0])
        if a == HUB or b == HUB:
            base = self._tramo_hub(b if a == HUB else a, fr, key + ("h",))
        else:
            base = self.cfg.detour * (
                self._tramo_hub(a, fr, key + ("a",)) + self._tramo_hub(b, fr, key + ("b",))
            )
        return max(_MIN_TRAMO, base * self.f_dia)

    def _aplicar_ventanas(self, nodo: str, t_inicio: float, base: float, key: Tuple) -> float:
        if self.ventanas is None:
            return base
        return self.ventanas.aplicar(
            self.topo.nodos[nodo].pseudo, t_inicio, base, key, self.rng, deterministic=self.det
        )

    def dwell(self, nodo: str, t_inicio: float, key: Tuple) -> float:
        """Minutos de permanencia en el nodo (la fuente de error grande: CV ~0,6)."""
        if self.paradas is not None:
            # Piezas 1+2: el total se reconstruye desde las rachas medidas. Los jitters f_dwell/jp
            # NO aplican al total de piezas (la dispersion vive dentro de los pools empiricos);
            # las ventanas de CD siguen mandando encima. Declared en paradas_modelo_v1.json.
            base, det = self.paradas.estadia_en_predio(nodo, key + ("pa12",))
            self._paradas_detalle.append(det)
            return self._aplicar_ventanas(nodo, t_inicio, base, key)
        r = self.topo.ruta(nodo)
        if r is None:
            return 0.0
        if self.det:
            base = self.nominal.dwell(nodo, "med")[0]
            return self._aplicar_ventanas(nodo, t_inicio, base, key)
        cs = self.cv_scale
        if r.emp_perm:
            n = len(r.emp_perm)
            x = r.emp_perm[min(int(self.rng.u(*key, "pi") * n), n - 1)]
            x = r.perm_mean + (x - r.perm_mean) * cs
            x *= self.rng.lognormal_factor(self.cfg.sigma_kernel_empirico, *key, "pk")
        else:
            x = self.rng.lognormal_mean_sd(r.perm_mean, r.perm_sd * cs, *key, "pl")
        x = min(max(x, 1.0, 0.5 * r.perm_min), 2.5 * max(r.perm_max, 1.0))
        base = x * self._jit_perm(nodo) * self.f_dwell
        return self._aplicar_ventanas(nodo, t_inicio, base, key)
