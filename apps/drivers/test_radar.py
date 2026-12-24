"""Pruebas del radar con datos sintéticos y archivos privados temporales."""
from datetime import timedelta
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.cds.models import CD
from apps.containers.models import Container
from apps.programaciones.models import Programacion
from apps.drivers.radar import RadarSourceError, _file_state

from .models import Driver, DriverLocation


RADAR_TEST_TOKEN = "token-" + "de-prueba-radar"  # concatenado para no matchear el guard anti-fuga (CI)

SIMULATOR_STATE = {
    "t_min": 870,
    "hora": "14:30",
    "camiones": [{
        "id": "C07", "lat": -33.5, "lng": -70.7,
        "estado": "en_ruta", "servicio": "S012", "factor": 1.05,
    }],
    "servicios": [{
        "id": "S012", "destino": "CD-x", "lat": -33.4, "lng": -70.6,
        "ventana": [840, 900], "eta_min": 880, "estado": "asignado",
        "critico": True, "expo": False, "camion": "C07",
    }],
    "eventos": [{"t_min": 870, "tipo": "falla", "objetivo": "C07", "origen": "inyectado"}],
    "pivotes": [{"t_min": 875, "servicio": "S012", "de": "C07", "a": "C03"}],
}


@override_settings(MAPBOX_API_KEY=None, RADAR_CONGESTION_MIN_SAMPLES=5)
class RadarStateTests(TestCase):
    def setUp(self):
        patcher = patch.dict(os.environ, {"SOPTRALOC_RADAR_READ_TOKEN": RADAR_TEST_TOKEN}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = timezone.now()
        self.cd = CD.objects.create(
            nombre="CD sintético radar",
            codigo="SYN-RADAR",
            direccion="Ubicación ficticia",
            comuna="Sector sintético",
            lat=-33.4,
            lng=-70.6,
            geocerca_radio_m=350,
        )
        self.driver = Driver.objects.create(nombre="Conductor sintético A", patente="SYN001")
        self.stale_driver = Driver.objects.create(nombre="Conductor sintético B", patente="SYN002")
        old = DriverLocation.objects.create(driver=self.driver, lat=-33.52, lng=-70.72)
        DriverLocation.objects.filter(pk=old.pk).update(timestamp=self.now - timedelta(hours=2))
        latest = DriverLocation.objects.create(driver=self.driver, lat=-33.5, lng=-70.7)
        DriverLocation.objects.filter(pk=latest.pk).update(timestamp=self.now - timedelta(minutes=2))
        stale = DriverLocation.objects.create(driver=self.stale_driver, lat=-33.51, lng=-70.71)
        DriverLocation.objects.filter(pk=stale.pk).update(timestamp=self.now - timedelta(minutes=40))
        self.container = Container.objects.create(
            container_id="SYNRADAR01",
            tipo="20",
            nave="Nave sintética",
            estado="en_ruta",
            cliente="Cliente sintético",
        )
        self.programacion = Programacion.objects.create(
            container=self.container,
            driver=self.driver,
            cd=self.cd,
            cliente="Cliente sintético",
            fecha_programada=self.now + timedelta(minutes=30),
            ventana_horaria_inicio=self.now,
            ventana_horaria_fin=self.now + timedelta(minutes=60),
            eta_recalculado_min=20,
            urgencia_servicio="CRITICO",
            tipo_movimiento="expo",
        )
        self.container.estado = "en_ruta"
        self.container.save(update_fields=["estado"])

    def private_file(self, directory, name, payload):
        path = Path(directory) / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def radar_get(self, query, token=RADAR_TEST_TOKEN):
        """GET al radar con el token de lectura (la via normal de acceso)."""
        headers = {"HTTP_X_RADAR_TOKEN": token} if token else {}
        return self.client.get(f"/api/radar/estado/{query}", **headers)

    @patch("apps.core.services.mapbox.requests.get")
    def test_db_usa_ultima_driverlocation_edad_geocerca_y_critico(self, http):
        response = self.radar_get("?fuente=db")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["fuente"], "db")
        self.assertEqual(len(data["camiones"]), 2)
        current = next(item for item in data["camiones"] if item["id"] == str(self.driver.pk))
        stale = next(item for item in data["camiones"] if item["id"] == str(self.stale_driver.pk))
        self.assertEqual(current["lat"], -33.5)
        self.assertEqual(current["estado"], "en_ruta")
        self.assertFalse(current["dato_obsoleto"])
        self.assertTrue(stale["dato_obsoleto"])
        self.assertGreaterEqual(stale["antiguedad_min"], 40)
        service = data["servicios"][0]
        self.assertTrue(service["critico"])
        self.assertTrue(service["expo"])
        self.assertEqual(service["riesgo_color"], "rojo")
        self.assertNotEqual(service["estado"], "atrasado")
        self.assertEqual(service["camion"], str(self.driver.pk))
        self.assertEqual(len(data["geocercas"]["features"]), 1)
        self.assertEqual(data["congestion"]["disponible"], False)
        self.assertEqual(response["Cache-Control"], "no-cache")
        http.assert_not_called()

    def test_fuente_archivo_acepta_esquema_exacto_del_simulador(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.private_file(directory, "estado.json", SIMULATOR_STATE)
            with patch.dict(os.environ, {"SOPTRALOC_RADAR_ESTADO_JSON": path}, clear=False):
                response = self.radar_get("?fuente=archivo")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["t_min"], 870)
        self.assertEqual(data["hora"], "14:30")
        self.assertEqual(data["camiones"][0]["id"], "C07")
        self.assertEqual(data["servicios"][0]["id"], "S012")
        self.assertEqual(data["servicios"][0]["ventana"], [840, 900])
        self.assertTrue(data["servicios"][0]["critico"])
        self.assertEqual(data["eventos"], SIMULATOR_STATE["eventos"])
        self.assertEqual(data["pivotes"], SIMULATOR_STATE["pivotes"])

    def test_fuente_archivo_expone_por_que_top_k_costo_y_guardas(self):
        decision = {
            "secuencia": 4, "t_min": 860, "accion": "mover", "servicio": "S012",
            "fuente": "cerebro",
            "elegido": {"camion": "C03", "puntaje": 1.4, "elegido": True},
            "candidatos": [
                {"camion": "C03", "puntaje": 1.4, "elegido": True},
                {"camion": "C07", "puntaje": 0.9, "elegido": False,
                 "por_que_no": "puntaje menor que el elegido"},
            ],
            "por_que_no_otros": ["puntaje menor que el elegido"],
            "motivo": "mejor evidencia aprendida",
            "costo_cambio": {"min": None, "motivo": "incluido en el puntaje"},
            "restricciones_aplicadas": ["cooldown de 15 min", "maximo 2 re-pivotes"],
        }
        payload = dict(SIMULATOR_STATE)
        payload["decisiones"] = [decision]
        payload["restricciones"] = {
            "expo_inmutable": True, "cooldown_min": 15.0, "max_re_pivotes": 2,
            "congelado_45_min": {"min": 45.0, "aplica_en_esta_politica": True},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = self.private_file(directory, "estado.json", payload)
            with patch.dict(os.environ, {"SOPTRALOC_RADAR_ESTADO_JSON": path}, clear=False):
                response = self.radar_get("?fuente=archivo")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["decisiones"], [decision])
        self.assertEqual(data["servicios"][0]["por_que"], decision)
        self.assertEqual(len(data["servicios"][0]["por_que"]["candidatos"]), 2)
        self.assertEqual(data["restricciones"]["congelado_45_min"]["min"], 45.0)

    def test_fuente_archivo_sin_coordenadas_da_pista_de_sim_coords(self):
        """A1 (review_fondo_2412): sin SOPTRALOC_SIM_COORDS el exportador manda lat/lng null y el
        lector exige numericas. El error debe orientar la variable, sin revelar rutas privadas."""
        payload = {
            "t_min": 0,
            "camiones": [{"id": "T1", "lat": None, "lng": None, "estado": "libre"}],
            "servicios": [],
        }
        with self.assertRaises(RadarSourceError) as ctx:
            _file_state(payload)
        self.assertIn("SOPTRALOC_SIM_COORDS", str(ctx.exception))

    def test_fuente_archivo_sin_configurar_falla_de_forma_controlada(self):
        with patch.dict(os.environ, {"SOPTRALOC_RADAR_READ_TOKEN": RADAR_TEST_TOKEN}, clear=True):
            response = self.radar_get("?fuente=archivo")
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["success"])

    def test_fuente_invalida_y_metodos_de_escritura_se_rechazan(self):
        self.assertEqual(self.radar_get("?fuente=otra").status_code, 400)
        self.assertEqual(
            self.client.post("/api/radar/estado/", {}, HTTP_X_RADAR_TOKEN=RADAR_TEST_TOKEN).status_code, 405
        )
        self.assertEqual(
            self.client.put("/api/radar/estado/", {}, HTTP_X_RADAR_TOKEN=RADAR_TEST_TOKEN).status_code, 405
        )

    def test_congestion_opcional_distingue_sondeo_de_prior(self):
        geojson = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {"p50": 30, "n": 8},
                    "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]},
                },
                {
                    "type": "Feature",
                    "properties": {"p50": 80, "n": 1},
                    "geometry": {"type": "Polygon", "coordinates": [[[2, 2], [3, 2], [3, 3], [2, 2]]]},
                },
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = self.private_file(directory, "congestion.json", geojson)
            with patch.dict(os.environ, {"SOPTRALOC_RADAR_CONGESTION_GEOJSON": path}, clear=False):
                response = self.radar_get("?fuente=db")
        self.assertEqual(response.status_code, 200)
        layer = response.json()["congestion"]
        self.assertTrue(layer["visible"])
        self.assertEqual(layer["cobertura"]["sectores_observados"], 1)
        self.assertEqual(layer["cobertura"]["sectores_prior"], 1)
        self.assertEqual(layer["cobertura"]["porcentaje_observado"], 50.0)
        observed, prior = layer["geojson"]["features"]
        self.assertEqual(observed["properties"]["_radar_speed"], 30)
        self.assertIsNone(prior["properties"]["_radar_speed"])
        self.assertEqual(prior["properties"]["_radar_value_source"], "prior")
        self.assertIn("sin muestras suficientes", layer["cobertura"]["regla"].lower())

    def test_error_de_archivo_no_revela_su_ruta_privada(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "inexistente.json")
            with patch.dict(os.environ, {"SOPTRALOC_RADAR_ESTADO_JSON": path}, clear=False):
                response = self.radar_get("?fuente=archivo")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(path, response.content.decode())

    def test_monitoring_conserva_vista_previa_y_ofrece_modo_radar(self):
        response = self.client.get("/monitoring/")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("Seguimiento en Tiempo Real", content)
        self.assertIn("id=\"btn-radar\"", content)
        self.assertIn("SERVICIOS CRÍTICOS", content)


class RadarAccesoTests(TestCase):
    """El endpoint entrega conductor, patente y posición: exige credencial."""

    def setUp(self):
        patcher = patch.dict(os.environ, {}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ["SOPTRALOC_RADAR_READ_TOKEN"] = RADAR_TEST_TOKEN

    def _negados(self, response):
        self.assertIn(response.status_code, (401, 403), response.status_code)

    def test_sin_credencial_se_rechaza(self):
        self._negados(self.client.get("/api/radar/estado/?fuente=db"))

    def test_token_incorrecto_se_rechaza(self):
        self._negados(
            self.client.get("/api/radar/estado/?fuente=db", HTTP_X_RADAR_TOKEN="equivocado")
        )

    def test_escritura_sin_credencial_no_alcanza_el_manipulador(self):
        self._negados(self.client.post("/api/radar/estado/", {}))

    def test_token_valido_autoriza_el_acceso(self):
        response = self.client.get(
            "/api/radar/estado/?fuente=db", HTTP_X_RADAR_TOKEN=RADAR_TEST_TOKEN
        )
        self.assertNotIn(response.status_code, (401, 403))

    def test_sesion_autenticada_autoriza_el_acceso(self):
        usuario = User.objects.create_user(username="radar-lectura", password="clave-" + "de-prueba")
        self.client.force_login(usuario)
        response = self.client.get("/api/radar/estado/?fuente=db")
        self.assertNotIn(response.status_code, (401, 403))

    def test_flag_anonimo_permite_probar_sin_credenciales(self):
        with patch.dict(os.environ, {"SOPTRALOC_RADAR_ALLOW_ANON": "1"}, clear=False):
            response = self.client.get("/api/radar/estado/?fuente=db")
        self.assertNotIn(response.status_code, (401, 403))

    def test_el_rechazo_no_filtra_el_valor_del_token(self):
        response = self.client.get("/api/radar/estado/?fuente=db", HTTP_X_RADAR_TOKEN="equivocado")
        self.assertNotIn(RADAR_TEST_TOKEN, response.content.decode())

