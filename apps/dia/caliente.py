"""Worker del día real anónimo, apagado por defecto y concrenado a la DB de soptraloc.

Regla literal del dueño: 'planillas del mes intocables; réplicas anónimas solo para
entrenamiento; escribir solo en soptraloc'.

* Fuentes externas: lectura absoluta. Este módulo no importa clientes HTTP ni abre una
  planilla para escritura. Lee la réplica dataset_v3 y conserva sólo hitos <= ``ahora``.
* Posiciones: la fuente activa autorizada es ``SOPTRALOC_GPS_REPLICA`` (GPS de flota),
  NUNCA la app del chofer hoy. La app existente queda intacta, como fuente alterna futura.
  ``gps_replica`` siembra snapshots anónimos en Driver/DriverLocation propios. Greedy sólo
  usa coordenadas almacenadas cuyo id haya sido certificado por esta réplica; cualquier otro
  dato previo se ignora con una copia en memoria, sin borrarlo. Sin réplica, no hay posición
  activa y la vista declara HUB; sembrar por app no existe en este camino.
* Salida: ``Programacion``, ``AssignmentService``, eventos y ``RegistroOperacion`` de la
  DB configurada para soptraloc. Nada sale a Drive, Drivetech ni a otro TMS.
* ``SOPTRALOC_CALIENTE`` vale OFF salvo el valor explícito ``on``. La primera instrucción
  del entrypoint es la guarda: sin flag hay cero lecturas, queries y escrituras.
* Política: greedy de ``AssignmentService``; con ``SOPTRALOC_CEREBRO_POLICY=cerebro`` se
  usa el enchufe existente ``CerebroPolicy`` (que exige DEMO=on y pesos externos).
* Re-pivotes: Detector + GuardRails del motor y la misma guarda de congelado en la
  persistencia. La fuente no tiene hora de salida: se declara ``salida_proxy=cita-60min``
  y se congela durante los 45 min anteriores. EXPO no se mueve, cooldown 15 min, tope 2
  y costo de cambio declarado 20 min. No se reprograman ventanas en caliente.
* Cerebro/greedy de ``sim`` reciben vistas inmutables del estado actual, no un mundo
  simulado. ``es_simulacion`` no se activa en ningún modelo por este worker.
"""
from __future__ import annotations

import math
import os
from collections import Counter
from dataclasses import replace
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.core.services.assignment import AssignmentService
from apps.core.services.ingest_dia import ENV_CALIENTE, importar_dia, leer_dia
from apps.core.services.ingest_planillas import sin_auto_asignacion
from apps.drivers.models import Driver
from apps.programaciones.models import Programacion, RegistroOperacion
from .gps_replica import ENV_GPS_REPLICA, cargar_snapshots, sembrar_snapshots
from sim.config import SimConfig
from sim.detector import Detector, GuardRails
from sim.interfaces import Cambio, CamionView, Estado, ServicioView

ENV_DATASET = "SOPTRALOC_INGEST_DATASET_V3"
ENV_POLICY = "SOPTRALOC_CEREBRO_POLICY"
ENV_DEMO = "SOPTRALOC_CEREBRO_DEMO"
CONGELADO_MIN = 45.0
COOLDOWN_MIN = 15.0
MAX_RE_PIVOTES = 2
COSTO_CAMBIO_MIN = 20.0
_Z90 = 1.2815515655446004
_TERMINADOS = {"entregado", "descargado", "devuelto"}


class CalienteError(RuntimeError):
    """Configuración o fuente insuficiente; el worker falla cerrado."""


def caliente_habilitado() -> bool:
    return os.environ.get(ENV_CALIENTE, "").strip().lower() == "on"


def _instante(valor: datetime | None) -> datetime:
    actual = valor or timezone.now()
    if timezone.is_naive(actual):
        actual = timezone.make_aware(actual, timezone.get_current_timezone())
    return actual


def _base_dia(fecha: str) -> datetime:
    return timezone.make_aware(
        datetime.combine(date.fromisoformat(fecha), time.min), timezone.get_current_timezone()
    )


def _minuto(instante: datetime, fecha: str) -> float:
    return (timezone.localtime(instante) - _base_dia(fecha)).total_seconds() / 60.0


def _percentil(valores_word: Sequence[float], q: float) -> float:
    orden = sorted(valores_word)
    pos = (len(orden) - 1) * q
    bajo = int(pos)
    alto = min(len(orden) - 1, bajo + 1)
    fraccion = pos - bajo
    return orden[bajo] * (1.0 - fraccion) + orden[alto] * fraccion


class PerfilAnonimo:
    """Creencia de viaje/estadía sólo con días ANTERIORES; nunca descarta permanencias largas."""

    def __init__(self, dataset: str | Path, fecha: str):
        self.por_destino: dict[str, dict[str, list[float]]] = {}
        self.globales = {"viaje": [], "estadia": []}
        dias = 0
        for ruta in sorted(Path(dataset).joinpath("dias").glob("*.json")):
            if ruta.stem >= fecha:
                continue
            for fila in leer_dia(Path(dataset), ruta.stem):
                for clave, campo in (("viaje", "viaje_real_min"), ("estadia", "estadia_real_min")):
                    valor = fila.get(campo)
                    try:
                        valor = float(valor)
                    except (TypeError, ValueError):
                        continue
                    if not math.isfinite(valor) or valor < 0:
                        continue
                    destino = str(fila["destino_anon"])
                    destinos = self.por_destino.setdefault(destino, {"viaje": [], "estadia": []})
                    destinos[clave].append(valor)
                    self.globales[clave].append(valor)
            dias += 1
        if not self.globales["viaje"] or not self.globales["estadia"]:
            raise CalienteError("la réplica no tiene historia anónima terminada anterior al día")
        self.dias_leidos = dias

    def predict_dist(self, features: Mapping[str, Any]) -> tuple[float, float]:
        tipo = "viaje" if features["leg"] in {"deadhead", "carry", "retorno"} else "estadia"
        destino = str(features.get("destino") or features.get("nodo") or "")
        valores = self.por_destino.get(destino, {}).get(tipo) or self.globales[tipo]
        p50 = max(0.5, _percentil(valores, 0.50))
        p90 = max(p50, _percentil(valores, 0.90))
        return p50, max(3.0, (p90 - p50) / _Z90)

    def predict(self, features: Mapping[str, Any]) -> float:
        return self.predict_dist(features)[0]


def _folio(programacion: Programacion) -> dict[str, Any]:
    datos = programacion.prediccion_ml if isinstance(programacion.prediccion_ml, dict) else {}
    folio = datos.get("caliente", {})
    return dict(folio) if isinstance(folio, dict) else {}


def _vista_servicio(
    programacion: Programacion, fecha: str, ahora: datetime, ultimo_min: float | None = None
) -> ServicioView | None:
    if programacion.fecha_programada is None:
        return None
    fuente = programacion.prediccion_ml.get("dataset_v3", {}) if isinstance(programacion.prediccion_ml, dict) else {}
    if fuente.get("hora_desconocida"):
        return None
    cita = _minuto(programacion.fecha_programada, fecha)
    inicio = programacion.fecha_inicio_ruta
    iniciado = bool(inicio and inicio <= ahora)
    arribado = bool(programacion.fecha_arribo_cd and programacion.fecha_arribo_cd <= ahora)
    if arribado or programacion.container.estado in _TERMINADOS:
        return None
    folio = _folio(programacion)
    ultimo = folio.get("ultimo_pivote")
    if ultimo_min is None and ultimo:
        try:
            ultimo_min = _minuto(datetime.fromisoformat(ultimo), fecha)
        except (TypeError, ValueError):
            ultimo_min = None
    camion = f"D{programacion.driver_id}" if programacion.driver_id else None
    return ServicioView(
        id=programacion.container.container_id,
        contenedor=str(programacion.prediccion_ml.get("dataset_v3", {}).get("contenedor_anon") or ""),
        tipo_mov=programacion.tipo_movimiento,
        origen="HUB", destino=programacion.cd.nombre, retorno="HUB",
        creado_t=0.0,
        ready_t=_minuto(inicio, fecha) if iniciado else cita - 60.0,
        ventana=(cita - 60.0, cita + 60.0), ventana_original=(cita - 60.0, cita + 60.0),
        estado="en_curso" if iniciado else ("asignado" if camion else "pendiente"),
        camion=camion,
        re_pivotes=int(folio.get("re_pivotes", 0)),
        ultimo_pivote_t=ultimo_min,
        camiones_previos=tuple(folio.get("camiones_previos", [])),
        reprogramado=False,
        pendiente_desde=0.0,
        llegada_cd=None,
    )


def _estado(
    programaciones: Sequence[Programacion], conductores: Sequence[Driver],
    predictor: PerfilAnonimo, fecha: str, ahora: datetime, cfg: SimConfig,
    ids_posicion_replica=frozenset(),
) -> Estado:
    vistas = [vista for p in programaciones if (vista := _vista_servicio(p, fecha, ahora)) is not None]
    por_camion: dict[str, list[ServicioView]] = {}
    for vista in vistas:
        if vista.camion:
            por_camion.setdefault(vista.camion, []).append(vista)
    camiones: list[CamionView] = []
    for driver in conductores:
        cid = f"D{driver.pk}"
        cola = sorted(
            (s for s in por_camion.get(cid, []) if s.estado == "asignado"),
            key=lambda s: (s.ventana[1], s.ventana[0], s.id),
        )
        actual = next((s for s in por_camion.get(cid, []) if s.estado == "en_curso"), None)
        decor = next((p for p in programaciones if p.driver_id == driver.pk and p.fecha_inicio_ruta and p.fecha_inicio_ruta <= ahora and not p.fecha_arribo_cd), None)
        camiones.append(CamionView(
            id=cid, conductor=driver.nombre, patente=driver.patente or "",
            ubicacion="GPS_REPLICA" if driver.pk in ids_posicion_replica else "HUB",
            estado="ausente" if not (driver.activo and driver.presente) else (
                "en_servicio" if actual is not None else "libre"
            ),
            en_falla=False, falla_desde=None,
            servicio_actual=actual.id if actual else None,
            fase="carry" if actual else None,
            fase_inicio=_minuto(decor.fecha_inicio_ruta, fecha) if decor else None,
            fase_origen="HUB" if actual else None,
            fase_destino=actual.destino if actual else None,
            cola=tuple(s.id for s in cola), n_servicios=driver.num_entregas_dia,
        ))
    conocidos_por_camion = {c.id for c in camiones}
    vistas = [s for s in vistas if s.camion is None or s.camion in conocidos_por_camion]
    return Estado(
        ahora=_minuto(ahora, fecha), dow=timezone.localtime(ahora).weekday(),
        camiones=tuple(camiones), servicios=tuple(vistas), cfg=cfg, predictor=predictor,
    )


def _config() -> SimConfig:
    return SimConfig(
        monitor_min=COOLDOWN_MIN, cooldown_min=COOLDOWN_MIN, max_re_pivotes=MAX_RE_PIVOTES,
        modo_pivote="active", operador_respaldo=False,
    )


def _cargar_politica():
    demo = os.environ.get(ENV_DEMO, "").strip().lower() == "on"
    spec = os.environ.get(ENV_POLICY, "").strip() or ("cerebro" if demo else "greedy")
    if spec == "greedy":
        from sim.policies import GreedyBaselinePolicy
        return GreedyBaselinePolicy(), "greedy"
    if spec in {"cerebro", "cerebro.politica:CerebroPolicy"}:
        from cerebro.politica import CerebroPolicy
        return CerebroPolicy(registrar=True), "cerebro"
    if ":" in spec:
        from sim.policies import crear_politica
        policy = crear_politica(spec, None)
        if hasattr(policy, "registrar"):
            policy.registrar = True
        return policy, spec
    raise CalienteError(f"política desconocida: {spec}")


def _guardas() -> dict[str, float]:
    return {
        "congelado_min": CONGELADO_MIN, "cooldown_min": COOLDOWN_MIN,
        "max_re_pivotes": MAX_RE_PIVOTES, "costo_cambio_min": COSTO_CAMBIO_MIN,
        "salida_proxy": "cita-60min (la fuente no declara salida)",
    }


def _registrar_decision(
    programacion: Programacion, *, ahora: datetime, politica: str, accion: str,
    elegido: Driver | None, motivo: str, top_k: Sequence[Mapping[str, Any]] = (),
    aplicada: bool, confianza: float | None = None, eta_min: float | None = None,
) -> None:
    """Deja el porqué en el JSON serializado por la API y en la bitácora operativa."""
    datos = dict(programacion.prediccion_ml or {})
    folio = _folio(programacion)
    entrada = {
        "instante": ahora.isoformat(), "accion": accion, "politica": politica,
        "aplicada": bool(aplicada),
        "elegido": {"driver_id": elegido.pk, "recurso": elegido.nombre} if elegido else None,
        "motivo": motivo, "top_k": list(top_k),
        "confianza": confianza, "guardas": _guardas(),
    }
    decisiones = list(folio.get("decisiones", []))
    decisiones.append(entrada)
    folio.update({
        "entorno": "real_anonimo", "politica": politica, "guardas": _guardas(),
        "ultima_decision": entrada, "decisiones": decisiones[-100:],
    })
    datos["caliente"] = folio
    programacion.prediccion_ml = datos
    programacion.save(update_fields=["prediccion_ml", "updated_at"])
    RegistroOperacion.objects.create(
        programacion=programacion,
        service_id=f"caliente:{programacion.pk}:{accion}",
        recurso_asignado=elegido.nombre if elegido else "",
        score_por_dimension={"caliente": entrada},
        clasificacion_sistema="DESPACHO_DIRECTO" if aplicada else "REVISION_OPERADOR",
        decision_operador="CONFIRMAR" if aplicada else "PENDIENTE",
        motivo_override=motivo,
        timestamp_despacho=ahora,
        eta_estimado_min=int(round(eta_min)) if eta_min is not None else None,
    )


def _resultados_greedy(
    programaciones: Iterable[Programacion], ahora: datetime, politica: str,
    ids_posicion_replica=frozenset(),
) -> Counter:
    resumen: Counter = Counter()
    for programacion in programaciones:
        fuente = programacion.prediccion_ml.get("dataset_v3", {}) if isinstance(programacion.prediccion_ml, dict) else {}
        if (
            programacion.driver_id or programacion.fecha_arribo_cd or fuente.get("hora_desconocida")
            or (programacion.fecha_inicio_ruta and programacion.fecha_inicio_ruta <= ahora)
            or programacion.container.estado in _TERMINADOS
        ):
            continue
        resultado = AssignmentService.asignar_mejor_conductor(
            programacion, "soptraloc_caliente", usar_posicion_almacenada=False,
            ids_posicion_replica=ids_posicion_replica,
        )
        driver = resultado.get("driver")
        top = [{"recurso": driver.nombre, "score": float(resultado.get("score", 0.0))}] if driver else []
        top += list(resultado.get("alternatives", []))
        aplicada = bool(resultado.get("success"))
        motivo = resultado.get("reason") or resultado.get("error") or "sin decisión"
        programacion.refresh_from_db()
        _registrar_decision(
            programacion, ahora=ahora, politica=politica, accion="asignar", elegido=driver,
            motivo=motivo, top_k=top, aplicada=aplicada,
            confianza=resultado.get("confidence"), eta_min=resultado.get("eta_estimado_min"),
        )
        resumen["asignadas" if aplicada else "revisiones"] += 1
    return resumen


def _asignar_elegido(
    programacion: Programacion, driver: Driver, confianza: float, eta: float | None
) -> Programacion:
    if not math.isfinite(confianza) or confianza < _config().conf_asignar:
        raise ValidationError("CONFIANZA_BAJA")
    with transaction.atomic():
        locked = Programacion.objects.select_for_update().select_related("container", "cd").get(pk=programacion.pk)
        if locked.driver_id:
            raise ValidationError("YA_ASIGNADO")
        locked.asignar_conductor(driver, "soptraloc_caliente")
        locked.nivel_confianza = Decimal(str(round(confianza * 100, 2)))
        locked.clasificacion_sistema = "DESPACHO_DIRECTO"
        locked.timestamp_despacho = timezone.now()
        locked.eta_recalculado_min = int(round(eta)) if eta is not None else None
        locked.save(update_fields=[
            "nivel_confianza", "clasificacion_sistema", "timestamp_despacho",
            "eta_recalculado_min", "updated_at",
        ])
    locked.refresh_from_db()
    return locked


def _asignaciones_politica(
    policy, estado: Estado, programaciones: Mapping[str, Programacion], conductores: Mapping[str, Driver],
    ahora: datetime, politica: str,
) -> Counter:
    resumen: Counter = Counter()
    antes = len(getattr(policy, "bitacora", []))
    propuestas = policy.assign(estado)
    decisiones = list(getattr(policy, "bitacora", []))[antes:]
    por_servicio = {item["servicio"]: item for item in decisiones}
    propuestas = list(propuestas)
    propuestos = set()
    for propuesta in propuestas:
        propuestos.add(propuesta.servicio_id)
        programacion = programaciones.get(propuesta.servicio_id)
        driver = conductores.get(propuesta.camion_id)
        if programacion is None or driver is None:
            resumen["rechazos_propuesta"] += 1
            continue
        por_que = por_servicio.get(propuesta.servicio_id, {})
        top = [por_que.get("elegido")] if por_que.get("elegido") else []
        top += list(por_que.get("alternativas", []))
        eta = max(0.0, propuesta.eta_cd_min - estado.ahora) if propuesta.eta_cd_min is not None else None
        motivo = propuesta.motivo or "política"
        try:
            fresh = _asignar_elegido(programacion, driver, float(propuesta.confianza), eta)
            aplicada = True
        except (ValidationError, Programacion.DoesNotExist) as exc:
            fresh = programacion
            fresh.refresh_from_db()
            aplicada = False
            motivo = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
        _registrar_decision(
            fresh, ahora=ahora, politica=politica, accion="asignar", elegido=driver,
            motivo=motivo, top_k=top, aplicada=aplicada,
            confianza=float(propuesta.confianza), eta_min=eta,
        )
        resumen["asignadas" if aplicada else "rechazadas"] += 1
    for vista in estado.pendientes():
        if vista.id in propuestos:
            continue
        programacion = programaciones[vista.id]
        _registrar_decision(
            programacion, ahora=ahora, politica=politica, accion="asignar", elegido=None,
            motivo="sin candidato aceptable en el estado observable", top_k=(), aplicada=False,
        )
        resumen["sin_candidato"] += 1
    return resumen


def _bloqueo_operativo(guard: GuardRails, vista: ServicioView, cambio: Cambio, destino: CamionView, ahora: float) -> str | None:
    motivo = guard.validar_cambio(vista, cambio, destino, ahora)
    if motivo:
        return motivo
    if ahora >= vista.ready_t - CONGELADO_MIN:
        return "CONGELADO_45"
    return None


def _aplicar_repivote(
    propuesta: Cambio, estado: Estado, programaciones: Mapping[str, Programacion],
    conductores: Mapping[str, Driver], fecha: str, ahora: datetime,
) -> tuple[Programacion, Driver | None, bool, str]:
    actual = programaciones[propuesta.servicio_id]
    destino = conductores.get(propuesta.camion_id or "")
    if propuesta.tipo != "reasignar" or destino is None:
        return actual, destino, False, "Solo re-pivotes de asignación permitidos"
    try:
        with transaction.atomic():
            locked = Programacion.objects.select_for_update().select_related("container", "cd", "driver").get(pk=actual.pk)
            vista = _vista_servicio(locked, fecha, ahora)
            if vista is None or not locked.driver_id or vista.camion == propuesta.camion_id:
                raise ValidationError("NO_PIVOTABLE_ESTADO")
            camion_vista = next((c for c in estado.camiones if c.id == propuesta.camion_id), None)
            if camion_vista is None:
                raise ValidationError("CAMION_NO_DISPONIBLE")
            bloqueo = _bloqueo_operativo(GuardRails(estado.cfg), vista, propuesta, camion_vista, estado.ahora)
            if bloqueo:
                raise ValidationError(bloqueo)
            locked_driver = Driver.objects.select_for_update().get(pk=destino.pk)
            folio = _folio(locked)
            anterior = locked.driver
            locked.liberar_conductor()
            locked.driver = None
            locked.fecha_asignacion = None
            # La nueva asignación sigue activa: su liberación anterior no puede quedar como cierre.
            locked.fecha_liberacion_conductor = None
            locked.auto_pivot_motivo = (propuesta.motivo or "re-pivote caliente")[:120]
            locked.nivel_confianza = Decimal(str(round(float(propuesta.confianza) * 100, 2)))
            locked.save(update_fields=[
                "driver", "fecha_asignacion", "fecha_liberacion_conductor", "auto_pivot_motivo",
                "nivel_confianza", "updated_at",
            ])
            locked.asignar_conductor(locked_driver, "soptraloc_caliente")
            datos = dict(locked.prediccion_ml or {})
            folio = _folio(locked)
            previos = list(folio.get("camiones_previos", []))
            anterior_id = f"D{anterior.pk}"
            if anterior_id not in previos:
                previos.append(anterior_id)
            folio.update({
                "re_pivotes": int(folio.get("re_pivotes", 0)) + 1,
                "ultimo_pivote": ahora.isoformat(), "camiones_previos": previos,
                "entorno": "real_anonimo", "guardas": _guardas(),
            })
            datos["caliente"] = folio
            locked.prediccion_ml = datos
            locked.save(update_fields=["prediccion_ml", "updated_at"])
    except (ValidationError, Driver.DoesNotExist, Programacion.DoesNotExist) as exc:
        actual.refresh_from_db()
        return actual, destino, False, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
    locked.refresh_from_db()
    return locked, destino, True, propuesta.motivo or "re-pivote aplicado"


def _consultar(ids: Sequence[str]) -> tuple[list[Programacion], list[Driver]]:
    programaciones = list(
        Programacion.objects.filter(container__container_id__in=ids)
        .select_related("container", "cd", "driver").order_by("fecha_programada", "pk")
    )
    ids_drivers = {p.driver_id for p in programaciones if p.driver_id}
    conductores = list(Driver.objects.filter(activo=True).order_by("pk"))
    presentes = {d.pk for d in conductores}
    faltantes = ids_drivers - presentes
    if faltantes:
        conductores += list(Driver.objects.filter(pk__in=faltantes).order_by("pk"))
    return programaciones, conductores


def trabajar_dia_real(
    dataset_dir: str | Path | None = None, fecha: str | None = None,
    ahora: datetime | None = None, policy=None,
) -> dict[str, Any]:
    """Ejecuta un ciclo invocable manualmente. Sin flag retorna ANTES de cualquier E/S o query."""
    if not caliente_habilitado():
        return {"activo": False, "escrituras": 0, "motivo": f"{ENV_CALIENTE} distinto de on"}
    dataset = dataset_dir or os.environ.get(ENV_DATASET, "").strip()
    if not dataset:
        raise CalienteError(f"defina {ENV_DATASET}")
    repo = Path(__file__).resolve().parents[2]
    ruta_dataset = Path(dataset).expanduser().resolve()
    if ruta_dataset == repo or repo in ruta_dataset.parents:
        raise CalienteError("la réplica privada no puede residir dentro del repo público")
    dataset = ruta_dataset
    ahora = _instante(ahora)
    fecha = fecha or timezone.localtime(ahora).date().isoformat()
    filas = leer_dia(dataset, fecha)
    ids = [fila["servicio_id"] for fila in filas]
    if policy is None:
        policy, nombre_politica = _cargar_politica()
    else:
        nombre_politica = getattr(policy, "nombre", policy.__class__.__name__)
    predictor = PerfilAnonimo(dataset, fecha)  # preflight causal, antes de escribir
    snapshots, resumen_gps = cargar_snapshots(os.environ.get(ENV_GPS_REPLICA), fecha, ahora)
    cfg = _config()
    resumen: Counter = Counter()
    with sin_auto_asignacion():
        ingesta = importar_dia(
            dataset, fecha, permitir_escritura=True, entorno="caliente", observado_hasta=ahora
        )
        ids_posicion_replica = sembrar_snapshots(snapshots, resumen_gps)
        programaciones, conductores = _consultar(ids)
        resumen["sin_hora"] = sum(
            bool((p.prediccion_ml.get("dataset_v3", {}) or {}).get("hora_desconocida"))
            for p in programaciones
        )
        pendientes = [
            p for p in programaciones
            if not p.driver_id and not p.fecha_arribo_cd
            and not (p.fecha_inicio_ruta and p.fecha_inicio_ruta <= ahora)
            and p.container.estado not in _TERMINADOS
            and not (p.prediccion_ml.get("dataset_v3", {}) or {}).get("hora_desconocida")
        ]
        if policy is not None and nombre_politica == "greedy":
            resumen.update(_resultados_greedy(
                pendientes, ahora, nombre_politica, ids_posicion_replica
            ))
        else:
            estado = _estado(
                programaciones, conductores, predictor, fecha, ahora, cfg,
                ids_posicion_replica=ids_posicion_replica,
            )
            resumen.update(_asignaciones_politica(
                policy, estado, {p.container.container_id: p for p in programaciones},
                {f"D{d.pk}": d for d in conductores}, ahora, nombre_politica,
            ))
        # Re-pivote: reconstruye el estado DESPUÉS de asignar y revalida todo al persistir.
        programaciones, conductores = _consultar(ids)
        estado = _estado(
            programaciones, conductores, predictor, fecha, ahora, cfg,
            ids_posicion_replica=ids_posicion_replica,
        )
        guard = GuardRails(cfg)
        detector = Detector(cfg, guard)
        alertas = detector.evaluar(estado)
        operativas = []
        programas_por_id = {p.container.container_id: p for p in programaciones}
        for alerta in alertas:
            vista = estado.servicio(alerta.servicio_id)
            if alerta.pivotable and estado.ahora >= vista.ready_t - CONGELADO_MIN:
                alerta = replace(alerta, pivotable=False, bloqueo="CONGELADO_45")
            if not alerta.pivotable and alerta.bloqueo:
                resumen[f"bloqueo_{alerta.bloqueo}"] += 1
                programacion = programas_por_id[alerta.servicio_id]
                _registrar_decision(
                    programacion, ahora=ahora, politica=nombre_politica, accion="bloqueo_repivote",
                    elegido=programacion.driver, motivo=alerta.bloqueo,
                    top_k=[{"delta_min": alerta.delta_min, "p_ok": alerta.p_ok}], aplicada=False,
                )
            elif alerta.pivotable:
                operativas.append(alerta)
        if operativas:
            antes = len(getattr(policy, "bitacora", []))
            cambios = policy.repivot(estado, operativas)
            por_que = {item["servicio"]: item for item in list(getattr(policy, "bitacora", []))[antes:]}
            mapa_p = programas_por_id
            mapa_d = {f"D{d.pk}": d for d in conductores}
            for cambio in cambios:
                fresh, destino, aplicada, motivo = _aplicar_repivote(
                    cambio, estado, mapa_p, mapa_d, fecha, ahora
                )
                detalle = por_que.get(cambio.servicio_id, {})
                top = [detalle.get("elegido")] if detalle.get("elegido") else []
                top += list(detalle.get("alternativas", []))
                _registrar_decision(
                    fresh, ahora=ahora, politica=nombre_politica, accion="repivotar",
                    elegido=destino, motivo=motivo, top_k=top, aplicada=aplicada,
                    confianza=float(cambio.confianza), eta_min=None,
                )
                resumen["repivotes" if aplicada else "repivotes_rechazados"] += 1
    salida = dict(sorted(resumen.items()))
    salida.update({
        "activo": True, "fecha": fecha, "politica": nombre_politica,
        "ingesta": dict(sorted(ingesta.items())), "dias_historia": predictor.dias_leidos,
        "guardas": _guardas(), "externos_modificados": 0,
        "gps_replica": dict(sorted(resumen_gps.items())),
    })
    return salida
