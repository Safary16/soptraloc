"""Tests del importador de planillas. Fixtures 100% SINTÉTICAS: ningún valor es real.

Los RUT usados tienen dígito verificador válido pero no pertenecen a nadie; placas y contenedores
son inventados. Los tests que tocan base de datos usan la base de prueba en memoria: ninguno
escribe en la base real ni en disco. El mapa de anonimización de estos tests vive solo en memoria.
"""
import datetime
import io
from pathlib import Path
from unittest.mock import patch

import openpyxl
from django.db.models.signals import post_save
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.cds.models import CD
from apps.containers.models import Container
from apps.core.anon import Anon
from apps.core.services import ingest_planillas as ip
from apps.core.services.assignment import AssignmentService
from apps.drivers.models import Driver
from apps.programaciones.models import Programacion

FECHA_MARZO = datetime.datetime(2026, 3, 1)
CONTENEDOR = "ZZZU 123456-7"
# Tokens crudos de las fixtures: ninguno debe aparecer en la salida de la normalización.
TOKENS_CRUDOS = ("PERSONA", "SINTETIC", "CLIENTE", "ALFA", "BETA", "ZZZU", "QWRT", "PLAZ",
                 "12345678", "22222222", "RUTFALSO")


class _AnonEnMemoria(Anon):
    """Mapa solo en memoria: no escribe disco (ni /tmp ni HOME)."""

    def _persist(self) -> None:
        return None


def _anon() -> Anon:
    return _AnonEnMemoria(map_path=Path("/nonexistent-soptraloc-test/anon.json"))


def _encabezado() -> tuple:
    celdas = [None] * 19
    for idx, texto in ip.ENCABEZADOS_ESPERADOS.items():
        celdas[idx] = texto
    celdas[0], celdas[2], celdas[8], celdas[11], celdas[12] = "ID", "Pto", "Terminal", "TipodeServicioC", "EC"
    return tuple(celdas)


def _fila(*, fecha=FECHA_MARZO, contenedor=CONTENEDOR, med="40 HC", status="FINALIZADO", peso=12345,
          cliente="CLIENTE SINTETICO UNO", cd="CD SINTETICO ALFA",
          t1_patente="QWRT12", t1_conductor="PERSONA SINTETICA UNO", t1_rut="12.345.678-5",
          t2_patente=None, t2_conductor=None, t2_rut=None):
    celdas = [None] * 19
    celdas[0] = "SINT-1"
    celdas[ip.IDX_CLIENTE] = cliente
    celdas[ip.IDX_ETA] = FECHA_MARZO
    celdas[ip.IDX_CONTENEDOR] = contenedor
    celdas[ip.IDX_STATUS] = status
    celdas[ip.IDX_MED] = med
    celdas[ip.IDX_PESO] = peso
    celdas[ip.IDX_FECHA_PROGRAMA] = fecha
    celdas[ip.IDX_CD] = cd
    celdas[ip.IDX_PATENTE_T1] = f"T000 ({t1_patente})" if t1_patente else None
    celdas[ip.IDX_CONDUCTOR_T1] = t1_conductor
    celdas[ip.IDX_RUT_T1] = t1_rut
    celdas[ip.IDX_PATENTE_T2] = t2_patente
    celdas[ip.IDX_CONDUCTOR_T2] = t2_conductor
    celdas[ip.IDX_RUT_T2] = t2_rut
    return tuple(celdas)


def _normalizar(filas, *, anon=None, mes=(2026, 3)):
    return ip.normalizar_hoja(_encabezado(), filas, anon=anon or _anon(), mes=mes)


def _conectado(receptor, sender) -> bool:
    """Django 6.1 guarda receivers como (lookup_key, receiver, sender_ref, is_async)."""
    clave = (id(receptor), id(sender))
    return any(entrada[0] == clave for entrada in post_save.receivers)


class EncabezadoTests(SimpleTestCase):
    def test_acepta_conductor_con_espacio_final(self):
        ip.verificar_encabezado(_encabezado())

    def test_rechaza_conductor_sin_espacio_final(self):
        enc = list(_encabezado())
        enc[ip.IDX_CONDUCTOR_T2] = "CONDUCTOR"
        with self.assertRaises(ip.EncabezadoInesperado):
            ip.verificar_encabezado(tuple(enc))

    def test_leer_hoja_sin_nombre_falla_cerrado(self):
        with self.assertRaises(ValueError):
            ip.leer_hoja(io.BytesIO(), hoja="")

    def test_leer_hoja_desde_memoria_en_solo_lectura(self):
        nombre_hoja = "Hoja Sintetica"
        libro = openpyxl.Workbook()
        hoja = libro.active
        hoja.title = nombre_hoja
        hoja.append(list(_encabezado()))
        hoja.append(list(_fila()))
        buf = io.BytesIO()
        libro.save(buf)
        buf.seek(0)
        encabezado, filas = ip.leer_hoja(buf, hoja=nombre_hoja)
        ip.verificar_encabezado(encabezado)
        self.assertEqual(len(filas), 1)
        self.assertEqual(filas[0][ip.IDX_CONTENEDOR], CONTENEDOR)


class NormalizacionTests(SimpleTestCase):
    def test_bi_tramo_con_driver2(self):
        anon = _anon()
        res = _normalizar(
            [_fila(t2_patente="PLAZ34", t2_conductor="PERSONA SINTETICA DOS", t2_rut="22222222-2")],
            anon=anon,
        )
        self.assertEqual(len(res.servicios), 1)
        s = res.servicios[0]
        self.assertTrue(s["bi_tramo"])
        self.assertTrue(s["driver"].startswith("DRV-"))
        self.assertTrue(s["driver2"].startswith("DRV-"))
        self.assertNotEqual(s["driver"], s["driver2"])
        self.assertTrue(s["patente2"].startswith("PT-"))
        self.assertEqual(s["driver2"], anon.pseudonym_driver("PERSONA SINTETICA DOS", "22222222-2"))
        self.assertEqual(s["anomalias"], [])

    def test_misma_persona_en_ambos_tramos_mismo_pseudonimo(self):
        res = _normalizar([_fila(t2_patente="PLAZ34", t2_conductor="PERSONA SINTETICA UNO", t2_rut="12.345.678-5")])
        s = res.servicios[0]
        self.assertEqual(s["driver"], s["driver2"])

    def test_filtra_mes_y_descarta_sin_contenedor(self):
        filas = [
            _fila(fecha=datetime.datetime(2026, 2, 10), contenedor="ZZZU 111111-1"),
            _fila(contenedor=""),
            _fila(),
        ]
        res = _normalizar(filas)
        self.assertEqual(res.filas_leidas, 3)
        self.assertEqual(res.filas_mes, 2)
        self.assertEqual(res.descartes["fuera_de_mes"], 1)
        self.assertEqual(res.descartes["sin_contenedor"], 1)
        self.assertEqual(len(res.servicios), 1)

    def test_tramo2_basura_se_anota_sin_romper(self):
        res = _normalizar([_fila(t2_patente="12.345.678-5", t2_conductor="PERSONA SINTETICA DOS", t2_rut="22222222-2")])
        s = res.servicios[0]
        self.assertIsNone(s["patente2"])
        self.assertTrue(s["driver2"].startswith("DRV-"))
        self.assertIn("patente_t2_formato", s["anomalias"])

    def test_rut_formato_invalido_no_se_usa_como_identidad(self):
        anon = _anon()
        res = _normalizar([_fila(t1_rut="RUTFALSO")], anon=anon)
        s = res.servicios[0]
        self.assertIn("rut_t1_formato", s["anomalias"])
        self.assertEqual(s["driver"], anon.pseudonym_driver("PERSONA SINTETICA UNO", ""))

    def test_rut_dv_incorrecto_se_usa_y_se_anota(self):
        anon = _anon()
        res = _normalizar([_fila(t1_rut="12345678-9")], anon=anon)
        s = res.servicios[0]
        self.assertIn("rut_t1_dv", s["anomalias"])
        self.assertEqual(s["driver"], anon.pseudonym_driver("PERSONA SINTETICA UNO", "12345678-9"))

    def test_mapeo_de_tipos(self):
        casos = {
            "40 HC": ("40HC", []),
            "40 ST": ("40", []),
            "20 ST": ("20", []),
            "20 HC": ("20", ["tipo_20hc_sin_equivalente"]),
            "BASURA": (None, ["tipo_desconocido"]),
        }
        for med, (tipo, anomalias) in casos.items():
            with self.subTest(med=med):
                s = _normalizar([_fila(med=med)]).servicios[0]
                self.assertEqual(s["tipo"], tipo)
                self.assertEqual([a for a in s["anomalias"] if a.startswith("tipo_")], anomalias)

    def test_contenedor_normalizado_y_repetido_se_descarta(self):
        anon = _anon()
        res = _normalizar([_fila(contenedor="ZZZU 123456-7"), _fila(contenedor="zzzu123456-7")], anon=anon)
        self.assertEqual(len(res.servicios), 1)
        self.assertEqual(res.descartes["contenedor_repetido"], 1)
        self.assertEqual(res.servicios[0]["contenedor"], anon.pseudonym_container("ZZZU 123456-7"))

    def test_filas_vacias_y_sin_fecha(self):
        res = _normalizar([(None,) * 19, _fila(fecha="no-es-fecha")])
        self.assertEqual(res.descartes["fila_vacia"], 1)
        self.assertEqual(res.descartes["sin_fecha"], 1)
        self.assertEqual(res.servicios, [])

    def test_anti_fuga_ningun_valor_crudo_en_la_salida(self):
        filas = [
            _fila(t2_patente="PLAZ34", t2_conductor="PERSONA SINTETICA DOS", t2_rut="22222222-2"),
            _fila(contenedor="ZZZU 999999-9", cliente="CLIENTE SINTETICO DOS", cd="CD SINTETICO BETA",
                  t1_rut="RUTFALSO"),
        ]
        res = _normalizar(filas)
        self.assertEqual(len(res.servicios), 2)
        salida = repr(res.servicios) + repr(dict(res.anomalias)) + repr(dict(res.descartes))
        for crudo in TOKENS_CRUDOS:
            self.assertNotIn(crudo, salida)


class SupresionTests(SimpleTestCase):
    def test_suprime_y_restaura(self):
        self.assertTrue(all(_conectado(r, s) for s, r in ip.RECEPTORES_SUPRIMIDOS))
        with ip.sin_auto_asignacion():
            self.assertFalse(any(_conectado(r, s) for s, r in ip.RECEPTORES_SUPRIMIDOS))
        self.assertTrue(all(_conectado(r, s) for s, r in ip.RECEPTORES_SUPRIMIDOS))

    def test_anidado_no_reconecta_antes_de_tiempo(self):
        with ip.sin_auto_asignacion():
            with ip.sin_auto_asignacion():
                pass
            self.assertFalse(any(_conectado(r, s) for s, r in ip.RECEPTORES_SUPRIMIDOS))
        self.assertTrue(all(_conectado(r, s) for s, r in ip.RECEPTORES_SUPRIMIDOS))

    def test_restaura_aunque_falle_el_bloque(self):
        with self.assertRaises(RuntimeError):
            with ip.sin_auto_asignacion():
                raise RuntimeError("fallo sintético")
        self.assertTrue(all(_conectado(r, s) for s, r in ip.RECEPTORES_SUPRIMIDOS))


class CreacionTests(TestCase):
    def setUp(self):
        self.anon = _anon()
        # Nombre sintético que hace de CD real: la BD guarda el nombre real, el servicio solo el pseudónimo.
        self.cd = CD.objects.create(
            nombre="CD SINTETICO ALFA",
            direccion="Calle ficticia 1",
            comuna="Comuna ficticia",
            lat="-33.450000",
            lng="-70.660000",
        )
        self.cds = ip.mapa_cds_por_pseudonimo(self.anon, [self.cd])

    def _servicios(self, **kw):
        return _normalizar([_fila(**kw)], anon=self.anon).servicios

    def test_mapa_cds_solo_expone_pseudonimos(self):
        self.assertEqual(len(self.cds), 1)
        self.assertTrue(all(clave.startswith("CD-") for clave in self.cds))
        self.assertNotIn("CD SINTETICO ALFA", self.cds)

    def test_creacion_no_dispara_autoasignacion(self):
        # Sin conductor: fuera del bloque, el disparador SÍ llamaría al asignador.
        servicios = self._servicios(t1_conductor="")
        with patch.object(AssignmentService, "asignar_mejor_conductor") as asignar, \
                self.captureOnCommitCallbacks(execute=True):
            resumen = ip.crear_servicios_sin_autoasignacion(servicios, self.cds)
        self.assertEqual(resumen["creados"], 1)
        self.assertEqual(asignar.call_count, 0)
        self.assertIsNone(Programacion.objects.get().driver)

    def test_control_fuera_del_bloque_si_dispara_la_autoasignacion(self):
        otro = Container.objects.create(container_id="CONTROL-0001", tipo="40", estado="por_arribar")
        with patch.object(AssignmentService, "asignar_mejor_conductor") as asignar, \
                self.captureOnCommitCallbacks(execute=True):
            Programacion.objects.create(container=otro, cd=self.cd, fecha_programada=timezone.now(), cliente="CONTROL")
        self.assertEqual(asignar.call_count, 1)

    def test_container_programado_no_duplica_programacion(self):
        with patch.object(AssignmentService, "asignar_mejor_conductor"), \
                self.captureOnCommitCallbacks(execute=True):
            with ip.sin_auto_asignacion():
                Container.objects.create(container_id="CONTROL-0002", tipo="40", estado="programado",
                                         cd_entrega=self.cd)
            self.assertFalse(Programacion.objects.filter(container__container_id="CONTROL-0002").exists())
            # Control: fuera del bloque, crear_programacion_automatica sí crea la programación.
            Container.objects.create(container_id="CONTROL-0003", tipo="40", estado="programado",
                                     cd_entrega=self.cd)
            self.assertTrue(Programacion.objects.filter(container__container_id="CONTROL-0003").exists())

    def test_bi_tramo_guarda_driver2(self):
        servicios = self._servicios(t2_patente="PLAZ34", t2_conductor="PERSONA SINTETICA DOS", t2_rut="22222222-2")
        ip.crear_servicios_sin_autoasignacion(servicios, self.cds)
        prog = Programacion.objects.get()
        self.assertEqual(prog.driver2.nombre, servicios[0]["driver2"])
        self.assertNotEqual(prog.driver.nombre, prog.driver2.nombre)

    def test_conductores_importados_inactivos_y_sin_rut(self):
        servicios = self._servicios()
        ip.crear_servicios_sin_autoasignacion(servicios, self.cds)
        conductor = Driver.objects.get(nombre=servicios[0]["driver"])
        self.assertFalse(conductor.activo)
        self.assertFalse(conductor.presente)
        self.assertTrue(conductor.excluir_ml)
        self.assertIsNone(conductor.rut)

    def test_tolera_peso_y_conductor_vacios(self):
        # Caso real (dic-2026): servicio sin peso ni conductor de tramo 1 ni de tramo 2 se crea igual.
        resumen = ip.crear_servicios_sin_autoasignacion(
            self._servicios(peso=None, t1_conductor=""), self.cds)
        self.assertEqual(resumen["creados"], 1)
        prog = Programacion.objects.get()
        self.assertIsNone(prog.container.peso_carga)
        self.assertIsNone(prog.driver)
        self.assertIsNone(prog.driver2)

    def test_omisiones_e_idempotencia(self):
        resumen = ip.crear_servicios_sin_autoasignacion(
            _normalizar([_fila(cd="CD SINTETICO GAMMA")], anon=self.anon).servicios, self.cds)
        self.assertEqual(resumen["omitido_cd_inexistente"], 1)
        resumen = ip.crear_servicios_sin_autoasignacion(
            _normalizar([_fila(med="BASURA")], anon=self.anon).servicios, self.cds)
        self.assertEqual(resumen["omitido_tipo_invalido"], 1)
        servicios = self._servicios()
        self.assertEqual(ip.crear_servicios_sin_autoasignacion(servicios, self.cds)["creados"], 1)
        self.assertEqual(
            ip.crear_servicios_sin_autoasignacion(servicios, self.cds)["omitido_contenedor_existente"], 1)
        self.assertEqual(Programacion.objects.count(), 1)
