"""Mascarado determinista de identidad para lecturas anónimas.

Regla del dueño (20-12-2026): las lecturas anónimas de los dashboards de prueba
se mantienen, pero **RUT, teléfono, nombre y patente no pueden salir reales**.
Un lector anónimo recibe seudónimos **estables** (mismo valor de entrada → misma
etiqueta, para poder seguir una fila entre días) y no invertibles sin la clave
del servidor. Una sesión iniciada ve el dato real.

No se cifra para descifrar: es HMAC truncado con ``SECRET_KEY``. Borrar o rotar
``SECRET_KEY`` rompe la estabilidad de los seudónimos a propósito.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

from django.conf import settings

# Campos cuya identidad no puede viajar en claro en una lectura anónima.
CAMPOS_IDENTIDAD = ("nombre", "rut", "telefono", "patente", "conductor", "driver")

_PREFIJO = {
    "nombre": "CONDUCTOR",
    "conductor": "CONDUCTOR",
    "driver": "CONDUCTOR",
    "rut": "RUT",
    "telefono": "TEL",
    "patente": "PATENTE",
}


def puede_ver_pii(request: Any) -> bool:
    """Verdadero solo con sesión iniciada. Token de lectura NO desmascara."""
    user = getattr(request, "user", None)
    return bool(user is not None and getattr(user, "is_authenticated", False))


def seudonimo(campo: str, valor: Any) -> str | None:
    """Etiqueta determinista no invertible. ``None`` si el valor está vacío."""
    if valor is None:
        return None
    texto = str(valor).strip()
    if not texto:
        return None
    clave = getattr(settings, "SECRET_KEY", "soptraloc-anon-read").encode("utf-8")
    cuerpo = hmac.new(clave, f"{campo}\x1f{texto}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{_PREFIJO.get(campo, 'ANON')}-{cuerpo[:8].upper()}"


def mascarar_anonimo(datos: dict, *, campos: tuple[str, ...] = CAMPOS_IDENTIDAD) -> dict:
    """Devuelve una copia de ``datos`` con los campos de identidad seudonimizados.

    Tolerante a payloads anidados: si el valor es una lista de dicts, se aplica a
    cada elemento. No inventa campos que no existían.
    """
    salida: dict = dict(datos)
    for clave, valor in salida.items():
        if clave in campos:
            salida[clave] = seudonimo(clave, valor)
        elif isinstance(valor, dict):
            salida[clave] = mascarar_anonimo(valor, campos=campos)
        elif isinstance(valor, list):
            salida[clave] = [
                mascarar_anonimo(item, campos=campos) if isinstance(item, dict) else item for item in valor
            ]
    return salida
