"""Pruebas del cliente Mapbox: HTTP siempre simulado, tokens sólo ficticios."""
from unittest.mock import Mock, patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from apps.core.services.mapbox import MapboxService


def response_json(payload):
    response = Mock()
    response.raise_for_status.return_value = None
    response.json.return_value = payload
    return response


ROUTE_RESPONSE = {
    "routes": [{
        "distance": 12500,
        "duration": 900,
        "geometry": {"type": "LineString", "coordinates": [[-70.7, -33.5], [-70.6, -33.4]]},
    }]
}


@override_settings(
    MAPBOX_API_KEY="unit-test-token-not-secret",
    MAPBOX_CACHE_ENABLED=True,
    MAPBOX_CACHE_PRECISION_DEGREES=0.0005,
    MAPBOX_CACHE_ROUTE_TTL=21600,
    MAPBOX_CACHE_GEOCODE_TTL=2592000,
)
class MapboxCacheTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        MapboxService.reset_cache_stats()

    def tearDown(self):
        cache.clear()

    @patch("apps.core.services.mapbox.requests.get")
    def test_doce_evaluaciones_equivalentes_hacen_una_sola_llamada_http(self, http):
        http.return_value = response_json(ROUTE_RESPONSE)
        for _ in range(12):
            result = MapboxService.calcular_ruta(-70.7, -33.5, -70.6, -33.4)
            self.assertTrue(result["success"])
            self.assertEqual(result["duration_minutes"], 15)

        self.assertEqual(http.call_count, 1)
        stats = MapboxService.cache_stats()["total"]
        self.assertEqual(stats["llamadas_reales"], 1)
        self.assertEqual(stats["servidas_cache"], 11)
        self.assertEqual(stats["hit_rate_pct"], 91.67)

    @patch("apps.core.services.mapbox.requests.get")
    def test_malla_de_50m_comparte_resultado_pero_destino_distinto_no(self, http):
        http.return_value = response_json(ROUTE_RESPONSE)
        MapboxService.calcular_ruta(-70.700001, -33.500001, -70.6, -33.4)
        MapboxService.calcular_ruta(-70.700010, -33.500010, -70.6, -33.4)
        MapboxService.calcular_ruta(-70.700001, -33.500001, -70.61, -33.4)
        self.assertEqual(http.call_count, 2)

    @patch("apps.core.services.mapbox.requests.get")
    def test_ruta_simple_y_alternativas_tienen_claves_independientes(self, http):
        http.side_effect = [
            response_json(ROUTE_RESPONSE),
            response_json({"routes": ROUTE_RESPONSE["routes"] * 2}),
        ]
        simple = MapboxService.calcular_ruta(-70.7, -33.5, -70.6, -33.4)
        alternatives = MapboxService.calcular_rutas_alternativas(-70.7, -33.5, -70.6, -33.4)
        MapboxService.calcular_rutas_alternativas(-70.7, -33.5, -70.6, -33.4)

        self.assertIn("distance_km", simple)
        self.assertEqual(len(alternatives["routes"]), 2)
        self.assertEqual(http.call_count, 2)
        self.assertEqual(MapboxService.cache_stats()["alternatives"]["servidas_cache"], 1)

    @patch("apps.core.services.mapbox.requests.get")
    def test_geocoding_normaliza_direccion_y_cachea(self, http):
        http.return_value = response_json({
            "features": [{"place_name": "Dirección sintética", "center": [-70.6, -33.4]}]
        })
        first = MapboxService.geocode("  Dirección   DE PRUEBA ")
        second = MapboxService.geocode("dirección de prueba")
        self.assertEqual(first, second)
        self.assertEqual(http.call_count, 1)
        self.assertEqual(MapboxService.cache_stats()["geocode"]["llamadas_reales"], 1)

    @patch("apps.core.services.mapbox.requests.get")
    def test_errores_http_no_quedan_cacheados(self, http):
        http.side_effect = [RuntimeError("falla sintética"), response_json(ROUTE_RESPONSE)]
        failed = MapboxService.calcular_ruta(-70.7, -33.5, -70.6, -33.4)
        recovered = MapboxService.calcular_ruta(-70.7, -33.5, -70.6, -33.4)
        self.assertFalse(failed["success"])
        self.assertTrue(recovered["success"])
        self.assertEqual(http.call_count, 2)
        self.assertEqual(MapboxService.cache_stats()["total"]["llamadas_reales"], 2)

    @override_settings(MAPBOX_API_KEY=None, MAPBOX_ACCESS_TOKEN=None)
    @patch("apps.core.services.mapbox.requests.get")
    def test_sin_token_no_intenta_http(self, http):
        result = MapboxService.calcular_ruta(-70.7, -33.5, -70.6, -33.4)
        self.assertFalse(result["success"])
        http.assert_not_called()
        self.assertEqual(MapboxService.cache_stats()["total"]["llamadas_reales"], 0)

    @patch("apps.core.services.mapbox.requests.get")
    def test_token_no_aparece_en_la_clave_ni_en_la_respuesta_cacheada(self, http):
        http.return_value = response_json(ROUTE_RESPONSE)
        result = MapboxService.calcular_ruta(-70.7, -33.5, -70.6, -33.4)
        identity = MapboxService._route_identity(-70.7, -33.5, -70.6, -33.4, False)
        key = MapboxService._cache_key("route", identity)
        serialized = key + str(result)
        self.assertNotIn("unit-test-token-not-secret", serialized)
        self.assertIn("access_token", http.call_args.kwargs["params"])
