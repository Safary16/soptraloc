"""Mundo del simulador construido sobre lugares y rutas OBSERVADAS en el GPS (D4 / diseño C).

Condición de Safari (20-12): este módulo se construye, pero NO se enchufa a `env`/`radar` hasta que
él revise el diseño (`reportes/diseno_mundo_gps.md`). Por eso:

* está **APAGADO en repo limpio**: sin `SOPTRALOC_MUNDO_GPS` explícito, nada lo llama;
* no toca `sim/env.py`, el reward, `dwell()`, ni los umbrales del gate;
* el puente de 90 nodos de `scenarios.py` queda como baseline vigente, no se borra.

Qué produce
-----------
`cargar_mundo_gps()` entrega el MISMO contrato `Datos` que construye `sim/data.py` (topología, días,
pool de asignación, meta), para que `scenarios.generar_mundo()` y el radar lo consuman sin cambios.

Tres decisiones de diseño que son reglas, no preferencias
---------------------------------------------------------
1. **La identidad del nodo es la geocerca.** `dia_real_*.json` ya trae `lugar = LUG-<sha del _id de
   geocerca>`: es el único vocabulario estable entre el GPS y el mapa. Los `L01..L224` de
   `mapa_lugares.parquet` NO comparten vocabulario, así que no se mezclan a la fuerza: si no hay
   puente real, el par queda como hueco.
2. **Cero geometría inventada.** Un par sin traza observada es T3 y **no es asignable**: levanta
   `ValueError`. Está prohibido componer dos saltos o tirar una recta; ese `interp` es el que produce
   el 85-100 % del error de rumbo (medido 20-12).
3. **Los TRES denominadores van en el meta, siempre.** Nunca se publica el favorable aislado.

Anonimización
-------------
Los nombres y direcciones reales del tenant viven **solo** en `lugares_a_geocerca_PRIVADO.csv`
(0600, fuera del repo). Lo que sale de acá son seudónimos `P-<sha1(gid)[:12]>` y coordenadas.
"""

from __future__ import annotations

import hashlib
import json
import os
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .data import HUB, Datos, Nodo, RutaStats, ServicioAnon, Topologia, cargar_datos

ENV_ACTIVA = "SOPTRALOC_MUNDO_GPS"
ENV_CAMPO = "SOPTRALOC_CAMPO_DIR"      # OJO: esa la usa `sim/campo.py` para el modelo de velocidades
ENV_DIAS = "SOPTRALOC_DIA_REAL_DIR"    # de aca salen los dias medidos (`dia_real_*.json`)

PRIV = Path.home() / "Proyectos" / "soptraloc-arch-privado"
GEOCERCAS_CACHE = Path.home() / ".cache" / "dt_geofences_full.json"

# Estratos de geometría (definiciones declaradas en el diseño C; se publican SIEMPRE)
T1_MIN_TRAVESIAS = 3          # >= 3 trazas del mismo par: geometría con dispersión medida
MIN_ESTANCIA_MIN = 5.0        # coherente con el anclaje de dia_real
DIAGONAL_MAX_KM = 1.5         # "predio" y no corredor de transito (criterio declarado)
HORA_BASE = timezone.utc      # los ts de dia_real son epoch UTC; el sim trabaja en minutos

# Techos NUMERICOS de QC (condicion C3 del review de Safari, dictamen 6). Son techos de ESTE
# modulo para PUBLICAR el mundo, no umbrales del gate R-0 (esos son de Safari y no se tocan aqui).
# Medidos sobre el corpus: paradas de segunda clase 4,9 % (9 dias) / 9,3 % (32 dias); predios no
# asignables 61 % (10 dias, por el `hueco_de_asignacion` hub-centrico). Los techos van un escalon
# arriba de lo medido para que detecten degradacion del mundo, no para que disfracen el hueco.
# Propuesta de Flaco; la ratificacion final es de Safari.
SEGUNDA_CLASE_MAX = 0.20      # fraccion de paradas en lugares SIN geocerca
NO_ASIGNABLE_MAX = 0.80       # fraccion de predios vistos que no llegan al mundo
# Mundo ralo PERO honesto: declarable, jamas invisible. Solo cubre techos de publicacion; la
# geometria inventada sigue siendo ValueError con cualquier bandera puesta.
ENV_DEMOSTRACION = "SOPTRALOC_MUNDO_GPS_DEMOSTRACION"

# Corpus de desarrollo para el VASO 2 (parametros). Son los 9 dias con los que se construyo la
# muestra original; el resto del barrido es held-out. OJO con las palabras: estos dias YA son
# diciembre, la linea no es diciembre/no-diciembre sino desarrollo/nuevos (fallo Safari 20-12).
DEFAULT_DIAS_PARAMETRO = tuple(f"2026-12-{d:02d}" for d in range(1, 10))

Par = Tuple[str, str]


class MundoGPSInvalido(ValueError):
    """Geometría inventada, nodo sin predio, o QC que no se sostiene. Nunca se advierte: se rechaza."""


def pseudo_predio(gid: str) -> str:
    """Identidad anonima y estable del predio, **la misma** que usa `21_dia_real.py`.

    Importa que coincidan: si el nodo del sim se llama distinto que el lugar del GPS, el gate no puede
    comparar "estoy dentro del predio" lado a lado (esa es la poblacion comparable que pacto Safari).
    Regla verificada en el codigo fuente: sha256("geo:<gid>") truncado a 10 hex, prefijo `LUG-`.
    """
    if not gid or not str(gid).strip():
        raise MundoGPSInvalido("no se puede seudonimizar un predio sin gid de geocerca")
    return "LUG-" + hashlib.sha256(f"geo:{gid}".encode("utf-8")).hexdigest()[:10]


def _decodificar_polyline(poly: str) -> List[Tuple[float, float]]:
    """Polyline codificado estilo Google (lat primero, deltas zigzag+varint) -> [(lat, lng), ...].

    Validacion dura obligatoria: si el ancla verificada del cliente no cae dentro de su poligono, el
    decodificador esta roto y NINGUN numero de cobertura vale (a mi me dio 0/224 falsamente vacio).
    """
    if not poly:
        return []
    s = str(poly)
    pts: List[Tuple[float, float]] = []
    lat = lng = 0
    i = 0
    n = len(s)
    while i < n:
        for eje in (0, 1):
            shift = 0
            resultado = 0
            while True:
                if i >= n:
                    return pts
                b = ord(s[i]) - 63
                i += 1
                resultado |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            delta = ~(resultado >> 1) if (resultado & 1) else (resultado >> 1)
            if eje == 0:
                lat += delta
            else:
                lng += delta
        pts.append((lat * 1e-5, lng * 1e-5))
    return pts


def _diagonal_km(pts: List[Tuple[float, float]]) -> float:
    import math

    las = [p[0] for p in pts]
    lns = [p[1] for p in pts]
    dlat = (max(las) - min(las)) * 111.32
    dlng = (max(lns) - min(lns)) * 111.32 * math.cos(math.radians(sum(las) / len(las)))
    return (dlat**2 + dlng**2) ** 0.5


def cargar_predios(geocercas: Path = GEOCERCAS_CACHE, diagonal_max_km: float = DIAGONAL_MAX_KM) -> Dict[str, dict]:
    """gid de geocerca -> {pseudo, pts, bbox}. Excluye corredores de transito por diagonal.

    Si entre las geocercas no esta la del predio base del cliente (validacion dura), rechaza: sin
    esa no hay forma de saber si el decodificador esta bien.
    """
    if not Path(geocercas).exists():
        raise MundoGPSInvalido(f"no hay cache de geocercas en {geocercas}: el mundo GPS no se inventa")
    datos = json.loads(Path(geocercas).read_text())
    items = datos.get("items", datos if isinstance(datos, list) else [])
    predios: Dict[str, dict] = {}
    for it in items:
        pts = _decodificar_polyline(it.get("polyline") or "")
        if len(pts) < 3:
            continue
        if _diagonal_km(pts) > diagonal_max_km:
            continue  # corredor de transito: no es un predio
        gid = str(it.get("_id") or it.get("id") or "").strip()
        if not gid:
            continue
        las = [p[0] for p in pts]
        lns = [p[1] for p in pts]
        predios[gid] = {
            "pseudo": pseudo_predio(gid),
            "pts": pts,
            "bbox": (min(las), max(las), min(lns), max(lns)),
            "lat": sum(las) / len(las),
            "lng": sum(lns) / len(lns),
            "diagonal_km": _diagonal_km(pts),
        }
    if not predios:
        raise MundoGPSInvalido("cache de geocercas presente pero no decodifico NINGUN poligono util")
    return predios


# --------------------------------------------------------------------------------------- mundo
@dataclass
class AristaGPS:
    origen: str
    destino: str
    travesias: int            # MUNDO: cuantas veces se viajo (todos los dias)
    min_med: float            # PARAMETRO: mediana SOLO del corpus de desarrollo
    km_med: float             # MUNDO: longitud observada
    estrato: str          # 'T1' | 'T2'
    dispersion_min: float = 0.0
    puntos_polilinea: int = 0
    n_dev: int = 0            # travesias que entraron en la estimacion del tiempo
    sin_parametro_dev: bool = False   # True => el par solo se vio en dias held-out
    # GEOMETRIA MATERIALIZADA (OPCION A, dictamen 9 de Safari): centros de las celdas h3 que la
    # flota piso realmente en ESTA direccion, en el orden en que las piso. Vacio = el par no tiene
    # camino medido: en modo mundo GPS no es dibujable (el radar levanta ValueError, nunca recta).
    celdas: List[Tuple[float, float]] = field(default_factory=list)
    n_celdas: int = 0


@dataclass
class MundoGPS:
    """El mundo observado: nodos=predios, aristas=pares viajados, dia=forma medida."""

    topologia: Topologia
    dias: Dict[str, List[ServicioAnon]]
    pool_pares: List[Par]
    aristas: Dict[Tuple[str, str], AristaGPS]
    meta: Dict[str, object] = field(default_factory=dict)

    @property
    def datos(self) -> Datos:
        return Datos(
            topologia=self.topologia,
            dias=self.dias,
            pool_pares=self.pool_pares,
            meta=dict(self.meta),
        )

    def geometria(self, origen: str, destino: str) -> AristaGPS:
        """Hechos del par (travesias, longitud, tiempo). Acepta el sentido inverso: el TIEMNO de un
        tramo se comporta simetrico y esa es la unica razon.

        Para DIBUJAR no: `geometria()` no sirve, hay que pedir `celdas_de()`, que exige la direccion
        exacta. Confundir las dos es como invertir un mapa.
        """
        a = self.aristas.get((origen, destino)) or self.aristas.get((destino, origen))
        if a is None:
            raise MundoGPSInvalido(
                f"par {origen}->{destino} no tiene traza observada (estrato T3). Componer dos saltos "
                "o tirar una recta esta prohibido: reportar el hueco."
            )
        return a

    def celdas_de(self, origen: str, destino: str) -> List[Tuple[float, float]]:
        """Camino MEDIDO de este par en ESTA direccion. Sin secuencia => ValueError, no recta.

        Condicion (b) del dictamen 9: en modo mundo GPS el radar no tiene fallback sintetico. La
        secuencia del sentido contrario NO sirve de respaldo: invertir una ruta observada es
        geometria inventada con mejor cara.
        """
        a = self.aristas.get((origen, destino))
        if a is None or not a.celdas:
            raise MundoGPSInvalido(
                f"par {origen}->{destino} sin celdas materializadas: prohibido dibujar una recta entre "
                "anclas o invertir la secuencia del otro sentido. Retirar el servicio o construir el "
                "camino con travesias observadas de esta direccion."
            )
        return a.celdas


def _estabilidad_por_arista(crudos: Dict[Tuple[str, str], list]) -> Dict[str, object]:
    """Control que pidio Safari: medias de duracion por arista, desarrollo vs held-out.

    Es la validacion del vaso 2. Compara solo aristas con >=3 trazas a cada lado, para no comparar
    medianas de dos observaciones contra medianas de veinte.
    """
    desvios: List[float] = []
    peores: List[dict] = []
    for (na, nb), vals in crudos.items():
        dev = [v[0] for v in vals if v[0] > 0 and v[2]]
        nuevo = [v[0] for v in vals if v[0] > 0 and not v[2]]
        if len(dev) < 3 or len(nuevo) < 3:
            continue
        d = abs(statistics.median(dev) - statistics.median(nuevo))
        desvios.append(d)
        peores.append(
            {"par": f"{na}->{nb}", "dev_med": round(statistics.median(dev), 2),
             "nuevo_med": round(statistics.median(nuevo), 2), "abs_delta_min": round(d, 2)}
        )
    peores.sort(key=lambda r: -r["abs_delta_min"])
    return {
        "aristas_comparables": len(desvios),
        "delta_mediano_min": round(statistics.median(desvios), 3) if desvios else None,
        "delta_p90_min": round(sorted(desvios)[min(len(desvios) - 1, int(0.9 * len(desvios)))], 3) if desvios else None,
        "peores": peores[:10],
    }


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _dias_disponibles(campo_dir: Path) -> List[Path]:
    return sorted(campo_dir.glob("dia_real_*_v1.json"))


# -------------------------------------------------------------------------------- celdas de ruta
ENV_CELDAS = "SOPTRALOC_CELDAS_ARISTAS"
# Default canonico derivado de `PRIV` (misma convencion que `sim/data.py`): nunca la ruta absoluta
# con el usuario de la máquina, porque este archivo vive en el repo PUBLICO.
CELDAS_POR_DEFECTO = PRIV / "gym_campo_work" / "campo_runtime" / "celdas_aristas_v1.parquet"
_CEELS_REQUERIDAS = ("origen_lug", "destino_lug", "seq", "lat", "lng")


def cargar_celdas_aristas(
    ruta: Optional[Path] = None,
) -> Tuple[Dict[Tuple[str, str], List[Tuple[float, float]]], Dict[str, object]]:
    """Celdas materializadas por par y DIRECCION (las produce `36_celdas_por_arista.py`).

    Enlazadas por IDENTIDAD AUDITADA: `origen_lug`/`destino_lug` ya son el seudonimo `LUG-` del
    `_id` de geocerca. Aca no se hace NINGUN match de etiqueta `L##` ni de nombre: esa fue la
    trampa de esta noche y queda prohibida en runtime (dictamen 9, condicion a). Secuencia POR
    DIRECCION: (a->b) y (b->a) son claves distintas y jamas se invierte una para dibujar la otra.

    Devuelve `({(origen, destino): [(lat, lng), ...]}, info)`. Falla duro si el artefacto falta o
    esta mal formado: en modo mundo GPS no hay geometria de respaldo, asi que un artefacto roto
    tiene que reventar aca, no dibujar una recta dos horas despues.
    """
    import pandas as pd          # import perezoso: el modulo se usa en CI sin pandas en el path

    ruta = Path(ruta) if ruta else Path(os.environ.get(ENV_CELDAS) or CELDAS_POR_DEFECTO)
    if not ruta.exists():
        raise MundoGPSInvalido(
            f"falta el artefacto de geometria materializada: {ruta}. Reconstruir con "
            "`campo_v1_work/36_celdas_por_arista.py` o exportar " + ENV_CELDAS + " a la version "
            "correcta. Sin el, el modo mundo GPS no tiene camino que dibujar y se niega a inventarlo."
        )
    crudo = pd.read_parquet(ruta)
    faltan = [c for c in _CEELS_REQUERIDAS if c not in crudo.columns]
    if faltan:
        raise MundoGPSInvalido(f"{ruta} sin columnas requeridas: {faltan}")
    if crudo.empty:
        raise MundoGPSInvalido(f"{ruta} esta vacio: no hay ninguna cadena que dibujar")
    mapa: Dict[Tuple[str, str], List[Tuple[float, float]]] = {}
    for (o, d), g in crudo.groupby(["origen_lug", "destino_lug"], sort=True):
        g = g.sort_values("seq")
        seq = [int(x) for x in g["seq"].to_numpy(dtype=float)]
        if seq[0] != 0 or seq != list(range(len(seq))):
            raise MundoGPSInvalido(f"{ruta}: la secuencia de {o}->{d} no es 0..n-1 (artefacto corrupto)")
        mapa[(str(o), str(d))] = [(round(float(a), 6), round(float(b), 6))
                                  for a, b in zip(g["lat"].to_numpy(dtype=float),
                                                  g["lng"].to_numpy(dtype=float))]
    info: Dict[str, object] = {
        "ruta": str(ruta),
        "sha_archivo": hashlib.sha256(ruta.read_bytes()).hexdigest(),
        "pares": len(mapa),
        "celdas": int(len(crudo)),
        "resolucion": int(crudo["resolucion"].iloc[0]) if "resolucion" in crudo.columns else None,
        "mediana_celdas_por_par": float(statistics.median([len(v) for v in mapa.values()])),
    }
    return mapa, info


def cargar_mundo_gps(
    campo_dir: Optional[Path] = None,
    geocercas: Path = GEOCERCAS_CACHE,
    *,
    fecha: Optional[str] = None,
    min_travesias: int = 1,
    exigir_activacion: bool = True,
    dias_parametro: Optional[set] = None,
    celdas_aristas: Optional[Path] = None,
) -> MundoGPS:
    """Construye el `Datos` del mundo observado. Falla duro antes que inventar algo.

    Divisoria de vasos (fallo de Safari, 20-12, DICTAMEN 4). NO es diciembre/no-diciembre: el corpus
    de desarrollo YA es diciembre temprano. La linea es **corpus de desarrollo vs dias nuevos del
    sweep (held-out)**:

    * VASO 1 (MUNDO, los dias nuevos entran libremente): que un par exista, cuantas veces se viajo,
      su longitud, la geometria de la traza, los predios, la topologia.
    * VASO 2 (PARAMETRO, solo corpus de desarrollo): los **tiempos** (min_mediana / dispersion). Con
      tiempos ajustados sobre held-out, la validacion de timemodel queda contaminada.

    `dias_parametro` fija el corpus de desarrollo. Si no se pasa, se usa el default declarado de abajo.
    Un par visto solo en held-out existe como geometria pero **no es asignable** (queda declarado como
    hueco con `sin_parametro_dev`), porque no tiene tiempo estimado limpiamente.
    """
    if dias_parametro is None:
        dias_parametro = set(DEFAULT_DIAS_PARAMETRO)
    if exigir_activacion and not os.environ.get(ENV_ACTIVA):
        raise MundoGPSInvalido(
            f"el mundo GPS esta APAGADO por defecto; exportar {ENV_ACTIVA}=1 para usarlo "
            "(asi el puente de 90 nodos sigue siendo el baseline mientras Safari revisa el diseño)"
        )
    # Donde viven los dias medidos. Variable PROPIA (`SOPTRALOC_DIA_REAL_DIR`): `SOPTRALOC_CAMPO_DIR`
    # es la del modelo de velocidades de `sim/campo.py` y apunta a `gym_campo_work/campo_runtime`, que
    # NO tiene `dia_real_*`. Reutilizarla hacia que el mundo GPS y el campo apuntaran a directorios
    # incompatibles (medido: `FileNotFoundError: field_config.json`). Se aceptan ambos por
    # compatibilidad, con prioridad al especifico, y el directorio usado se publica en el meta.
    campo_dir = Path(campo_dir or os.environ.get(ENV_DIAS) or os.environ.get(ENV_CAMPO)
                     or (PRIV / "campo_v1_work" / "campo_runtime"))
    archivos = _dias_disponibles(campo_dir)
    if not archivos:
        raise MundoGPSInvalido(f"no hay dia_real_* en {campo_dir}: sin dias medidos no hay mundo")

    predios = cargar_predios(geocercas)
    pseudo_de_gid = {g: p["pseudo"] for g, p in predios.items()}
    # Indice directo LUG-... -> gid con la MISMA regla que `21_dia_real.py`: la clave del seudonimo
    # no es el gid pelado sino la cadena "geo:<gid>", hasheada con sha256 y truncada a 10 hex.
    # (Verificado contra una estancia real: la geocerca que la contiene es la misma que reporta la
    # API del tenant; el nombre real NO va al codigo, es PII y lo caza test_pii.) Usar el gid
    # a secas o sha1 da un indice que no calza con ninguno y el mundo sale vacio.
    indice_lug = {
        _LUG_RE + hashlib.sha256(f"geo:{g}".encode("utf-8")).hexdigest()[:10]: g for g in predios
    }

    # ---- 1) nodos: los predios que de algo aparecen en los dias medidos -------------------
    #  dia_real trae `lugar` = LUG-<sha del gid> cuando la estancia tiene geocerca. Ese LUG- es
    #  el puente real con la geocerca; sin geocerca, es un cluster sin predio => segunda clase.
    nodos: Dict[str, dict] = {}
    segunda: Dict[str, int] = {}
    piernas_dia: Dict[str, list] = {}
    estancias_dia: Dict[str, list] = {}
    for f in archivos:
        dia = json.loads(f.read_text())
        dia_id = str(dia["dia"])
        piernas_dia[dia_id] = dia.get("piernas", [])
        estancias_dia[dia_id] = dia.get("estancias", [])
        for e in dia.get("estancias", []):
            if not e.get("con_geocerca"):
                segunda[e.get("lugar") or "SIN_LUGAR"] = segunda.get(e.get("lugar") or "SIN_LUGAR", 0) + 1
                continue
            lug = e.get("lugar") or ""
            gid = _gid_desde_lugar(lug, indice_lug)
            if gid is None:
                # geocerca existio pero ya no esta en el cache: hueco declarado, no invento nodo
                segunda[lug or "SIN_LUGAR"] = segunda.get(lug or "SIN_LUGAR", 0) + 1
                continue
            p = pseudo_de_gid[gid]
            nodos.setdefault(p, {"pseudo": p, "lat": 0.0, "lng": 0.0, "paradas": 0, "gids": set(),
                                "puntos_parada": []})
            nodos[p]["paradas"] += 1
            nodos[p]["gids"].add(gid)
            if e.get("lat") is not None and e.get("lng") is not None:
                # POSICION OBSERVADA DE LA PARADA (decreto 10, ii): el GPS fijo al camion ahi quieto
                # dentro de la geocerca. Es la mejor posicion de un estado quieto: la identidad del
                # lugar sigue siendo el id de geocerca, nunca la coordenada.
                nodos[p]["puntos_parada"].append((float(e["lat"]), float(e["lng"])))
            nodos[p]["lat"] = predios[gid]["lat"]
            nodos[p]["lng"] = predios[gid]["lng"]

    if not nodos:
        raise MundoGPSInvalido("los dias medidos no tienen NINGUNA estancia con geocerca util")

    # ---- 2) aristas: pares OD observados, con ambos extremos en predio ---------------------
    crudos: Dict[Tuple[str, str], list] = {}
    piernas_sin_predio = 0
    for dia_id, piernas in piernas_dia.items():
        es_dev = dia_id in dias_parametro
        for pi in piernas:
            a = _gid_desde_lugar(pi.get("origen", ""), indice_lug)
            b = _gid_desde_lugar(pi.get("destino", ""), indice_lug)
            if a is None or b is None:
                piernas_sin_predio += 1        # hueco declarado: al menos un extremo sin predio
                continue
            na, nb = pseudo_de_gid[a], pseudo_de_gid[b]
            if na == nb:
                continue  # maniobra de patio, no es una pierna
            km = float(pi.get("distancia_km") or 0.0)
            if km <= 0.0:
                continue
            crudos.setdefault((na, nb), []).append((float(pi.get("min") or 0.0), km, es_dev))
    aristas: Dict[Tuple[str, str], AristaGPS] = {}
    for (na, nb), vals in crudos.items():
        n = len(vals)
        if n < max(1, int(min_travesias)):
            continue
        mins = [v[0] for v in vals if v[0] > 0 and v[2]]      # PARAMETRO: solo desarrollo
        kms = [v[1] for v in vals]
        aristas[(na, nb)] = AristaGPS(
            origen=na,
            destino=nb,
            travesias=n,
            min_med=statistics.median(mins) if mins else 0.0,
            km_med=statistics.median(kms),
            estrato="T1" if n >= T1_MIN_TRAVESIAS else "T2",
            dispersion_min=(max(mins) - min(mins)) if len(mins) > 1 else 0.0,
            n_dev=len(mins),
            sin_parametro_dev=not mins,
        )
    # Referencia para el control de estabilidad que pidio Safari: medias dev vs held-out por arista.
    estabilidad = _estabilidad_por_arista(crudos)

    # ---- 2b) GEOMETRIA MATERIALIZADA por par y DIRECCION (OPCION A, dictamen 9) --------------
    # Enlace por identidad LUG exacta, en tiempo de carga del mundo. Un par del mundo sin celdas
    # sigue existiendo como hecho medido (cuantas veces se viajo, cuanto tardo) pero NO es dibujable.
    celdas_map, info_celdas = cargar_celdas_aristas(celdas_aristas)
    con_celdas = 0
    for (na, nb), a in aristas.items():
        sec = celdas_map.get((na, nb))
        if sec:
            a.celdas = sec
            a.n_celdas = len(sec)
            con_celdas += 1

    def _con_celdas(origen: str, destino: str) -> bool:
        """Hay camino MEDIDO en ESA direccion? Jamas se acepta la inversa como respaldo."""
        a = aristas.get((origen, destino))
        return bool(a is not None and a.celdas)

    # El hub es el predio con mas paradas (es donde duermen: la base). Se declara en el meta.
    base = max(nodos.values(), key=lambda d: d["paradas"])["pseudo"]
    if base not in nodos:
        raise MundoGPSInvalido("no determine el predio base")

    # ---- 3) topologia con RutaStats desde lo OBSERVADO (hub->nodo) --------------------------
    def _ruta_stats(origen: str, destino: str) -> Optional[RutaStats]:
        a = aristas.get((origen, destino)) or aristas.get((destino, origen))
        if a is None:
            return None
        if a.sin_parametro_dev:
            # Solo se vio en dias held-out: existe como geometria pero NO le pongo un tiempo
            # estimado con la vara con la que despues hay que validar. Hueco declarado.
            return None
        muestra = crudos.get((origen, destino)) or crudos.get((destino, origen)) or []
        mins = sorted(v[0] for v in muestra if v[0] > 0 and v[2])   # solo desarrollo
        if not mins:
            return None
        med = statistics.median(mins)
        media = statistics.fmean(mins)
        sd = statistics.pstdev(mins) if len(mins) > 1 else 0.0
        p90 = mins[min(len(mins) - 1, int(0.9 * len(mins)))]
        return RutaStats(
            ruta_id=f"{origen}->{destino}",
            origen=origen,
            destino=destino,
            tipo_destino="cd",
            n_obs=a.travesias,
            tramo_mean=media,
            tramo_sd=sd,
            tramo_med=med,
            tramo_p90=p90,
            tramo_min=min(mins),
            tramo_max=max(mins),
            perm_mean=0.0,   # la permanencia real vive en timemodel; aca NO se inventa
            perm_sd=0.0,
            perm_med=0.0,
            perm_p90=0.0,
            perm_min=0.0,
            perm_max=0.0,
        )

    topo_nodos: Dict[str, Nodo] = {HUB: Nodo(id=HUB, tipo="hub", ruta=None, pseudo=base)}
    terminales: List[str] = []
    candidatos: Dict[str, object] = {}
    excluidos: Dict[str, int] = {"sin_arista_a_base": 0, "sin_celdas_en_ambas_direcciones": 0,
                                 "fuera_del_aro_mutuo": 0}

    def _id_de(nodo_pseudo: str) -> str:
        return HUB if nodo_pseudo == base else nodo_pseudo

    def _id(nodo_pseudo: str) -> str:
        """Identidad del contrato: la base se llama `HUB` (id literal que esperan `world`, `scenarios`
        y `timemodel`), no por seudonimo. El seudonimo sigue siendo la IDENTIDAD geocercada y queda
        en `meta['base_pseudo']` y en `Nodo.pseudo`."""
        return HUB if nodo_pseudo == base else nodo_pseudo

    for p, d in sorted(nodos.items()):
        if p == base:
            continue
        rs = _ruta_stats(base, p)
        if rs is None:
            # Nodo observado pero SIN arista a la base: queda fuera del mundo asignable.
            # Se declara en el meta como hueco; no se le dibuja ruta.
            excluidos["sin_arista_a_base"] += 1
            continue
        if not (_con_celdas(base, p) and _con_celdas(p, base)):
            # Condicion (b) del dictamen 9, aplicada donde nace el problema: el generador puede
            # mandarse un camion a CUALQUIER terminal del mundo, asi que un nodo sin camino medido en
            # LAS DOS DIRECCIONES no puede entrar al mundo (el dia terminaria en un tramo que el
            # radar no sabe dibujar y la corrida revienta ahi, con razon). Hueco declarado.
            exclidos_ok = excluidos["sin_celdas_en_ambas_direcciones"] + 1
            excluidos["sin_celdas_en_ambas_direcciones"] = exclidos_ok
            continue
        candidatos[p] = rs

    # --- LEY (3) del dictamen 12: el mundo se arma SOLO con piernas medidas -------------------
    # El generador encadena tramos terminal->terminal (descarga, vuelve, busca el siguiente
    # servicio), asi que "medido" tiene que valer para CUALQUIER par del mundo, no solo para el
    # hub. Eso deja un conjunto mutuamente medido (un aro): cada kilometro que recorre la politica
    # fue recorrido por la flota y tiene cadena de celdas en la direccion que se va a dibujar.
    # No se componen sub-tramos (prohibido otra vez por Safari: piezas medidas != recorrido
    # observado) y no se dibuja recta jamas. El aro se sembrado con el CD de servicio porque sin CD
    # no hay dia; el orden de los demas es determinista (grado, seudonimo), no a mano.
    cd_candidato = _id_de(topologia_cd_servicio(candidatos, base, crudos))
    grado = {p: sum(1 for q in candidatos if q != p and _con_celdas(p, q) and _con_celdas(q, p))
             for p in candidatos}
    aro: List[str] = []
    simiente = [cd_candidato] if cd_candidato in candidatos else []
    for p in simiente + sorted(candidatos, key=lambda x: (-grado[x], x)):
        if p in aro:
            continue
        if all(p == q or (_con_celdas(p, q) and _con_celdas(q, p)) for q in aro):
            aro.append(p)
    for p in sorted(set(candidatos) - set(aro)):
        excluidos["fuera_del_aro_mutuo"] += 1

    for p in sorted(aro):
        topo_nodos[p] = Nodo(id=p, tipo="terminal", ruta=candidatos[p], pseudo=p)
        terminales.append(p)
    if not terminales:
        raise MundoGPSInvalido("ningun predio observado tiene traza hacia la base: mundo no conectivo")

    # POSICIONES OBSERVADAS por predio (decreto 10, ii): mediana de los fixes quietos de la geocerca.
    # Viaja en el meta porque es pequeno (una pareja por predio, <=449) y porque el radar no ve el
    # `MundoGPS`: el mundo le llega como contrato. Es el primer peldano del anclaje quieto.
    def _mediana(puntos: List[Tuple[float, float]]) -> Tuple[float, float]:
        la = sorted(x[0] for x in puntos)
        ln = sorted(x[1] for x in puntos)
        m = len(la) // 2
        return (round(la[m] if len(la) % 2 else 0.5 * (la[m - 1] + la[m]), 6),
                round(ln[m] if len(ln) % 2 else 0.5 * (ln[m - 1] + ln[m]), 6))

    paradas_observadas: Dict[str, Tuple[float, float]] = {
        p: _mediana(d["puntos_parada"]) for p, d in nodos.items() if d.get("puntos_parada")
    }

    cd_servicio = _id(topologia_cd_servicio(topo_nodos, base, crudos))
    if cd_servicio not in topo_nodos:
        # El CD de servicio medido es un predio que NO llego al mundo asignable. No se elige otro a
        # mano ni se manda el servicio al HUB: sin CD no hay dia, y se ve.
        raise MundoGPSInvalido(
            f"el CD de servicio medido ({cd_servicio}) no es asignable (sin traza a la base)"
        )
    topologia = Topologia(
        nodos=topo_nodos,
        terminales=tuple(sorted(terminales)),
        cds=tuple(sorted(terminales)),
        cd_servicio=_id(cd_servicio),
        franja_global={f: 1.0 for f in ("noche_22-06", "punta_am_06-10", "valle_10-16", "punta_pm_16-22")},
    )

    # ---- 4) dias: la forma MEDIDA, sin fabricar trabajo ------------------------------------
    dias: Dict[str, List[ServicioAnon]] = {}
    fecha_elegida = fecha
    for dia_id, estancias in sorted(estancias_dia.items()):
        if fecha_elegida and dia_id != fecha_elegida:
            continue
        servicios: List[ServicioAnon] = []
        orden_por_camion: Dict[str, int] = {}
        for e in sorted(estancias, key=lambda x: x.get("t0", 0.0)):
            if not e.get("con_geocerca"):
                continue
            gid = _gid_desde_lugar(e.get("lugar", ""), indice_lug)
            if gid is None:
                continue
            p = pseudo_de_gid[gid]
            p = _id(p)
            if p not in topo_nodos:
                continue
            cam = str(e.get("camion", ""))
            orden_por_camion[cam] = orden_por_camion.get(cam, 0) + 1
            orden = orden_por_camion[cam]
            try:
                dow = datetime.strptime(dia_id, "%Y-%m-%d").weekday()
            except ValueError:
                continue
            par = _par_desde_camion(cam, orden_por_camion[cam])
            servicios.append(
                ServicioAnon(
                    contenedor=hashlib.sha1(f"{dia_id}|{cam}|{orden}".encode()).hexdigest()[:12].upper(),
                    destino=p,
                    fecha=dia_id,
                    dow=dow,
                    par_t1=par,
                    par_t2=None,
                    orden=orden,
                )
            )
        if servicios:
            dias[dia_id] = servicios
    if not dias:
        raise MundoGPSInvalido("ningun dia medido produjo servicios asignables")

    # ---- 4b) al mundo solo entran los servicios que se pueden DIBUJAR (condicion b) ------------
    # Sin celdas materializadas en AMBAS direcciones (ida hub->predio y vuelta predio->hub) no hay
    # camino que recorrer: el servicio se retira y se DECLARA en el meta. Rellenar con una recta
    # seria exactamente la geometria inventada que el M5 nos estoy midiendo desde hace dos dias.
    sin_geometria_por_dia: Dict[str, int] = {}
    for dia_id in list(dias):
        pintables = [s for s in dias[dia_id]
                     if _con_celdas(base, s.destino) and _con_celdas(s.destino, base)]
        caidos = len(dias[dia_id]) - len(pintables)
        if caidos:
            sin_geometria_por_dia[dia_id] = caidos
        if pintables:
            dias[dia_id] = pintables
        else:
            del dias[dia_id]
    servicios_sin_geometria = sum(sin_geometria_por_dia.values())
    servicios_pintables = sum(len(v) for v in dias.values())
    if not dias:
        raise MundoGPSInvalido(
            "ningun destino tiene celdas materializadas en ambas direcciones: el mundo no se puede "
            "dibujar. Reconstruir `celdas_aristas_v1.parquet` con mas dias o aceptar que este mundo "
            "todavia no es de entrenamiento (Sello: DEMOSTRACION)."
        )

    pool = sorted({s.par_t1 for ss in dias.values() for s in ss})

    # ---- 5) QC obligatorio: los TRES denominadores, siempre declarados ----------------------
    n_paradas = sum(d["paradas"] for d in nodos.values())
    paradas_segunda = sum(segunda.values())
    trav_tot = sum(len(v) for v in crudos.values()) + piernas_sin_predio
    t1 = sum(1 for a in aristas.values() if a.estrato == "T1")
    t2 = sum(1 for a in aristas.values() if a.estrato == "T2")
    sin_param = sum(1 for a in aristas.values() if a.sin_parametro_dev)
    meta: Dict[str, object] = {
        "fuente": "mundo_gps (dia_real + geocercas del tenant)",
        "activador": ENV_ACTIVA,
        "dias": sorted(dias),
        "base_pseudo": base,
        "hub_id": HUB,          # la base entra al contrato con el id literal que espera el motor
        "dias_dir": str(campo_dir),   # de donde salieron los dias medidos (QC de reproducibilidad)
        "nodos_predio": len(nodos),
        "nodos_al_mundo": len(topo_nodos),
        "aristas": len(aristas),
        "estratos": {"T1": t1, "T2": t2},
        # --- los TRES denominadores (nunca elegir el favorable) ---
        "cobertura_paradas_pct": round(100.0 * n_paradas / max(n_paradas + paradas_segunda, 1), 2),
        "cobertura_travesias_pct": round(100.0 * sum(a.travesias for a in aristas.values()) / max(trav_tot, 1), 2),
        "cobertura_lugares_pct": round(
            100.0 * len(nodos) / max(len(nodos) + len(segunda), 1), 2
        ),
        "piernas_reales": sum(a.travesias for a in aristas.values()),
        "piernas_compuestas": 0,        # por construccion: T3 no es asignable
        "huecos_sin_traza": len(segunda),
        "predios_segunda_clase": len(segunda),
        "paradas_segunda_clase": paradas_segunda,
        # --- C3 (revision Safari, dictamen 6): QC de geometria con TECHOS NUMERICOS ---------
        # No son umbrales del gate R-0 (esos son de Safari y no se tocan): son techos de ESTE
        # modulo. Si uno se rompe, el mundo no se publica: prefiere ruido visible a mundo mudo.
        "cobertura_geometria": {
            "criterio_predio": "geocerca con diagonal <= 1500 m (declarado, ver `cobertura_mundo.py`)",
            "paradas_pct": round(100.0 * n_paradas / max(n_paradas + paradas_segunda, 1), 2),
            "travesias_pct": round(100.0 * sum(a.travesias for a in aristas.values()) / max(trav_tot, 1), 2),
            "lugares_pct": round(100.0 * len(nodos) / max(len(nodos) + len(segunda), 1), 2),
            "km_con_traza": round(sum(a.km_med * a.travesias for a in aristas.values()), 1),
            "km_sin_traza": 0.0,          # por construccion: T3 no se compone
        },
        "techos": {
            "piernas_compuestas_max": 0,                    # estructural: inventar geometria = fallo
            "fraccion_segunda_clase": round(paradas_segunda / max(n_paradas + paradas_segunda, 1), 4),
            "fraccion_segunda_clase_max": SEGUNDA_CLASE_MAX,  # paradas en lugares sin geocerca
            "fraccion_no_asignable": round(1.0 - len(topo_nodos) / max(len(nodos), 1), 4),
            "fraccion_no_asignable_max": NO_ASIGNABLE_MAX,    # predios vistos que no llegan al mundo
            # DEFINICION DEL DENOMINADOR (dictamen 12: el denominador se declara, sexta vez).
            # "asignable" = par hub<->X con celdas medidas en AMBAS direcciones Y mutuo con todos los
            # nodos del aro (el contrato de servicio exige ida y vuelta y el generador encadena
            # terminales). No es un castigo al corpus: es el costo de exigir el bi-tramo.
            "definicion_asignable": ("par hub<->X con celdas medidas en ambas direcciones y mutuo con "
                                     "el resto del aro; el resto se declara, nunca se rellena"),
            "composicion_no_asignable": dict(excluidos),
        },
        # --- C2 (revision Safari): el hueco hub-centrico tiene nombre y deuda explícita ------
        "hueco_de_asignacion": {
            "nombre": "hueco_de_asignacion",
            "motivo": ("el contrato `Datos` es hub-centrico: `RutaStats` solo existe hub->nodo, así "
                       "que un predio visitado a mitad de ruta no es asignable aunque tenga traza"),
            "predios_detectados": len(nodos),
            "predios_asignables": len(topo_nodos),
            "predios_no_asignables": len(nodos) - len(topo_nodos),
            "deuda": "servicios multi-parada (mas de una visita por girada) no son representables con este contrato",
            "reabrir_cuando": "el contrato de servicio admita piernas encadenadas (no hub->nodo)",
            "prohibido_tapar_con": "geometria inventada ni nodos duplicados por gid",
        },
        "regla_geometria": "solo traza observada; T3 no asignable (ValueError)",
        # --- OPCION A (dictamen 9): geometria materializada por par y direccion ----------------
        "geometria_celdas": {
            **info_celdas,
            "aristas_del_mundo": len(aristas),
            "aristas_con_celdas": con_celdas,
            "aristas_sin_celdas": len(aristas) - con_celdas,
            "pct_aristas_con_celdas": round(100.0 * con_celdas / max(len(aristas), 1), 2),
            "servicios_pintables": servicios_pintables,
            "nodos_excluidos_del_mundo": dict(excluidos),
            "servicios_sin_geometria": servicios_sin_geometria,
            "pct_servicios_pintables": round(
                100.0 * servicios_pintables / max(servicios_pintables + servicios_sin_geometria, 1), 2
            ),
            "sin_geometria_por_dia": dict(sorted(sin_geometria_por_dia.items())),
            # NOTA: la carga (las secuencias de coordenadas) NO viaja en el meta. `eval_runner` publica
            # `datos.meta` en cada informe y 7.480 pares de coordenadas harian un JSON inleible. El que
            # necesita dibujar lee `ruta` con `cargar_celdas_aristas()`: una sola fuente de verdad.
            "regla": ("enlace por identidad LUG auditada (nunca etiqueta `L##`); secuencia por "
                      "direccion; sin celdas el servicio no entra al mundo y el radar no cae a "
                      "recta ni a anclas sinteticas"),
        },
        # --- divisoria de vasos (fallo Safari 20-12): que se estimo con que dias ---
        "dias_parametro": sorted(dias_parametro),
        "dias_mundo": sorted(estancias_dia),
        # Anclaje del estado quieto: mediana de fixes por geocerca (identidad = seudonimo LUG-).
        "paradas_observadas": {k: [v[0], v[1]] for k, v in sorted(paradas_observadas.items())},
        "paradas_observadas_predios": len(paradas_observadas),
        "aristas_sin_parametro_dev": sin_param,
        "estabilidad_dev_vs_holdout": estabilidad,
        "holdout": "activos medidos pueden incluir diciembre; parametros y re-baselines se fijan sin el",
        "sha_mundo": "",
    }
    meta["sha_mundo"] = _sha(
        {
            "nodos": sorted(topo_nodos),
            "aristas": sorted((k[0], k[1], v.travesias, round(v.min_med, 3)) for k, v in aristas.items()),
            # condicion (d) de Safari: la geometria materializada tambien esta sellada, asi que un
            # cambio de celdas cambia `sha_mundo` y el gate de determinismo lo ve.
            "geometria": sorted((k[0], k[1], v.n_celdas,
                                 round(sum(p[0] for p in v.celdas), 4),
                                 round(sum(p[1] for p in v.celdas), 4)) for k, v in aristas.items()),
            "celdas_sha": info_celdas["sha_archivo"],
            "dias": {d: len(s) for d, s in dias.items()},
        }
    )
    # --- QC dura (C3), en DOS categorias que NO son lo mismo -------------------------------
    # (1) ESTRUCTURAL (anti-inversion, no se negocia con ninguna bandera): piernas compuestas y
    #     servicios sin camino medido. Romperlas es dibujar el mundo a mano; la corrida es invalida.
    # (2) TECHOS DE PUBLICACION (calidad del corpus): segunda clase y no-asignables. Con geometria
    #     materializada en AMBAS direcciones el mundo medido de 37 dias deja solo 6 % de predios
    #     asignables: el techo que propuse (0,80) lo rechaza, y tiene razon. Para poder SEGUIR
    #     construyendo el pipeline (D4 de Safari: hoy se desarrolla el metodo, no se entrena) existe
    #     `SOPTRALOC_MUNDO_GPS_DEMOSTRACION=1`, que NO borra el roto: lo escribe en el meta con el
    #     sello `DEMOSTRACION` para que cualquier informe lo grite. La ratificacion de los techos es
    #     de Safari; mientras no este, el modo duro sigue siendo el default.
    t = meta["techos"]
    rotos_estructurales: List[str] = []
    rotos_de_techo: List[str] = []
    if meta["piernas_compuestas"] > t["piernas_compuestas_max"]:
        rotos_estructurales.append(
            f"piernas_compuestas={meta['piernas_compuestas']} > {t['piernas_compuestas_max']}")
    if t["fraccion_segunda_clase"] > t["fraccion_segunda_clase_max"]:
        rotos_de_techo.append(
            f"segunda_clase={t['fraccion_segunda_clase']:.3f} > {t['fraccion_segunda_clase_max']}")
    if t["fraccion_no_asignable"] > t["fraccion_no_asignable_max"]:
        rotos_de_techo.append(
            f"no_asignable={t['fraccion_no_asignable']:.3f} > {t['fraccion_no_asignable_max']}")
    # Invariante estructural: todo servicio publicado tiene camino medido en las dos direcciones.
    # Es la defensa contra un futuro fallback que vuelva a colar la recta entre anclas.
    no_pintables = [f"{dia}:{s.destino}" for dia, ss in dias.items() for s in ss
                    if not (_con_celdas(base, s.destino) and _con_celdas(s.destino, base))]
    if no_pintables:
        rotos_estructurales.append(f"servicios_sin_camino_materializado={len(no_pintables)} "
                                   f"(primeros: {no_pintables[:3]})")
    if rotos_estructurales:
        raise MundoGPSInvalido("invariantes estructurales rotas (no hay modo que las cubra): "
                               + "; ".join(rotos_estructurales))
    if rotos_de_techo:
        if not os.environ.get(ENV_DEMOSTRACION):
            raise MundoGPSInvalido(
                "techos de QC rotos: " + "; ".join(rotos_de_techo)
                + ". Para construir el pipeline sobre un mundo todavia ralo, exportar "
                + ENV_DEMOSTRACION + "=1 (sella DEMOSTRACION y declara los techos rotos en el meta; "
                "NO habilita geometria inventada)."
            )
        meta["modo"] = "DEMOSTRACION"
        meta["techos_rotos_declarados"] = rotos_de_techo
    return MundoGPS(
        topologia=topologia,
        dias=dias,
        pool_pares=pool,
        aristas=aristas,
        meta=meta,
    )


# ----------------------------------------------------------------------------------- puentes
_LUG_RE = "LUG-"


def _gid_desde_lugar(lugar: str, indice_lug: Dict[str, str]) -> Optional[str]:
    """`lugar` de dia_real -> gid de geocerca, por indice previo (nunca en bucle con hashes).

    `dia_real` fue construido por `21_dia_real.py` con `lugar = LUG-<sha1(gid)>` cuando la estancia
    tiene geocerca. Si el seudonimo no esta en el indice devolvemos None (hueco declarado) y NUNCA
    inventamos un gid.
    """
    if not lugar:
        return None
    return indice_lug.get(str(lugar))


def _par_desde_camion(camion_pseudo: str, orden: int) -> Par:
    """Un 'camion logico' anonimo a partir del seudonimo del GPS. Sin patente real en el objeto."""
    base = hashlib.sha1(str(camion_pseudo).encode("utf-8")).hexdigest()[:10]
    return (f"PT-{base}", f"CD-{base}")


def topologia_cd_servicio(nodos: Dict[str, Nodo], base: str, crudos: Dict[Tuple[str, str], list]) -> str:
    """El CD de servicio = el predio al que llegan mas piernas (medido, no elegido a mano)."""
    llegadas: Dict[str, int] = {}
    for (na, nb), vals in crudos.items():
        llegadas[nb] = llegadas.get(nb, 0) + len(vals)
    if not llegadas:
        return base
    return max(llegadas.items(), key=lambda kv: kv[1])[0]


def resumen(meta: Dict[str, object]) -> str:
    """Linea de QC para pegar en el informe: los tres denominadores, sin adornos."""
    c = meta.get("estratos", {})
    return (
        f"mundo GPS: {meta['nodos_predio']} predios ({meta['nodos_al_mundo']} al mundo), "
        f"{meta['aristas']} aristas T1={c.get('T1')} T2={c.get('T2')} | "
        f"cobertura paradas {meta['cobertura_paradas_pct']} % / travesias {meta['cobertura_travesias_pct']} % / "
        f"lugares {meta['cobertura_lugares_pct']} % | piernas reales {meta['piernas_reales']} "
        f"compuestas {meta['piernas_compuestas']} | segunda clase {meta['predios_segunda_clase']} lugares "
        f"({meta['paradas_segunda_clase']} paradas)"
    )


# ------------------------------------------------------------- elección del mundo de una corrida
def cargar_mundo_gps_desde_entorno(
    campo_dir: Optional[Path] = None,
    geocercas: Path = GEOCERCAS_CACHE,
    **kw,
) -> Optional[Datos]:
    """`Datos` del mundo observado **solo si** `SOPTRALOC_MUNDO_GPS` esta exportado; si no, None.

    Off por defecto en repo limpio: quien no exporta la variable corre exactamente el mismo mundo
    de siempre, asi que el CI y las corridas de referencia no cambian de mundo por accidente."""
    if not os.environ.get(ENV_ACTIVA):
        return None
    return cargar_mundo_gps(campo_dir=campo_dir, geocercas=geocercas, **kw).datos


def datos_de_corrida(
    data_dir: Optional[str] = None,
    campo_dir: Optional[Path] = None,
    geocercas: Path = GEOCERCAS_CACHE,
    **kw,
) -> Tuple[Datos, str]:
    """PUNTO UNICO por donde elige su mundo una corrida (lo llama `sim/eval_runner.py`).

    Devuelve (`Datos`, aviso_para_log). Con el mundo GPS activo, `Datos.meta` trae el QC de
    geometria (los tres denominadores, `techos`, `hueco_de_asignacion`, `sha_mundo`) y el runner
    ya publica `datos.meta` en el informe: QC **por corrida**, no solo en el agregado del mundo.

    El `aviso` existe porque cambiar de mundo tiene que verse en el log: un informe generado con
    el mundo GPS y leido como si fuera el sintetico de siempre es exactamente el error que ya
    pagamos dos veces con unidades y namespaces.
    """
    gps = cargar_mundo_gps_desde_entorno(campo_dir=campo_dir, geocercas=geocercas, **kw)
    if gps is None:
        return cargar_datos(data_dir), ""
    m = gps.meta
    aviso = (f"mundo = GPS observado sha {str(m.get('sha_mundo', ''))[:12]}"
             f" | nodos al mundo {m.get('nodos_al_mundo')} | aristas {m.get('aristas')}"
             f" | {resumen(m)}")
    return gps, aviso
