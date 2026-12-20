"""Cliente único de Mapbox con caché geográfica y métricas de consumo.

Todas las llamadas HTTP del proyecto entran por ``_request_cached``. La clave
nunca contiene el token: incluye endpoint, perfil y coordenadas cuantizadas a
una malla configurable (0,0005° ≈ 50 m de latitud por defecto).
"""
from copy import deepcopy
import hashlib
import json
import logging

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)


class MapboxService:
    """Integración con Directions y Geocoding; compatible con la API previa."""

    CACHE_VERSION = "v1"
    _MISS = object()

    @classmethod
    def get_access_token(cls):
        """Obtiene el token desde settings, sin escribirlo en claves ni logs."""
        return getattr(
            settings,
            "MAPBOX_API_KEY",
            getattr(settings, "MAPBOX_ACCESS_TOKEN", None),
        )

    @classmethod
    def get_route_signature(cls, geometry):
        """Genera una firma SHA-256 única para una geometría de ruta."""
        if not geometry:
            return None
        if isinstance(geometry, (dict, list)):
            geometry = json.dumps(geometry, sort_keys=True)
        return hashlib.sha256(geometry.encode()).hexdigest()

    @classmethod
    def _quantized_coordinate(cls, value):
        precision = float(getattr(settings, "MAPBOX_CACHE_PRECISION_DEGREES", 0.0005))
        if precision <= 0:
            raise ValueError("MAPBOX_CACHE_PRECISION_DEGREES debe ser positivo")
        quantized = round(float(value) / precision) * precision
        # Evita '-0.0' y limita artefactos binarios en la identidad de caché.
        return round(quantized + 0.0, 6)

    @classmethod
    def _cache_key(cls, kind, identity):
        canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return f"mapbox:{cls.CACHE_VERSION}:{kind}:{digest}"

    @staticmethod
    def _counter_key(metric, kind="total"):
        return f"mapbox:stats:{metric}:{kind}"

    @classmethod
    def _bump_counter(cls, metric, kind):
        for counter_kind in ("total", kind):
            key = cls._counter_key(metric, counter_kind)
            try:
                cache.add(key, 0, timeout=None)
                cache.incr(key)
            except (ValueError, TypeError):
                # Backend sin incr: mantiene métricas best-effort sin romper rutas.
                try:
                    cache.set(key, int(cache.get(key, 0)) + 1, timeout=None)
                except Exception:
                    logger.debug("No fue posible actualizar métrica Mapbox", exc_info=True)
            except Exception:
                logger.debug("Backend de caché no disponible para métricas", exc_info=True)

    @classmethod
    def cache_stats(cls):
        """Llamadas HTTP reales y respuestas evitadas, global y por operación."""
        kinds = ("route", "alternatives", "geocode")
        result = {}
        for kind in ("total",) + kinds:
            upstream = int(cache.get(cls._counter_key("upstream", kind), 0) or 0)
            hits = int(cache.get(cls._counter_key("hits", kind), 0) or 0)
            misses = int(cache.get(cls._counter_key("misses", kind), 0) or 0)
            denominator = upstream + hits
            result[kind] = {
                "llamadas_reales": upstream,
                "servidas_cache": hits,
                "cache_misses": misses,
                "hit_rate_pct": round(100.0 * hits / denominator, 2) if denominator else 0.0,
            }
        return result

    @classmethod
    def reset_cache_stats(cls):
        for metric in ("upstream", "hits", "misses"):
            for kind in ("total", "route", "alternatives", "geocode"):
                cache.delete(cls._counter_key(metric, kind))

    @classmethod
    def _request_cached(cls, *, kind, identity, url, params, ttl, transform):
        """Una sola frontera HTTP; sólo respuestas HTTP válidas se cachean."""
        use_cache = bool(getattr(settings, "MAPBOX_CACHE_ENABLED", True))
        key = cls._cache_key(kind, identity)
        if use_cache:
            try:
                cached = cache.get(key, cls._MISS)
            except Exception:
                cached = cls._MISS
                logger.debug("Falló lectura de caché Mapbox", exc_info=True)
            if cached is not cls._MISS:
                cls._bump_counter("hits", kind)
                return deepcopy(cached)
            cls._bump_counter("misses", kind)

        cls._bump_counter("upstream", kind)
        try:
            response = requests.get(
                url,
                params=params,
                timeout=float(getattr(settings, "MAPBOX_HTTP_TIMEOUT_SECONDS", 10)),
            )
            response.raise_for_status()
            result = transform(response.json())
        except Exception as exc:
            # Los errores de red/HTTP no se cachean: el próximo intento puede sanar.
            logger.error("Error HTTP Mapbox (%s): %s", kind, exc)
            return {"success": False, "error": str(exc)}

        if use_cache:
            try:
                cache.set(key, deepcopy(result), timeout=int(ttl))
            except Exception:
                logger.debug("Falló escritura de caché Mapbox", exc_info=True)
        return result

    @classmethod
    def _route_identity(cls, origin_lng, origin_lat, dest_lng, dest_lat, alternatives):
        return {
            "endpoint": "directions/v5",
            "profile": "driving",
            "alternatives": bool(alternatives),
            "coordinates": [
                [cls._quantized_coordinate(origin_lng), cls._quantized_coordinate(origin_lat)],
                [cls._quantized_coordinate(dest_lng), cls._quantized_coordinate(dest_lat)],
            ],
        }

    @classmethod
    def calcular_ruta(cls, origin_lng, origin_lat, dest_lng, dest_lat):
        """Calcula una ruta simple; TTL predeterminado: 6 horas."""
        token = cls.get_access_token()
        if not token:
            return {"success": False, "error": "MAPBOX_API_KEY no configurado"}

        url = (
            "https://api.mapbox.com/directions/v5/mapbox/driving/"
            f"{origin_lng},{origin_lat};{dest_lng},{dest_lat}"
        )
        params = {
            "access_token": token,
            "geometries": "geojson",
            "overview": "full",
            "steps": "false",
            "alternatives": "false",
        }

        def transform(data):
            if not data.get("routes"):
                return {"success": False, "error": "No se encontraron rutas"}
            route = data["routes"][0]
            return {
                "success": True,
                "distance_km": round(route["distance"] / 1000, 2),
                "duration_minutes": round(route["duration"] / 60, 2),
                "geometry": route["geometry"],
                "route_signature": cls.get_route_signature(route["geometry"]),
                "route_index": 0,
            }

        return cls._request_cached(
            kind="route",
            identity=cls._route_identity(origin_lng, origin_lat, dest_lng, dest_lat, False),
            url=url,
            params=params,
            ttl=getattr(settings, "MAPBOX_CACHE_ROUTE_TTL", 6 * 60 * 60),
            transform=transform,
        )

    @classmethod
    def calcular_rutas_alternativas(
        cls, origin_lng, origin_lat, dest_lng, dest_lat, alternatives=True
    ):
        """Calcula alternativas; tiene entrada de caché separada de ruta simple."""
        token = cls.get_access_token()
        if not token:
            return {"success": False, "error": "MAPBOX_API_KEY no configurado"}

        url = (
            "https://api.mapbox.com/directions/v5/mapbox/driving/"
            f"{origin_lng},{origin_lat};{dest_lng},{dest_lat}"
        )
        params = {
            "access_token": token,
            "geometries": "geojson",
            "overview": "full",
            "alternatives": "true" if alternatives else "false",
            "steps": "false",
        }

        def transform(data):
            if not data.get("routes"):
                return {"success": False, "error": "No se encontraron rutas"}
            processed_routes = []
            for index, route in enumerate(data["routes"]):
                processed_routes.append({
                    "route_index": index,
                    "distance_km": round(route["distance"] / 1000, 2),
                    "duration_minutes": round(route["duration"] / 60, 2),
                    "geometry": route["geometry"],
                    "route_signature": cls.get_route_signature(route["geometry"]),
                })
            return {"success": True, "routes": processed_routes}

        return cls._request_cached(
            kind="alternatives",
            identity=cls._route_identity(origin_lng, origin_lat, dest_lng, dest_lat, alternatives),
            url=url,
            params=params,
            ttl=getattr(settings, "MAPBOX_CACHE_ROUTE_TTL", 6 * 60 * 60),
            transform=transform,
        )

    @classmethod
    def geocode(cls, address):
        """Geocodifica una dirección; TTL predeterminado: 30 días."""
        token = cls.get_access_token()
        if not token:
            return {"success": False, "error": "MAPBOX_API_KEY no configurado"}

        normalized = " ".join(str(address).strip().casefold().split())
        url = (
            "https://api.mapbox.com/geocoding/v5/mapbox.places/"
            f"{requests.utils.quote(str(address))}.json"
        )
        params = {"access_token": token, "limit": 1}

        def transform(data):
            if not data.get("features"):
                return {"success": False, "error": "Dirección no encontrada"}
            feature = data["features"][0]
            return {
                "success": True,
                "address": feature["place_name"],
                "lng": feature["center"][0],
                "lat": feature["center"][1],
            }

        return cls._request_cached(
            kind="geocode",
            identity={
                "endpoint": "geocoding/v5/mapbox.places",
                "profile": "default",
                "address": normalized,
                "limit": 1,
            },
            url=url,
            params=params,
            ttl=getattr(settings, "MAPBOX_CACHE_GEOCODE_TTL", 30 * 24 * 60 * 60),
            transform=transform,
        )
