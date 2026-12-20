"""Permisos compartidos.

`LeePII` es la puerta de los endpoints que devuelven datos personales de
conductores (nombre, patente, posición). Nace de la condición de Seba del
20-12-2026 sobre `/api/radar/estado/`, que estaba en `AllowAny`.

Acceso válido, en este orden:

1. `SOPTRALOC_API_ALLOW_ANON_READ=1` (o el equivalente histórico
   `SOPTRALOC_RADAR_ALLOW_ANON`): flag de DESARROLLO para probar sin
   credenciales. Nunca activarlo donde haya datos reales.
2. Sesión de Django o JWT (los autenticadores ya están en `REST_FRAMEWORK`).
3. Header `X-Soptraloc-Read-Token` (o el histórico `X-Radar-Token`) con el
   valor de `SOPTRALOC_API_READ_TOKEN` (o `SOPTRALOC_RADAR_READ_TOKEN`).

Si no hay token configurado y no hay sesión, se rechaza: la ausencia de
configuración cierra el endpoint, no lo abre.

Nota: `POST /api/drivers/verify-patente/` queda abierto a propósito — es el
ingreso de la app nativa del conductor, no un endpoint de consulta masiva.
"""

import hmac
import logging
import os

from rest_framework import permissions

logger = logging.getLogger(__name__)

READ_TOKEN_ENV = "SOPTRALOC_API_READ_TOKEN"
ALLOW_ANON_ENV = "SOPTRALOC_API_ALLOW_ANON_READ"
LEGACY_TOKEN_ENVS = ("SOPTRALOC_RADAR_READ_TOKEN",)
LEGACY_ANON_ENVS = ("SOPTRALOC_RADAR_ALLOW_ANON",)
TOKEN_HEADERS = ("HTTP_X_SOPTRALOC_READ_TOKEN", "HTTP_X_RADAR_TOKEN")
_TRUTHY = {"1", "true", "on", "si", "sí"}


def _anon_allowed() -> bool:
    """True solo si algún flag de desarrollo está encendido."""
    names = (ALLOW_ANON_ENV, *LEGACY_ANON_ENVS)
    return any(os.environ.get(name, "").strip().lower() in _TRUTHY for name in names)


def _expected_token() -> str:
    for name in (READ_TOKEN_ENV, *LEGACY_TOKEN_ENVS):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def _supplied_token(request) -> str:
    for header in TOKEN_HEADERS:
        value = request.META.get(header, "").strip()
        if value:
            return value
    return ""


def _token_ok(request) -> bool:
    expected = _expected_token()
    supplied = _supplied_token(request)
    if not expected or not supplied:
        return False
    return hmac.compare_digest(expected, supplied)


class LeePII(permissions.BasePermission):
    """Lectura de datos personales: sesión/JWT o token de lectura."""

    message = "Se requiere sesión o el token de lectura para ver estos datos."

    def has_permission(self, request, view):
        if _anon_allowed():
            return True
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            return True
        return _token_ok(request)
