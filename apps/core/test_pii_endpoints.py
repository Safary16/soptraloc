"""Guardarrail de PII: los endpoints con datos de conductores no pueden abrirse.

La decision del dueno de dejar el resto del proyecto en `AllowAny` (para probar
sin auth) se respeta. Lo que no puede volver a pasar es que un endpoint que
entrega nombre + patente + posicion quede sin credencial por descuido
(condicion de Seba, 20-12-2026, via Safari).

Si alguien cierra otro endpoint con PII, lo agrega a `URLS_CERRADAS`.
"""

import os
from unittest.mock import patch

from django.test import TestCase

URLS_CERRADAS = [
    "/api/radar/estado/?fuente=db",
    "/api/drivers/active_locations/",
    "/api/drivers/",
]

TOKEN_PRUEBA = "token" + "-de-prueba-pii"


class EndpointsConPIITest(TestCase):
    def setUp(self):
        patcher = patch.dict(os.environ, {}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_sin_credenciales_todos_quedan_rechazados(self):
        for url in URLS_CERRADAS:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertIn(response.status_code, (401, 403), f"{url} sigue abierto")

    def test_token_de_lectura_autoriza(self):
        os.environ["SOPTRALOC_API_READ_TOKEN"] = TOKEN_PRUEBA
        for url in URLS_CERRADAS:
            with self.subTest(url=url):
                response = self.client.get(url, HTTP_X_SOPTRALOC_READ_TOKEN=TOKEN_PRUEBA)
                self.assertNotIn(response.status_code, (401, 403))

    def test_sin_token_configurado_el_endpoint_cierra(self):
        """La ausencia de configuracion no puede dejar la puerta abierta."""
        for url in URLS_CERRADAS:
            with self.subTest(url=url):
                response = self.client.get(url, HTTP_X_SOPTRALOC_READ_TOKEN=TOKEN_PRUEBA)
                self.assertIn(response.status_code, (401, 403))

    def test_flag_de_desarrollo_permite_probar_sin_credenciales(self):
        with patch.dict(os.environ, {"SOPTRALOC_API_ALLOW_ANON_READ": "1"}, clear=False):
            for url in URLS_CERRADAS:
                with self.subTest(url=url):
                    self.assertNotIn(self.client.get(url).status_code, (401, 403))

    def test_el_token_historico_del_radar_sigue_servindo(self):
        os.environ["SOPTRALOC_RADAR_READ_TOKEN"] = TOKEN_PRUEBA
        response = self.client.get(
            "/api/radar/estado/?fuente=db", HTTP_X_RADAR_TOKEN=TOKEN_PRUEBA
        )
        self.assertNotIn(response.status_code, (401, 403))
