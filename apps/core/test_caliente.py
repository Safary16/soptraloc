"""Pruebas del worker caliente con fixtures anónimas 100% sintéticas."""
from __future__ import annotations

import ast
import hashlib
import io
import json
import os
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from cerebro.politica import guardar_pesos, prior
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from apps.core.services.assignment import AssignmentService
from apps.core.services.ingest_dia import ENV_CALIENTE, importar_dia
from apps.dia.caliente import (
    CONGELADO_MIN, ENV_DATASET, ENV_DEMO, ENV_POLICY,
    _asignar_elegido, _bloqueo_operativo, _config, trabajar_dia_real,
)
from apps.drivers.models import Driver
from apps.programaciones.models import Programacion, RegistroOperacion
from sim.detector import GuardRails
from sim.interfaces import Cambio, CamionView, ServicioView

FECHA = "2030-01-02"
AYER = "2030-01-01"
SID = "SVC-20300102-T1-aaaaaaaaaaaa-001"
HIST_SID = "SVC-20300101-H1-bbbbbbbbbbbb-001"


def servicio(sid=SID, fecha=FECHA, *, viaje=30.0, estadia=20.0, tipo="normal", futuro=False):
    real = fecha if futuro or fecha == FECHA else AYER
    return {
        "servicio_id": sid,
        "fuente_registro": "sintetico",
        "fuente_detalle": "fixture",
        "fecha": fecha,
        "dia_semana": datetime.fromisoformat(fecha).weekday(),
        "hora_programada": "09:00" if fecha == FECHA else "08:00",
        "hora_desconocida": False,
        "orden_planeado": 1,
        "orden_desconocido": False,
        "contenedor_anon": "CNT-aaaaaaaaaaaa" if sid == SID else "CNT-bbbbbbbbbbbb",
        "cliente_anon": "CV-eeeeeeeeeeee",
        "destino_anon": "CD-dddddddddddd",
        "geocerca_id": "sintetico",
        "geocerca_confianza": 1.0,
        "geocerca_metodo": "fixture",
        "latitud": -33.4,
        "longitud": -70.6,
        "sector_h3": "sintetico",
        "patente_anon": "PT-cccccccccccc",
        "conductor_anon": "DRV-ffffffffffff",
        "tramo": 1,
        "tipo_servicio": tipo,
        "tipo_contenedor": None,
        "viaje_real_min": viaje,
        "estadia_real_min": estadia,
        "estrato_estadia": "fixture-largo",
        "inicio_viaje_real": f"{real} 07:00:00",
        "fin_viaje_real": f"{real} 08:00:00",
        "inicio_estadia_real": f"{real} 08:00:00",
        "fin_estadia_real": f"{real} 15:00:00",
        "calidad_tiempos": "sintetico",
        "franja_perfil": "fixture",
        "franja_fuente": "sintetico",
    }


class Forzador:
    nombre = "forzador"

    def __init__(self, camion_id):
        self.camion_id = camion_id
        self.repivote_llamadas = 0

    def assign(self, estado):
        return []

    def repivot(self, estado, alertas):
        self.repivote_llamadas += 1
        vista = next(iter(alertas))
        return [Cambio(vista.servicio_id, "reasignar", 0.90, camion_id=self.camion_id, motivo="fixture")]


class CalienteBase(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="caliente-fixture-")
        self.root = Path(self.tmp.name) / "dataset"
        (self.root / "dias").mkdir(parents=True)
        self._dia(AYER, [servicio(HIST_SID, AYER)])
        self._dia(FECHA, [servicio()])
        self.ahora = timezone.make_aware(datetime(2030, 1, 2, 6, 0), timezone.get_current_timezone())
        self.driver = Driver.objects.create(nombre="DRV-local-A", activo=True, presente=True)
        self.env = patch.dict(os.environ, {
            ENV_CALIENTE: "on", ENV_DATASET: str(self.root), ENV_POLICY: "greedy", ENV_DEMO: "",
        }, clear=False)

    def tearDown(self):
        self.tmp.cleanup()

    def _dia(self, fecha, filas):
        (self.root / "dias" / f"{fecha}.json").write_text(json.dumps(filas), encoding="utf-8")

    def _candidatos(self, programacion, **kwargs):
        return [{
            "driver": self.driver, "score": Decimal("0.95"), "desglose": {},
            "score_por_dimension": {}, "weights": {}, "anomalies": [],
            "classification": "DESPACHO_DIRECTO", "confidence": 0.9,
            "similar_cases": [], "reason": "fixture greedy", "eta_estimado_min": 30,
        }]

    def _greedy(self):
        with self.env, patch.object(
            AssignmentService, "obtener_conductores_disponibles_con_score", side_effect=self._candidatos
        ):
            return trabajar_dia_real(ahora=self.ahora)


class DefaultOffTests(CalienteBase):
    def test_sin_flag_es_cero_io_y_cero_queries(self):
        os.environ.pop(ENV_CALIENTE, None)
        conteos = (Programacion.objects.count(), Driver.objects.count())
        with patch("apps.dia.caliente.importar_dia") as ingesta, self.assertNumQueries(0):
            salida = trabajar_dia_real("/no/existe", "fecha-invalida")
        self.assertFalse(salida["activo"])
        self.assertEqual(salida["escrituras"], 0)
        ingesta.assert_not_called()
        self.assertEqual(conteos, (Programacion.objects.count(), Driver.objects.count()))

    def test_comando_sin_flag_no_parsea_ni_escribe(self):
        os.environ.pop(ENV_CALIENTE, None)
        salida = io.StringIO()
        with self.assertNumQueries(0):
            call_command("trabajar_dia_real", "--fecha", "invalida", "--ahora", "invalida", stdout=salida)
        self.assertFalse(json.loads(salida.getvalue())["activo"])

    def test_ingesta_caliente_sin_flag_queda_bloqueada(self):
        os.environ.pop(ENV_CALIENTE, None)
        with self.assertRaises(PermissionError):
            importar_dia(self.root, FECHA, permitir_escritura=True, entorno="caliente", observado_hasta=self.ahora)
        self.assertEqual(Programacion.objects.count(), 0)

    def test_worker_no_invoca_la_app_movil(self):
        rutas = (
            "apps/dia/caliente.py",
            "apps/dia/gps_replica.py",
            "apps/core/services/ingest_dia.py",
            "apps/core/management/commands/trabajar_dia_real.py",
        )
        raiz = Path(__file__).resolve().parents[2]
        for ruta in rutas:
            arbol = ast.parse((raiz / ruta).read_text(encoding="utf-8"))
            llamadas_moviles = [
                nodo.func.attr for nodo in ast.walk(arbol)
                if isinstance(nodo, ast.Call) and isinstance(nodo.func, ast.Attribute)
                and nodo.func.attr in {"actualizar_posicion", "track_location"}
            ]
            self.assertEqual(llamadas_moviles, [])

    def test_regla_dueno_quedo_en_docstrings(self):
        import apps.core.test_fuentes_externas_solo_lectura as guarda
        import apps.dia.caliente as worker
        for modulo in (guarda, worker):
            self.assertIn("planillas del mes intocables", modulo.__doc__)
            self.assertIn("entrenamiento; escribir solo en soptraloc", modulo.__doc__)


class WorkerCalienteTests(CalienteBase):
    def test_ingesta_real_no_simulada_y_sin_futuro(self):
        self._dia(FECHA, [servicio(futuro=True)])
        with self.env:
            importar_dia(self.root, FECHA, permitir_escritura=True, entorno="caliente", observado_hasta=self.ahora)
        programa = Programacion.objects.get()
        self.assertIsNone(programa.driver)
        self.assertIsNone(programa.fecha_inicio_ruta)
        self.assertIsNone(programa.fecha_arribo_cd)
        self.assertIsNone(programa.fecha_liberacion_conductor)
        metadata = programa.prediccion_ml["dataset_v3"]
        self.assertEqual(metadata["modo_ingesta"], "real_anonimo")
        self.assertIsNone(metadata["viaje_real_min"])
        self.assertIsNone(metadata["fin_estadia_real"])
        self.assertIsNone(RegistroOperacion.objects.get().eta_real_min)

    def test_greedy_asigna_db_propia_deja_folio_y_no_toca_fuente(self):
        original = (self.root / "dias" / f"{FECHA}.json").read_bytes()
        huella = hashlib.sha256(original).hexdigest()
        salida = self._greedy()
        self.assertEqual(salida["asignadas"], 1)
        self.assertEqual(salida["externos_modificados"], 0)
        programa = Programacion.objects.get()
        self.assertEqual(programa.driver, self.driver)
        self.assertEqual(programa.prediccion_ml["caliente"]["entorno"], "real_anonimo")
        folio = RegistroOperacion.objects.get(service_id__startswith="caliente:")
        self.assertEqual(folio.score_por_dimension["caliente"]["accion"], "asignar")
        self.assertEqual(hashlib.sha256((self.root / "dias" / f"{FECHA}.json").read_bytes()).hexdigest(), huella)
        segunda = self._greedy()
        self.assertNotIn("asignadas", segunda)
        self.assertEqual(Programacion.objects.count(), 1)
        self.assertEqual(Programacion.objects.get().driver, self.driver)

    def test_greedy_ignora_posicion_sin_origen_certificado_y_no_la_pisa(self):
        from apps.core.services.anomaly_detector import ETAEstimator

        self.driver.ultima_posicion_lat = -33.123
        self.driver.ultima_posicion_lng = -70.456
        self.driver.save(update_fields=["ultima_posicion_lat", "ultima_posicion_lng"])
        with self.env:
            importar_dia(
                self.root, FECHA, permitir_escritura=True,
                entorno="caliente", observado_hasta=self.ahora,
            )
        vistas = []

        def eta(programacion, driver):
            vistas.append((driver.ultima_posicion_lat, driver.ultima_posicion_lng))
            return 30

        with self.env, patch.object(ETAEstimator, "estimate_minutes", side_effect=eta), patch.object(
            AssignmentService, "_classify", return_value="DESPACHO_DIRECTO"
        ):
            salida = trabajar_dia_real(ahora=self.ahora)
        self.assertEqual(salida["asignadas"], 1)
        self.assertTrue(vistas)
        self.assertTrue(all(par == (None, None) for par in vistas))
        self.driver.refresh_from_db()
        self.assertEqual(float(self.driver.ultima_posicion_lat), -33.123)
        self.assertEqual(float(self.driver.ultima_posicion_lng), -70.456)

    def test_gps_replica_es_fuente_activa_certificada_e_idempotente(self):
        from apps.core.services.anomaly_detector import ETAEstimator
        from apps.dia.gps_replica import ENV_GPS_REPLICA
        from apps.drivers.models import DriverLocation

        self.driver.patente = "PT-cccccccccccc"
        self.driver.save(update_fields=["patente"])
        sin_certificar = Driver.objects.create(
            nombre="DRV-local-app", activo=True, presente=True,
            ultima_posicion_lat=-33.777, ultima_posicion_lng=-70.777,
        )
        instante = int(self.ahora.timestamp()) - 3600
        fuente = Path(self.tmp.name) / "gps_replica.json"
        fuente.write_text(json.dumps([{
            "camion": self.driver.patente, "dt": instante, "lat": -33.111, "lng": -70.555,
        }]), encoding="utf-8")
        huella = hashlib.sha256(fuente.read_bytes()).hexdigest()
        vistas = []

        def eta(programacion, driver):
            vistas.append((driver.pk, driver.ultima_posicion_lat, driver.ultima_posicion_lng))
            return 30

        with patch.dict(os.environ, {ENV_GPS_REPLICA: str(fuente)}, clear=False), self.env, patch.object(
            ETAEstimator, "estimate_minutes", side_effect=eta
        ), patch.object(AssignmentService, "_classify", return_value="DESPACHO_DIRECTO"):
            salida = trabajar_dia_real(ahora=self.ahora)
        self.assertEqual(salida["gps_replica"]["sembrados"], 1)
        self.assertEqual(salida["gps_replica"]["confiables"], 1)
        self.assertTrue(any(
            pk == self.driver.pk and abs(float(lat) + 33.111) < 1e-6 and abs(float(lng) + 70.555) < 1e-6
            for pk, lat, lng in vistas if lat is not None and lng is not None
        ))
        self.assertTrue(all(
            lat is None and lng is None
            for pk, lat, lng in vistas if pk == sin_certificar.pk
        ))
        self.assertEqual(DriverLocation.objects.count(), 1)
        self.assertEqual(int(DriverLocation.objects.get().timestamp.timestamp()), instante)
        self.assertEqual(hashlib.sha256(fuente.read_bytes()).hexdigest(), huella)

        with patch.dict(os.environ, {ENV_GPS_REPLICA: str(fuente)}, clear=False), self.env, patch.object(
            AssignmentService, "obtener_conductores_disponibles_con_score", side_effect=self._candidatos
        ):
            segunda = trabajar_dia_real(ahora=self.ahora)
        self.assertEqual(segunda["gps_replica"]["duplicados"], 1)
        self.assertEqual(DriverLocation.objects.count(), 1)
        self.assertEqual(hashlib.sha256(fuente.read_bytes()).hexdigest(), huella)

    def test_hora_desconocida_no_se_asigna(self):
        fila = servicio()
        fila["hora_programada"] = None
        fila["hora_desconocida"] = True
        self._dia(FECHA, [fila])
        salida = self._greedy()
        self.assertEqual(salida["sin_hora"], 1)
        self.assertNotIn("asignadas", salida)
        self.assertIsNone(Programacion.objects.get().driver)

    def test_cerebro_real_usa_enchufe_y_explica(self):
        from cerebro.politica import ENV_PESOS
        pesos = Path(self.tmp.name) / "pesos.json"
        guardar_pesos(pesos, prior())
        with patch.dict(os.environ, {
            ENV_CALIENTE: "on", ENV_DATASET: str(self.root), ENV_POLICY: "cerebro",
            ENV_DEMO: "on", ENV_PESOS: str(pesos),
        }, clear=False):
            salida = trabajar_dia_real(ahora=self.ahora)
        self.assertEqual(salida["politica"], "cerebro")
        self.assertEqual(salida["asignadas"], 1)
        folio = Programacion.objects.get().prediccion_ml["caliente"]["ultima_decision"]
        self.assertEqual(folio["politica"], "cerebro")
        self.assertTrue(folio["top_k"])
        self.assertLessEqual({"puntaje", "p_ok"}, set(folio["top_k"][0]))

    def test_cerebro_sin_demo_falla_antes_de_importar(self):
        with patch.dict(os.environ, {
            ENV_CALIENTE: "on", ENV_DATASET: str(self.root), ENV_POLICY: "cerebro", ENV_DEMO: "",
        }, clear=False), self.assertRaises(RuntimeError):
            trabajar_dia_real(ahora=self.ahora)
        self.assertEqual(Programacion.objects.count(), 0)

    def test_repivote_aplica_guardas_y_luego_cooldown(self):
        self._dia(AYER, [servicio(HIST_SID, AYER, viaje=300.0, estadia=200.0)])
        segundo = Driver.objects.create(nombre="DRV-local-B", activo=True, presente=True)
        tercero = Driver.objects.create(nombre="DRV-local-C", activo=True, presente=True)
        with self.env:
            importar_dia(self.root, FECHA, permitir_escritura=True, entorno="caliente", observado_hasta=self.ahora)
            programa = _asignar_elegido(Programacion.objects.get(), self.driver, 0.90, 30)
            salida = trabajar_dia_real(ahora=self.ahora, policy=Forzador(f"D{segundo.pk}"))
        self.assertEqual(salida["repivotes"], 1)
        programa.refresh_from_db()
        self.assertEqual(programa.driver, segundo)
        self.assertEqual(programa.prediccion_ml["caliente"]["re_pivotes"], 1)
        with self.env:
            salida2 = trabajar_dia_real(ahora=self.ahora, policy=Forzador(f"D{tercero.pk}"))
        self.assertEqual(salida2["bloqueo_COOLDOWN"], 1)
        programa.refresh_from_db()
        self.assertEqual(programa.driver, segundo)
        self.assertEqual(programa.prediccion_ml["caliente"]["re_pivotes"], 1)
        self.assertIn("COOLDOWN", programa.prediccion_ml["caliente"]["ultima_decision"]["motivo"])


class GuardasOperativasTests(TestCase):
    def _vista(self):
        return ServicioView(
            id="SVC-sintetico", contenedor="CNT-aaaaaaaaaaaa", tipo_mov="imp",
            origen="HUB", destino="CD-dddddddddddd", retorno="HUB", creado_t=0,
            ready_t=500, ventana=(540, 660), ventana_original=(540, 660), estado="asignado",
            camion="D1", re_pivotes=0, ultimo_pivote_t=None, camiones_previos=(),
            reprogramado=False, pendiente_desde=0, llegada_cd=None,
        )

    def _destino(self):
        return CamionView(
            id="D2", conductor="DRV-local-B", patente="PT-cccccccccccc", ubicacion="HUB",
            estado="libre", en_falla=False, falla_desde=None, servicio_actual=None,
            fase=None, fase_inicio=None, fase_origen=None, fase_destino=None,
            cola=(), n_servicios=0,
        )

    def test_timestamp_gps_acepta_datetime_logico_parquet(self):
        from apps.dia.gps_replica import _instante_gps

        instante = datetime.fromisoformat("2026-12-03T14:00:00+00:00")
        self.assertEqual(_instante_gps(instante), instante)

    def test_congelado_cooldown_tope_y_expo(self):
        guard = GuardRails(_config())
        destino = self._destino()
        cambio = Cambio("SVC-sintetico", "reasignar", 0.90, camion_id="D2")
        self.assertEqual(_bloqueo_operativo(guard, self._vista(), cambio, destino, 500 - CONGELADO_MIN), "CONGELADO_45")
        self.assertEqual(
            _bloqueo_operativo(guard, replace(self._vista(), ready_t=1000, ultimo_pivote_t=487), cambio, destino, 500),
            "COOLDOWN",
        )
        self.assertEqual(
            _bloqueo_operativo(guard, replace(self._vista(), ready_t=1000, re_pivotes=2), cambio, destino, 500),
            "MAX_RE_PIVOTES",
        )
        self.assertEqual(
            _bloqueo_operativo(guard, replace(self._vista(), ready_t=1000, tipo_mov="expo"), cambio, destino, 500),
            "EXPO_INMUTABLE",
        )
