"""
API de auditoría: expone el registro de eventos del sistema.
"""
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticatedOrReadOnly
from rest_framework.response import Response

from apps.events.models import Event
from apps.events.serializers import EventSerializer


@api_view(['GET'])
@permission_classes([IsAuthenticatedOrReadOnly])
def auditoria_events(request):
    """
    Lista eventos de auditoría con filtros opcionales:
      ?container_id=... (id numérico o container_id texto)
      ?event_type=...
      ?limit=200 (default 100)
      ?offset=0
    """
    qs = Event.objects.select_related('container').all()

    container_id = request.query_params.get('container_id', '').strip()
    if container_id:
        from django.db.models import Q

        from apps.containers.models import Container
        # El docstring promete "id numérico o container_id texto"; antes solo
        # se filtraba por container_id normalizado, así que un pk numérico
        # (ej. ?container_id=5) devolvía 0 filas o matcheaba otro contenedor
        # cuyo texto normalizara a "5" — resultados silenciosamente falsos.
        # Ahora un valor puramente numérico matchea el pk O el texto.
        norm = Container.normalize_container_id(container_id)
        q = Q(container__container_id=norm)
        if container_id.isdigit():
            q |= Q(container__pk=int(container_id))
        qs = qs.filter(q)

    event_type = request.query_params.get('event_type', '').strip()
    if event_type:
        qs = qs.filter(event_type=event_type)

    # Bug detectado en auditoría Flaco 2026-10-02: int() sin try lanzaba 500
    # con '?limit=abc'. Ahora responde 400 con mensaje claro.
    def _parse_int_param(request, name, default):
        raw = request.query_params.get(name, '')
        if not raw:
            return default
        try:
            return int(raw)
        except (TypeError, ValueError):
            from rest_framework.exceptions import ValidationError as DRFValidationError
            raise DRFValidationError(f"Parámetro '{name}' debe ser un entero (recibido: {raw!r}).")

    limit = min(_parse_int_param(request, 'limit', 100), 500)
    offset = max(_parse_int_param(request, 'offset', 0), 0)

    total = qs.count()
    eventos = qs.order_by('-created_at')[offset:offset + limit]

    types = [{'value': v, 'label': l} for v, l in Event.EVENT_TYPES]
    return Response({
        'success': True,
        'total': total,
        'limit': limit,
        'offset': offset,
        'event_types': types,
        'eventos': EventSerializer(eventos, many=True).data,
    })