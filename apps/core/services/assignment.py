import copy
from decimal import Decimal
from datetime import timedelta
import logging
from django.conf import settings
from django.db import transaction
from django.db.models import Avg, ExpressionWrapper, FloatField, F
from django.db.models.functions import Abs
from django.utils import timezone

from apps.drivers.models import Driver
from apps.programaciones.models import Programacion, RegistroOperacion
from apps.core.services.learning_engine import OperationalLearningEngine
from apps.core.services.anomaly_detector import (
    AnomalyDetector, DelayRiskScorer, CapacityChecker, ETAEstimator, RouteFeasibilityValidator
)
from apps.core.services.contextual_reasoning import ContextualReasoningService
from apps.core.services.openclaw import OpenClawService
from apps.events.models import Event

logger = logging.getLogger(__name__)


class AssignmentService:
    # Capacidad operacional por defecto (toneladas) cuando no existe metadata del vehículo.
    DEFAULT_VEHICLE_CAPACITY_TON = 28

    DEFAULT_WEIGHTS = {
        'disponibilidad_confirmada': 0.30,
        'riesgo_de_atraso': 0.25,
        'adecuacion_vehiculo_carga': 0.20,
        'historial_operativo': 0.15,
        'urgencia_del_servicio': 0.10,
    }

    @classmethod
    def _get_base_weights(cls) -> dict:
        return {
            'disponibilidad_confirmada': float(getattr(settings, 'PESO_DISPONIBILIDAD_CONFIRMADA', cls.DEFAULT_WEIGHTS['disponibilidad_confirmada'])),
            'riesgo_de_atraso': float(getattr(settings, 'PESO_RIESGO_ATRASO', cls.DEFAULT_WEIGHTS['riesgo_de_atraso'])),
            'adecuacion_vehiculo_carga': float(getattr(settings, 'PESO_ADECUACION_VEHICULO_CARGA', cls.DEFAULT_WEIGHTS['adecuacion_vehiculo_carga'])),
            'historial_operativo': float(getattr(settings, 'PESO_HISTORIAL_OPERATIVO', cls.DEFAULT_WEIGHTS['historial_operativo'])),
            'urgencia_del_servicio': float(getattr(settings, 'PESO_URGENCIA_SERVICIO', cls.DEFAULT_WEIGHTS['urgencia_del_servicio'])),
        }

    @classmethod
    def _score_disponibilidad(cls, driver: Driver) -> float:
        return 1.0 if CapacityChecker.has_capacity(driver) else 0.0

    @classmethod
    def _score_riesgo(cls, programacion: Programacion, driver: Driver) -> float:
        return max(0.0, 1.0 - DelayRiskScorer.score(programacion, driver))

    @classmethod
    def _score_adecuacion(cls, programacion: Programacion, driver: Driver) -> float:
        capacidad_base_ton = float(
            driver.capacidad_ton
            if driver and driver.capacidad_ton
            else getattr(settings, 'VEHICLE_DEFAULT_CAPACITY_TON', cls.DEFAULT_VEHICLE_CAPACITY_TON)
        )
        peso = float(programacion.container.peso_total_tons)
        if peso <= 0:
            return 0.7
        ratio = min(1.0, peso / capacidad_base_ton)
        # penalizar sobrecapacidad
        if peso > capacidad_base_ton:
            return 0.0
        return round(1.0 - (ratio * 0.35), 3)

    @classmethod
    def _score_historial(cls, driver: Driver) -> float:
        cumplimiento = float(driver.cumplimiento_porcentaje) / 100.0
        profile = OperationalLearningEngine.driver_profile(driver)
        # P1-7: perfil de descarga del conductor alimenta el score.
        # Conductor con descarga más rápida que la media sube el score,
        # sin superar cumplimiento declarado.
        discharge_profile = OperationalLearningEngine.driver_discharge_profile(driver)
        base = round(cumplimiento, 3)
        if profile['samples'] < OperationalLearningEngine.MIN_DRIVER_SAMPLES and \
           discharge_profile['samples'] < OperationalLearningEngine.MIN_DISCHARGE_SAMPLES:
            return base
        pace_score = max(0.0, min(1.0, 1.15 - (profile['factor'] - 0.85)))
        confidence = profile['confidence']
        route_part = (cumplimiento * (1 - 0.35 * confidence)) + (pace_score * 0.35 * confidence)
        # Sumar leve bono de descarga (max +0.05) si el conductor descarga
        # consistentemente más rápido (factor <0.85 y confianza alta).
        discharge_bonus = 0.0
        if discharge_profile['samples'] >= OperationalLearningEngine.MIN_DISCHARGE_SAMPLES:
            d_conf = discharge_profile['confidence']
            d_factor = discharge_profile['factor']
            # factor<1 = más rápido. Mapeo lineal en [-0.05, +0.05].
            discharge_bonus = max(-0.05, min(0.05, (1.0 - d_factor) * 0.15 * d_conf))
        return round(min(1.0, route_part + discharge_bonus), 3)

    @classmethod
    def _score_urgencia(cls, programacion: Programacion) -> float:
        if programacion.urgencia_servicio == 'CRITICO':
            return 1.0
        if programacion.urgencia_servicio == 'URGENTE':
            return 0.75
        return 0.5

    @classmethod
    def _classify(cls, score: float, anomalies: list[dict], confidence: float) -> str:
        severities = {a['severity'] for a in anomalies}
        if 'P0' in severities or 'P1' in severities:
            return 'INTERVENCION'
        if confidence < float(getattr(settings, 'MIN_CONFIDENCE_AUTO_DISPATCH', 0.55)):
            return 'REVISION_OPERADOR'
        if score >= 0.75:
            return 'DESPACHO_DIRECTO'
        if score < 0.45:
            return 'INTERVENCION'
        return 'REVISION_OPERADOR'

    @classmethod
    def _build_reason(cls, driver: Driver, score: float, classification: str, anomalies: list[dict], confidence: float) -> str:
        if classification == 'DESPACHO_DIRECTO':
            return f"{driver.nombre} cumple condiciones para despacho directo (score {score:.2f}, confianza {confidence:.2f})."
        if classification == 'REVISION_OPERADOR':
            return f"{driver.nombre} recomendado con revisión de operador (score {score:.2f}, confianza {confidence:.2f})."
        if anomalies:
            top = anomalies[0]
            return f"Intervención requerida por {top['code']} - {top['message']}"
        return f"Intervención requerida por score bajo ({score:.2f})."

    @classmethod
    def calcular_score_total(cls, driver: Driver, programacion: Programacion, _similar_cases_cache=None):
        base_weights = cls._get_base_weights()
        dyn_weights = ContextualReasoningService.dynamic_weights(base_weights, programacion)

        dimensions = {
            'disponibilidad_confirmada': cls._score_disponibilidad(driver),
            'riesgo_de_atraso': cls._score_riesgo(programacion, driver),
            'adecuacion_vehiculo_carga': cls._score_adecuacion(programacion, driver),
            'historial_operativo': cls._score_historial(driver),
            'urgencia_del_servicio': cls._score_urgencia(programacion),
        }

        deterministic = sum(dimensions[k] * dyn_weights[k] for k in dimensions)
        similar_cases = _similar_cases_cache if _similar_cases_cache is not None else \
            ContextualReasoningService.similar_cases(programacion, top_n=5)
        confidence = ContextualReasoningService.confidence(similar_cases)
        similar_boost = (sum(c.similarity for c in similar_cases) / len(similar_cases)) if similar_cases else 0.0
        final_score = round((deterministic * 0.8) + (similar_boost * 0.2), 3)

        anomalies = AnomalyDetector.detect(programacion, driver)
        # Fix auditoría 07-oct: la notificación OpenClaw se movió al punto de
        # decisión (asignar_mejor_conductor). Antes disparaba I/O de red una vez
        # por CADA conductor candidato dentro del loop de scoring.

        classification = cls._classify(final_score, anomalies, confidence)
        reason = cls._build_reason(driver, final_score, classification, anomalies, confidence)
        # Fix auditoría 07-oct: UNA sola llamada al estimador (antes se llamaba
        # 2 veces = doble I/O a Mapbox por conductor evaluado).
        eta_estimado = ETAEstimator.estimate_minutes(programacion, driver)

        return {
            'score_total': Decimal(str(final_score)),
            'score_por_dimension': dimensions,
            # Mapeo para el frontend (4 badges: Disp/Ocup/Cumpl/Prox).
            # Antes el JS leía desglose.disponibilidad|ocupacion|cumplimiento|proximidad
            # y siempre quedaba en 0 porque el backend usaba nombres distintos
            # (disponibilidad_confirmada, riesgo_de_atraso, etc.).
            'desglose': {
                'disponibilidad': round(dimensions['disponibilidad_confirmada'] * 100, 1),
                'ocupacion': round(dimensions['adecuacion_vehiculo_carga'] * 100, 1),
                'cumplimiento': round(dimensions['historial_operativo'] * 100, 1),
                'proximidad': round(dimensions['riesgo_de_atraso'] * 100, 1),
            },
            'weights': dyn_weights,
            'anomalies': anomalies,
            'classification': classification,
            'confidence': confidence,
            'similar_cases': [
                {'programacion_id': c.id, 'similarity': c.similarity, 'outcome': c.outcome}
                for c in similar_cases
            ],
            'reason': reason,
            # Si el estimador cae a None (Mapbox/ML sin respuesta), propagamos None
            # y marcamos 'requires_attention' para que la vista muestre advertencia.
            'eta_estimado_min': eta_estimado,
            'factible': RouteFeasibilityValidator.is_feasible(programacion, eta_estimado) if eta_estimado is not None else False,
        }

    @classmethod
    def obtener_conductores_disponibles_con_score(
        cls, programacion: Programacion, *, usar_posicion_almacenada: bool = True,
        ids_posicion_replica=None,
    ):
        """Evalúa disponibles; caliente puede excluir posiciones sin procedencia certificada.

        Con ``usar_posicion_almacenada=False`` los cálculos reciben copias superficiales sin
        ``ultima_posicion_lat/lng``, salvo para ids incluidos en ``ids_posicion_replica``.
        Así el worker usa exclusivamente GPS de flota validado por su semilla y no depende
        de una app del chofer ni modifica las coordenadas previas. El default conserva la web.
        """
        drivers = list(Driver.objects.filter(activo=True, presente=True))
        ids_posicion_replica = set(ids_posicion_replica or ())
        if not drivers:
            return []

        # N+1 fix: los casos similares solo dependen de la programación, NO del conductor.
        # Se calculan una vez y se reutilizan para todos los drivers.
        similar_cases = ContextualReasoningService.similar_cases(programacion, top_n=5)

        resultados = []
        for driver in drivers:
            driver_evaluado = driver
            if not usar_posicion_almacenada and driver.pk not in ids_posicion_replica:
                driver_evaluado = copy.copy(driver)
                driver_evaluado.ultima_posicion_lat = None
                driver_evaluado.ultima_posicion_lng = None
            score_data = cls.calcular_score_total(
                driver_evaluado, programacion, _similar_cases_cache=similar_cases
            )
            resultados.append({
                'driver': driver,
                'score': score_data['score_total'],
                # 'desglose' = 4 badges del frontend (Disp/Ocup/Cumpl/Prox).
                # Ver calcular_score_total: la dimension interna sigue siendo 5 keys.
                'desglose': score_data['desglose'],
                'score_por_dimension': score_data['score_por_dimension'],
                'weights': score_data['weights'],
                'anomalies': score_data['anomalies'],
                'classification': score_data['classification'],
                'confidence': score_data['confidence'],
                'similar_cases': score_data['similar_cases'],
                'reason': score_data['reason'],
                'eta_estimado_min': score_data['eta_estimado_min'],
            })
        # ROTACIÓN EQUITATIVA (fix 04-oct-2026): antes el sort usaba SOLO el score,
        # y con empate (sin historial/ML todos en 0.0) el sort estable devolvía
        # SIEMPRE el mismo conductor (obs: noches de simulación sugerían siempre
        # 'SIM-DIA Conductor 03'). Ahora: score desc → menos cargado primero
        # (num_entregas_dia asc, que sube con cada asignación F+1) → id como
        # desempate final determinístico. El consejo rota de verdad.
        resultados.sort(key=lambda x: (
            -float(x['score']),
            x['driver'].num_entregas_dia,
            x['driver'].id,
        ))
        return resultados

    @classmethod
    def _persist_operation_log(cls, programacion: Programacion, candidate: dict, decision_operador='PENDIENTE', motivo_override=''):
        driver = candidate['driver']
        registro = RegistroOperacion.objects.create(
            programacion=programacion,
            service_id=str(programacion.id),
            recurso_asignado=driver.nombre,
            # Persistimos el desglose interno (5 dimensiones) en la bitácora
            # operativa. 'candidate["desglose"]' es la vista de 4 badges del frontend.
            score_por_dimension=candidate['score_por_dimension'],
            clasificacion_sistema=candidate['classification'],
            decision_operador=decision_operador,
            motivo_override=motivo_override,
            anomalias_detectadas=candidate['anomalies'],
            similitud_historica_usada=candidate['similar_cases'],
            timestamp_despacho=timezone.now(),
            eta_estimado_min=candidate.get('eta_estimado_min'),
        )
        cls._evaluate_learning_triggers(programacion, registro)

    @classmethod
    def _evaluate_learning_triggers(cls, programacion: Programacion, registro: RegistroOperacion):
        cadence = int(getattr(settings, 'LEARNING_CADENCE_SERVICES', 100))
        total = RegistroOperacion.objects.count()
        if total == 0 or (total % cadence) != 0:
            return

        last_30d = RegistroOperacion.objects.filter(created_at__gte=timezone.now() - timedelta(days=30))
        # Fix auditoría 07-oct: aggregate en SQL (antes cargaba todas las filas
        # en Python para promediar el error porcentual).
        eta_error_pct = last_30d.filter(
            eta_real_min__isnull=False,
            eta_estimado_min__isnull=False,
            eta_estimado_min__gt=0,
        ).aggregate(
            pct=Avg(ExpressionWrapper(
                Abs(F('eta_real_min') - F('eta_estimado_min')) * 100.0 / F('eta_estimado_min'),
                output_field=FloatField(),
            ))
        )['pct']
        eta_error_pct = round(eta_error_pct, 2) if eta_error_pct is not None else 0.0

        overrides_14d = RegistroOperacion.objects.filter(
            created_at__gte=timezone.now() - timedelta(days=14),
            decision_operador__in=['RECHAZAR', 'MODIFICAR', 'ESCALAR']
        )
        total_14d = RegistroOperacion.objects.filter(created_at__gte=timezone.now() - timedelta(days=14)).count()
        override_rate = round((overrides_14d.count() / total_14d) * 100, 2) if total_14d else 0.0

        review_required = eta_error_pct > 20 or override_rate > 30
        if not review_required:
            return

        Event.objects.create(
            container=programacion.container,
            event_type='model_review_trigger',
            detalles={
                'tipo': 'MODEL_REVIEW_TRIGGER',
                'eta_error_pct_30d': eta_error_pct,
                'override_rate_14d': override_rate,
                'accion': 'Revisión humana de pesos/contexto requerida (sin autoaplicar cambios)',
            },
            usuario='system_learning'
        )

    @classmethod
    def asignar_mejor_conductor(
        cls, programacion: Programacion, usuario=None, *, usar_posicion_almacenada: bool = True,
        ids_posicion_replica=None,
    ):
        if programacion.driver:
            return {
                'success': False,
                'error': f'La programación ya tiene conductor asignado: {programacion.driver.nombre}'
            }

        if usar_posicion_almacenada:
            conductores = cls.obtener_conductores_disponibles_con_score(programacion)
        else:
            conductores = cls.obtener_conductores_disponibles_con_score(
                programacion, usar_posicion_almacenada=False,
                ids_posicion_replica=ids_posicion_replica,
            )
        if not conductores:
            return {'success': False, 'error': 'No hay conductores disponibles'}

        mejor = conductores[0]
        driver = mejor['driver']

        # Bloque transaccional unico: persistimos scores + asignacion real + bitacora.
        # Si algo falla (incluida la asignacion_conductor), nada queda parcial en BD.
        # La llamada a OpenClaw queda FUERA del atomic (es I/O externa; su fallo no
        # debe revertir la transaccion) y se envuelve en try/except.
        pending_operator_review = False
        with transaction.atomic():
            # score_por_dimension del Programacion guarda el desglose INTERNO (5 dimensiones)
            # para auditoría y BitácoraOperacion; el frontend lee desde el payload de la
            # respuesta donde 'desglose' = 4 badges legibles.
            programacion.score_por_dimension = mejor['score_por_dimension']
            programacion.clasificacion_sistema = mejor['classification']
            programacion.nivel_confianza = Decimal(str(round(mejor['confidence'] * 100, 2)))
            programacion.anomalias_detectadas = mejor['anomalies']
            programacion.similitud_historica_usada = mejor['similar_cases']
            programacion.eta_recalculado_min = mejor['eta_estimado_min']
            programacion.timestamp_despacho = timezone.now()
            programacion.save(update_fields=[
                'score_por_dimension', 'clasificacion_sistema', 'nivel_confianza',
                'anomalias_detectadas', 'similitud_historica_usada', 'eta_recalculado_min', 'timestamp_despacho'
            ])

            if mejor['classification'] != 'DESPACHO_DIRECTO':
                cls._persist_operation_log(programacion, mejor, decision_operador='PENDIENTE')
                pending_operator_review = True
            else:
                programacion.asignar_conductor(driver, usuario)
                cls._persist_operation_log(programacion, mejor, decision_operador='CONFIRMAR')

        # OpenClaw I/O externo: fuera del lock y del atomic; el fallo NO revierte la
        # asignacion. Si OpenClaw esta caido, el operador ve la alerta en el panel
        # igualmente porque la bitacora ya quedo persistida arriba.
        if pending_operator_review:
            try:
                OpenClawService.request_review(programacion, mejor)
            except Exception:
                logger.exception(
                    'OpenClaw.request_review fallo para programacion %s; '
                    'la asignacion y bitacora quedaron registradas localmente.',
                    programacion.id,
                )

        # Fix auditoría 07-oct: notificación de anomalías UNA vez por programación,
        # en el punto de decisión y fuera del atomic (antes vivía dentro de
        # calcular_score_total y disparaba por cada conductor candidato).
        if mejor.get('anomalies'):
            try:
                OpenClawService.notify_anomaly(programacion, mejor['anomalies'])
            except Exception:
                logger.exception(
                    'OpenClaw.notify_anomaly fallo para programacion %s',
                    programacion.id,
                )

        if pending_operator_review:
            return {
                'success': False,
                'requires_operator': True,
                'error': 'Requiere revisión de operador antes de despachar',
                'driver': driver,
                'score': mejor['score'],
                'desglose': mejor['desglose'],
                'classification': mejor['classification'],
                'anomalies': mejor['anomalies'],
                'similar_cases': mejor['similar_cases'],
                'confidence': mejor['confidence'],
                'reason': mejor['reason'],
                'alternatives': [
                    {
                        'driver': c['driver'].nombre,
                        'score': float(c['score']),
                        'classification': c['classification'],
                        'reason': c['reason'],
                    } for c in conductores[1:4]
                ],
            }

        return {
            'success': True,
            'driver': driver,
            'score': mejor['score'],
            'desglose': mejor['desglose'],
            'classification': mejor['classification'],
            'anomalies': mejor['anomalies'],
            'similar_cases': mejor['similar_cases'],
            'confidence': mejor['confidence'],
            'reason': mejor['reason'],
            'alternatives': [
                {
                    'driver': c['driver'].nombre,
                    'score': float(c['score']),
                    'classification': c['classification'],
                    'reason': c['reason'],
                } for c in conductores[1:4]
            ],
        }

    @classmethod
    def asignar_multiples(cls, programaciones, usuario=None):
        resultados = {'asignadas': 0, 'fallidas': 0, 'detalles': []}
        for programacion in programaciones:
            resultado = cls.asignar_mejor_conductor(programacion, usuario)
            selected_driver = resultado.get('driver')
            if resultado['success']:
                resultados['asignadas'] += 1
            else:
                resultados['fallidas'] += 1
            resultados['detalles'].append({
                'programacion_id': programacion.id,
                'container_id': programacion.container.container_id,
                'success': resultado['success'],
                'driver': selected_driver.nombre if selected_driver else None,
                'score': float(resultado['score']) if resultado.get('score') else None,
                'classification': resultado.get('classification'),
                'reason': resultado.get('reason') or resultado.get('error'),
                'requires_operator': resultado.get('requires_operator', False),
            })
        return resultados
