"""Motor híbrido de aprendizaje operacional, explicable y con fallback seguro."""
from __future__ import annotations

import time
from datetime import timedelta
from math import exp
from statistics import median

from django.utils import timezone

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from apps.core.services.mapbox import MapboxService
from apps.programaciones.models import TiempoViaje, TiempoOperacion


class OperationalLearningEngine:
    """Aprende factores reales por tramo, horario, ruta y conductor."""

    HISTORY_DAYS = 120
    MIN_ROUTE_SAMPLES = 2
    MIN_DRIVER_SAMPLES = 3
    MIN_DISCHARGE_SAMPLES = 3

    # Auditoría Flaco 2026-10-02: los perfiles de conductor se recalculaban
    # contra la BD en cada request (dashboard, assignment, ML). Caché en proceso
    # con TTL corto: suficiente para absorber ráfagas de requests sin servir
    # datos stale más allá de PROFILE_TTL_SECONDS.
    PROFILE_TTL_SECONDS = 120
    _profile_cache: dict = {}

    @classmethod
    def _cached(cls, key, producer):
        now = time.monotonic()
        entry = cls._profile_cache.get(key)
        if entry and (now - entry[0]) < cls.PROFILE_TTL_SECONDS:
            return entry[1]
        value = producer()
        cls._profile_cache[key] = (now, value)
        # Evitar crecimiento ilimitado si hay muchos conductores.
        if len(cls._profile_cache) > 512:
            cutoff = now - cls.PROFILE_TTL_SECONDS
            cls._profile_cache = {k: v for k, v in cls._profile_cache.items() if v[0] >= cutoff}
        return value

    @classmethod
    def invalidate_driver(cls, driver):
        """Invalida el caché de perfiles de un conductor.

        Auditoría Flaco 2026-10-02: sin invalidación explícita, un perfil
        cacheado queda stale hasta expirar el TTL después de registrar un
        viaje/operación real (los tests lo detectaron: crear trips y pedir
        el perfil inmediatamente devolvía 'sin_datos_suficientes').
        """
        key = getattr(driver, 'pk', driver)  # acepta instancia o id crudo
        if key is None:
            return
        cls._profile_cache.pop(('driver_profile', key), None)
        cls._profile_cache.pop(('driver_discharge_profile', key), None)

    @classmethod
    def _near(cls, value, target, radius=0.012):
        return target - radius <= float(value) <= target + radius

    @classmethod
    def _history(cls, origin, destination):
        cutoff = timezone.localdate() - timedelta(days=cls.HISTORY_DAYS)
        rows = TiempoViaje.objects.filter(
            anomalia=False, es_simulacion=False, fecha__gte=cutoff,
        ).exclude(conductor__excluir_ml=True).select_related('conductor')
        return [
            row for row in rows
            if cls._near(row.origen_lat, float(origin[0]))
            and cls._near(row.origen_lon, float(origin[1]))
            and cls._near(row.destino_lat, float(destination[0]))
            and cls._near(row.destino_lon, float(destination[1]))
            and row.tiempo_mapbox_min > 0
            and row.tiempo_real_min > 0
        ]

    @staticmethod
    def _circular_hour_distance(left, right):
        delta = abs(left - right)
        return min(delta, 24 - delta)

    @classmethod
    def _weighted_factor(cls, rows, departure, driver=None, route_signature=None):
        weighted = []
        for row in rows:
            factor = row.calcular_factor_correccion()
            factor = factor if factor == factor else 1.0  # NaN guard
            factor = max(0.45, min(2.5, factor))
            age_days = max(0, (timezone.localdate() - row.fecha).days)
            weight = exp(-age_days / 75)
            hour_distance = cls._circular_hour_distance(row.hora_del_dia, departure.hour)
            weight *= exp(-hour_distance / 3.0)
            weight *= 1.35 if row.dia_semana == departure.weekday() else 0.82
            if route_signature and row.ruta_firma == route_signature:
                weight *= 1.8
            if driver and row.conductor_id == driver.id:
                weight *= 1.65
            weighted.append((factor, weight))
        if not weighted:
            return 1.0
        total_weight = sum(weight for _, weight in weighted)
        return sum(factor * weight for factor, weight in weighted) / total_weight

    @classmethod
    def driver_profile(cls, driver, rows=None):
        if rows is None and driver is not None:
            # Auditoría Flaco 2026-10-02: caché por conductor (TTL corto) para
            # no golpear la BD en cada request del dashboard/assignment.
            cache_key = ('driver_profile', driver.pk)
            return cls._cached(cache_key, lambda: cls._compute_driver_profile(driver))
        return cls._compute_driver_profile(driver, rows=rows)

    @classmethod
    def _compute_driver_profile(cls, driver, rows=None):
        rows = rows if rows is not None else list(
            TiempoViaje.objects.filter(
                conductor=driver, anomalia=False, es_simulacion=False,
            ).exclude(conductor__excluir_ml=True).order_by('-fecha')[:40]
        )
        factors = [r.calcular_factor_correccion() for r in rows if r.tiempo_mapbox_min > 0 and r.tiempo_real_min > 0]
        samples = len(factors)
        if samples < cls.MIN_DRIVER_SAMPLES:
            return {
                'samples': samples, 'factor': 1.0, 'label': 'sin_datos_suficientes',
                'confidence': round(min(0.35, samples / 10), 2),
            }
        factor = float(median(factors))
        if factor <= 0.92:
            label = 'más_rápido_que_referencia'
        elif factor >= 1.12:
            label = 'más_lento_que_referencia'
        else:
            label = 'ritmo_esperado'
        return {
            'samples': samples,
            'factor': round(factor, 3),
            'label': label,
            'confidence': round(min(0.95, 0.35 + samples / 30), 2),
        }

    # ---------- P1-5: descarga_cd ----------
    @classmethod
    def predict_discharge(cls, cd, conductor=None, departure=None):
        """Predice la duración de descarga en CD a partir de TiempoOperacion.

        Filtro: tipo_operacion='descarga_cd', anomalia=False, últimos
        HISTORY_DAYS días. Si hay datos del conductor, pondera por él;
        si no, cae al CD general; si no, fallback al tiempo_promedio_descarga_min
        del CD. Devuelve dict con 'estimated_minutes', 'samples', 'confidence'
        o 'cold_start' para auditoría.
        """
        departure = departure or timezone.now()
        cutoff = timezone.localdate() - timedelta(days=cls.HISTORY_DAYS)
        rows_qs = TiempoOperacion.objects.filter(
            cd=cd,
            tipo_operacion='descarga_cd',
            anomalia=False,
            fecha__gte=cutoff,
        ).exclude(conductor__excluir_ml=True)
        conductor_rows = []
        if conductor is not None:
            conductor_rows = list(
                rows_qs.filter(conductor=conductor).order_by('-fecha')[:20]
            )
        cd_rows = list(rows_qs.order_by('-fecha')[:40])
        weighted_minutes = []
        # Si tenemos conductor con datos suficientes, ponderamos por él;
        # siempre damos peso al CD general para suavizar.
        samples_conductor = len(conductor_rows)
        for row in conductor_rows:
            if row.tiempo_real_min <= 0:
                continue
            age_days = max(0, (timezone.localdate() - row.fecha).days)
            weight = exp(-age_days / 60)
            weighted_minutes.append((row.tiempo_real_min, weight * 1.4))
        for row in cd_rows:
            if row.tiempo_real_min <= 0:
                continue
            age_days = max(0, (timezone.localdate() - row.fecha).days)
            weight = exp(-age_days / 60)
            weighted_minutes.append((row.tiempo_real_min, weight))
        if not weighted_minutes:
            # Cold start: devolver el estático del CD para que ETAEstimator tenga un fallback.
            return {
                'estimated_minutes': cd.tiempo_promedio_descarga_min or 60,
                'samples': 0,
                'confidence': 0.0,
                'cold_start': True,
                'source': 'cd_static',
            }
        total_w = sum(w for _, w in weighted_minutes)
        estimated = sum(m * w for m, w in weighted_minutes) / max(total_w, 1e-9)
        estimated = max(1, int(round(estimated)))
        samples = len(weighted_minutes)
        confidence = round(min(0.95, 0.25 + samples / 20), 2)
        return {
            'estimated_minutes': estimated,
            'samples': samples,
            'samples_conductor': samples_conductor,
            'confidence': confidence,
            'cold_start': False,
            'source': 'hybrid_ml_history',
        }

    # ---------- P1-7: perfil de descarga por conductor ----------
    @classmethod
    def driver_discharge_profile(cls, driver):
        """Resumen de la velocidad de descarga de un conductor.

        Combina TiempoOperacion con tipo_operacion='descarga_cd' del conductor
        para producir un factor multiplicativo sobre el tiempo estimado del CD.
        """
        if driver is not None:
            cache_key = ('driver_discharge_profile', driver.pk)
            return cls._cached(cache_key, lambda: cls._compute_driver_discharge_profile(driver))
        return cls._compute_driver_discharge_profile(driver)

    @classmethod
    def _compute_driver_discharge_profile(cls, driver):
        rows = list(
            TiempoOperacion.objects.filter(
                conductor=driver,
                tipo_operacion='descarga_cd',
                anomalia=False,
            ).exclude(conductor__excluir_ml=True).order_by('-fecha')[:40]
        )
        samples = len(rows)
        if samples < cls.MIN_DISCHARGE_SAMPLES:
            return {
                'samples': samples, 'factor': 1.0, 'label': 'sin_datos_suficientes',
                'confidence': round(min(0.35, samples / 10), 2),
            }
        # Factor: mediana(tiempo_real / tiempo_estimado) usando el tiempo estimado
        # del CD al momento del registro. Si el registro tiene tiempo_estimado_min=0
        # cae a 1.0 (no se puede comparar).
        ratios = []
        for row in rows:
            if row.tiempo_estimado_min and row.tiempo_real_min:
                ratios.append(row.tiempo_real_min / row.tiempo_estimado_min)
        if not ratios:
            return {
                'samples': samples, 'factor': 1.0, 'label': 'sin_datos_suficientes',
                'confidence': 0.0,
            }
        factor = float(median(ratios))
        if factor <= 0.85:
            label = 'más_rápido_descargando'
        elif factor >= 1.15:
            label = 'más_lento_descargando'
        else:
            label = 'ritmo_descarga_esperado'
        return {
            'samples': samples,
            'factor': round(factor, 3),
            'label': label,
            'confidence': round(min(0.95, 0.35 + samples / 20), 2),
        }

    @classmethod
    def predict_route(cls, origin, destination, departure, base_route, driver=None, history=None):
        history = history if history is not None else cls._history(origin, destination)
        signature = base_route.get('route_signature')
        route_rows = [r for r in history if signature and r.ruta_firma == signature]
        relevant = route_rows if len(route_rows) >= cls.MIN_ROUTE_SAMPLES else history
        learned_factor = cls._weighted_factor(
            relevant, departure, driver=driver, route_signature=signature
        )
        samples = len(relevant)
        # Mezcla progresiva: Mapbox domina al inicio; el histórico gana peso al madurar.
        learned_weight = min(0.78, samples / 18)
        blended_factor = (1 - learned_weight) + learned_weight * learned_factor
        predicted = max(1, round(float(base_route['duration_minutes']) * blended_factor))
        confidence = min(0.96, 0.25 + samples / 24)
        return {
            **base_route,
            'predicted_minutes': predicted,
            'mapbox_minutes': float(base_route['duration_minutes']),
            'learned_factor': round(learned_factor, 3),
            'samples': samples,
            'confidence': round(confidence, 2),
            'source': 'hybrid_ml_mapbox' if samples else 'mapbox_cold_start',
            'driver_profile': cls.driver_profile(driver, relevant) if driver else None,
        }

    @classmethod
    def recommend(cls, origin, destination, departure, driver=None, window_hours=3):
        mapbox = MapboxService.calcular_rutas_alternativas(
            float(origin[1]), float(origin[0]), float(destination[1]), float(destination[0])
        )
        if not mapbox.get('success'):
            fallback = MapboxService.calcular_ruta(
                float(origin[1]), float(origin[0]), float(destination[1]), float(destination[0])
            )
            if not fallback.get('success'):
                return {'success': False, 'error': fallback.get('error') or mapbox.get('error')}
            routes = [{**fallback, 'route_index': 0}]
        else:
            routes = mapbox['routes']

        history = cls._history(origin, destination)
        candidates = []
        for hour_offset in range(max(0, int(window_hours)) + 1):
            candidate_departure = departure + timedelta(hours=hour_offset)
            for route in routes:
                candidate = cls.predict_route(
                    origin, destination, candidate_departure, route,
                    driver=driver, history=history,
                )
                candidate['departure'] = candidate_departure
                candidates.append(candidate)
        candidates.sort(key=lambda item: (item['predicted_minutes'], item['distance_km']))
        best = candidates[0]
        return {
            'success': True,
            'recommended': best,
            'alternatives': candidates[1:6],
            'history_samples': len(history),
            'cold_start': len(history) < 3,
            'explanation': (
                f"Recomendación basada en {len(history)} viajes válidos; "
                f"Mapbox {best['mapbox_minutes']:.0f} min, predicción {best['predicted_minutes']} min, "
                f"confianza {best['confidence']:.0%}."
            ),
        }


@receiver(post_save, sender=TiempoViaje)
@receiver(post_delete, sender=TiempoViaje)
def _invalidate_on_viaje(sender, instance, **kwargs):
    OperationalLearningEngine.invalidate_driver(instance.conductor_id)

@receiver(post_save, sender=TiempoOperacion)
@receiver(post_delete, sender=TiempoOperacion)
def _invalidate_on_operacion(sender, instance, **kwargs):
    OperationalLearningEngine.invalidate_driver(instance.conductor_id)
