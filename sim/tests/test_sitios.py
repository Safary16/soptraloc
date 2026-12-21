"""Pruebas del pool de sitios de estacionamiento (`sim/sitios.py`).

Lo que tiene que garantizar el contrato, en el orden en que importa:
  1. Apagado por default: sin `SOPTRALOC_SITIOS` el mundo es el de siempre (ancla exacta).
  2. Config explicita rota = error duro, nunca degradado silencioso.
  3. Cero invención: un predio sin pool NO recibe desplazamiento.
  4. Congelado dentro de la parada: el offset depende del INICIO de fase, no del instante.
  5. No toca el RNG del motor: same ids -> same offset, sin importar el estado del RNG.
  6. El HUB sale como `BASE-<hash>` y los demás nodos conservan su seudónimo.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from sim.radar import PuntoRadar  # noqa: E402,F401  (fija que el modulo importa bien)
from sim.sitios import (  # noqa: E402
    ENV_SITIOS,
    OFFSET_MAX_M,
    Sitios,
    cargar_desde_entorno,
    etiqueta_geocerca,
)


class _Nodo:
    """Stub con la forma minima que usa `etiqueta_geocerca` (tipo + pseudo)."""

    def __init__(self, tipo: str, pseudo: str):
        self.tipo = tipo
        self.pseudo = pseudo


def _pool(dx=40.0, dy=-25.0):
    return {
        "version": 1,
        "poblacion": "2 paradas sinteticas",
        "definicion": "offset medido",
        "por_ancla": {"CD-015e2ec2a7ff": [[dx, dy]], "CD-aaaaaaaaaaaa": [[0.0, 12.0]]},
    }


class PruebaEtiqueta(unittest.TestCase):
    def test_hub_cambia_de_canasto_sin_perder_identidad(self):
        e = etiqueta_geocerca(_Nodo("hub", "CD-015e2ec2a7ff"))
        self.assertEqual(e, "BASE-015e2ec2a7ff")

    def test_los_demas_nodos_no_se_tocan(self):
        self.assertEqual(etiqueta_geocerca(_Nodo("cd", "CD-015e2ec2a7ff")), "CD-015e2ec2a7ff")
        self.assertEqual(etiqueta_geocerca(_Nodo("terminal", "CD-abcdef012345")), "CD-abcdef012345")

    def test_hub_sin_pseudo_no_inventa(self):
        self.assertEqual(etiqueta_geocerca(_Nodo("hub", "")), "")


class PruebaCarga(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.previo = os.environ.pop(ENV_SITIOS, None)

    def tearDown(self):
        os.environ.pop(ENV_SITIOS, None)
        if self.previo is not None:
            os.environ[ENV_SITIOS] = self.previo
        self.tmp.cleanup()

    def _ruta(self, datos):
        p = os.path.join(self.tmp.name, "sitios.json")
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(datos, fh)
        return p

    def test_sin_variable_es_apagado(self):
        self.assertIsNone(cargar_desde_entorno())

    def test_no_se_autocarga_desde_el_campo(self):
        """Politica declarada: SOPTRALOC_CAMPO_DIR NO enciende los sitios."""
        os.environ["SOPTRALOC_CAMPO_DIR"] = self.tmp.name
        self.assertIsNone(cargar_desde_entorno())

    def test_ruta_rota_falla(self):
        os.environ[ENV_SITIOS] = os.path.join(self.tmp.name, "no-esta.json")
        with self.assertRaises(FileNotFoundError):
            cargar_desde_entorno()

    def test_json_podrido_falla(self):
        p = os.path.join(self.tmp.name, "roto.json")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write('{"version": 1, ')
        with self.assertRaises(ValueError):
            cargar_desde_entorno(p)

    def test_version_cero_no_se_cuela(self):
        with self.assertRaises(ValueError):
            cargar_desde_entorno(self._ruta(dict(_pool(), version=0)))

    def test_pool_vacio_falla(self):
        with self.assertRaises(ValueError):
            cargar_desde_entorno(self._ruta(dict(_pool(), por_ancla={})))

    def test_offset_fuera_de_radio_falla(self):
        pool = dict(_pool(), por_ancla={"CD-015e2ec2a7ff": [[OFFSET_MAX_M + 5.0, 0.0]]})
        with self.assertRaises(ValueError):
            cargar_desde_entorno(self._ruta(pool))

    def test_offset_mal_formado_falla(self):
        pool = dict(_pool(), por_ancla={"CD-015e2ec2a7ff": [[1.0]]})
        with self.assertRaises(ValueError):
            cargar_desde_entorno(self._ruta(pool))


class PruebaSorteo(unittest.TestCase):
    def setUp(self):
        self.s = Sitios(_pool(), "memoria")

    def test_predio_sin_pool_no_recibe_ofset(self):
        self.assertIsNone(self.s.ofset("T01", "CD-noesta", 300.0))

    def test_ofset_congelado_dentro_de_la_parada(self):
        a = self.s.ofset("T01", "CD-015e2ec2a7ff", 300.0)
        for t in (300.0, 301.7, 340.0, 399.9):
            self.assertEqual(self.s.ofset("T01", "CD-015e2ec2a7ff", t), a)

    def test_paradas_distintas_del_mismo_camion_pueden_cambiar(self):
        vistos = {self.s.ofset("T01", "CD-015e2ec2a7ff", t0) for t0 in range(0, 600, 5)}
        self.assertIn((40.0, -25.0), vistos)

    def test_camiones_distintos_no_quedan_en_el_mismo_sitio(self):
        pool = dict(_pool(), por_ancla={"CD-015e2ec2a7ff": [[i * 1.0, 0.0] for i in range(30)]})
        s = Sitios(pool, "memoria")
        sitios = {s.ofset(f"T{i:02d}", "CD-015e2ec2a7ff", 300.0) for i in range(12)}
        self.assertGreater(len(sitios), 1)

    def test_no_toca_el_rng_global(self):
        import random
        random.seed(7)
        antes = random.random()
        random.seed(7)
        self.s.ofset("T01", "CD-015e2ec2a7ff", 300.0)
        self.assertAlmostEqual(random.random(), antes)

    def test_desplazar_mide_metros(self):
        lat, lng = -33.475762, -70.771098
        for dx, dy in ((0.0, 100.0), (100.0, 0.0), (-60.0, 80.0)):
            nlat, nlng = Sitios.desplazar(lat, lng, (dx, dy))
            import math
            kl = 111320.0 * math.cos(math.radians(lat))
            self.assertAlmostEqual(math.hypot((nlng - lng) * kl, (nlat - lat) * 111320.0),
                                   math.hypot(dx, dy), places=3)

    def test_resumen_declara_procedencia(self):
        self.s.ofset("T01", "CD-015e2ec2a7ff", 300.0)
        self.s.ofset("T01", "CD-noesta", 300.0)
        r = self.s.resumen()
        self.assertEqual(r["anclas_con_pool"], 2)
        self.assertEqual(r["sorteos"], 2)
        self.assertEqual(r["sorteos_con_ofset"], 1)
        self.assertEqual(r["poblacion"], "2 paradas sinteticas")


if __name__ == "__main__":
    unittest.main()
