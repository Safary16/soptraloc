"""Aislamiento de viajes sintéticos en aprendizaje y reclasificación auditable."""

from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from apps.cds.models import CD
from apps.containers.models import Container
from apps.core.services.learning_engine import OperationalLearningEngine
from apps.drivers.models import Driver
from apps.programaciones.models import Programacion, TiempoViaje


class SimulatedLearningIsolationTests(TestCase):
    def setUp(self):
        self.driver = Driver.objects.create(nombre='Conductor de prueba ML')
        self.cd = CD.objects.create(
            nombre='CD de prueba ML', codigo='ML-CD-SIM', direccion='Destino', comuna='Santiago',
            lat=-33.45, lng=-70.65,
        )
        self.origin = (-33.50, -70.70)
        self.destination = (-33.45, -70.65)
        self.departure = timezone.now().replace(hour=8, minute=0, second=0, microsecond=0)

    def _trip(self, real, mapbox=40, days_ago=1, es_simulacion=False):
        departure = self.departure - timedelta(days=days_ago)
        return TiempoViaje.objects.create(
            conductor=self.driver,
            programacion=None,
            origen_lat=self.origin[0], origen_lon=self.origin[1],
            destino_lat=self.destination[0], destino_lon=self.destination[1],
            origen_nombre='Origen', destino_nombre='Destino',
            tiempo_mapbox_min=mapbox, tiempo_real_min=real,
            hora_salida=departure, hora_llegada=departure + timedelta(minutes=real),
            hora_del_dia=8, dia_semana=departure.weekday(),
            distancia_km=25, ruta_firma='route-a', anomalia=False,
            es_simulacion=es_simulacion,
        )

    def test_simulated_trip_is_excluded_from_history_and_profile(self):
        real = self._trip(real=50, es_simulacion=False)
        self._trip(real=200, es_simulacion=True)

        history = OperationalLearningEngine._history(self.origin, self.destination)
        profile = OperationalLearningEngine.driver_profile(self.driver)
        self.assertEqual([row.pk for row in history], [real.pk])
        self.assertEqual(profile['samples'], 1)
        self.assertEqual(profile['label'], 'sin_datos_suficientes')

    def test_simulated_trips_do_not_change_profile_or_learned_eta(self):
        for days_ago in (1, 2, 3):
            self._trip(real=50, days_ago=days_ago, es_simulacion=False)
            self._trip(real=200, days_ago=days_ago, es_simulacion=True)

        learned = TiempoViaje.obtener_tiempo_aprendido(
            self.origin, self.destination, 40, self.departure, conductor=self.driver,
        )
        profile = OperationalLearningEngine.driver_profile(self.driver)
        self.assertEqual(learned, 50)
        self.assertEqual(profile['samples'], 3)
        self.assertEqual(profile['factor'], 1.25)


class MarcarViajesSimuladosTests(TestCase):
    def setUp(self):
        self.real_driver = Driver.objects.create(nombre='Conductor real de prueba')
        self.sim_driver = Driver.objects.create(nombre='SIM Conductor de prueba')
        self.cd = CD.objects.create(
            nombre='CD de prueba', codigo='SIM-CD-TEST', direccion='Destino', comuna='Santiago',
            lat=-33.45, lng=-70.65,
        )
        container = Container.objects.create(
            container_id='SIMP1234567', referencia='SIM-PRUEBA', estado='liberado', cliente='Cliente',
        )
        self.sim_programacion = Programacion.objects.create(
            container=container, cd=self.cd, cliente='Cliente',
            fecha_programada=timezone.now() + timedelta(hours=2),
        )
        self.departure = timezone.now().replace(hour=8, minute=0, second=0, microsecond=0)

    def _trip(self, driver, programacion=None):
        return TiempoViaje.objects.create(
            conductor=driver, programacion=programacion,
            origen_lat=-33.50, origen_lon=-70.70, destino_lat=-33.45, destino_lon=-70.65,
            tiempo_mapbox_min=40, tiempo_real_min=50,
            hora_salida=self.departure, hora_llegada=self.departure + timedelta(minutes=50),
            hora_del_dia=8, dia_semana=self.departure.weekday(), distancia_km=25,
        )

    def test_dry_run_no_escribe_y_aplicar_solo_marca_sinteticos(self):
        real = self._trip(self.real_driver)
        por_conductor = self._trip(self.sim_driver)
        por_contenedor = self._trip(self.real_driver, self.sim_programacion)
        salida = StringIO()

        call_command('marcar_viajes_simulados', stdout=salida)
        self.assertIn('DRY-RUN: 2 viajes', salida.getvalue())
        for trip in (real, por_conductor, por_contenedor):
            trip.refresh_from_db()
            self.assertFalse(trip.es_simulacion)

        call_command('marcar_viajes_simulados', '--aplicar', stdout=StringIO())
        real.refresh_from_db()
        por_conductor.refresh_from_db()
        por_contenedor.refresh_from_db()
        self.assertFalse(real.es_simulacion)
        self.assertTrue(por_conductor.es_simulacion)
        self.assertTrue(por_contenedor.es_simulacion)
