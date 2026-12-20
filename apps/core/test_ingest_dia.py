"""Pruebas de ingesta diaria V3 con fixtures 100% seudónimas y sintéticas."""
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.containers.models import Container
from apps.core.services.assignment import AssignmentService
from apps.core.services.ingest_dia import (
    ENV_DATASET,
    ENV_ENTORNO,
    ENV_FECHA,
    ENV_PERMITIR,
    DatosIncompletosDia,
    IngestDiaError,
    importar_dia,
    leer_dia,
)
from apps.drivers.models import Driver
from apps.programaciones.models import Programacion, RegistroOperacion, TiempoOperacion

FECHA = "2030-01-02"
SID1 = "SVC-20300102-T1-aaaaaaaaaaaa-001"
SID2 = "SVC-20300102-T2-bbbbbbbbbbbb-001"


def servicio(sid=SID1):
    return {
        "servicio_id": sid,
        "fuente_registro": "sintetico",
        "fuente_detalle": "prueba",
        "fecha": FECHA,
        "dia_semana": 2,
        "hora_programada": None,
        "hora_desconocida": True,
        "orden_planeado": None,
        "orden_desconocido": True,
        "contenedor_anon": "CNT-aaaaaaaaaaaa" if sid == SID1 else "CNT-bbbbbbbbbbbb",
        "cliente_anon": "CV-eeeeeeeeeeee",
        "destino_anon": "CD-dddddddddddd",
        "geocerca_id": "opaque-test-id",
        "geocerca_confianza": 1.0,
        "geocerca_metodo": "sintetico",
        "latitud": -33.4,
        "longitud": -70.6,
        "sector_h3": "synthetic-sector",
        "sector_velocidad_observado": False,
        "patente_anon": "PT-cccccccccccc",
        "conductor_anon": "DRV-ffffffffffff",
        "tramo": 1 if sid == SID1 else 2,
        "tipo_servicio": "normal",
        "tipo_contenedor": None,
        "viaje_real_min": 30.25,
        "estadia_real_min": 501.4,
        "estrato_estadia": ">480",
        "inicio_viaje_real": "2030-01-02 07:00:00",
        "fin_viaje_real": "2030-01-02 07:30:15",
        "inicio_estadia_real": "2030-01-02 07:30:15",
        "fin_estadia_real": "2030-01-02 15:51:39",
        "calidad_tiempos": "sintetico",
        "franja_perfil": "punta_am_06-10",
        "franja_fuente": "gps_real",
    }


class DatasetTemporal:
    def __init__(self, rows):
        self.rows = rows

    def __enter__(self):
        self.tmp = TemporaryDirectory(prefix="ingest-dia-sintetico-")
        root = Path(self.tmp.name) / "dataset"
        (root / "dias").mkdir(parents=True)
        (root / "dias" / f"{FECHA}.json").write_text(json.dumps(self.rows))
        return root

    def __exit__(self, *args):
        self.tmp.cleanup()


class LecturaDiaTests(SimpleTestCase):
    def test_lectura_acepta_seudonimos_y_rechaza_clave_cruda(self):
        row = servicio()
        with DatasetTemporal([row]) as root:
            self.assertEqual(leer_dia(root, FECHA)[0]["servicio_id"], SID1)
        row["conductor"] = "valor-no-permitido"
        with DatasetTemporal([row]) as root, self.assertRaises(IngestDiaError) as caught:
            leer_dia(root, FECHA)
        self.assertNotIn("valor-no-permitido", str(caught.exception))

    def test_rechaza_seudonimo_invalido_y_flags_hora_incoherentes(self):
        row = servicio()
        row["conductor_anon"] = "nombre-no-hmac"
        with DatasetTemporal([row]) as root, self.assertRaises(IngestDiaError):
            leer_dia(root, FECHA)
        row = servicio()
        row["hora_desconocida"] = False
        with DatasetTemporal([row]) as root, self.assertRaises(IngestDiaError):
            leer_dia(root, FECHA)

    def test_sin_confirmacion_no_toca_base(self):
        with DatasetTemporal([servicio()]) as root:
            with self.assertRaises(PermissionError):
                importar_dia(root, FECHA)


class IngestaDiaTests(TestCase):
    def _importar(self, rows, **kwargs):
        with DatasetTemporal(rows) as root:
            return importar_dia(root, FECHA, permitir_escritura=True, entorno="simulacion", **kwargs)

    def test_crea_dia_sin_autoasignar_conserva_estadia_larga_y_es_idempotente(self):
        second = servicio(SID2)
        second.update(
            conductor_anon="DRV-999999999999", patente_anon="PT-888888888888",
            hora_programada="08:30", hora_desconocida=False, orden_planeado=2,
            orden_desconocido=False, viaje_real_min=None, estadia_real_min=None,
            estrato_estadia=None, inicio_viaje_real=None, fin_viaje_real=None,
            inicio_estadia_real=None, fin_estadia_real=None,
        )
        with patch.object(AssignmentService, "asignar_mejor_conductor") as asignar:
            resumen = self._importar([servicio(), second])
        self.assertEqual(resumen["creados"], 2)
        self.assertEqual(asignar.call_count, 0)
        self.assertEqual(Programacion.objects.count(), 2)
        self.assertEqual(Container.objects.count(), 2)
        self.assertEqual(Driver.objects.count(), 2)
        first = Programacion.objects.get(container__container_id=SID1)
        self.assertTrue(first.anomalias_detectadas)
        self.assertEqual(timezone.localtime(first.fecha_programada).hour, 0)
        self.assertEqual(first.container.tipo, "")
        self.assertIsNone(first.container.tara)
        self.assertEqual(first.prediccion_ml["dataset_v3"]["estadia_real_min"], 501.4)
        self.assertIsNone(first.prediccion_ml["prediccion"])
        self.assertFalse(first.driver.activo)
        self.assertFalse(first.driver.presente)
        self.assertTrue(first.driver.excluir_ml)
        operation = TiempoOperacion.objects.get(container=first.container)
        self.assertEqual(operation.tiempo_real_min, 501)
        self.assertFalse(operation.anomalia)
        self.assertIn(">480", operation.observaciones)
        self.assertEqual(RegistroOperacion.objects.get(service_id=SID1).eta_real_min, 30)

        resumen2 = self._importar([servicio(), second])
        self.assertEqual(resumen2["creados"], 0)
        self.assertEqual(resumen2["omitidos_ya_importados"], 2)
        self.assertEqual(Programacion.objects.count(), 2)
        self.assertEqual(TiempoOperacion.objects.count(), 1)

    def test_acepta_tiempos_reales_con_precision_de_minutos(self):
        row = servicio()
        for key in ("inicio_viaje_real", "fin_viaje_real", "inicio_estadia_real", "fin_estadia_real"):
            row[key] = row[key][:16]
        self._importar([row])
        self.assertEqual(Programacion.objects.count(), 1)
        self.assertEqual(TiempoOperacion.objects.get().tiempo_real_min, 501)

    def test_expo_solo_se_mapea_cuando_el_canon_lo_declara(self):
        row = servicio()
        row["tipo_servicio"] = "EXPO"
        self._importar([row])
        programacion = Programacion.objects.get()
        self.assertEqual(programacion.tipo_movimiento, "expo")
        self.assertEqual(programacion.prediccion_ml["dataset_v3"]["tipo_servicio"], "EXPO")

    def test_sin_coordenadas_falla_y_hace_rollback_o_omite_explicitamente(self):
        valid = servicio()
        invalid = servicio(SID2)
        invalid.update(latitud=None, longitud=None)
        with self.assertRaises(DatosIncompletosDia):
            self._importar([valid, invalid])
        self.assertEqual(Programacion.objects.count(), 0)
        resumen = self._importar([valid, invalid], omitir_sin_coordenadas=True)
        self.assertEqual(resumen["creados"], 1)
        self.assertEqual(resumen["omitidos_sin_coordenadas"], 1)
        self.assertFalse(Programacion.objects.filter(container__container_id=SID2).exists())

    def test_sin_conductor_no_publica_tiempo_operacion_huerfano(self):
        row = servicio()
        row["conductor_anon"] = None
        resumen = self._importar([row])
        self.assertEqual(resumen["estadias_solo_en_metadatos"], 1)
        self.assertEqual(TiempoOperacion.objects.count(), 0)
        self.assertEqual(Programacion.objects.get().prediccion_ml["dataset_v3"]["estadia_real_min"], 501.4)

    def test_comando_reproducible_por_env_y_guarda_obligatoria(self):
        env = {
            ENV_DATASET: "",
            ENV_FECHA: FECHA,
            ENV_ENTORNO: "simulacion",
            ENV_PERMITIR: "NO",
        }
        with DatasetTemporal([servicio()]) as root:
            env[ENV_DATASET] = str(root)
            with patch.dict(os.environ, env, clear=False), self.assertRaises(CommandError):
                call_command("ingest_dia_anon")
            self.assertEqual(Programacion.objects.count(), 0)
            env[ENV_PERMITIR] = "SI"
            output = io.StringIO()
            with patch.dict(os.environ, env, clear=False):
                call_command("ingest_dia_anon", stdout=output)
        self.assertEqual(json.loads(output.getvalue())["creados"], 1)
        self.assertEqual(Programacion.objects.count(), 1)
