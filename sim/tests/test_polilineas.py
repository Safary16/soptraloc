"""Pruebas de las polilíneas observadas.

Lo que tiene que garantizar el instrumento, en orden de importancia:

1. **El mundo no se mueve**: con polilínea puesta, el perfil de tiempos (`cum_t`, `t_total`,
   `dist_total_m`) tiene que quedar IDENTICO al de la malla. La polilínea cambia la FORMA del
   camino, nunca cuándo se llega.
2. **Cero geometría inventada**: un tramo sin polilínea observada devuelve `None` (el radar
   sigue con su malla) y eso se cuenta.
3. **Configuración inválida = fallo ruidoso**: una `SOPTRALOC_POLILINEAS` rota no puede
   degradar el mundo en silencio.
"""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from sim.polilineas import (  # noqa: E402
    Polilineas,
    _acum,
    _remuestrear,
    cargar_polilineas,
)


def _json_ok(puntos):
    return {"tramos": {"A>B": {"puntos": puntos, "n_piernas": 9, "dispersion_m": 12.0}}}


class PruebaRemuestreo(unittest.TestCase):
    def test_extremos_son_los_del_camino(self):
        pts = [(0.0, 0.0), (0.0, 0.01), (0.0, 0.02)]
        r = _remuestrear(pts, [0.0, 0.5, 1.0])
        self.assertAlmostEqual(r[0][1], 0.0, places=9)
        self.assertAlmostEqual(r[1][1], 0.01, places=9)
        self.assertAlmostEqual(r[2][1], 0.02, places=9)

    def test_es_por_distancia_no_por_indice(self):
        """Un vertice cercano al inicio no puede arrastrar la mitad del camino."""
        pts = [(0.0, 0.0), (0.0, 0.001), (0.0, 1.0)]        # 2do punto casi encima del 1ro
        r = _remuestrear(pts, [0.5])
        self.assertAlmostEqual(r[0][1], 0.5, places=3)       # mitad de DISTANCIA, no punto 2

    def test_camino_degenerado_no_revienta(self):
        r = _remuestrear([(1.0, 2.0), (1.0, 2.0)], [0.0, 1.0])
        self.assertEqual(r, [(1.0, 2.0), (1.0, 2.0)])

    def test_acum_es_monotona(self):
        s = _acum([(0.0, 0.0), (0.01, 0.0), (0.01, 0.01)])
        self.assertEqual(s[0], 0.0)
        self.assertTrue(all(b > a for a, b in zip(s, s[1:])))


class PruebaCatalogo(unittest.TestCase):
    def setUp(self):
        self.pts = [(-33.4 + 0.001 * i, -70.7) for i in range(5)]
        self.cat = Polilineas({"CD-1>CD-2": list(self.pts)}, "memoria")

    def test_tramo_conocido_devuelve_vertices(self):
        v = self.cat.vertices("CD-1", "CD-2", [0.0, 0.5, 1.0])
        self.assertIsNotNone(v)
        self.assertEqual(len(v), 3)
        self.assertEqual(self.cat.golpes_obs, 1)
        self.assertEqual(self.cat.golpes_malla, 0)

    def test_tramo_desconocido_devuelve_none_y_se_cuenta(self):
        self.assertIsNone(self.cat.vertices("CD-1", "CD-9", [0.0, 1.0]))
        self.assertEqual(self.cat.golpes_obs, 0)
        self.assertEqual(self.cat.golpes_malla, 1)

    def test_resumen_declarar_fraccion(self):
        self.cat.vertices("CD-1", "CD-2", [0.0, 1.0])
        self.cat.vertices("CD-1", "CD-9", [0.0, 1.0])
        r = self.cat.resumen()
        self.assertEqual(r["dibujos_observados"], 1)
        self.assertEqual(r["dibujos_de_malla"], 1)
        self.assertEqual(r["fraccion_observada"], 0.5)

    def test_la_curvatura_sobrevive_el_remuestreo(self):
        """Un camino en escuadra tiene que seguir girando despues de remuestrear."""
        angulo = [(-33.4, -70.7), (-33.4, -70.6), (-33.3, -70.6)]
        cat = Polilineas({"A>B": angulo}, "memoria")
        v = cat.vertices("A", "B", [0.25, 0.5, 0.75])
        def rumbo(a, b):
            return math.degrees(math.atan2(b[1] - a[1], b[0] - a[0])) % 360.0
        self.assertGreater(abs((rumbo(v[1], v[2]) - rumbo(v[0], v[1]) + 180) % 360 - 180), 20.0)


class PruebaCarga(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.pop("SOPTRALOC_POLILINEAS", None)

    def tearDown(self):
        os.environ.pop("SOPTRALOC_POLILINEAS", None)
        if self.old is not None:
            os.environ["SOPTRALOC_POLILINEAS"] = self.old
        self.tmp.cleanup()

    def _escribir(self, datos, nombre="poli.json"):
        p = os.path.join(self.tmp.name, nombre)
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(datos, fh)
        return p

    def test_sin_variable_es_apagado(self):
        self.assertIsNone(cargar_polilineas())

    def test_apunta_a_inexistente_falla(self):
        os.environ["SOPTRALOC_POLILINEAS"] = os.path.join(self.tmp.name, "nadie.json")
        with self.assertRaises(FileNotFoundError):
            cargar_polilineas()

    def test_json_roto_falla(self):
        p = os.path.join(self.tmp.name, "roto.json")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write('{"tramos": ')
        with self.assertRaises(ValueError):
            cargar_polilineas(p)

    def test_sin_tramos_falla(self):
        with self.assertRaises(ValueError):
            cargar_polilineas(self._escribir({"tramos": {}}))

    def test_coordenada_fuera_de_rango_falla(self):
        d = _json_ok([[999.0, -70.7], [999.0, -70.6], [999.0, -70.5]])
        with self.assertRaises(ValueError):
            cargar_polilineas(self._escribir(d))

    def test_pocos_puntos_falla(self):
        d = _json_ok([[-33.4, -70.7], [-33.4, -70.6]])
        with self.assertRaises(ValueError):
            cargar_polilineas(self._escribir(d))

    def test_clave_sin_flecha_falla(self):
        with self.assertRaises(ValueError):
            cargar_polilineas(self._escribir(
                {"tramos": {"CD-1CD-2": {"puntos": [[-33.4, -70.7]] * 3}}}))

    def test_catalogo_valido_carga(self):
        p = self._escribir(_json_ok([[-33.4, -70.7], [-33.4, -70.6], [-33.4, -70.5]]))
        os.environ["SOPTRALOC_POLILINEAS"] = p
        cat = cargar_polilineas()
        self.assertIsNotNone(cat)
        self.assertEqual(len(cat.tramos), 1)


class PruebaMundoInmune(unittest.TestCase):
    """La polilínea no puede cambiar CUANDO se llega, solo POR DONDE se pasa."""

    def test_perfil_de_tiempo_identico(self):
        from sim.radar import _Geometria

        celdas = [(0.0, 400.0), (400.0, 900.0), (900.0, 1500.0)]
        vel = (60_000.0 / 3600.0, 40_000.0 / 3600.0, 70_000.0 / 3600.0)  # m/min
        inicio = [i for i, _ in celdas]
        largo = [l for _, l in celdas]
        malla = _Geometria("campo", [(-33.4, -70.7), (-33.4, -70.6), (-33.4, -70.5), (-33.4, -70.5)],
                           [i + l / 2.0 for i, l in celdas] + [1500.0], inicio, largo, vel)
        # misma firma de argumentos pero con vertices torcidos (una polilinea observada)
        torcido = _Geometria("traza", [(-33.4, -70.7), (-33.45, -70.62), (-33.38, -70.55), (-33.4, -70.5)],
                             [i + l / 2.0 for i, l in celdas] + [1500.0], inicio, largo, vel)
        self.assertAlmostEqual(malla.t_total, torcido.t_total, places=12)
        self.assertEqual(malla.cum_t, torcido.cum_t)
        self.assertEqual(malla.dist_total_m, torcido.dist_total_m)
        # ... y aun asi la posicion difiere: eso es justo lo que se busca
        self.assertNotEqual(malla.pos(malla.t_total / 2.0)[:2], torcido.pos(torcido.t_total / 2.0)[:2])


if __name__ == "__main__":
    unittest.main()
