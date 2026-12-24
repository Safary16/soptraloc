"""Carga de UN día del esquema canónico ``dataset_v3`` a modelos Django.

El archivo ya viene anonimizado: esta ruta nunca recibe ni deriva nombres crudos.
Reutiliza ``sin_auto_asignacion`` del importador mensual para no disparar el motor
asignador ni los efectos de inventario del alta histórica.

Seguridad y fidelidad:
- ``importar_dia`` exige confirmación explícita y entorno='simulacion'; por defecto no escribe.
- El entorno='caliente' es real anónimo, NO simulación: además exige SOPTRALOC_CALIENTE=on y
  ``observado_hasta``. Ningún hito posterior a ese instante se persiste en la DB propia.
- Regla literal del dueño: 'planillas del mes intocables; réplicas anónimas solo para
  entrenamiento; escribir solo en soptraloc'. La única lectura es el JSON anonimizado.
- Sin coordenadas, el servicio falla cerrado salvo omisión explícita. Nunca usa (0, 0).
- Hora desconocida usa 00:00 sólo como centinela del DateTime legado y queda marcada;
  el valor canónico en metadatos sigue siendo null. No es una hora planificada inferida.
- Tipo de contenedor desconocido queda cadena vacía y tara null. No se fabrica capacidad.
- ``container_id`` guarda ``servicio_id`` porque hay servicios repetidos del mismo contenedor.
  El seudónimo físico permanece en los metadatos del servicio, sin perder estabilidad.
- Tiempos reales se guardan enteros y sin trimming. ``TiempoViaje`` no se crea: el insumo no
  trae origen, distancia ni baseline de ruta que ese modelo exige; viaje queda auditable en
  ``Programacion.prediccion_ml`` y ``RegistroOperacion.eta_real_min``.
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from apps.cds.models import CD
from apps.containers.models import Container
from apps.drivers.models import Driver
from apps.programaciones.models import Programacion, RegistroOperacion, TiempoOperacion

from .ingest_planillas import sin_auto_asignacion

ENV_DATASET = "SOPTRALOC_INGEST_DATASET_V3"
ENV_FECHA = "SOPTRALOC_INGEST_FECHA"
ENV_PERMITIR = "SOPTRALOC_INGEST_PERMITIR_ESCRITURA"
ENV_ENTORNO = "SOPTRALOC_INGEST_ENTORNO"
ENV_OMITIR = "SOPTRALOC_INGEST_OMITIR_SIN_COORDENADAS"
ENV_CALIENTE = "SOPTRALOC_CALIENTE"

_PSEUD = {
    "contenedor_anon": re.compile(r"^CNT-[0-9a-f]{12}$"),
    "cliente_anon": re.compile(r"^CV-[0-9a-f]{12}$"),
    "destino_anon": re.compile(r"^CD-[0-9a-f]{12}$"),
    "patente_anon": re.compile(r"^PT-[0-9a-f]{12}$"),
    "conductor_anon": re.compile(r"^DRV-[0-9a-f]{12}$"),
}
# Incluye variantes crudas y nombres que no pertenecen al contrato V3.
_CRUDOS_PROHIBIDOS = {
    "contenedor", "cliente", "destino", "conductor", "rut", "patente", "cd",
    "nombre_crudo_planilla", "nombre_geocerca", "nombre", "direccion",
}


class IngestDiaError(ValueError):
    """Entrada diaria inválida o autorización de escritura ausente."""


class DatosIncompletosDia(IngestDiaError):
    """Falta un dato que no se puede completar sin inventarlo."""


def _fecha_local(value: str | None, *, fecha: str, hora_centinela: bool = False):
    if not value:
        if not hora_centinela:
            return None
        value = f"{fecha} 00:00:00"
    text = str(value).strip()
    text = text[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            naive = datetime.strptime(text, fmt)
            break
        except ValueError:
            naive = None
    if naive is None:
        raise IngestDiaError("timestamp local inválido en dataset diario")
    return timezone.make_aware(naive, timezone.get_current_timezone())


def leer_dia(dataset_dir: str | Path, fecha: str) -> list[dict]:
    """Lee y valida ``dias/FECHA.json`` sin tocar BD ni expandir datos crudos."""
    try:
        datetime.strptime(fecha, "%Y-%m-%d")
    except ValueError as exc:
        raise IngestDiaError("SOPTRALOC_INGEST_FECHA debe ser YYYY-MM-DD") from exc
    path = Path(dataset_dir) / "dias" / f"{fecha}.json"
    with path.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, list) or not payload:
        raise IngestDiaError("el día debe ser una lista no vacía de servicios")
    ids: set[str] = set()
    for row in payload:
        if not isinstance(row, dict):
            raise IngestDiaError("servicio diario no es objeto")
        prohibited = _CRUDOS_PROHIBIDOS.intersection(row)
        if prohibited:
            # Sólo nombres de claves; jamás valores de la entrada.
            raise IngestDiaError(f"claves crudas no admitidas: {sorted(prohibited)}")
        if row.get("fecha") != fecha:
            raise IngestDiaError("servicio con fecha distinta al archivo diario")
        sid = row.get("servicio_id")
        if not isinstance(sid, str) or not re.fullmatch(r"SVC-[0-9A-Za-z-]{8,80}", sid):
            raise IngestDiaError("servicio_id inválido")
        if sid in ids:
            raise IngestDiaError("servicio_id repetido dentro del día")
        ids.add(sid)
        for field, pattern in _PSEUD.items():
            value = row.get(field)
            if field in {"contenedor_anon", "destino_anon"} and not value:
                raise IngestDiaError(f"{field} obligatorio")
            if value is not None and not pattern.fullmatch(str(value)):
                raise IngestDiaError(f"seudónimo inválido en {field}")
        if row.get("tramo") not in (1, 2):
            raise IngestDiaError("tramo fuera de dominio")
        if row.get("tipo_servicio") not in {"normal", "EXPO"}:
            raise IngestDiaError("tipo_servicio fuera de dominio")
        if bool(row.get("hora_desconocida")) != (row.get("hora_programada") is None):
            raise IngestDiaError("hora_programada/hora_desconocida incoherentes")
    return payload


def _metadata(row: dict) -> dict:
    # Lista blanca: no propaga claves futuras desconocidas a una base pública.
    keys = (
        "servicio_id", "fuente_registro", "fuente_detalle", "fecha", "dia_semana",
        "hora_programada", "hora_desconocida", "orden_planeado", "orden_desconocido",
        "contenedor_anon", "geocerca_id", "geocerca_confianza", "geocerca_metodo",
        "sector_h3", "patente_anon", "conductor_anon", "tramo", "tipo_servicio",
        "tipo_contenedor", "viaje_real_min", "estadia_real_min", "estrato_estadia",
        "inicio_viaje_real", "fin_viaje_real", "inicio_estadia_real", "fin_estadia_real",
        "calidad_tiempos", "franja_perfil", "franja_fuente",
    )
    result = {key: row.get(key) for key in keys}
    result["esquema"] = "dataset_v3/3.0.0"
    result["tipo_contenedor_desconocido"] = row.get("tipo_contenedor") is None
    return result


def _coords(row: dict) -> tuple[float, float]:
    lat, lng = row.get("latitud"), row.get("longitud")
    if lat is None or lng is None:
        raise DatosIncompletosDia("servicio sin coordenadas reales; no se importa ni se usa (0,0)")
    try:
        lat_f, lng_f = float(lat), float(lng)
    except (TypeError, ValueError) as exc:
        raise IngestDiaError("coordenadas no numéricas") from exc
    if not (-90 <= lat_f <= 90 and -180 <= lng_f <= 180) or (lat_f == 0 and lng_f == 0):
        raise IngestDiaError("coordenadas fuera de dominio o centinela no admitido")
    return lat_f, lng_f


def _cd(row: dict, cache: dict[str, CD], resumen: Counter) -> CD:
    pseud = row["destino_anon"]
    lat, lng = _coords(row)
    cd = cache.get(pseud) or CD.objects.filter(nombre=pseud).first()
    if cd is None:
        cd = CD.objects.create(
            nombre=pseud, codigo=pseud, direccion="", comuna="", tipo="cliente",
            lat=lat, lng=lng, tiempo_promedio_descarga_min=60,
        )
        resumen["cds_creados"] += 1
    elif cd.lat is None or cd.lng is None or abs(float(cd.lat) - lat) > 1e-6 or abs(float(cd.lng) - lng) > 1e-6:
        raise DatosIncompletosDia("mismo destino_anon con ubicaciones distintas")
    cache[pseud] = cd
    return cd


def _driver(pseud: str | None, patent: str | None, cache: dict[str, Driver], resumen: Counter) -> Driver | None:
    if not pseud:
        return None
    driver = cache.get(pseud) or Driver.objects.filter(nombre=pseud).first()
    if driver is None:
        driver = Driver.objects.create(
            nombre=pseud, patente=patent or None,
            activo=False, presente=False, excluir_ml=True,
        )
        resumen["conductores_creados"] += 1
    # Una patente cambiante no se propaga al maestro: la de cada servicio queda en metadata.
    cache[pseud] = driver
    return driver


def importar_dia(
    dataset_dir: str | Path,
    fecha: str,
    *,
    permitir_escritura: bool = False,
    entorno: str = "",
    omitir_sin_coordenadas: bool = False,
    observado_hasta=None,
) -> Counter:
    """Importa un día de forma transaccional e idempotente.

    En simulación conserva el replay completo. En caliente recorta toda observación al instante
    ``observado_hasta`` y deja la asignación humana sólo como referencia en metadatos: la política
    decide desde ``driver=None`` sobre la DB propia. Los conductores de la fuente quedan inactivos,
    no presentes y excluidos del ML; nunca se transforman en disponibilidad operativa.
    """
    modo = entorno.strip().lower()
    if not permitir_escritura or modo not in {"simulacion", "caliente"}:
        raise PermissionError("ingesta bloqueada: exige permitir_escritura y entorno='simulacion'")
    caliente = modo == "caliente"
    if caliente and os.environ.get(ENV_CALIENTE, "").strip().lower() != "on":
        raise PermissionError(f"ingesta caliente bloqueada: exige {ENV_CALIENTE}=on")
    if caliente and observado_hasta is None:
        raise IngestDiaError("ingesta caliente exige observado_hasta: no se admite lectura del futuro")
    if caliente and timezone.is_naive(observado_hasta):
        observado_hasta = timezone.make_aware(observado_hasta, timezone.get_current_timezone())
    rows = leer_dia(dataset_dir, fecha)
    resumen: Counter = Counter(leidos=len(rows))
    cd_cache: dict[str, CD] = {}
    driver_cache: dict[str, Driver] = {}
    with transaction.atomic(), sin_auto_asignacion():
        for row in rows:
            sid = row["servicio_id"]
            if Programacion.objects.filter(container__container_id=sid).exists():
                resumen["omitidos_ya_importados"] += 1
                continue
            if Container.objects.filter(container_id=sid).exists():
                raise IngestDiaError("container existe sin programación; conflicto no sobrescrito")
            try:
                cd = _cd(row, cd_cache, resumen)
            except DatosIncompletosDia:
                if not omitir_sin_coordenadas:
                    raise
                resumen["omitidos_sin_coordenadas"] += 1
                continue
            metadata = _metadata(row)
            if caliente:
                metadata["modo_ingesta"] = "real_anonimo"
            hour_unknown = bool(row.get("hora_desconocida"))
            scheduled = _fecha_local(None, fecha=fecha, hora_centinela=True) if hour_unknown else _fecha_local(
                f"{fecha} {row['hora_programada']}:00", fecha=fecha
            )
            driver_fuente = _driver(
                row.get("conductor_anon"), row.get("patente_anon"), driver_cache, resumen
            )
            driver = None if caliente else driver_fuente
            tipo = row.get("tipo_contenedor") or ""  # desconocido, no una capacidad 20/40 inferida
            container = Container.objects.create(
                container_id=sid, tipo=tipo, nave="", puerto="", cliente=row.get("cliente_anon") or None,
                estado="programado", cd_entrega=cd, fecha_programacion=scheduled,
            )
            # Container.save asigna una tara típica incluso para tipo desconocido; se elimina
            # inmediatamente dentro de la transacción para que no quede como observación falsa.
            if not tipo:
                Container.objects.filter(pk=container.pk).update(tara=None)
                container.tara = None
            anomalies = [
                flag for flag in ("hora_desconocida", "orden_desconocido", "tipo_contenedor_desconocido")
                if metadata.get(flag)
            ]
            inicio_viaje = _fecha_local(row.get("inicio_viaje_real"), fecha=fecha)
            fin_viaje = _fecha_local(row.get("fin_viaje_real"), fecha=fecha)
            start_stay = _fecha_local(row.get("inicio_estadia_real"), fecha=fecha)
            end_stay = _fecha_local(row.get("fin_estadia_real"), fecha=fecha)
            viaje = row.get("viaje_real_min")
            stay = row.get("estadia_real_min")
            arribo = start_stay or fin_viaje
            if caliente:
                def observado(instante):
                    return instante is not None and instante <= observado_hasta

                inicio_viaje = inicio_viaje if observado(inicio_viaje) else None
                fin_viaje = fin_viaje if observado(fin_viaje) else None
                start_stay = start_stay if observado(start_stay) else None
                end_stay = end_stay if observado(end_stay) else None
                arribos = [instante for instante in (start_stay, fin_viaje) if instante is not None]
                arribo = min(arribos) if arribos else None
                viaje = viaje if inicio_viaje is not None and fin_viaje is not None else None
                stay = stay if start_stay is not None and end_stay is not None else None
                # Ni la bitácora ni el JSON operativo pueden transportar resultados futuros.
                for clave, instante in (
                    ("inicio_viaje_real", inicio_viaje), ("fin_viaje_real", fin_viaje),
                    ("inicio_estadia_real", start_stay), ("fin_estadia_real", end_stay),
                ):
                    metadata[clave] = instante.strftime("%Y-%m-%d %H:%M:%S") if instante else None
                metadata["viaje_real_min"] = viaje
                metadata["estadia_real_min"] = stay
                if stay is None:
                    metadata["estrato_estadia"] = None
            programacion = Programacion.objects.create(
                container=container, cd=cd, fecha_programada=scheduled,
                cliente=row.get("cliente_anon") or "", driver=driver,
                tipo_movimiento="expo" if row["tipo_servicio"] == "EXPO" else "imp",
                observaciones=json.dumps(metadata, ensure_ascii=False, sort_keys=True),
                anomalias_detectadas=anomalies,
                prediccion_ml={"dataset_v3": metadata, "prediccion": None},
                fecha_inicio_ruta=inicio_viaje,
                fecha_arribo_cd=arribo,
                fecha_liberacion_conductor=end_stay,
            )
            RegistroOperacion.objects.create(
                programacion=programacion, service_id=sid,
                recurso_asignado="" if caliente else "/".join(
                    filter(None, (row.get("conductor_anon"), row.get("patente_anon")))
                ),
                clasificacion_sistema="REVISION_OPERADOR", decision_operador="PENDIENTE",
                anomalias_detectadas=anomalies,
                eta_real_min=int(round(float(viaje))) if viaje is not None else None,
                similitud_historica_usada=[{
                    "fuente": "dataset_v3",
                    "observacion_real": bool(
                        inicio_viaje or arribo or end_stay
                    ) if caliente else True,
                }],
            )
            if stay is not None and start_stay and end_stay and driver_fuente:
                minutes = int(round(float(stay)))
                TiempoOperacion.objects.create(
                    cd=cd, conductor=driver_fuente, container=container, tipo_operacion="descarga_cd",
                    tiempo_estimado_min=minutes, tiempo_real_min=minutes,
                    hora_inicio=start_stay, hora_fin=end_stay,
                    # Las estadías largas NO son anomalías descartables: conservar y estratificar.
                    anomalia=False,
                    observaciones=json.dumps({"fuente": "dataset_v3", "estrato": row.get("estrato_estadia")}),
                )
                resumen["tiempos_operacion_creados"] += 1
            elif stay is not None:
                resumen["estadias_solo_en_metadatos"] += 1
            if viaje is not None:
                resumen["viajes_en_metadatos_y_registro"] += 1
            resumen["creados"] += 1
    return resumen
