"""Pruebas del mascarado de identidad en lecturas anónimas (orden Seba 20-12).

Verifican tres cosas que importan: que el dato real no sale, que el seudónimo es
estable entre lecturas y que la escritura/operación con sesión no se rompe.
"""

from types import SimpleNamespace

from django.test import TestCase, override_settings

from apps.core.anon_read import (
    CAMPOS_PII_GENERICOS,
    mascarar_anonimo,
    puede_ver_pii,
    seudonimo,
)

RUT_FALSO = "12345678-9"
TEL_FALSO = "+56911112222"


class TestSeudonimo(TestCase):
    def test_es_determinista_y_no_revela_el_original(self):
        primero = seudonimo("rut", RUT_FALSO)
        self.assertEqual(primero, seudonimo("rut", RUT_FALSO))
        self.assertTrue(primero.startswith("RUT-"))
        self.assertNotIn(RUT_FALSO, primero)

    def test_prefijo_por_campo(self):
        self.assertTrue(seudonimo("telefono", TEL_FALSO).startswith("TEL-"))
        self.assertTrue(seudonimo("nombre", "Pepe").startswith("CONDUCTOR-"))
        self.assertTrue(seudonimo("patente", "ABCD123").startswith("PATENTE-"))

    def test_valores_vacios_quedan_vacios(self):
        self.assertIsNone(seudonimo("rut", None))
        self.assertIsNone(seudonimo("rut", "   "))

    def test_campos_distintos_no_colisionan(self):
        self.assertNotEqual(seudonimo("rut", "11111111-1"), seudonimo("telefono", "11111111-1"))

    def test_rotar_secret_key_cambia_el_seudonimo(self):
        base = seudonimo("rut", RUT_FALSO)
        with override_settings(SECRET_KEY="otra-clave-distinta"):
            otro = seudonimo("rut", RUT_FALSO)
        self.assertNotEqual(base, otro)


class TestMascarar(TestCase):
    def test_mascara_identidad_y_deja_el_resto(self):
        salida = mascarar_anonimo(
            {
                "rut": RUT_FALSO,
                "telefono": TEL_FALSO,
                "cumplimiento_porcentaje": 91,
            },
            campos=CAMPOS_PII_GENERICOS,
        )
        self.assertEqual(salida["cumplimiento_porcentaje"], 91)
        self.assertNotIn(RUT_FALSO, str(salida))
        self.assertNotIn(TEL_FALSO, str(salida))

    def test_recorre_listas_anidadas(self):
        salida = mascarar_anonimo(
            {"conductores": [{"driver_nombre": "Pepe", "driver_patente": "ABCD123", "viajes": 4}]},
            campos=CAMPOS_PII_GENERICOS,
        )
        fila = salida["conductores"][0]
        self.assertEqual(fila["viajes"], 4)
        self.assertNotIn("Pepe", str(salida))
        self.assertNotIn("ABCD123", str(salida))

    def test_nombres_de_cd_no_se_mascaran(self):
        """'nombre' a secas viaja en payloads de CD/contenedor: no es identidad."""
        salida = mascarar_anonimo({"nombre": "CD Lonquén"}, campos=CAMPOS_PII_GENERICOS)
        self.assertEqual(salida["nombre"], "CD Lonquén")

    def test_sesion_autenticada_si_puede_ver(self):
        anonimo = SimpleNamespace(user=SimpleNamespace(is_authenticated=False))
        dueno = SimpleNamespace(user=SimpleNamespace(is_authenticated=True))
        self.assertFalse(puede_ver_pii(anonimo))
        self.assertTrue(puede_ver_pii(dueno))
        self.assertFalse(puede_ver_pii(SimpleNamespace(user=None)))


class TestSerializerConductor(TestCase):
    def test_lectura_anonima_oculta_rut_telefono_nombre_patente(self):
        from apps.drivers.models import Driver
        from apps.drivers.serializers import DriverSerializer

        conductor = Driver(
            nombre="Pepe Perez", rut=RUT_FALSO, telefono=TEL_FALSO, patente="ABCD123"
        )
        datos = DriverSerializer(conductor).data
        self.assertNotIn(RUT_FALSO, str(datos))
        self.assertNotIn(TEL_FALSO, str(datos))
        self.assertNotIn("Pepe", str(datos))
        self.assertNotIn("ABCD123", str(datos))
        self.assertTrue(str(datos["rut"]).startswith("RUT-"))

    def test_sesion_iniciada_ve_el_dato_real(self):
        from apps.drivers.models import Driver
        from apps.drivers.serializers import DriverSerializer

        conductor = Driver(
            nombre="Pepe Perez", rut=RUT_FALSO, telefono=TEL_FALSO, patente="ABCD123"
        )
        peticion = SimpleNamespace(user=SimpleNamespace(is_authenticated=True))
        datos = DriverSerializer(conductor, context={"request": peticion}).data
        self.assertEqual(datos["rut"], RUT_FALSO)
        self.assertEqual(datos["nombre"], "Pepe Perez")

    def test_el_mascarado_no_interfiere_con_validaciones(self):
        """Un RUT real escrito hoy debe seguir siendo un RUT valido, no un codigo."""
        from apps.drivers.models import Driver
        from apps.drivers.serializers import DriverSerializer

        conductor = Driver(nombre="Pepe", rut=RUT_FALSO, telefono=TEL_FALSO, patente="ABCD123")
        DriverSerializer(conductor).data  # no debe lanzar
        self.assertEqual(conductor.rut, RUT_FALSO)
