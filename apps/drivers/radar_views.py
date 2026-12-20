"""Vista JSON del radar; deliberadamente sólo lectura.

El payload trae datos personales (nombre de conductor, patente y posición), así
que NO puede quedar en `AllowAny` como el resto del proyecto. Acceso válido:

1. sesión de Django o JWT (los autenticadores ya están en `REST_FRAMEWORK`), o
2. el header `X-Radar-Token` con el valor de `SOPTRALOC_RADAR_READ_TOKEN`.

Para probar sin credenciales en local, exportar `SOPTRALOC_RADAR_ALLOW_ANON=1`.
Ese flag es una comodidad de desarrollo: nunca debe activarse donde haya datos
reales. Condición de Seba (vía Safari, 20-12-2026) antes del PR #101.
"""
import hmac
import logging
import os

from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import BasePermission
from rest_framework.response import Response

from .radar import RadarSourceError, radar_state

logger = logging.getLogger(__name__)

READ_TOKEN_ENV = "SOPTRALOC_RADAR_READ_TOKEN"
ALLOW_ANON_ENV = "SOPTRALOC_RADAR_ALLOW_ANON"
TOKEN_HEADER = "HTTP_X_RADAR_TOKEN"
_TRUTHY = {"1", "true", "on", "si", "sí"}


def _anon_allowed() -> bool:
    return os.environ.get(ALLOW_ANON_ENV, "").strip().lower() in _TRUTHY


def _token_ok(request) -> bool:
    expected = os.environ.get(READ_TOKEN_ENV, "").strip()
    supplied = request.META.get(TOKEN_HEADER, "").strip()
    if not expected or not supplied:
        return False
    return hmac.compare_digest(expected, supplied)


class RadarReadPermission(BasePermission):
    """Sólo lectura autenticada: sesión/JWT o token de lectura por header."""

    def has_permission(self, request, view):
        if _anon_allowed():
            return True
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            return True
        return _token_ok(request)


@api_view(["GET"])
@permission_classes([RadarReadPermission])
def radar_estado(request):
    """GET /api/radar/estado/?fuente=db|archivo (predeterminado: db)."""
    source = request.query_params.get("fuente", "db").strip().lower()
    if source not in {"db", "archivo"}:
        return Response(
            {"success": False, "error": "fuente debe ser db o archivo"},
            status=400,
        )
    try:
        payload = radar_state(source)
    except RadarSourceError as exc:
        return Response({"success": False, "error": str(exc)}, status=503)
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("Estado de radar inválido (%s): %s", source, type(exc).__name__)
        return Response(
            {"success": False, "error": "El estado de la fuente no cumple el esquema"},
            status=503,
        )
    response = Response(payload)
    response["Cache-Control"] = "no-cache"
    response["X-Radar-Fuente"] = source
    return response
