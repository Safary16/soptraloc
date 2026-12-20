"""Verificación del exportador agregado con posiciones totalmente sintéticas."""
from datetime import timedelta
import csv
import json
import os
from pathlib import Path
import tempfile

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from .models import Driver, DriverLocation
from .sector_speeds import (
    FIELDS, aggregate_locations, bearing_degrees, direction8, geohash6,
    private_destination,
)


class SectorSpeedExportTests(TestCase):
    def setUp(self):
        self.driver_a = Driver.objects.create(nombre="Unidad sintética A")
        self.driver_b = Driver.objects.create(nombre="Unidad sintética B")
        _, self.center_lat, self.center_lng = geohash6(-33.5, -70.7)
        self.day = timezone.localtime(timezone.now() - timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
        self.night = self.day.replace(hour=23)
        for driver in (self.driver_a, self.driver_b):
            self._series(driver, self.day)
            self._series(driver, self.night)

    def _series(self, driver, start):
        # Siete puntos, seis segmentos de 2 s y ~10 km/h alrededor del centro
        # de una misma celda. No se persiste ninguna velocidad de entrada.
        for index in range(7):
            location = DriverLocation.objects.create(
                driver=driver,
                lat=self.center_lat - 0.00015 + index * 0.00005,
                lng=self.center_lng,
                accuracy=5,
            )
            DriverLocation.objects.filter(pk=location.pk).update(
                timestamp=start + timedelta(seconds=index * 2)
            )

    def test_geohash_y_rumbo_son_deterministicos(self):
        first = geohash6(-33.5, -70.7)
        second = geohash6(-33.5, -70.7)
        self.assertEqual(first, second)
        self.assertEqual(len(first[0]), 6)
        self.assertEqual(direction8(bearing_degrees(-33.5, -70.7, -33.4, -70.7)), 0)
        self.assertEqual(direction8(bearing_degrees(-33.4, -70.7, -33.5, -70.7)), 4)

    def test_agrega_sin_puntos_crudos_y_enmascara_noche(self):
        rows, stats = aggregate_locations(
            self.day - timedelta(minutes=1),
            self.night + timedelta(minutes=1),
            min_samples=5,
            min_drivers=2,
        )
        self.assertEqual(len(rows), 2)
        by_night = {row["night"]: row for row in rows}
        self.assertEqual(by_night[0]["night_mask"], "agregado_sin_identidad")
        self.assertEqual(by_night[1]["night_mask"], "sin_identidad_unidad")
        self.assertEqual(by_night[0]["n"], 12)
        self.assertEqual(by_night[1]["n"], 12)
        self.assertEqual(stats["night_segments"], 12)
        self.assertTrue(5 < by_night[0]["speed"] < 20)
        allowed = set(FIELDS)
        for row in rows:
            self.assertEqual(set(row), allowed)
            for forbidden in ("driver", "driver_id", "timestamp", "accuracy", "date"):
                self.assertNotIn(forbidden, row)
            # El centroide representa la celda, no uno de los puntos de entrada.
            self.assertEqual(row["lat"], round(self.center_lat, 6))

    def test_umbral_k_suprime_grupos_pequenos(self):
        rows, stats = aggregate_locations(
            self.day - timedelta(minutes=1),
            self.night + timedelta(minutes=1),
            min_samples=5,
            min_drivers=3,
        )
        self.assertEqual(rows, [])
        self.assertEqual(stats["groups_suppressed"], 2)

    def test_command_escribe_csv_privado_modo_600(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "velocidades.csv"
            call_command(
                "exportar_velocidades_sector",
                "--desde", self.day.date().isoformat(),
                "--hasta", self.day.date().isoformat(),
                "--salida", str(output),
            )
            self.assertTrue(output.exists())
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            with output.open(encoding="utf-8", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 2)
            self.assertEqual(set(rows[0]), set(FIELDS))
            raw = output.read_text(encoding="utf-8")
            self.assertNotIn("Unidad sintética", raw)
            self.assertNotIn(str(self.day.date()), raw)

    def test_command_json_solo_contiene_agregados(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "velocidades.json"
            call_command(
                "exportar_velocidades_sector",
                "--desde", (self.day - timedelta(minutes=1)).isoformat(),
                "--hasta", (self.night + timedelta(minutes=1)).isoformat(),
                "--salida", str(output),
            )
            payload = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(len(payload["filas"]), 2)
            self.assertIn("mascara_nocturna", payload["metadata"])
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)

    def test_destino_debe_ser_absoluto_privado_y_fuera_del_repo(self):
        with self.assertRaises(ValidationError):
            private_destination("relativo.csv")
        with self.assertRaises(ValidationError):
            private_destination(str(Path.cwd() / "datos.csv"))
        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o755)
            with self.assertRaises(ValidationError):
                private_destination(str(Path(directory) / "datos.csv"))
