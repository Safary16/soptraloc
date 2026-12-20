"""Verdad de conduccion muestreada desde un campo posterior de velocidades.

El directorio se resuelve EXCLUSIVAMENTE con ``SOPTRALOC_CAMPO_DIR`` y debe estar
fuera del repo publico. No contiene nombres crudos: las rutas se asocian a la
hub-and-spoke del gimnasio mediante los mismos seudonimos anon v2.1.

Ademas de los artefactos del campo, el directorio admite ``route_cells.parquet``:
una vista anonima y precalculada de las rutas con columnas ``route_key``,
``origen_pseudo``, ``destino_pseudo``, ``segment_seq``, ``supersegment_id``,
``h3``, ``dir`` y ``distance_m``. Cada fila agrega una celda dentro de un
supersegmento; el orden de ``segment_seq`` es topologico. Los nodos sin este
enlace usan los pools del simulador como fallback.

La distribucion por celda reproduce el posterior jerarquico del modelo:
exacto 15 min -> 15 min tipo-dia -> 60 min tipo-dia -> celda/direccion -> global.
La velocidad se recorta al intervalo fisico [5, 125] km/h. Un latente por
supersegmento x franja x tipo-dia se comparte entre todos los tramos del rollout;
otro termino local por servicio evita independencia perfecta entre viajes.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple

from . import anon_bridge
from .rng import KeyedRNG

ENV_CAMPO_DIR = "SOPTRALOC_CAMPO_DIR"
ENV_CAMPO_CAL = "SOPTRALOC_CAMPO_CAL"
_ARCHIVO_RUTAS = "route_cells.parquet"
_MIN_VEL = 5.0
_MAX_VEL = 125.0
_RHO_SS = 0.5

Stat = Tuple[float, float, float]  # n, media, varianza de velocidad


def _cuantil_empirico(values: Sequence[float], probability: float) -> float:
    """Cuantil lineal sobre residuos ordenados; no requiere numpy en el gym."""
    if not values:
        raise ValueError("la calibracion tiene una franja sin residuos")
    position = min(1.0, max(0.0, float(probability))) * (len(values) - 1)
    lower = int(position)
    upper = min(lower + 1, len(values) - 1)
    fraction = position - lower
    return float(values[lower] * (1.0 - fraction) + values[upper] * fraction)


def _franja_calibracion(slot: int, dow: int) -> str:
    hour = int(slot) % 96 // 4
    if hour < 6 or hour >= 22:
        return "extremo_horario"
    if int(dow) < 5 and (7 <= hour < 10 or 17 <= hour < 20):
        return "punta"
    return "valle"


def _leer_calibracion(raw_path: str | Path | None) -> Optional[Dict]:
    """Lee EMOS privado; None conserva exactamente la verdad campo original."""
    if raw_path is None or not str(raw_path).strip():
        return None
    path = Path(raw_path).expanduser().resolve()
    if anon_bridge.dentro_del_repo(path):
        raise RuntimeError("SOPTRALOC_CAMPO_CAL no puede apuntar dentro del repo publico")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if int(payload.get("format_version", 0)) != 1 or payload.get("variant") != "emos_armonico_v1":
        raise ValueError("calibracion campo no soportada; se esperaba emos_armonico_v1/format_version=1")
    slope = float(payload["b_log_t0"])
    if not math.isfinite(slope):
        raise ValueError("b_log_t0 debe ser finito")
    franjas = {}
    for name in ("punta", "valle", "extremo_horario"):
        source = payload["franjas"][name]
        intercept = float(source["intercept"])
        residuals = tuple(sorted(float(value) for value in source["residual_log"]))
        if not residuals or not math.isfinite(intercept) or not all(math.isfinite(v) for v in residuals):
            raise ValueError(f"calibracion invalida en franja {name}")
        franjas[name] = {
            "intercept": intercept,
            "residuals": residuals,
            "residual_p50": _cuantil_empirico(residuals, 0.5),
        }
    return {"b_log_t0": slope, "franjas": franjas}


def _stats_dict(frame, keys: Sequence[str]) -> Dict[object, Stat]:
    """Convierte una tabla de momentos en un indice escalar, sin retener DataFrames."""
    out: Dict[object, Stat] = {}
    cols = list(keys) + ["w_n", "stat_mean", "stat_var"]
    for vals in frame[cols].itertuples(index=False, name=None):
        key: object = vals[0] if len(keys) == 1 else tuple(vals[: len(keys)])
        out[key] = (float(vals[-3]), float(vals[-2]), float(vals[-1]))
    return out


def _posterior(stat: Optional[Stat], prior: Stat, k: float) -> Stat:
    if stat is None or stat[0] <= 0.0:
        return prior
    n, mean, var = stat
    total = n + k
    post_mean = (n * mean + k * prior[1]) / total
    between = n * k / total * (mean - prior[1]) ** 2
    return total, post_mean, max(1.0, (n * var + k * prior[2] + between) / total)


@dataclass(frozen=True)
class SegmentoCampo:
    supersegment_id: str
    cells: Tuple[Tuple[str, int, float], ...]


class CampoSpeedModel:
    """Campo cargado una vez por proceso; rutas y consultas posteriores memoizadas."""

    def __init__(self, directory: str | Path, calibration_path: str | Path | None = None):
        self.directory = Path(directory).expanduser().resolve()
        if anon_bridge.dentro_del_repo(self.directory):
            raise RuntimeError("SOPTRALOC_CAMPO_DIR no puede apuntar dentro del repo publico")
        config = json.loads((self.directory / "field_config.json").read_text(encoding="utf-8"))
        if int(config.get("format_version", 0)) != 1:
            raise ValueError("formato del campo no soportado; se esperaba format_version=1")
        k = config.get("k") or {}
        self.k_fine = float(k.get("fine", 5.0))
        self.k_15 = float(k.get("15min", 10.0))
        self.k_60 = float(k.get("60min", 20.0))
        self.k_cell = float(k.get("cell", 30.0))
        self._cargar_posterior()
        self._cargar_rutas()
        if calibration_path is None:
            calibration_path = os.environ.get(ENV_CAMPO_CAL, "").strip()
        self.calibration = _leer_calibracion(calibration_path)

    def _cargar_posterior(self) -> None:
        import pandas as pd  # dependencia pesada: solo se importa con truth=campo

        def read(name: str):
            return pd.read_parquet(self.directory / name)

        global_time_frame = read("prior_global_time.parquet")
        self.global_time = _stats_dict(global_time_frame, ["slot", "dow"])
        n = float(global_time_frame.w_n.sum())
        mean = float((global_time_frame.w_n * global_time_frame.stat_mean).sum() / n)
        var = float(
            (global_time_frame.w_n * (global_time_frame.stat_var + global_time_frame.stat_mean ** 2)).sum() / n
            - mean ** 2
        )
        self.global_stat: Stat = (n, mean, max(1.0, var))
        self.cell = _stats_dict(read("prior_cell.parquet"), ["h3"])
        self.cell_dir = _stats_dict(read("prior_cell_dir.parquet"), ["h3", "dir"])
        self.win60 = _stats_dict(read("prior_60min.parquet"), ["h3", "dir", "hour", "dow_type"])
        self.win15 = _stats_dict(read("prior_15min.parquet"), ["h3", "dir", "slot", "dow_type"])
        self.exact = _stats_dict(read("observed_15min.parquet"), ["h3", "dir", "slot", "dow"])

    def _cargar_rutas(self) -> None:
        import pandas as pd  # dependencia pesada: solo se importa con truth=campo

        path = self.directory / _ARCHIVO_RUTAS
        if not path.is_file():
            raise FileNotFoundError("el campo no incluye route_cells.parquet (vista anonima de rutas)")
        frame = pd.read_parquet(path)
        required = {
            "route_key", "origen_pseudo", "destino_pseudo", "segment_seq",
            "supersegment_id", "h3", "dir", "distance_m",
        }
        missing = sorted(required - set(frame.columns))
        if missing:
            raise ValueError(f"route_cells.parquet carece de columnas: {', '.join(missing)}")
        frame = frame.sort_values(["route_key", "segment_seq"], kind="stable")
        self.routes: Dict[str, Tuple[SegmentoCampo, ...]] = {}
        self._pair_to_route: Dict[Tuple[str, str], str] = {}
        endpoint_counts: Dict[Tuple[str, str], Dict[str, int]] = {}
        endpoint_pairs: Dict[str, Tuple[Tuple[str, str], ...]] = {}
        aliases = frame[["route_key", "origen_pseudo", "destino_pseudo"]].drop_duplicates()
        geometry_cols = [
            "route_key", "segment_seq", "supersegment_id", "h3", "dir", "distance_m",
        ]
        frame = frame[geometry_cols].drop_duplicates()
        for route_key, group in frame.groupby("route_key", sort=True):
            route_aliases = aliases[aliases.route_key == route_key]
            pairs = tuple(sorted(set(zip(
                route_aliases.origen_pseudo.astype(str), route_aliases.destino_pseudo.astype(str)
            ))))
            endpoint_pairs[str(route_key)] = pairs
            for pair in pairs:
                endpoint_counts.setdefault(pair, {})[str(route_key)] = 1
            segments = []
            for _seq, seg in group.groupby("segment_seq", sort=True):
                cells = []
                for (cell, direction), part in seg.groupby(["h3", "dir"], sort=True):
                    distance = float(part.distance_m.sum())
                    if distance > 0.0 and math.isfinite(distance):
                        cells.append((str(cell), int(direction) % 8, distance))
                ss_ids = seg.supersegment_id.astype(str).unique()
                if len(ss_ids) != 1:
                    raise ValueError("cada segment_seq debe tener un unico supersegment_id")
                if cells:
                    segments.append(SegmentoCampo(ss_ids[0], tuple(cells)))
            self.routes[str(route_key)] = tuple(segments)
        # Un par fisico puede tener caches duplicados: se escoge el de mayor soporte y se desempata por id.
        for pair, choices in endpoint_counts.items():
            self._pair_to_route[pair] = min(choices, key=lambda rid: (-choices[rid], rid))
        self.n_endpoints = sum(len(pairs) for pairs in endpoint_pairs.values())

    @lru_cache(maxsize=262144)
    def query(self, cell: str, direction: int, slot: int, dow: int) -> Tuple[float, float]:
        """Media y sigma posterior de velocidad para celda/direccion/franja/dow."""
        slot, dow, direction = int(slot) % 96, int(dow) % 7, int(direction) % 8
        hour, dow_type = slot // 4, int(dow >= 5)
        gt = self.global_time.get((slot, dow), self.global_stat)
        broad = self.cell_dir.get((cell, direction)) or self.cell.get(cell) or self.global_stat
        cell_post = _posterior(broad, self.global_stat, self.k_cell)
        prior_time = (
            cell_post[0],
            min(_MAX_VEL, max(_MIN_VEL, cell_post[1] + gt[1] - self.global_stat[1])),
            max(1.0, cell_post[2] + 0.25 * gt[2]),
        )
        post60 = _posterior(self.win60.get((cell, direction, hour, dow_type)), prior_time, self.k_60)
        post15 = _posterior(self.win15.get((cell, direction, slot, dow_type)), post60, self.k_15)
        post = _posterior(self.exact.get((cell, direction, slot, dow)), post15, self.k_fine)
        mu = min(_MAX_VEL, max(_MIN_VEL, float(post[1])))
        sigma = min(45.0, max(1.0, math.sqrt(float(post[2]))))
        return mu, sigma

    def route_key(self, origen_pseudo: str, destino_pseudo: str) -> Optional[str]:
        return self._pair_to_route.get((str(origen_pseudo), str(destino_pseudo)))

    def has_route(self, origen_pseudo: str, destino_pseudo: str) -> bool:
        rid = self.route_key(origen_pseudo, destino_pseudo)
        return bool(rid and self.routes.get(rid))

    @staticmethod
    def latent_key_slot(t_inicio: float, dow: int) -> Tuple[int, int]:
        day_offset = max(0, int(float(t_inicio) // 1440.0))
        return int(float(t_inicio) // 15.0) % 96, (int(dow) + day_offset) % 7

    def latente_supersegmento(self, ss_id: str, slot: int, dow: int, rng: KeyedRNG) -> float:
        """Shock compartido por rollout, supersegmento y franja/tipo de dia."""
        dow_type = int(int(dow) >= 5)
        return rng.normal("campo_ss_v1", str(ss_id), int(slot) % 96, dow_type)

    @lru_cache(maxsize=262144)
    def _tiempo_armonico(self, route_key: str, slot: int, dow: int) -> float:
        """Centro fisico sin Jensen: suma d/mu, equivalente a velocidad armonica."""
        total = 0.0
        for segment in self.routes[str(route_key)]:
            for cell, direction, distance in segment.cells:
                mu, _sigma = self.query(cell, direction, slot, dow)
                total += 0.06 * distance / mu
        return max(0.5, total)

    def _sample_route_calibrado(
        self, route_key: str, slot: int, dow: int, key: Tuple, rng: KeyedRNG,
        *, cv_scale: float, deterministic: bool,
    ) -> float:
        assert self.calibration is not None
        franja = self.calibration["franjas"][_franja_calibracion(slot, dow)]
        center = self._tiempo_armonico(route_key, slot, dow)
        linear = franja["intercept"] + self.calibration["b_log_t0"] * math.log(center)
        residual_p50 = franja["residual_p50"]
        if deterministic:
            residual = residual_p50
        else:
            probability = rng.u("campo_cal_emos_v1", str(route_key), int(slot), int(dow), *key)
            sampled = _cuantil_empirico(franja["residuals"], probability)
            residual = residual_p50 + float(cv_scale) * (sampled - residual_p50)
        return max(0.5, math.exp(linear + residual))

    def sample_route(
        self,
        route_key: str,
        t_inicio: float,
        dow: int,
        key: Tuple,
        rng: KeyedRNG,
        *,
        cv_scale: float = 1.0,
        deterministic: bool = False,
    ) -> Optional[float]:
        """Suma longitud/velocidad sobre los supersegmentos; None si no hay ruta."""
        segments = self.routes.get(str(route_key))
        if not segments:
            return None
        slot, actual_dow = self.latent_key_slot(t_inicio, dow)
        if self.calibration is not None:
            return self._sample_route_calibrado(
                str(route_key), slot, actual_dow, key, rng,
                cv_scale=cv_scale, deterministic=deterministic,
            )
        total = 0.0
        for seq, segment in enumerate(segments):
            z_ss = 0.0 if deterministic else self.latente_supersegmento(
                segment.supersegment_id, slot, actual_dow, rng
            )
            for cell, direction, distance in segment.cells:
                mu, sigma = self.query(cell, direction, slot, actual_dow)
                if deterministic:
                    speed = mu
                else:
                    z_local = rng.normal(
                        "campo_cell_v1", segment.supersegment_id, seq, cell, direction, *key
                    )
                    z = math.sqrt(_RHO_SS) * z_ss + math.sqrt(1.0 - _RHO_SS) * z_local
                    speed = min(_MAX_VEL, max(_MIN_VEL, mu + sigma * float(cv_scale) * z))
                total += 0.06 * distance / speed
        return max(0.5, total)

    def sample_between(
        self,
        origen_pseudo: str,
        destino_pseudo: str,
        t_inicio: float,
        dow: int,
        key: Tuple,
        rng: KeyedRNG,
        *,
        cv_scale: float = 1.0,
        deterministic: bool = False,
    ) -> Optional[float]:
        rid = self.route_key(origen_pseudo, destino_pseudo)
        if rid is None:
            return None
        return self.sample_route(
            rid, t_inicio, dow, key, rng, cv_scale=cv_scale, deterministic=deterministic
        )

    def summary(self) -> Dict[str, float]:
        out = {
            "campo_n_rutas": float(len(self.routes)),
            "campo_n_pares_seudonimos": float(len(self._pair_to_route)),
            "campo_n_celdas_posterior_exacto": float(len(self.exact)),
        }
        if self.calibration is not None:
            out["campo_calibrada"] = 1.0
        return out


@lru_cache(maxsize=8)
def _cached_field(raw_directory: str, raw_calibration: str) -> CampoSpeedModel:
    return CampoSpeedModel(raw_directory, calibration_path=raw_calibration)


def cargar_campo_desde_entorno() -> CampoSpeedModel:
    raw = os.environ.get(ENV_CAMPO_DIR, "").strip()
    if not raw:
        raise RuntimeError("truth=campo requiere SOPTRALOC_CAMPO_DIR (directorio privado fuera del repo)")
    raw_calibration = os.environ.get(ENV_CAMPO_CAL, "").strip()
    calibration = str(Path(raw_calibration).expanduser().resolve()) if raw_calibration else ""
    return _cached_field(str(Path(raw).expanduser().resolve()), calibration)
