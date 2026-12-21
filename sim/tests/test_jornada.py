"""Pruebas del perfil de jornada que consume `sim/scenarios.py`."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from sim.jornada import ENV_JORNADA, Jornada, cargar_desde_entorno  # noqa: E402
from sim.rng import KeyedRNG  # noqa: E402

# Perfil sintetico pero verosimil: arranques de -120 a +900 min, ventanas de 300 a 1200 min.
def _perfil(version=1, n=40):
    return {
        "version": version,
        "poblacion": f"{n} dias-camion sinteticos",
        "arranque_pool_min": [round(-120.0 + 1020.0 * i / (n - 1), 2) for i in range(n)],
        "ventana_pool_min": [round(300.0 + 900.0 * i / (n - 1), 1) for i in range(n)],
        "posicion_pool": [round(i / (4 * n - 1), 4) for i in range(4 * n)],
    }


class PruebaCarga(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.previo = os.environ.pop(ENV_JORNADA, None)

    def tearDown(self):
        os.environ.pop(ENV_JORNADA, None)
        if self.previo is not None:
            os.environ[ENV_JORNADA] = self.previo
        self.tmp.cleanup()

    def _ruta(self, datos):
        p = os.path.join(self.tmp.name, "perfil_jornada_sim.json")
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(datos, fh)
        return p

    def test_sin_variable_es_apagado(self):
        self.assertIsNone(cargar_desde_entorno())

    def test_variable_rota_falla(self):
        os.environ[ENV_JORNADA] = os.path.join(self.tmp.name, "no-esta.json")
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
            cargar_desde_entorno(self._ruta(_perfil(version=0)))

    def test_ventanas_absurdas_fallan(self):
        d = _perfil()
        d["ventana_pool_min"] = [10.0] * len(d["ventana_pool_min"])
        with self.assertRaises(ValueError):
            cargar_desde_entorno(self._ruta(d))

    def test_perfil_chico_falla(self):
        d = _perfil(n=5)
        with self.assertRaises(ValueError):
            cargar_desde_entorno(self._ruta(d))

    def test_perfil_sano_carga(self):
        os.environ[ENV_JORNADA] = self._ruta(_perfil())
        j = cargar_desde_entorno()
        self.assertIsNotNone(j)
        self.assertEqual(j.version, 1)


class PruebaSampleo(unittest.TestCase):
    def setUp(self):
        self.j = Jornada(_perfil(), "memoria")
        self.rng = KeyedRNG(20261220)

    def test_arranque_negativo_se_recorta_y_se_cuenta(self):
        vistos = [self.j.arranque_min(self.rng, f"c{i}") for i in range(200)]
        self.assertTrue(all(v >= 0.0 for v in vistos))
        self.assertEqual(self.j.recortados, sum(1 for i in range(200)
                                                if self._bruto(i) <= 0.0))

    def _bruto(self, i):
        """El mismo sorteo, leido del pool, para verificar que el recorte es lo unico que paso."""
        u = KeyedRNG(20261220).u("jn-arr", f"c{i}")
        pool = self.j.arranques
        idx = min(max(u, 0.0), 1.0 - 1e-12) * (len(pool) - 1)
        lo = int(idx)
        hi = min(lo + 1, len(pool) - 1)
        return pool[lo] + (pool[hi] - pool[lo]) * (idx - lo)

    def test_ventana_dentro_del_pool(self):
        vs = [self.j.ventana_min(self.rng, f"c{i}") for i in range(100)]
        self.assertGreaterEqual(min(vs), self.j.ventanas[0])
        self.assertLessEqual(max(vs), self.j.ventanas[-1])

    def test_posiciones_crecientes_y_en_rango(self):
        for k in (1, 2, 3, 7):
            pos = self.j.posiciones(k)
            self.assertEqual(len(pos), k)
            self.assertTrue(all(0.0 <= p <= 1.0 for p in pos))
            self.assertEqual(pos, sorted(pos))

    def test_un_servicio_cae_en_el_centro_de_la_jornada(self):
        self.assertGreater(self.j.posiciones(1)[0], 0.3)
        self.assertLess(self.j.posiciones(1)[0], 0.7)

    def test_el_mismo_seed_da_el_mismo_plan(self):
        a = [Jornada(_perfil(), "m").arranque_min(KeyedRNG(7), "c3") for _ in range(3)]
        b = [Jornada(_perfil(), "m").arranque_min(KeyedRNG(7), "c3") for _ in range(3)]
        self.assertEqual(a, b)

    def test_resumen_declara_poblacion(self):
        self.j.arranque_min(self.rng, "c1")
        r = self.j.resumen()
        self.assertEqual(r["poblacion"], "40 dias-camion sinteticos")
        self.assertEqual(r["sorteos"], 1)


if __name__ == "__main__":
    unittest.main()
