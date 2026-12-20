"""Vista JSON del radar; deliberadamente sólo lectura."""
import logging

from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from .radar import RadarSourceError, radar_state

logger = logging.getLogger(__name__)


@api_view(["GET"])
@permission_classes([AllowAny])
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
