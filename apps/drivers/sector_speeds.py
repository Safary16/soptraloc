"""Agregación privada de DriverLocation a hechos de velocidad por sector.

No se escriben coordenadas de puntos, timestamps exactos, conductores ni días
naturales. La unidad mínima persistida es ``geohash6 × dir8 × 15min × dow``.
Geohash-6 tiene ~0,61 × 1,22 km en el ecuador (~0,61 × 1,02 km a 33° de
latitud, ~0,62 km²), equivalente en área a H3 resolución 8 (~0,62 km²).
"""
from dataclasses import dataclass
import csv
import json
import math
import os
from pathlib import Path
import tempfile

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone

from .models import DriverLocation


BASE32 = "0123456789bcdefghjkmnpqrstuvwxyz"
DIRECTION_NAMES = ("N", "NE", "E", "SE", "S", "SO", "O", "NO")
DOW_NAMES = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")
FIELDS = (
    "cell", "cell_system", "lat", "lon", "dir", "dir_nombre", "slot", "franja",
    "dow", "dow_nombre", "night", "night_mask", "speed", "mean", "p10", "p50",
    "p90", "n",
)


@dataclass
class ExportResult:
    output_path: str
    rows_written: int
    points_read: int
    segments_used: int
    night_segments: int
    groups_suppressed: int


def geohash6(lat, lng, precision=6):
    """Devuelve (celda, latitud_centro, longitud_centro), sin dependencias."""
    if not (5 <= int(precision) <= 9):
        raise ValueError("La precisión geohash debe estar entre 5 y 9")
    lat_interval = [-90.0, 90.0]
    lng_interval = [-180.0, 180.0]
    result = []
    even_bit = True
    bit = 0
    char = 0
    while len(result) < int(precision):
        if even_bit:
            middle = sum(lng_interval) / 2
            if lng >= middle:
                char |= 1 << (4 - bit)
                lng_interval[0] = middle
            else:
                lng_interval[1] = middle
        else:
            middle = sum(lat_interval) / 2
            if lat >= middle:
                char |= 1 << (4 - bit)
                lat_interval[0] = middle
            else:
                lat_interval[1] = middle
        even_bit = not even_bit
        if bit < 4:
            bit += 1
        else:
            result.append(BASE32[char])
            bit = 0
            char = 0
    return "".join(result), sum(lat_interval) / 2, sum(lng_interval) / 2


def haversine_km(lat1, lng1, lat2, lng2):
    lat1, lng1, lat2, lng2 = map(math.radians, (lat1, lng1, lat2, lng2))
    dlat, dlng = lat2 - lat1, lng2 - lng1
    value = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 6371.0088 * 2 * math.asin(min(1.0, math.sqrt(value)))


def bearing_degrees(lat1, lng1, lat2, lng2):
    lat1, lat2 = math.radians(lat1), math.radians(lat2)
    delta_lng = math.radians(lng2 - lng1)
    y = math.sin(delta_lng) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(delta_lng)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def direction8(bearing):
    # Misma convención del campo: redondeo a 8 rumbos y O/SO para poniente.
    return int(round(bearing / 45.0)) % 8


def is_night_local(moment):
    local = timezone.localtime(moment)
    return local.hour >= 22 or local.hour < 6


def _quantile(sorted_values, quantile):
    if not sorted_values:
        return None
    position = (len(sorted_values) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return sorted_values[lower]
    fraction = position - lower
    return sorted_values[lower] * (1 - fraction) + sorted_values[upper] * fraction


def aggregate_locations(desde, hasta, *, min_samples=5, min_drivers=2, max_accuracy_m=100.0, precision=6):
    """Consume puntos en streaming y devuelve sólo agregados más estadísticas.

    La máscara [22:00, 06:00) no forma grupos por unidad ni por fecha: todas
    las sondas nocturnas se mezclan exclusivamente por sector/rumbo/franja/dow.
    Los conjuntos de ids se usan en RAM únicamente para el umbral k y jamás se
    incluyen en la salida.
    """
    if not desde or not hasta or desde >= hasta:
        raise ValidationError("El intervalo debe tener desde < hasta")
    if min_samples < 1 or min_drivers < 1:
        raise ValidationError("Los umbrales de privacidad deben ser positivos")

    # Cada valor contiene velocidades agregables, nunca coordenadas/timestamps.
    groups = {}
    points_read = 0
    segments_used = 0
    night_segments = 0
    previous = None
    previous_driver = None
    queryset = DriverLocation.objects.filter(
        timestamp__gte=desde,
        timestamp__lt=hasta,
    ).order_by("driver_id", "timestamp", "id").values(
        "driver_id", "timestamp", "lat", "lng", "accuracy",
    ).iterator(chunk_size=2000)

    for point in queryset:
        points_read += 1
        driver_id = point["driver_id"]
        if driver_id != previous_driver:
            previous = None
            previous_driver = driver_id
        try:
            lat = float(point["lat"])
            lng = float(point["lng"])
        except (TypeError, ValueError):
            previous = None
            continue
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            previous = None
            continue
        accuracy = point["accuracy"]
        if max_accuracy_m is not None and accuracy is not None and accuracy > max_accuracy_m:
            previous = None
            continue
        current = (point["timestamp"], lat, lng)
        if previous is not None:
            delta_seconds = (current[0] - previous[0]).total_seconds()
            if 2 <= delta_seconds <= 120:
                distance_km = haversine_km(previous[1], previous[2], lat, lng)
                speed = distance_km / (delta_seconds / 3600.0)
                # Mismo filtro sanitario del campo: en movimiento y sin saltos GPS.
                if 5.0 < speed <= 125.0:
                    moment = timezone.localtime(current[0])
                    cell, center_lat, center_lng = geohash6(lat, lng, precision)
                    direction = direction8(bearing_degrees(previous[1], previous[2], lat, lng))
                    slot = moment.hour * 4 + moment.minute // 15
                    dow = moment.weekday()
                    night = is_night_local(current[0])
                    key = (cell, direction, slot, dow)
                    if key not in groups:
                        groups[key] = {
                            "speeds": [], "driver_ids": set(), "center": (center_lat, center_lng),
                            "night": night,
                        }
                    group = groups[key]
                    group["speeds"].append(speed)
                    group["driver_ids"].add(driver_id)
                    segments_used += 1
                    night_segments += int(night)
        previous = current

    rows = []
    groups_suppressed = 0
    for (cell, direction, slot, dow), group in groups.items():
        speeds = group["speeds"]
        if len(speeds) < min_samples or len(group["driver_ids"]) < min_drivers:
            groups_suppressed += 1
            continue
        speeds.sort()
        mean = sum(speeds) / len(speeds)
        p10 = _quantile(speeds, 0.10)
        p50 = _quantile(speeds, 0.50)
        p90 = _quantile(speeds, 0.90)
        center_lat, center_lng = group["center"]
        hour, quarter = divmod(slot, 4)
        night = group["night"]
        rows.append({
            "cell": cell,
            "cell_system": f"geohash{precision}",
            "lat": round(center_lat, 6),
            "lon": round(center_lng, 6),
            "dir": direction,
            "dir_nombre": DIRECTION_NAMES[direction],
            "slot": slot,
            "franja": f"{hour:02d}:{quarter * 15:02d}",
            "dow": dow,
            "dow_nombre": DOW_NAMES[dow],
            "night": int(night),
            # Ninguna fila lleva unidad; nocturno tampoco forma cluster por conductor.
            "night_mask": "sin_identidad_unidad" if night else "agregado_sin_identidad",
            "speed": round(mean, 3),
            "mean": round(mean, 3),
            "p10": round(p10, 3),
            "p50": round(p50, 3),
            "p90": round(p90, 3),
            "n": len(speeds),
        })
    rows.sort(key=lambda row: (row["cell"], row["dir"], row["slot"], row["dow"]))
    return rows, {
        "points_read": points_read,
        "segments_used": segments_used,
        "night_segments": night_segments,
        "groups_suppressed": groups_suppressed,
    }


def private_destination(raw_path):
    """Exige ruta absoluta fuera del repo público y directorio cerrado (700)."""
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        raise ValidationError("--salida debe ser una ruta absoluta privada")
    destination = path.resolve()
    public_root = Path(settings.BASE_DIR).resolve()
    if destination == public_root or public_root in destination.parents:
        raise ValidationError("La salida no puede quedar dentro del repositorio público")
    destination.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    mode = destination.parent.stat().st_mode & 0o777
    if mode & 0o077:
        raise ValidationError("El directorio de salida debe tener permisos 700")
    if destination.suffix.lower() not in {".csv", ".json"}:
        raise ValidationError("La salida debe terminar en .csv o .json")
    return destination


def write_private_output(destination, rows, metadata):
    """Escritura atómica en el mismo directorio; archivo final siempre 600."""
    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="",
        dir=destination.parent,
        prefix=".velocidades-",
        suffix=".tmp",
        delete=False,
    )
    temporary = Path(handle.name)
    try:
        with handle:
            if destination.suffix.lower() == ".csv":
                writer = csv.DictWriter(handle, fieldnames=FIELDS, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(rows)
            else:
                json.dump({"metadata": metadata, "filas": rows}, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
        os.chmod(destination, 0o600)
    finally:
        if temporary.exists():
            temporary.unlink()


def export_speed_facts(desde, hasta, salida, **options):
    destination = private_destination(salida)
    rows, stats = aggregate_locations(desde, hasta, **options)
    metadata = {
        "desde": desde.isoformat(),
        "hasta_exclusivo": hasta.isoformat(),
        "esquema": "geohash6_dir8_15min_dow",
        "speed": "media_kmh",
        "mascara_nocturna": "22:00-06:00 agregada sin unidad ni fecha natural",
        **stats,
    }
    write_private_output(destination, rows, metadata)
    return ExportResult(str(destination), len(rows), **stats)
