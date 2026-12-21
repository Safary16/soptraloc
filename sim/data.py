"""Carga de datos reales -> estructuras del simulador. TODO el PII pasa por anon.py.

Fuentes (copia durable privada, fuera del repo):
* servicios (298 bi-tramo de marzo, CONTIENE PII): cada registro se pasa por
  `Anon.anonymize_service` ANTES de entrar al modelo. Del registro crudo solo se conserva el
  pseudonimo; el unico uso transitorio de un valor crudo es el emparejamiento difuso
  destino-del-servicio -> ruta GPS (`_match_cd`), en memoria y descartado de inmediato.
* tiempos por ruta (`gps_tiempos.json`): media/desv/mediana/p90 de tramo y de permanencia en CD,
  y razon por franja horaria. Los NOMBRES de origen/destino (clientes/CD) se reemplazan por ids
  del simulador (HUB, T01.., C01..); el pseudonimo `anon.pseudonym_cd` queda solo como atributo
  de auditoria.
* viajes reales (`gps_tiempos_viajes.csv`): se leen SOLO las columnas numericas necesarias
  (ruta, tramo_min, permanencia_min). Las columnas imei / patente / vehiculo NO se retienen.

El resultado (`Datos`) no contiene ningun valor crudo identificable.
"""

from __future__ import annotations

import csv
import json
import math
import os
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from . import anon_bridge

# Nombres de archivo por defecto dentro del directorio de datos privado.
ARCHIVO_SERVICIOS = os.environ.get("SOPTRALOC_SIM_SERVICIOS", "servicios_bitramo.json")
ARCHIVO_RUTAS = "gps_tiempos.json"
ARCHIVO_VIAJES = "gps_tiempos_viajes.csv"
ENV_DATA_DIR = "SOPTRALOC_SIM_DATA_DIR"
DATA_DIR_PROPIO = Path.home() / "Proyectos" / "soptraloc-arch-privado" / "soptraloc_arch"

HUB = "HUB"
FRANJAS = ("noche_22-06", "punta_am_06-10", "valle_10-16", "punta_pm_16-22")

Par = Tuple[str, str]  # (patente_pseudo, conductor_pseudo): un "camion logico"


def franja_de(hora: float) -> str:
    h = hora % 24.0
    if h < 6.0 or h >= 22.0:
        return FRANJAS[0]
    if h < 10.0:
        return FRANJAS[1]
    if h < 16.0:
        return FRANJAS[2]
    return FRANJAS[3]


# ---------------------------------------------------------------------------------------
# Estructuras
# ---------------------------------------------------------------------------------------
@dataclass(frozen=True)
class RutaStats:
    ruta_id: str
    origen: str
    destino: str
    tipo_destino: str
    n_obs: int
    tramo_mean: float
    tramo_sd: float
    tramo_med: float
    tramo_p90: float
    tramo_min: float
    tramo_max: float
    perm_mean: float
    perm_sd: float
    perm_med: float
    perm_p90: float
    perm_min: float
    perm_max: float
    franja_ratio: Mapping[str, float] = field(default_factory=dict)
    emp_tramo: Tuple[float, ...] = ()
    emp_perm: Tuple[float, ...] = ()


@dataclass(frozen=True)
class Nodo:
    id: str
    tipo: str  # 'hub' | 'terminal' | 'cd'
    ruta: Optional[RutaStats]  # ruta hub->nodo (None para el hub)
    pseudo: str = ""  # anon.pseudonym_cd del nombre real (solo auditoria)


@dataclass
class Topologia:
    nodos: Dict[str, Nodo]
    terminales: Tuple[str, ...]
    cds: Tuple[str, ...]
    cd_servicio: str
    franja_global: Dict[str, float]

    def ruta(self, nodo: str) -> Optional[RutaStats]:
        return self.nodos[nodo].ruta


@dataclass(frozen=True)
class ServicioAnon:
    contenedor: str  # pseudonimo CNT-...
    destino: str  # pseudonimo CD-...
    fecha: str  # YYYY-MM-DD
    dow: int
    par_t1: Par
    par_t2: Optional[Par]
    orden: int


@dataclass
class Datos:
    topologia: Topologia
    dias: Dict[str, List[ServicioAnon]]
    pool_pares: List[Par]
    meta: Dict[str, object]

    def dias_validos(self, min_servicios: int) -> List[str]:
        return sorted(d for d, s in self.dias.items() if len(s) >= min_servicios)


# ---------------------------------------------------------------------------------------
# Utilidades de parseo
# ---------------------------------------------------------------------------------------
def _num(x, default: Optional[float] = None) -> Optional[float]:
    if x is None:
        return default
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def _tokens(s: str) -> List[str]:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return [t for t in re.split(r"[^a-z0-9]+", s) if len(t) >= 2]


def _match_cd(destino_raw: str, candidatos: Sequence[Tuple[str, str, int]]) -> Tuple[Optional[str], float]:
    """Empareja el destino de los servicios con una ruta GPS a CD por tokens ponderados por IDF.

    Generico (sin nombres de negocio en el codigo): exige al menos un token RARO en comun
    (aparece en <= max(2, 3 %) de los destinos), para que tokens comunes como "cd" no bastan.
    `candidatos`: (node_id, nombre_destino_gps, n_obs). Devuelve (node_id | None, score).
    """
    docs = [set(_tokens(nombre)) for _, nombre, _ in candidatos]
    n = len(docs)
    df = Counter(t for d in docs for t in d)
    raro = max(2, int(0.03 * n))
    q = set(_tokens(destino_raw))
    mejor: Optional[Tuple[float, int, str]] = None
    for (nid, _nombre, nobs), d in zip(candidatos, docs):
        comunes = q & d
        if not any(df[t] <= raro for t in comunes):
            continue
        score = sum(math.log((n + 1) / (df[t] + 1)) + 1.0 for t in comunes)
        cand = (score, nobs, nid)
        if mejor is None or (cand[0], cand[1]) > (mejor[0], mejor[1]):
            mejor = cand
    if mejor is None:
        return None, 0.0
    return mejor[2], float(mejor[0])


# ---------------------------------------------------------------------------------------
# Rutas (JSON) + viajes (CSV) -> topologia hub-and-spoke
# ---------------------------------------------------------------------------------------
def _ruta_stats(rid: str, origen_id: str, destino_id: str, v: Mapping) -> RutaStats:
    tm = _num(v.get("media_tramo_min"), 0.0) or 0.0
    ts = _num(v.get("desv_tramo_min"))
    if ts is None:
        cv = _num(v.get("cv_tramo"))
        ts = cv * tm if cv is not None else 0.25 * tm
    pm = _num(v.get("media_permanencia_cd_min"), 0.0) or 0.0
    ps = _num(v.get("desv_permanencia_min"))
    if ps is None:
        ps = 0.6 * pm
    fr: Dict[str, float] = {}
    for fk, fv in (v.get("tramo_por_franja") or {}).items():
        n = int(_num((fv or {}).get("n"), 0) or 0)
        m = _num((fv or {}).get("media_min"))
        if fk in FRANJAS and n >= 5 and m is not None and tm > 1.0:
            fr[fk] = min(2.5, max(0.5, m / tm))
    return RutaStats(
        ruta_id=rid,
        origen=origen_id,
        destino=destino_id,
        tipo_destino=str(v.get("tipo_destino") or ""),
        n_obs=int(_num(v.get("n_obs"), 0) or 0),
        tramo_mean=tm,
        tramo_sd=max(0.0, ts),
        tramo_med=_num(v.get("mediana_tramo_min"), tm) or tm,
        tramo_p90=_num(v.get("p90_tramo_min"), tm + 1.28 * ts) or tm,
        tramo_min=_num(v.get("min_tramo_min"), 0.0) or 0.0,
        tramo_max=_num(v.get("max_tramo_min"), tm * 3.0) or tm * 3.0,
        perm_mean=pm,
        perm_sd=max(0.0, ps),
        perm_med=_num(v.get("mediana_permanencia_cd_min"), pm) or pm,
        perm_p90=_num(v.get("p90_permanencia_cd_min"), pm + 1.28 * ps) or pm,
        perm_min=_num(v.get("min_permanencia_min"), 0.0) or 0.0,
        perm_max=_num(v.get("max_permanencia_min"), pm * 4.0) or pm * 4.0,
        franja_ratio=fr,
    )


def _leer_pools_csv(path: Path, claves_ruta: Mapping[str, str], n_min: int,
                    col_tramo: str = "tramo_min", filtro_dev: bool = False,
                    ) -> Tuple[Dict[str, Tuple[List[float], List[float]]], int, Dict[str, object]]:
    """Lee ruta/<tiempo base>/permanencia_min. Devuelve (pools, n_filas, info).

    MATRIZ de coherencia (dictamen 29): UNA sola columna de tiempo por carga (`col_tramo` =
    'tramo_min' | 'tramo_mov_min'), nada de mezclar en silencio. `filtro_dev=True` (modo mov)
    re-agrega los PARÁMETROS solo con el corpus de desarrollo 2026-12-01..09 (vaso 2: la columna
    cruda de 32 días es activo vaso 1, pero el emp/stats por ruta no absorbe el held-out —
    `emp_fuente_dias = dev`). Filas con la columna de tiempo vacía se DESCUENTAN y se cuentan en
    `sin_medida`: jamás se imputan (hueco declarado). `info['tramo_min_media']` = referencia del
    control de reconstrucción (siempre sobre la columna clásica)."""
    pools: Dict[str, Tuple[List[float], List[float]]] = {}
    n_filas = 0
    en_dev = 0
    sin_medida = 0
    suma_ref = 0.0
    n_ref = 0
    suma_col = 0.0
    n_col = 0
    with open(path, newline="", encoding="utf-8") as fh:
        rd = csv.reader(fh)
        header = next(rd)
        try:
            i_ruta, i_tr, i_pm = header.index("ruta"), header.index(col_tramo), header.index("permanencia_min")
        except ValueError as exc:
            raise ValueError(f"el CSV de viajes no tiene las columnas ruta/{col_tramo}/permanencia_min") from exc
        i_ref = header.index("tramo_min")
        i_fecha = header.index("salida_origen") if filtro_dev else -1
        for row in rd:
            n_filas += 1
            clave = row[i_ruta]
            ref = _num(row[i_ref])
            if ref is not None:
                suma_col += ref        # media de la columna TODA (externa, solo etiquetada)
                n_col += 1
            if clave not in claves_ruta:
                continue
            if filtro_dev:
                if not ("2026-12-01" <= row[i_fecha][:10] <= "2026-12-09"):
                    continue
                en_dev += 1
            celda = row[i_tr].strip() if i_tr < len(row) else ""
            if not celda:
                sin_medida += 1
                continue          # hueco declarado: jamás se rellena
            tr, pm = _num(celda), _num(row[i_pm])
            lst = pools.setdefault(clave, ([], []))
            if tr is not None:
                lst[0].append(tr)
            if pm is not None:
                lst[1].append(pm)
            # AJUSTE dictamen 31: la referencia del centinela se acumula DESPUÉS de los filtros
            # (mismas rutas del mundo + ventana dev en modo mov) = ref y salida miden LO MISMO.
            # Antes estaba antes de los `continue` y comparaba poblaciones distintas: la trampa de
            # población en el centinela hacía que avisara de más o tapara deriva real.
            if ref is not None:
                suma_ref += ref
                n_ref += 1
    info = {"sin_medida": sin_medida, "en_ventana_dev": en_dev,
            "tramo_min_media": (suma_ref / n_ref if n_ref else None),
            "tramo_min_media_columna": (suma_col / n_col if n_col else None)}
    return pools, n_filas, info


def _stats_tramo(rs: RutaStats, vals: List[float]) -> RutaStats:
    """Estadísticas de tramo RE-AGREGADAS desde la columna de tiempo de la carga (anti-mixto).

    En modo `tramo_mov_min` el JSON de la tabla también trae el tiempo quieto incrustado (es lo que
    P-DOBLE confirmó), así que media/desv(muestra)/mediana/p90/min/max salen de LO MEDIDO en la
    misma columna de tiempo que alimenta el pool. Unidades: min. `n_obs`/permanencias/franjas se
    conservan tal cual.
    """
    import statistics as st
    xs = sorted(float(x) for x in vals)
    n = len(xs)
    return RutaStats(**{**rs.__dict__,
                        "tramo_mean": sum(xs) / n,
                        "tramo_sd": st.stdev(xs) if n > 1 else 0.0,
                        "tramo_med": float(st.median(xs)),
                        "tramo_p90": xs[min(n - 1, int(0.9 * n))],
                        "tramo_min": xs[0], "tramo_max": xs[-1]})


def cargar_rutas(
    rutas_path: Path, viajes_path: Optional[Path], mod, anon, n_min_emp: int = 30,
    tiempo_base: str = "tramo_min",
) -> Tuple[Topologia, Dict[str, object], List[Tuple[str, str, int]]]:
    """Construye la topologia hub-and-spoke.

    Devuelve (topologia, meta, candidatos_cd) donde candidatos_cd = [(node_id, nombre_destino_gps_CRUDO,
    n_obs)] es TRANSITORIO: solo sirve para emparejar el CD de los servicios y lo descarta el llamador.
    """
    raw = json.loads(Path(rutas_path).read_text(encoding="utf-8"))
    claves = list(raw.keys())
    cuenta_orig = Counter(v.get("origen") for v in raw.values())
    primero = {}
    for i, v in enumerate(raw.values()):
        primero.setdefault(v.get("origen"), i)
    hub_name = max(cuenta_orig, key=lambda o: (cuenta_orig[o], -primero[o]))

    hub_rutas = [(k, v) for k, v in raw.items() if v.get("origen") == hub_name]
    terminales = [(k, v) for k, v in hub_rutas if v.get("tipo_destino") == "deposito_terminal"]
    cds = [(k, v) for k, v in hub_rutas if v.get("tipo_destino") == "cd_cliente"]
    orden = lambda kv: (-(int(_num(kv[1].get("n_obs"), 0) or 0)), claves.index(kv[0]))  # noqa: E731
    terminales.sort(key=orden)
    cds.sort(key=orden)

    pools: Dict[str, Tuple[List[float], List[float]]] = {}
    n_viajes = 0
    sin_base: List[str] = []          # rutas sin medida mov: FUERA del mundo ON (se declara)
    info_pools: Dict[str, object] = {}
    if viajes_path is not None and Path(viajes_path).exists():
        pools, n_viajes, info_pools = _leer_pools_csv(
            Path(viajes_path), {k: "" for k, _ in hub_rutas}, n_min_emp,
            col_tramo=tiempo_base, filtro_dev=(tiempo_base == "tramo_mov_min"))

    nodos: Dict[str, Nodo] = {HUB: Nodo(HUB, "hub", None, anon.pseudonym_cd(hub_name))}
    n_pool = 0

    def _registrar(prefijo: str, tipo: str, lista) -> List[str]:
        nonlocal n_pool
        ids = []
        for i, (k, v) in enumerate(lista, start=1):
            nid = f"{prefijo}{i:02d}"
            rs = _ruta_stats(f"R_{nid}", HUB, nid, v)
            tr, pm = pools.get(k, ([], []))
            if tiempo_base == "tramo_mov_min":
                # anti-mixto: en modo mov TODO el tiempo base sale de la columna mov (el JSON
                # tambien trae quieto incrustado = P-DOBLE). Ruta sin medida mov => FUERA del
                # mundo ON (dictamen 29); se lista en huecos_tramo_mov_min, jamas se rellena.
                if not tr:
                    sin_base.append(anon.pseudonym_cd(str(v.get("destino"))))
                    continue
                rs = _stats_tramo(rs, tr)
            # recorte a los extremos LIMPIOS de la tabla (el JSON ya excluyo outliers)
            tr = [x for x in tr if rs.tramo_min - 1e-6 <= x <= rs.tramo_max + 1e-6]
            pm = [x for x in pm if rs.perm_min - 1e-6 <= x <= rs.perm_max + 1e-6]
            emp_t = tuple(tr) if len(tr) >= n_min_emp else ()
            emp_p = tuple(pm) if len(pm) >= n_min_emp else ()
            if emp_t or emp_p:
                n_pool += 1
                rs = RutaStats(**{**rs.__dict__, "emp_tramo": emp_t, "emp_perm": emp_p})
            nodos[nid] = Nodo(nid, tipo, rs, anon.pseudonym_cd(str(v.get("destino"))))
            ids.append(nid)
        return ids

    ids_t = _registrar("T", "terminal", terminales)
    ids_c = _registrar("C", "cd", cds)

    # razon de franja global (ponderada por n) como respaldo para rutas sin dato de franja
    acum: Dict[str, List[float]] = {f: [0.0, 0.0] for f in FRANJAS}
    for nd in nodos.values():
        if nd.ruta is None:
            continue
        for f, r in nd.ruta.franja_ratio.items():
            w = float(nd.ruta.n_obs)
            acum[f][0] += r * w
            acum[f][1] += w
    franja_global = {f: (a[0] / a[1] if a[1] > 0 else 1.0) for f, a in acum.items()}

    # nombres de destino de CD (crudos, TRANSITORIOS) para el emparejamiento difuso
    cand = [(nid, str(v.get("destino")), int(_num(v.get("n_obs"), 0) or 0)) for nid, (k, v) in zip(ids_c, cds)]

    topo = Topologia(
        nodos=nodos,
        terminales=tuple(ids_t),
        cds=tuple(ids_c),
        cd_servicio=ids_c[0] if ids_c else "",
        franja_global=franja_global,
    )
    meta: Dict[str, object] = {
        "n_rutas_json": len(raw),
        "n_rutas_hub": len(hub_rutas),
        "n_rutas_no_hub_sin_usar": len(raw) - len(hub_rutas),
        "n_terminales": len(ids_t),
        "n_cds": len(ids_c),
        "n_viajes_csv": n_viajes,
        "n_rutas_con_pool_empirico": n_pool,
        "n_obs_hub": sum(nd.ruta.n_obs for nd in nodos.values() if nd.ruta),
    }
    meta["fuente_tiempo_base"] = tiempo_base
    meta["emp_fuente_dias"] = ("dev 2026-12-01..09" if tiempo_base == "tramo_mov_min" else "historico")
    meta["huecos_tramo_mov_min"] = sin_base
    meta["sin_medida_tramo_mov_min"] = info_pools.get("sin_medida", 0)
    meta["viajes_en_ventana_dev"] = info_pools.get("en_ventana_dev", 0)
    topo.fuente_tiempo_base = tiempo_base        # Topologia es dataclass mutable
    topo.tramo_pool_media_min = info_pools.get("tramo_min_media")   # ref. reconstruccion
    return topo, meta, cand


# ---------------------------------------------------------------------------------------
# Servicios (JSON con PII) -> anonimizados
# ---------------------------------------------------------------------------------------
def cargar_servicios(servicios_path: Path, mod, anon) -> Tuple[Dict[str, List[ServicioAnon]], List[Par], str]:
    """Pasa CADA registro por Anon.anonymize_service. Devuelve (dias, pool_pares, destino_raw_mas_comun).

    `destino_raw_mas_comun` es el unico valor crudo que sale de aqui y SOLO se usa en memoria para
    emparejar el CD con una ruta GPS (ver `cargar_datos`); nunca se persiste.
    """
    registros = json.loads(Path(servicios_path).read_text(encoding="utf-8"))
    A = mod.Anon
    dias: Dict[str, List[ServicioAnon]] = {}
    pool: List[Par] = []
    vistos = set()
    destinos = Counter()

    def _par(t: Mapping) -> Optional[Par]:
        a = A.anonymize_service(
            {"conductor": t.get("conductor"), "rut": t.get("rut"), "patente": t.get("patente")}, anon
        )
        if "conductor_pseudo" in a and "patente_pseudo" in a:
            return (a["patente_pseudo"], a["conductor_pseudo"])
        return None

    for orden, r in enumerate(registros):
        base = A.anonymize_service(
            {"contenedor": r.get("contenedor"), "destino": r.get("destino"), "fecha": r.get("fecha")}, anon
        )
        destinos[str(r.get("destino") or "")] += 1
        p1 = _par(r.get("tramo1_retira_region") or {})
        p2 = _par(r.get("tramo2_entrega_cd") or {})
        if p1 is None:
            continue  # sin camion de retiro no hay servicio utilizable
        fecha = str(base.get("fecha") or "")[:10]
        try:
            dow = datetime.strptime(fecha, "%Y-%m-%d").weekday()
        except ValueError:
            continue
        for p in (p1, p2):
            if p is not None and p not in vistos:
                vistos.add(p)
                pool.append(p)
        dias.setdefault(fecha, []).append(
            ServicioAnon(
                contenedor=str(base.get("contenedor_pseudo", "")),
                destino=str(base.get("destino_pseudo", "")),
                fecha=fecha,
                dow=dow,
                par_t1=p1,
                par_t2=p2,
                orden=orden,
            )
        )
    destino_raw = destinos.most_common(1)[0][0] if destinos else ""
    return dias, pool, destino_raw


# ---------------------------------------------------------------------------------------
# Punto de entrada
# ---------------------------------------------------------------------------------------
def resolver_data_dir(data_dir: Optional[str | Path] = None) -> Path:
    import os

    if data_dir:
        return Path(data_dir).expanduser()
    env = os.environ.get(ENV_DATA_DIR)
    if env:
        return Path(env).expanduser()
    return DATA_DIR_PROPIO


def cargar_datos(
    data_dir: Optional[str | Path] = None,
    *,
    servicios: Optional[str | Path] = None,
    rutas: Optional[str | Path] = None,
    viajes: Optional[str | Path] = None,
    n_min_emp: int = 30,
    permitir_fallback_cd: bool = False,
    tiempo_base: Optional[str] = None,
) -> Datos:
    """Carga datos anonimizados; un CD sin match falla salvo fallback explícito y unívoco."""
    tiempo_base = tiempo_base or os.environ.get("SOPTRALOC_TIEMPO_BASE") or "tramo_min"
    if tiempo_base not in ("tramo_min", "tramo_mov_min"):
        raise ValueError(f"SOPTRALOC_TIEMPO_BASE desconocido: {tiempo_base!r} "
                         "(valores: tramo_min | tramo_mov_min)")
    base = resolver_data_dir(data_dir)
    sp = Path(servicios) if servicios else base / ARCHIVO_SERVICIOS
    rp = Path(rutas) if rutas else base / ARCHIVO_RUTAS
    vp = Path(viajes) if viajes else base / ARCHIVO_VIAJES
    for p in (sp, rp):
        if not p.exists():
            raise FileNotFoundError(f"falta el archivo de datos: {p.name} (directorio {p.parent})")

    mod, anon = anon_bridge.make_anon()
    topo, meta, cand = cargar_rutas(rp, vp if vp.exists() else None, mod, anon, n_min_emp, tiempo_base)
    dias, pool, destino_raw = cargar_servicios(sp, mod, anon)

    # destino de los servicios -> nodo CD (uso transitorio del valor crudo, descartado al salir)
    nid, score = _match_cd(destino_raw, cand) if cand else (None, 0.0)
    if nid is not None:
        topo.cd_servicio = nid
        meta["cd_servicio_emparejado"] = True
        meta["cd_servicio_score"] = round(score, 3)
        meta["cd_servicio_fallback"] = False
    elif permitir_fallback_cd and len(topo.cds) == 1:
        topo.cd_servicio = topo.cds[0]
        meta["cd_servicio_emparejado"] = False
        meta["cd_servicio_score"] = 0.0
        meta["cd_servicio_fallback"] = True
    else:
        raise ValueError(
            "CD operativo sin ruta coincidente; el fallback requiere opción explícita y un único candidato"
        )
    del destino_raw, cand

    meta.update(
        {
            "n_servicios": sum(len(v) for v in dias.values()),
            "n_dias": len(dias),
            "n_pares_pool": len(pool),
            "servicios_por_dia": sorted(len(v) for v in dias.values()),
        }
    )
    return Datos(topologia=topo, dias=dias, pool_pares=pool, meta=meta)
