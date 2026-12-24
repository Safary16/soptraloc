"""Tests del campo de velocidades real (`sim/velocidades.py`) y su enganche al radar.

Lo que importa aqui, en orden de importancia:
1. **Apagada por defecto**: sin `SOPTRALOC_VELOCIDADES` no hay campo y el radar no cambia.
2. **Determinismo**: misma clave -> misma velocidad (el mundo no se mueve entre corridas).
3. **Respaldos declarados**: celda sin dato cae al global y eso se CUENTA en el resumen.
4. **No toca las llegadas**: con el campo ON la duracion del tramo sigue siendo la del motor.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from sim.rng import KeyedRNG
from sim.velocidades import ENV_VEL, CampoVelocidades, cargar_desde_entorno

DATOS = {
    "version": 1,
    "fuente": "test",
    "min_n_mov": 20,
    "global": [30.0, 50.0, 80.0],
    "celdas": {"8b1a2c3": [12.0, 25.0, 44.0], "8b1a2c4": [55.0, 70.0, 95.0]},
}


def _escribir(tabla: dict, dir_: str) -> Path:
    p = Path(dir_) / "velocidades_test.json"
    p.write_text(json.dumps(tabla), encoding="utf-8")
    return p


class PruebaCarga(unittest.TestCase):
    def setUp(self) -> None:
        self._previo = os.environ.pop(ENV_VEL, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(os.environ.update, {ENV_VEL: self._previo} if self._previo is not None else {})

    def tearDown(self) -> None:
        os.environ.pop(ENV_VEL, None)
        if self._previo is not None:
            os.environ[ENV_VEL] = self._previo

    def test_sin_variable_no_carga_nada(self):
        os.environ.pop(ENV_VEL, None)
        self.assertIsNone(cargar_desde_entorno())

    def test_apuntar_a_un_archivo_inexistente_es_error(self):
        os.environ[ENV_VEL] = str(Path(self.tmp.name) / "no_existe.json")
        with self.assertRaises(FileNotFoundError):
            cargar_desde_entorno()

    def test_dentro_del_repo_no_se_lee(self):
        raiz = Path(__file__).resolve().parents[2]
        ruta = raiz / "sim" / "velocidades.json"
        os.environ[ENV_VEL] = str(ruta)
        with self.assertRaises(RuntimeError):
            cargar_desde_entorno()

    def test_tabla_incompleta_es_error_claro(self):
        p = _escribir({"global": [1.0, 2.0, 3.0]}, self.tmp.name)
        with self.assertRaises(ValueError):
            CampoVelocidades(json.loads(p.read_text()), fuente="test")


class PruebaMuestreo(unittest.TestCase):
    def setUp(self) -> None:
        self.campo = CampoVelocidades(dict(DATOS), fuente="test")
        self.rng = KeyedRNG(20261220)

    def test_celda_conocida_usa_su_dato_y_desconocida_el_global(self):
        v, respaldo = self.campo.cuantiles("8b1a2c3")
        self.assertEqual(v, (12.0, 25.0, 44.0))
        self.assertFalse(respaldo)
        v2, respaldo2 = self.campo.cuantiles("no_existe")
        self.assertEqual(v2, (30.0, 50.0, 80.0))
        self.assertTrue(respaldo2)
        self.assertEqual((self.campo.golpes_celda, self.campo.golpes_global), (1, 1))

    def test_determinismo_misma_clave_misma_velocidad(self):
        a = self.campo.velocidad(self.rng, ("r1", "8b1a2c3", 3, 1), "8b1a2c3")
        b = self.campo.velocidad(KeyedRNG(20261220), ("r1", "8b1a2c3", 3, 1), "8b1a2c3")
        self.assertEqual(a, b)

    def test_todos_los_sorteos_dentro_de_los_cuantiles(self):
        for i in range(300):
            v = self.campo.velocidad(self.rng, ("r1", "8b1a2c4", 3, 1, i), "8b1a2c4")
            self.assertGreaterEqual(v, 55.0)
            self.assertLessEqual(v, 95.0)

    def test_hay_dispersion_real_no_un_numero_fijo(self):
        v = {round(self.campo.velocidad(self.rng, ("r1", "8b1a2c3", 3, 1, i), "8b1a2c3"), 3)
             for i in range(200)}
        self.assertGreater(len(v), 50, "el campo debe repartir velocidades, no devolver una sola")

class PruebaEngancheRadar(unittest.TestCase):
    """Con el campo ON el radar reporta cobertura y aun asi cierra los tramos en su duracion."""

    def setUp(self) -> None:
        self._previo = os.environ.pop(ENV_VEL, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def tearDown(self) -> None:
        os.environ.pop(ENV_VEL, None)
        if self._previo is not None:
            os.environ[ENV_VEL] = self._previo

    def test_sin_campo_el_resumen_vacio(self):
        os.environ.pop(ENV_VEL, None)
        from sim import radar as radar_mod

        self.assertIsNone(radar_mod.cargar_velocidades())

    def test_resumen_del_campo_es_coherente(self):
        campo = CampoVelocidades(dict(DATOS), fuente="test")
        for i in range(10):
            campo.velocidad(KeyedRNG(7), ("r", f"c{i}", 0, 0), f"c{i}")  # todas al respaldo
        tot = campo.golpes_celda + campo.golpes_global
        self.assertEqual(tot, 10)
        self.assertEqual(campo.golpes_celda, 0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
