"""Vista JSON del radar; deliberadamente sólo lectura.

El payload trae datos personales (nombre de conductor, patente y posición), así
que NO puede quedar en `AllowAny` como el resto del proyecto. Acceso válido:

1. sesion de Django o JWT (los autenticadores ya estan en `REST_FRAMEWORK`), o
2. el header `X-Soptraloc-Read-Token` (acepta tambien el historico
   `X-Radar-Token`) con el valor de `SOPTRALOC_API_READ_TOKEN`.

Para probar sin credenciales en local, exportar `SOPTRALOC_API_ALLOW_ANON_READ=1`.
Ese flag es una comodidad de desarrollo: nunca debe activarse donde haya datos
reales. Condición de Seba (vía Safari, 20-12-2026) antes del PR #101.
"""
import logging

from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from apps.core.permissions import LeePII

from .radar import RadarSourceError, radar_state

logger = logging.getLogger(__name__)

# La puerta vive en `apps/core/permissions.py` porque no es el unico endpoint
# que entrega conductor, patente y posicion. Alias historico para no romper
# imports viejos.
RadarReadPermission = LeePII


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
