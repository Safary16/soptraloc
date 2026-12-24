"""Estado de sólo lectura para el radar operacional.

Ningún proveedor escribe en modelos ni en la fuente. ``archivo`` consume el
contrato del simulador; ``db`` normaliza los modelos al mismo esquema visual.
"""
from datetime import timedelta
import json
import math
import os
from pathlib import Path

from django.conf import settings
from django.db.models import Q, Window, F
from django.db.models.functions import RowNumber
from django.utils import timezone

from apps.cds.models import CD
from apps.core.services.mapbox import MapboxService
from apps.programaciones.models import Programacion

from .models import DriverLocation


ACTIVE_STATES = {"programado", "asignado", "en_ruta", "vacio_en_ruta", "incidente"}
FINISHED_STATES = {"entregado", "soltado", "descargado", "vacio", "en_patio", "devuelto"}
CAMION_STATES = {"en_ruta", "en_cd", "libre", "falla"}
SERVICIO_STATES = {"programado", "asignado", "en_ruta", "entregado", "atrasado"}


class RadarSourceError(Exception):
    """Error seguro para devolver al cliente sin revelar rutas del servidor."""


def _minutes_at(dt):
    local = timezone.localtime(dt) if timezone.is_aware(dt) else dt
    return local.hour * 60 + local.minute


def _iso(dt):
    return dt.isoformat() if dt else None


def _float(value, field, *, minimum=None, maximum=None):
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise RadarSourceError(f"Campo numérico inválido: {field}") from exc
    if not math.isfinite(result):
        raise RadarSourceError(f"Campo numérico inválido: {field}")
    if minimum is not None and result < minimum:
        raise RadarSourceError(f"Valor fuera de rango: {field}")
    if maximum is not None and result > maximum:
        raise RadarSourceError(f"Valor fuera de rango: {field}")
    return result


def _window_minutes(start, end):
    if not start and not end:
        return None
    start = start or end
    end = end or start
    start_local = timezone.localtime(start)
    end_local = timezone.localtime(end)
    days = (end_local.date() - start_local.date()).days
    return [_minutes_at(start), _minutes_at(end) + days * 1440]


def _risk(estimated, window_end, *, critical=False, failure=False, finished=False):
    """Verde/ámbar/rojo; crítico siempre rojo aunque el ETA aún cierre."""
    if critical or failure:
        return "rojo", "servicio crítico" if critical else "camión o servicio en falla"
    if estimated is None:
        return ("verde", "servicio finalizado") if finished else ("ambar", "ETA no disponible")
    if window_end is None:
        return "ambar", "sin ventana para evaluar ETA"
    margin = (window_end - estimated).total_seconds() / 60.0
    if margin < 0:
        return "rojo", f"ETA excede la ventana por {abs(margin):.0f} min"
    if margin <= 15 and not finished:
        return "ambar", f"quedan {max(0, margin):.0f} min de margen"
    return "verde", "dentro de ventana"


def _incident_failure(programacion):
    if programacion.container.estado == "incidente":
        return True
    incidents = programacion.incidentes_registrados or []
    if isinstance(incidents, dict):
        incidents = [incidents]
    for incident in incidents:
        if isinstance(incident, str):
            text = incident.casefold()
        elif isinstance(incident, dict):
            text = " ".join(str(incident.get(key, "")) for key in ("tipo", "estado", "detalle")).casefold()
        else:
            continue
        if any(word in text for word in ("falla", "avería", "averia", "breakdown")):
            return True
    return False


def _programacion_eta(programacion, now):
    """Timestamp estimado sin llamar a APIs externas desde el radar."""
    if programacion.fecha_arribo_cd:
        return programacion.fecha_arribo_cd
    if programacion.eta_recalculado_min is not None:
        base = programacion.ultima_actualizacion_tracking or now
        return base + timedelta(minutes=programacion.eta_recalculado_min)
    if programacion.eta_minutos is None:
        return None
    base = programacion.fecha_inicio_ruta or programacion.fecha_programada
    return base + timedelta(minutes=programacion.eta_minutos) if base else None


def _programacion_state(programacion, eta_timestamp, window_end, finished):
    if finished:
        return "entregado"
    if eta_timestamp and window_end and eta_timestamp > window_end:
        return "atrasado"
    container_state = programacion.container.estado
    if container_state in {"en_ruta", "vacio_en_ruta", "incidente"}:
        return "en_ruta"
    if container_state == "asignado" or programacion.driver_id:
        return "asignado"
    return "programado"


def _circle_coordinates(lat, lng, radius_m, vertices=48):
    coords = []
    for index in range(vertices):
        angle = index / vertices * 2 * math.pi
        delta_lat = radius_m / 111320.0
        delta_lng = radius_m / (111320.0 * max(0.01, math.cos(math.radians(lat))))
        coords.append([
            round(lng + delta_lng * math.cos(angle), 7),
            round(lat + delta_lat * math.sin(angle), 7),
        ])
    coords.append(coords[0])
    return coords


def geocercas():
    """CD activos convertidos a polígonos GeoJSON de radio en metros."""
    features = []
    for cd in CD.objects.filter(activo=True).order_by("id"):
        if cd.lat is None or cd.lng is None or not cd.geocerca_radio_m:
            continue
        lat, lng, radius = float(cd.lat), float(cd.lng), int(cd.geocerca_radio_m)
        features.append({
            "type": "Feature",
            "id": f"cd-{cd.pk}",
            "properties": {
                "id": cd.pk,
                "codigo": cd.codigo,
                "nombre": cd.nombre,
                "radio_m": radius,
            },
            "geometry": {
                "type": "Polygon",
                "coordinates": [_circle_coordinates(lat, lng, radius)],
            },
        })
    return {"type": "FeatureCollection", "features": features}


def _db_services(now):
    today = timezone.localdate(now)
    queryset = Programacion.objects.filter(
        Q(fecha_programada__date=today) | Q(container__estado__in=ACTIVE_STATES)
    ).select_related("container", "driver", "cd").order_by("fecha_programada", "id")

    services = []
    for programacion in queryset:
        finished = programacion.container.estado in FINISHED_STATES
        failure = _incident_failure(programacion)
        critical = programacion.urgencia_servicio == "CRITICO"
        eta_timestamp = _programacion_eta(programacion, now)
        window_end = programacion.ventana_horaria_fin or programacion.fecha_programada
        color, reason = _risk(
            eta_timestamp,
            window_end,
            critical=critical,
            failure=failure,
            finished=finished,
        )
        service_id = str(programacion.pk)
        cd = programacion.cd
        services.append({
            "id": service_id,
            "destino": cd.nombre if cd else None,
            "lat": float(cd.lat) if cd and cd.lat is not None else None,
            "lng": float(cd.lng) if cd and cd.lng is not None else None,
            "ventana": _window_minutes(
                programacion.ventana_horaria_inicio or programacion.fecha_programada,
                programacion.ventana_horaria_fin or programacion.fecha_programada,
            ),
            "ventana_iso": [
                _iso(programacion.ventana_horaria_inicio or programacion.fecha_programada),
                _iso(programacion.ventana_horaria_fin or programacion.fecha_programada),
            ],
            "eta_min": _minutes_at(eta_timestamp) if eta_timestamp else None,
            "eta_timestamp": _iso(eta_timestamp),
            "eta_minutos": programacion.eta_recalculado_min
                if programacion.eta_recalculado_min is not None else programacion.eta_minutos,
            "estado": _programacion_state(programacion, eta_timestamp, window_end, finished),
            "estado_operativo": programacion.container.estado,
            "critico": critical,
            "expo": programacion.tipo_movimiento == "expo",
            "camion": str(programacion.driver_id) if programacion.driver_id else None,
            "conductor": programacion.driver.nombre if programacion.driver else None,
            "patente": programacion.driver.patente if programacion.driver else None,
            "fecha_inicio_ruta": _iso(programacion.fecha_inicio_ruta),
            "fecha_arribo_cd": _iso(programacion.fecha_arribo_cd),
            "en_falla": failure,
            "riesgo_color": color,
            "riesgo": {"color": color, "motivo": reason},
        })
    return services


def _db_trucks(services, now):
    latest = DriverLocation.objects.filter(driver__activo=True).annotate(
        position_rank=Window(
            expression=RowNumber(),
            partition_by=[F("driver_id")],
            order_by=F("timestamp").desc(),
        )
    ).filter(position_rank=1).select_related("driver").order_by("driver_id")

    by_driver = {}
    for service in services:
        if service["camion"] and service["estado"] != "entregado":
            by_driver.setdefault(service["camion"], []).append(service)

    stale_after = int(getattr(settings, "RADAR_GPS_STALE_MINUTES", 15))
    trucks = []
    for location in latest:
        driver = location.driver
        driver_id = str(driver.pk)
        related = by_driver.get(driver_id, [])
        current = related[0] if related else None
        failure = bool(current and current["en_falla"])
        if failure:
            state = "falla"
        elif current and current["fecha_arribo_cd"]:
            state = "en_cd"
        elif current and current["estado"] in {"en_ruta", "atrasado"}:
            state = "en_ruta"
        elif current:
            state = "en_cd" if current["estado_operativo"] == "entregado" else "libre"
        else:
            state = "libre"
        age_seconds = max(0, int((now - location.timestamp).total_seconds()))
        trucks.append({
            "id": driver_id,
            "nombre": driver.nombre,
            "patente": driver.patente,
            "lat": float(location.lat),
            "lng": float(location.lng),
            "estado": state,
            "servicio": current["id"] if current else None,
            "factor": None,
            "timestamp": location.timestamp.isoformat(),
            "antiguedad_seg": age_seconds,
            "antiguedad_min": round(age_seconds / 60.0, 1),
            "dato_obsoleto": age_seconds > stale_after * 60,
            "accuracy_m": location.accuracy,
            "en_falla": failure,
        })
    return trucks


def _load_private_json(env_name, max_bytes):
    raw_path = os.environ.get(env_name, "").strip()
    if not raw_path:
        return None
    try:
        path = Path(raw_path).expanduser()
        if path.stat().st_size > max_bytes:
            raise RadarSourceError("El archivo configurado excede el tamaño permitido")
        with path.open("r", encoding="utf-8") as stream:
            return json.load(stream)
    except RadarSourceError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        # El mensaje nunca incluye la ruta ni el contenido del archivo privado.
        raise RadarSourceError("No se pudo leer el archivo privado configurado") from exc


def _file_state(payload):
    if not isinstance(payload, dict):
        raise RadarSourceError("El estado del simulador debe ser un objeto JSON")
    for key in ("t_min", "camiones", "servicios"):
        if key not in payload:
            raise RadarSourceError(f"Falta el campo requerido: {key}")
    if not isinstance(payload["camiones"], list) or not isinstance(payload["servicios"], list):
        raise RadarSourceError("Camiones y servicios deben ser listas")

    t_min = int(_float(payload["t_min"], "t_min", minimum=0))
    trucks = []
    for raw in payload["camiones"]:
        if not isinstance(raw, dict):
            raise RadarSourceError("Cada camión debe ser un objeto")
        state = str(raw.get("estado", "libre"))
        if state not in CAMION_STATES:
            raise RadarSourceError("Estado de camión no reconocido")
        if raw.get("lat") is None or raw.get("lng") is None:
            raise RadarSourceError(
                "camion sin coordenadas (lat/lng): exporta el estado con "
                "SOPTRALOC_SIM_COORDS apuntando al CSV de nodos"
            )
        trucks.append({
            "id": str(raw["id"]),
            "lat": _float(raw.get("lat"), "lat", minimum=-90, maximum=90),
            "lng": _float(raw.get("lng"), "lng", minimum=-180, maximum=180),
            "estado": state,
            "servicio": str(raw["servicio"]) if raw.get("servicio") is not None else None,
            "factor": _float(raw["factor"], "factor", minimum=0) if raw.get("factor") is not None else None,
            "timestamp": None,
            "antiguedad_seg": None,
            "antiguedad_min": None,
            "dato_obsoleto": False,
            "en_falla": state == "falla",
        })

    services = []
    for raw in payload["servicios"]:
        if not isinstance(raw, dict):
            raise RadarSourceError("Cada servicio debe ser un objeto")
        window = raw.get("ventana")
        if not isinstance(window, list) or len(window) != 2:
            raise RadarSourceError("La ventana debe contener [inicio, fin]")
        window = [int(_float(value, "ventana")) for value in window]
        if window[1] < window[0]:
            raise RadarSourceError("La ventana termina antes de su inicio")
        eta_min = int(_float(raw["eta_min"], "eta_min")) if raw.get("eta_min") is not None else None
        critical = bool(raw.get("critico", False))
        estimated = None if eta_min is None else timedelta(minutes=eta_min)
        window_end = None if window is None else timedelta(minutes=window[1])
        # Simulación: comparamos minutos en un reloj común, nunca contra wall-clock.
        state = str(raw.get("estado", "programado"))
        if state not in SERVICIO_STATES:
            raise RadarSourceError("Estado de servicio no reconocido")
        failure = any(
            truck["id"] == str(raw.get("camion")) and truck["estado"] == "falla"
            for truck in trucks
        )
        color, reason = _risk(
            estimated,
            window_end,
            critical=critical,
            failure=failure,
            finished=state == "entregado",
        )
        if eta_min is not None and eta_min > window[1] and state != "entregado":
            state = "atrasado"
        services.append({
            "id": str(raw["id"]),
            "destino": str(raw.get("destino", "")),
            "lat": _float(raw.get("lat"), "lat", minimum=-90, maximum=90),
            "lng": _float(raw.get("lng"), "lng", minimum=-180, maximum=180),
            "ventana": window,
            "ventana_iso": None,
            "eta_min": eta_min,
            "eta_timestamp": None,
            "eta_minutos": None if eta_min is None else max(0, eta_min - t_min),
            "estado": state,
            "estado_operativo": state,
            "critico": critical,
            "expo": bool(raw.get("expo", False)),
            "camion": str(raw["camion"]) if raw.get("camion") is not None else None,
            "en_falla": failure,
            "riesgo_color": color,
            "riesgo": {"color": color, "motivo": reason},
        })

    events = payload.get("eventos", [])
    pivots = payload.get("pivotes", [])
    if not isinstance(events, list) or not isinstance(pivots, list):
        raise RadarSourceError("Eventos y pivotes deben ser listas")
    decisions = payload.get("decisiones", [])
    restrictions = payload.get("restricciones", {})
    if not isinstance(decisions, list) or not all(isinstance(item, dict) for item in decisions):
        raise RadarSourceError("Las explicaciones de decisiones deben ser una lista de objetos")
    if not isinstance(restrictions, dict):
        raise RadarSourceError("Las restricciones del simulador deben ser un objeto")
    latest_by_service = {}
    for decision in decisions:
        service_id = decision.get("servicio")
        if service_id is not None:
            latest_by_service[str(service_id)] = decision
    for service in services:
        service["por_que"] = latest_by_service.get(service["id"])
    return {
        "fuente": "archivo",
        "t_min": t_min,
        "hora": payload.get("hora") or f"{(t_min // 60) % 24:02d}:{t_min % 60:02d}",
        "camiones": trucks,
        "servicios": services,
        "eventos": events,
        "pivotes": pivots,
        "decisiones": decisions,
        "restricciones": restrictions,
    }


def _congestion_properties(feature, minimum_samples):
    properties = dict(feature.get("properties") or {})
    speed = None
    for key in ("velocidad_kmh", "speed_kmh", "speed", "mean", "p50"):
        if properties.get(key) is not None:
            try:
                speed = float(properties[key])
            except (TypeError, ValueError):
                speed = None
            break
    samples = None
    for key in ("n", "muestras", "n_sondeos", "puntos", "cobertura_n"):
        if properties.get(key) is not None:
            try:
                samples = int(properties[key])
            except (TypeError, ValueError):
                samples = 0
            break
    coverage = properties.get("cobertura", properties.get("coverage"))
    if samples is None and coverage is not None:
        try:
            samples = int(coverage)
        except (TypeError, ValueError):
            samples = 1 if coverage is True else 0
    samples = samples or 0
    observed = speed is not None and samples >= minimum_samples
    properties.update({
        "_radar_speed": speed if observed else None,
        "_radar_speed_raw": speed,
        "_radar_samples": samples,
        "_radar_has_data": observed,
        "_radar_value_source": "sondeo" if observed else "prior",
        "_radar_coverage_text": (
            f"{samples} observaciones" if samples else "sin sondeo; valor prior, no observación"
        ),
    })
    normalized = dict(feature)
    normalized["properties"] = properties
    return normalized, observed


def congestion_layer():
    """Capa opcional: nunca revela su ruta y distingue prior de observación."""
    if not os.environ.get("SOPTRALOC_RADAR_CONGESTION_GEOJSON", "").strip():
        return {"disponible": False, "visible": False, "motivo": "variable_de_entorno_no_configurada"}
    max_bytes = int(getattr(settings, "RADAR_CONGESTION_MAX_BYTES", 25 * 1024 * 1024))
    payload = _load_private_json("SOPTRALOC_RADAR_CONGESTION_GEOJSON", max_bytes)
    if not isinstance(payload, dict) or payload.get("type") != "FeatureCollection":
        raise RadarSourceError("La congestión debe ser un FeatureCollection GeoJSON")
    features = payload.get("features")
    if not isinstance(features, list):
        raise RadarSourceError("La congestión no contiene features válidas")
    minimum_samples = int(getattr(settings, "RADAR_CONGESTION_MIN_SAMPLES", 5))
    normalized = []
    observed_count = 0
    for feature in features:
        if not isinstance(feature, dict) or not isinstance(feature.get("geometry"), dict):
            continue
        item, observed = _congestion_properties(feature, minimum_samples)
        normalized.append(item)
        observed_count += int(observed)
    total = len(normalized)
    without_data = total - observed_count
    return {
        "disponible": True,
        "visible": True,
        "min_muestras": minimum_samples,
        "cobertura": {
            "sectores_totales": total,
            "sectores_observados": observed_count,
            "sectores_prior": without_data,
            "porcentaje_observado": round(100.0 * observed_count / total, 2) if total else 0.0,
            "regla": "Sin muestras suficientes el valor es prior, no velocidad observada.",
        },
        "geojson": {"type": "FeatureCollection", "features": normalized},
    }


def _summary(services, trucks):
    return {
        "camiones": len(trucks),
        "camiones_en_falla": sum(truck["estado"] == "falla" for truck in trucks),
        "servicios": len(services),
        "servicios_criticos": sum(service["critico"] for service in services),
        "servicios_expo": sum(service["expo"] for service in services),
        "riesgo_rojo": sum(service["riesgo_color"] == "rojo" for service in services),
        "riesgo_ambar": sum(service["riesgo_color"] == "ambar" for service in services),
        "riesgo_verde": sum(service["riesgo_color"] == "verde" for service in services),
        "gps_obsoletos": sum(bool(truck.get("dato_obsoleto")) for truck in trucks),
    }


def radar_state(source="db"):
    """Construye la respuesta homogénea; excepciones controladas por la vista."""
    if source == "archivo":
        payload = _load_private_json("SOPTRALOC_RADAR_ESTADO_JSON", 10 * 1024 * 1024)
        if payload is None:
            raise RadarSourceError("Fuente archivo no configurada")
        state = _file_state(payload)
    elif source == "db":
        now = timezone.now()
        services = _db_services(now)
        state = {
            "fuente": "db",
            "t_min": _minutes_at(now),
            "hora": timezone.localtime(now).strftime("%H:%M"),
            "camiones": _db_trucks(services, now),
            "servicios": services,
            "eventos": [],
            "pivotes": [],
        }
    else:
        raise ValueError("Fuente no soportada")

    now = timezone.now()
    result = {
        "success": True,
        "generado_en": now.isoformat(),
        **state,
        "geocercas": geocercas(),
        "resumen": _summary(state["servicios"], state["camiones"]),
        "mapbox_cache": MapboxService.cache_stats()["total"],
    }
    try:
        result["congestion"] = congestion_layer()
    except RadarSourceError as exc:
        result["congestion"] = {
            "disponible": True,
            "visible": False,
            "error": str(exc),
        }
    return result
