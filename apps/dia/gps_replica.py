"""Réplica GPS de flota como fuente activa; la app del chofer queda intacta y alterna.

Regla literal del dueño: 'planillas del mes intocables; réplicas anónimas solo para
entrenamiento; escribir solo en soptraloc'.

Entrada admitida: parquet (columnas ``camion,dt,lat,lng``) o JSON con una lista de
objetos equivalentes. ``camion`` debe ser PT-<12 hex>, ya seudonimizado. Se lee por
lotes y se conserva el último punto por unidad que sea de la fecha y <= ahora.

Salida única: campos ``ultima_posicion_*`` de un Driver ya existente y un snapshot
``DriverLocation`` por unidad/ciclo en la DB propia. Nunca se crea roster desde la
placa, nunca se llama a la app/API del chofer y nunca se reescribe la fuente. Una
patente ambigua, faltante o con una posición más nueva no vinculada se omite: no se
copia sobre la app existente ni se adivina la unidad.
"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime
from datetime import timezone as tz_utc
from pathlib import Path
from typing import Any, Iterable

from django.db import transaction
from django.utils import timezone

from apps.drivers.models import Driver, DriverLocation

ENV_GPS_REPLICA = "SOPTRALOC_GPS_REPLICA"
_CAMION = re.compile(r"PT-[0-9a-f]{12}")


def _validar_ruta(ruta: Path) -> Path:
    ruta = ruta.expanduser().resolve()
    repo = Path(__file__).resolve().parents[2]
    if ruta == repo or repo in ruta.parents:
        raise ValueError("la réplica GPS privada no puede residir dentro del repo público")
    return ruta


def _filas(ruta: Path) -> Iterable[dict[str, Any]]:
    if ruta.suffix.lower() == ".parquet":
        import pyarrow.parquet as pq

        with pq.ParquetFile(ruta) as origen:
            for lote in origen.iter_batches(
                batch_size=50_000, columns=["camion", "dt", "lat", "lng"]
            ):
                yield from lote.to_pylist()
        return
    datos = json.loads(ruta.read_text(encoding="utf-8"))
    if not isinstance(datos, list):
        raise ValueError("la réplica GPS JSON debe ser una lista")
    yield from datos


def _instante_gps(valor: Any) -> datetime:
    """Acepta timestamp lógico pyarrow, epoch segundos o ISO; nunca deja hora naive."""
    if hasattr(valor, "to_pydatetime"):
        valor = valor.to_pydatetime()
    if isinstance(valor, datetime):
        instante = valor
    elif isinstance(valor, (int, float)):
        instante = datetime.fromtimestamp(float(valor), tz_utc.utc)
    else:
        instante = datetime.fromisoformat(str(valor).replace("Z", "+00:00"))
    if timezone.is_naive(instante):
        instante = timezone.make_aware(instante, timezone.get_current_timezone())
    return instante


def cargar_snapshots(
    ruta_configurada: str | Path | None, fecha: str, ahora: datetime
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Lee directo de la réplica y devuelve el último snapshot por camión, sin escribir."""
    estadisticas = {"configurada": bool(ruta_configurada)}
    if not ruta_configurada:
        return [], estadisticas
    ruta = _validar_ruta(Path(ruta_configurada))
    mejores: dict[str, dict[str, Any]] = {}
    for fila in _filas(ruta):
        camion = str(fila.get("camion") or "")
        if not _CAMION.fullmatch(camion):
            estadisticas["identidad_invalida"] = estadisticas.get("identidad_invalida", 0) + 1
            continue
        try:
            instante = _instante_gps(fila["dt"])
            lat = float(fila["lat"])
            lng = float(fila["lng"])
        except (KeyError, TypeError, ValueError, OSError, OverflowError):
            estadisticas["fila_invalida"] = estadisticas.get("fila_invalida", 0) + 1
            continue
        if not (math.isfinite(lat) and math.isfinite(lng)):
            continue
        if not (-90 <= lat <= 90 and -180 <= lng <= 180) or (lat == 0 and lng == 0):
            continue
        if instante > ahora or timezone.localtime(instante).date().isoformat() != fecha:
            continue
        candidato = {"camion": camion, "instante": instante, "lat": lat, "lng": lng}
        previo = mejores.get(camion)
        if previo is None or instante > previo["instante"]:
            mejores[camion] = candidato
    estadisticas["puntos_vinculables"] = len(mejores)
    return [mejores[camion] for camion in sorted(mejores)], estadisticas


def sembrar_snapshots(
    snapshots: Iterable[dict[str, Any]], estadisticas: dict[str, Any]
) -> set[int]:
    """Persiste en la DB propia y devuelve SOLAMENTE ids cuya posición es réplica certificada.

    La llamada es idempotente por unidad+timestamp. Un fix más viejo no pisa uno más nuevo;
    un timestamp repetido con coordenadas distintas se cuenta como conflicto y no se adopta.
    """
    confiables: set[int] = set()
    for punto in snapshots:
        with transaction.atomic():
            conductores = list(
                Driver.objects.select_for_update().filter(patente=punto["camion"]).order_by("pk")
            )
            activos = [driver for driver in conductores if driver.activo and driver.presente]
            if len(activos) == 1:
                driver = activos[0]
            elif len(conductores) == 1:
                driver = conductores[0]  # réplica histórica de una unidad sin roster activo
            else:
                clave = "sin_driver" if not conductores else "patente_ambigua"
                estadisticas[clave] = estadisticas.get(clave, 0) + 1
                continue
            almacenada = driver.ultima_actualizacion_posicion
            if almacenada and almacenada > punto["instante"]:
                estadisticas["antiguos"] = estadisticas.get("antiguos", 0) + 1
                continue
            if almacenada and almacenada == punto["instante"]:
                misma_lat = driver.ultima_posicion_lat is not None and math.isclose(
                    float(driver.ultima_posicion_lat), punto["lat"], abs_tol=1e-6
                )
                misma_lng = driver.ultima_posicion_lng is not None and math.isclose(
                    float(driver.ultima_posicion_lng), punto["lng"], abs_tol=1e-6
                )
                if not (misma_lat and misma_lng):
                    estadisticas["conflicto_mismo_instante"] = estadisticas.get("conflicto_mismo_instante", 0) + 1
                    continue
                confiables.add(driver.pk)
                estadisticas["duplicados"] = estadisticas.get("duplicados", 0) + 1
                continue
            ubicacion = DriverLocation.objects.create(
                driver=driver, lat=punto["lat"], lng=punto["lng"], accuracy=None
            )
            DriverLocation.objects.filter(pk=ubicacion.pk).update(timestamp=punto["instante"])
            driver.ultima_posicion_lat = punto["lat"]
            driver.ultima_posicion_lng = punto["lng"]
            driver.ultima_actualizacion_posicion = punto["instante"]
            driver.save(update_fields=[
                "ultima_posicion_lat", "ultima_posicion_lng", "ultima_actualizacion_posicion", "updated_at",
            ])
            confiables.add(driver.pk)
            estadisticas["sembrados"] = estadisticas.get("sembrados", 0) + 1
    estadisticas["confiables"] = len(confiables)
    return confiables
