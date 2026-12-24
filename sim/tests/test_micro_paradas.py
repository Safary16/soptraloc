"""Tests del perfil de micro-paradas (`sim/micro_paradas.py`) y su efecto sobre el radar.

Lo que hay que garantizar, en el orden en que importa:

1. **Apagada por defecto.** Sin `SOPTRALOC_MICRO_PARADAS` no hay perfil y el radar es el de siempre.
   Encender esto cambia el mundo compartido: solo se enciende apuntando un archivo, anunciado.
2. **No mueve el mundo.** Las llegadas y el veredicto del evaluador (`n_en_ventana`) tienen que ser
   IDÉNTICOS con la feature encendida y apagada con la misma semilla: el perfil se recorta DENTRO
   del tramo, no le suma tiempo. Si este test falla, se tocaron las ventanas: mal.
3. **Sí cambia la observación.** Con la feature encendida aparecen puntos con velocidad 0 dentro de
   una fase de movimiento (un semaforo), cosa que antes no existia.
4. **Determinismo puro.** Misma semilla y misma clave -> el mismo perfil, sin flujo secuencial.
5. **Limites fisicos declarados.** Las paradas caen dentro del tramo y nunca superan la fraccion
   tope del tiempo.

Higiene: datos sinteticos, clave de test, directorio temporal y tabla sintetica propia. Nada lee
datos reales ni `~/.config`.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Dict, Optional, Tuple

from sim import anon_bridge, micro_paradas
from sim.config import SimConfig
from sim.data import Topologia, cargar_datos
from sim.engine import Engine
from sim.micro_paradas import (ENV_MICRO, KM_MINIMO, MicroParadas, avance_movimiento,
                               avance_reescalado,
                               cargar_desde_entorno)
from sim.policies import GreedyBaselinePolicy
from sim.predictors import TablaMedianasPredictor
from sim.radar import RadarDelDia
from sim.rng import KeyedRNG
from sim.scenarios import generar_mundo
from sim.synthetic import escribir_datos_sinteticos

SEED = 20261220
_CLAVE_TEST = "clave-solo-tests-micro-paradas-no-es-la-real"

# Tabla sintetica: 4 duraciones de parada y 3 piernas reales pareadas (0/2/6 paradas en
# piernas de 2/10/40 minutos de duracion).
TABLA_SINT = {
    "version": 1,
    "muestra": {"camiones": 3, "camiones_dia": 9, "puntos": 12345},
    "cortes": {"micro_max_min": 3.0, "cola_larga_min": 240.0},
    "cadencia_mediana_s": 13.0,
    "duraciones_min": [0.3, 0.6, 1.0, 2.0],
    "ventana_por_pierna": [2.0, 10.0, 40.0],
    "km_por_pierna": [1.0, 8.0, 40.0],
    "n_micro_por_pierna": [0, 2, 6],
    "fraccion_parado_p95": 0.414,
}

# Version 2 = la que SIEDE encender el mundo por defecto. El numero no es cosmético: Safari pauso
# el default-ON mientras el perfil del campo viniera del pool MIXTO (v1). Ver `cargar_desde_entorno`.
TABLA_SINT_V2 = {**TABLA_SINT, "version": 2, "fuente": "pool_b_sintetico"}


def _escribir_tabla(directorio: Path) -> Path:
    directorio.mkdir(parents=True, exist_ok=True)
    ruta = directorio / "micro_paradas_sim.json"
    ruta.write_text(json.dumps(TABLA_SINT), encoding="utf-8")
    return ruta


def _grilla_coords(topo: Topologia) -> Dict[str, Tuple[float, float]]:
    return {info.pseudo: (-33.0 - 0.05 * k, -70.6 + 0.017 * k)
            for k, (_nodo, info) in enumerate(sorted(topo.nodos.items()))}


def _tabla(cuentas=(0, 2, 6), ventanas=(2.0, 10.0, 40.0)) -> MicroParadas:
    datos = dict(TABLA_SINT)
    datos["n_micro_por_pierna"] = list(cuentas)
    datos["ventana_por_pierna"] = list(ventanas)
    datos["km_por_pierna"] = [8.0] * len(ventanas)
    return MicroParadas(datos, "tabla-en-memoria")


class _Montaje(unittest.TestCase):
    """Corre un dia sintetico completo con el radar, con la feature apagada o encendida."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="micro_paradas_")
        cls._prev = {k: os.environ.get(k) for k in (anon_bridge.ENV_SECRET,
                                                    anon_bridge.ENV_PRIVATE_DIR, ENV_MICRO,
                                                    "SOPTRALOC_CAMPO_DIR")}
        os.environ[anon_bridge.ENV_SECRET] = _CLAVE_TEST
        os.environ[anon_bridge.ENV_PRIVATE_DIR] = str(Path(cls._tmp.name) / "privado")
        # El perfil ahora puede caer al directorio de campo por defecto. Un test de mundo NO puede
        # depender de que quien corre la suite tenga SOPTRALOC_CAMPO_DIR exportado: se aísla.
        os.environ.pop("SOPTRALOC_CAMPO_DIR", None)
        sint = escribir_datos_sinteticos(Path(cls._tmp.name) / "datos")
        cls.datos = cargar_datos(sint["dir"])
        cls.coords = _grilla_coords(cls.datos.topologia)
        cls.tabla = _escribir_tabla(Path(cls._tmp.name) / "micro")

    @classmethod
    def tearDownClass(cls) -> None:
        for clave, previo in cls._prev.items():
            if previo is None:
                os.environ.pop(clave, None)
            else:
                os.environ[clave] = previo
        cls._tmp.cleanup()

    def _correr(self, *, con_micro: bool):
        os.environ.pop(ENV_MICRO, None)
        if con_micro:
            os.environ[ENV_MICRO] = str(self.tabla)
        mundo = generar_mundo(self.datos, SEED, "normal", SimConfig())
        engine = Engine(mundo, GreedyBaselinePolicy(), TablaMedianasPredictor(self.datos),
                        cfg=SimConfig())
        radar = RadarDelDia(engine, cadencia_por_camion={}, paso_s=60, coords=self.coords)
        resultado = engine.run()
        try:
            observaciones = list(radar.tick_desde(0.0))
        finally:
            radar.desmontar()
        return resultado, observaciones, radar


class PruebaTabla(_Montaje):
    """La feature esta APAGADA salvo que se le apunte un archivo, y ese archivo es exigente."""

    def test_sin_variable_no_carga_nada(self):
        os.environ.pop(ENV_MICRO, None)
        self.assertIsNone(cargar_desde_entorno())

    def test_apuntar_a_un_archivo_inexistente_es_error(self):
        anterior = os.environ.get(ENV_MICRO)
        os.environ[ENV_MICRO] = str(Path(self.tabla).parent / "no-existe.json")
        try:
            with self.assertRaises(FileNotFoundError):
                cargar_desde_entorno()
        finally:
            self._restaurar(anterior)

    def test_no_deja_apuntar_dentro_del_repo(self):
        dentro = anon_bridge.REPO_ROOT / "micro_paradas_sim.json"
        anterior = os.environ.get(ENV_MICRO)
        os.environ[ENV_MICRO] = str(dentro)
        try:
            with self.assertRaises(RuntimeError):
                cargar_desde_entorno()
        finally:
            self._restaurar(anterior)

    def test_tabla_incompleta_es_error_claro(self):
        datos = dict(TABLA_SINT)
        datos["n_micro_por_pierna"] = []
        with self.assertRaises(ValueError):
            MicroParadas(datos, "tabla-rota")

    @staticmethod
    def _restaurar(previo: Optional[str]) -> None:
        if previo is None:
            os.environ.pop(ENV_MICRO, None)
        else:
            os.environ[ENV_MICRO] = previo


class PruebaPerfil(unittest.TestCase):
    """El perfil es puro, cabe dentro del tramo y respeta los limites declarados."""

    def setUp(self) -> None:
        self.tabla = _tabla()
        self.rng = KeyedRNG(SEED)

    def test_misma_clave_mismo_perfil(self):
        a = self.tabla.perfil(self.rng, ("T01", 100.0, "HUB", "N7"), 60.0, 25_000.0)
        b = self.tabla.perfil(self.rng, ("T01", 100.0, "HUB", "N7"), 60.0, 25_000.0)
        self.assertTrue(a, "una pierna de 60 min deberia traer las 6 paradas de su gema real")
        self.assertEqual(a, b)

    def test_dentro_del_tramo_y_bajo_el_tope(self):
        dur, metros = 45.0, 30_000.0
        perfil = self.tabla.perfil(self.rng, ("T02", 10.0, "HUB", "N3"), dur, metros)
        self.assertTrue(perfil)
        previo_fin = 0.0
        parado = 0.0
        for ini, fin in perfil:
            self.assertGreaterEqual(ini, previo_fin - 1e-9)
            self.assertGreater(fin, ini)
            previo_fin = fin
            parado += fin - ini
        self.assertLessEqual(previo_fin, dur + 1e-9)
        self.assertLessEqual(parado, self.tabla.fraccion_max * dur + 1e-9)

    def test_tramo_de_patio_no_tiene_perfil(self):
        for metros in (0.0, KM_MINIMO * 1000.0 * 0.5):
            self.assertEqual(self.tabla.perfil(self.rng, ("T03", 1.0, "A", "B"), 30.0, metros), ())
        # y un tramo real corto tampoco cobra paradas si la muestra no las pide
        self.assertEqual(_tabla(cuentas=(0, 0, 0)).perfil(
            self.rng, ("T04", 1.0, "HUB", "N9"), 40.0, 20_000.0), ())

    def test_se_pareja_por_duracion_no_por_kilometraje(self):
        """Una pierna corta del sim se parece a una real corta: casi nunca para.

        Es la correccion de la primera version, que emparejaba por km y reescalaba: llenaba de
        semaforos tramos de 3 minutos y subia la quietud del sim por encima de la realidad.
        """
        corta = self.tabla.perfil(self.rng, ("T05", 5.0, "HUB", "N2"), 2.5, 8_000.0)
        larga = self.tabla.perfil(self.rng, ("T05", 5.0, "HUB", "N2"), 40.0, 8_000.0)
        self.assertEqual(corta, (), "la gema de 2 min no tiene paradas observadas")
        self.assertGreater(len(larga), 0)


class PruebaAvance(unittest.TestCase):
    """La traduccion tiempo -> tiempo conduciendo, que es lo que congela la posicion."""

    def test_sin_perfil_es_identidad(self):
        self.assertEqual(avance_movimiento(7.5, ()), (7.5, False))

    def test_dentro_de_la_parada_no_avanza(self):
        perfil = ((2.0, 5.0), (8.0, 9.0))
        self.assertEqual(avance_movimiento(1.0, perfil), (1.0, False))
        self.assertEqual(avance_movimiento(3.0, perfil), (2.0, True))
        self.assertEqual(avance_movimiento(4.9, perfil), (2.0, True))
        self.assertEqual(avance_movimiento(6.0, perfil), (3.0, False))
        self.assertEqual(avance_movimiento(8.5, perfil), (5.0, True))
        mov, parado = avance_movimiento(12.0, perfil)
        self.assertFalse(parado)
        self.assertAlmostEqual(mov, 12.0 - 4.0)  # 4 min parados en total


class PruebaEfectoEnElMundo(_Montaje):
    """El coraz del pacto: cambia la observacion, NO cambia el mundo ni el veredicto."""

    @staticmethod
    def _quietos_gps(observaciones) -> int:
        """Fijos DENTRO de una fase de movimiento con velocidad 0: los semaforos que el radar ve."""
        return sum(1 for obs in observaciones for p in obs.puntos
                   if p.encendido and p.velocidad_kmh == 0.0)

    @staticmethod
    def _movimientos(observaciones) -> int:
        return sum(1 for obs in observaciones for p in obs.puntos
                   if p.encendido and p.velocidad_kmh > 0.0)

    def test_mismo_veredicto_y_mas_paradas_vistas(self):
        sin, obs_sin, radar_sin = self._correr(con_micro=False)
        con, obs_con, radar_con = self._correr(con_micro=True)

        self.assertIsNone(radar_sin._micro)
        self.assertIsNotNone(radar_con._micro)

        for clave in ("n_en_ventana", "n_servicios", "n_llegadas"):
            self.assertEqual(sin["metricas"].get(clave), con["metricas"].get(clave),
                             f"la feature movio {clave}: el mundo no deberia cambiar")

        resumen = radar_con.resumen_micro_paradas()
        self.assertTrue(resumen, "con la feature prendida deberia reportar paradas por camion")
        self.assertTrue(all(v["n_paradas"] > 0 and v["min_parados"] > 0 for v in resumen.values()))
        self.assertEqual(radar_sin.resumen_micro_paradas(), {})

        quietos_sin, quietos_con = self._quietos_gps(obs_sin), self._quietos_gps(obs_con)
        mov_sin, mov_con = self._movimientos(obs_sin), self._movimientos(obs_con)
        self.assertGreater(quietos_con, quietos_sin,
                           "no aparecieron paradas dentro del movimiento")
        self.assertLess(mov_con, mov_sin, "el tiempo de movimiento deberia bajar, no subir")


class PruebaReescalado(unittest.TestCase):
    """Invariantes geometricas del reescalado (el bug de los 8,85 km de corto).

    Con la feature encendida, 4 tests de `test_radar.py` rompieron: el camion se quedaba corto en el
    destino y saltaba al punto de dwell. Aqui quedan atadas las propiedades que lo impiden.
    """

    TABLA = {
        "duraciones_min": [0.5, 1.0, 2.0],
        "n_micro_por_pierna": [3, 5, 8],
        "ventana_por_pierna": [5.0, 20.0, 60.0],
        "km_por_pierna": [2.0, 10.0, 40.0],
        "fraccion_parado_p95": 0.414,
    }

    def setUp(self) -> None:
        self.tabla = MicroParadas(dict(self.TABLA), fuente="test")
        self.rng = KeyedRNG(20261220)
        self.dur = 30.0
        self.perfil = self.tabla.perfil(self.rng, ("T01", 0.0, "A", "B"), self.dur, 20000.0)

    def test_hay_perfil_para_probar(self):
        self.assertTrue(self.perfil, "el perfil sinteticodeberia dar paradas")

    def test_termina_exacto_en_el_destino(self):
        tau, parado = avance_reescalado(self.dur, self.perfil, self.dur)
        self.assertAlmostEqual(tau, self.dur, delta=1e-9)
        self.assertFalse(parado)

    def test_monotono_y_acotado(self):
        paso = self.dur / 200.0
        previo = -1.0
        for k in range(201):
            t = k * paso
            tau, _p = avance_reescalado(t, self.perfil, self.dur)
            self.assertGreaterEqual(tau, 0.0)
            self.assertLessEqual(tau, self.dur + 1e-9)
            self.assertGreaterEqual(tau, previo - 1e-9, f"retroceso en t={t}")
            previo = tau

    def test_dentro_de_parada_la_posicion_no_avanza(self):
        ini, fin = self.perfil[0]
        a, parado_a = avance_reescalado(ini, self.perfil, self.dur)
        b, parado_b = avance_reescalado((ini + fin) / 2.0, self.perfil, self.dur)
        self.assertAlmostEqual(a, b, delta=1e-9)
        self.assertTrue(parado_b)
        self.assertFalse(parado_a)

    def test_la_parada_no_retrasa_llegada_pero_sube_velocidad(self):
        """Sin micro: el tramo recorre D en dur. Con micro: recorre D en menos tiempo conducido,
        o sea mas rapido mientras avanza, y termina en el mismo punto."""
        mov_final, _ = avance_movimiento(self.dur, self.perfil)
        self.assertLess(mov_final, self.dur, "debe haber tiempo parado dentro del tramo")
        parado_total = sum(max(min(f, self.dur) - min(i, self.dur), 0.0) for i, f in self.perfil)
        self.assertAlmostEqual(mov_final, self.dur - parado_total, delta=1e-9)

    def test_sin_perfil_es_identidad_acotada(self):
        self.assertEqual(avance_reescalado(7.0, (), 10.0), (7.0, False))
        self.assertEqual(avance_reescalado(12.0, (), 10.0), (10.0, False))

    def test_duracion_cero_no_explota(self):
        self.assertEqual(avance_reescalado(0.0, self.perfil, 0.0), (0.0, False))


class TestEnvInvalidaFallaFuerte(_Montaje):
    """Condición (a) de Safari (20-12): si la variable está puesta, el archivo es LEY.

    El "modo apagado" existe solo cuando `SOPTRALOC_MICRO_PARADAS` no está. Si está y el archivo
    falta, está corrupto, o pide cosas físicamente absurdas, el simulador NO arranca. Importa
    porque una tabla degradada que se silencia a "sin micro-paradas" cambia el mundo de
    entrenamiento sin que nadie lo anuncie: exactamente el fallo que el evaluador quiere ver
    pasar rojo en CI, no en un informe tres semanas después.

    Todos los archivos se escriben FUERA del repo (directorito temporal): dentro del repo publico
    el cargador los rechaza a proposito.
    """

    def setUp(self):
        micro_paradas._CACHE.clear()
        self._dir = Path(tempfile.mkdtemp(prefix="micro-paradas-test-"))
        self.addCleanup(micro_paradas._CACHE.clear)
        self.addCleanup(shutil.rmtree, self._dir, True)
        self._env_previo = os.environ.get(ENV_MICRO)
        self._campo_previo = os.environ.get("SOPTRALOC_CAMPO_DIR")
        os.environ.pop("SOPTRALOC_CAMPO_DIR", None)   # el fallback de campo se prueba a proposito
        self.addCleanup(self._restaurar_env)

    def _restaurar_env(self):
        for var, previo in ((ENV_MICRO, self._env_previo),
                            ("SOPTRALOC_CAMPO_DIR", self._campo_previo)):
            if previo is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = previo

    def _ruta(self, contenido: str, nombre: str = "tabla.json") -> Path:
        ruta = self._dir / nombre
        ruta.write_text(contenido, encoding="utf-8")
        os.environ[ENV_MICRO] = str(ruta)
        return ruta

    def _mutada(self, datos: dict, nombre: str) -> Path:
        return self._ruta(json.dumps(datos), nombre)

    def _sin(self, nombre: str, clave: str) -> dict:
        datos = dict(TABLA_SINT)
        datos.pop(clave)
        return self._mutada(datos, nombre)

    # ------------------------------------------------------------------- el apagado legitimo
    def test_sin_variable_ni_campo_si_hay_apagado_licito(self):
        """Sin variable y sin directorio de campo, `None` es correcto: no confundir 'no probé' con 'falló'."""
        os.environ.pop(ENV_MICRO, None)
        os.environ.pop("SOPTRALOC_CAMPO_DIR", None)
        self.assertIsNone(cargar_desde_entorno())

    # ------------------------------------------------------- el encendido por defecto (Safari 20-12)
    def test_sin_variable_pero_con_campo_se_enciende(self):
        """Sin `SOPTRALOC_MICRO_PARADAS`, un perfil **version 2** del campo encibe la feature.

        Es el encendido por defecto que autoriz Safari, ahora con el candado de version que el mismo
        puso (buzon 22:16, punto 8). Dos cosas a revisar: que cargue sin exportar la ruta, y que el
        archivo venga del directorio privado (no del repo).
        """
        campo = self._dir / "campo_privado"
        campo.mkdir(parents=True)
        (campo / micro_paradas.ARCHIVO).write_text(json.dumps(TABLA_SINT_V2), encoding="utf-8")
        os.environ.pop(ENV_MICRO, None)
        os.environ["SOPTRALOC_CAMPO_DIR"] = str(campo)
        tabla = cargar_desde_entorno()
        self.assertIsNotNone(tabla)
        self.assertIn("campo_privado", tabla.fuente)
        self.assertGreaterEqual(tabla.version, 2)
        self.assertEqual(tabla.fuente_de_datos(), "pool_b_sintetico")

    def test_version_1_por_defecto_esta_pausada(self):
        """Safari (22:16, punto 8): perfil v1 = pool MIXTO rechazado -> el default-ON NO lo carga.

        No basta con que cargue y "ya lo miramos": el mundo de entrenamiento no puede encenderse
        con un pool que el dueno del carril rechazo. Y tiene que decirlo por stderr, no callarse.
        """
        campo = self._dir / "campo_v1"
        campo.mkdir(parents=True)
        (campo / micro_paradas.ARCHIVO).write_text(json.dumps(TABLA_SINT), encoding="utf-8")
        os.environ.pop(ENV_MICRO, None)
        os.environ["SOPTRALOC_CAMPO_DIR"] = str(campo)
        import io
        import contextlib
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            tabla = cargar_desde_entorno()
        self.assertIsNone(tabla)
        self.assertIn("PAUSADO", err.getvalue())

    def test_version_1_explicita_si_carga(self):
        """La pausa es sobre el DEFAULT, no sobre la feature: una ruta explcita es un experimento declarado."""
        ruta = self._dir / "v1_depurada.json"
        ruta.write_text(json.dumps(TABLA_SINT), encoding="utf-8")
        os.environ[ENV_MICRO] = str(ruta)
        tabla = cargar_desde_entorno()
        self.assertIsNotNone(tabla)
        self.assertEqual(tabla.version, 1)

    def test_version_distinta_de_2_explicita_avisa_greppable(self):
        """Dictamen 15 (4a): la regla es UNICA para los dos caminos.

        El explcito puede cargar un perfil fuera del contrato v2 (lo pidi el dueo de la ruta) pero
        NO puede pasar sin aviso: el pool v1 es el MIXTO que rechazo el carril. Sin este aviso, la
        nica seal estaba en el camino default, que es el que la pausa ya cubre: avisaba donde no
        hacia falta y callaba donde s.
        """
        ruta = self._dir / "v1_aviso.json"
        ruta.write_text(json.dumps(TABLA_SINT), encoding="utf-8")
        os.environ[ENV_MICRO] = str(ruta)
        import io
        import contextlib
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            tabla = cargar_desde_entorno()
        self.assertIsNotNone(tabla)
        self.assertEqual(tabla.version, 1)
        self.assertIn("AVISO MICRO_VERSION", err.getvalue())

    def test_version_2_explicita_no_avisa(self):
        """Un perfil dentro del contrato no ensucia el log: el aviso es por excepcin, no un saludo."""
        ruta = self._dir / "v2_ok.json"
        datos = dict(TABLA_SINT)
        datos["version"] = 2
        ruta.write_text(json.dumps(datos), encoding="utf-8")
        os.environ[ENV_MICRO] = str(ruta)
        import io
        import contextlib
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            tabla = cargar_desde_entorno()
        self.assertIsNotNone(tabla)
        self.assertEqual(tabla.version, 2)
        self.assertNotIn("AVISO MICRO_VERSION", err.getvalue())

    def test_campo_sin_archivo_no_inventa(self):
        """Directorio de campo sin perfil = apagado. La ausencia NO es un error."""
        campo = self._dir / "campo_vacio"
        campo.mkdir(parents=True)
        os.environ.pop(ENV_MICRO, None)
        os.environ["SOPTRALOC_CAMPO_DIR"] = str(campo)
        self.assertIsNone(cargar_desde_entorno())

    def test_perfil_invalido_en_campo_tambien_rebienta(self):
        """El camino por defecto no es un camino blando: misma validacin dura."""
        campo = self._dir / "campo_malo"
        campo.mkdir(parents=True)
        datos = dict(TABLA_SINT)
        datos["duraciones_min"] = [0.3, 900.0]
        (campo / micro_paradas.ARCHIVO).write_text(json.dumps(datos), encoding="utf-8")
        os.environ.pop(ENV_MICRO, None)
        os.environ["SOPTRALOC_CAMPO_DIR"] = str(campo)
        with self.assertRaises(ValueError):
            cargar_desde_entorno()

    def test_la_variable_manda_sobre_el_campo(self):
        """Con las dos cosas puestas, gana la ruta explcita (y el campo puede estar podrido)."""
        campo = self._dir / "campo_malo2"
        campo.mkdir(parents=True)
        podrido = dict(TABLA_SINT)
        podrido["duraciones_min"] = [0.3, 900.0]
        (campo / micro_paradas.ARCHIVO).write_text(json.dumps(podrido), encoding="utf-8")
        buena = self._dir / "buena.json"
        buena.write_text(json.dumps(TABLA_SINT), encoding="utf-8")
        os.environ[ENV_MICRO] = str(buena)
        os.environ["SOPTRALOC_CAMPO_DIR"] = str(campo)
        self.assertIsNotNone(cargar_desde_entorno())

    def test_tabla_valida_carga(self):
        """El contrapeso: una tabla sana tiene que cargar. Si todo reviente, este es el que avisa."""
        self._ruta(json.dumps(TABLA_SINT), "sana.json")
        tabla = cargar_desde_entorno()
        self.assertIsNotNone(tabla)
        self.assertEqual(len(tabla.duraciones), len(TABLA_SINT["duraciones_min"]))

    # --------------------------------------------------------------- formas de estar inválida
    def test_archivo_inexistente_no_se_apaga(self):
        os.environ[ENV_MICRO] = str(self._dir / "no-esta-aqui.json")
        with self.assertRaises(FileNotFoundError):
            cargar_desde_entorno()

    def test_json_corrupto_no_se_apaga(self):
        self._ruta("{ esto no es json", "corrupto.json")
        with self.assertRaises(ValueError):
            cargar_desde_entorno()

    def test_dentro_del_repo_se_rechaza(self):
        """Un perfil de datos reales dentro del repo publico es un incidente, no una config."""
        dentro = Path(__file__).resolve().parent.parent / "_tabla_provisoria_test.json"
        dentro.write_text(json.dumps(TABLA_SINT), encoding="utf-8")
        os.environ[ENV_MICRO] = str(dentro)
        self.addCleanup(dentro.unlink, True)
        with self.assertRaises(RuntimeError):
            cargar_desde_entorno()

    def test_columna_faltante_falla(self):
        self._sin("sin_cuentas.json", "n_micro_por_pierna")
        with self.assertRaises(ValueError):
            cargar_desde_entorno()

    def test_longitudes_desalineadas_fallan(self):
        datos = dict(TABLA_SINT)
        datos["n_micro_por_pierna"] = [0, 2]
        self._mutada(datos, "desalineada.json")
        with self.assertRaises(ValueError):
            cargar_desde_entorno()

    def test_duracion_nan_falla(self):
        datos = dict(TABLA_SINT)
        datos["duraciones_min"] = [0.3, float("nan"), 1.0]
        self._mutada(datos, "nan.json")
        with self.assertRaises(ValueError):
            cargar_desde_entorno()

    def test_duracion_absurda_falla(self):
        """Media hora quieto en calle ya es dwell: si la tabla lo llama micro-parada, miente."""
        datos = dict(TABLA_SINT)
        datos["duraciones_min"] = [0.3, 45.0]
        self._mutada(datos, "duracion_absurda.json")
        with self.assertRaises(ValueError):
            cargar_desde_entorno()

    def test_duracion_bajo_ruido_falla(self):
        datos = dict(TABLA_SINT)
        datos["duraciones_min"] = [0.0005, 0.6]
        self._mutada(datos, "ruido.json")
        with self.assertRaises(ValueError):
            cargar_desde_entorno()

    def test_cuentas_absurdas_fallan(self):
        datos = dict(TABLA_SINT)
        datos["n_micro_por_pierna"] = [0, 2, 900]
        self._mutada(datos, "cuentas.json")
        with self.assertRaises(ValueError):
            cargar_desde_entorno()

    def test_ventana_no_positiva_falla(self):
        datos = dict(TABLA_SINT)
        datos["ventana_por_pierna"] = [0.0, 10.0, 40.0]
        self._mutada(datos, "ventana_cero.json")
        with self.assertRaises(ValueError):
            cargar_desde_entorno()

    def test_kilometraje_negativo_falla(self):
        datos = dict(TABLA_SINT)
        datos["km_por_pierna"] = [-1.0, 8.0, 40.0]
        self._mutada(datos, "km_neg.json")
        with self.assertRaises(ValueError):
            cargar_desde_entorno()

    def test_fraccion_fuera_de_rango_falla(self):
        datos = dict(TABLA_SINT)
        datos["fraccion_parado_p95"] = 1.7
        self._mutada(datos, "fraccion.json")
        with self.assertRaises(ValueError):
            cargar_desde_entorno()

    def test_el_radar_no_arranca_con_env_invalida(self):
        """Lo que de verdad importa: el consumidor no degrada a "radar sin paradas".

        `RadarDelDia` carga el perfil en su constructor. Si una tabla inválida terminara en un
        radar igual pero mudo, el entrenamiento seguiría corriendo con un mundo distinto del que
        cree estar usando: el veredicto del gate quedaría escrito sobre un mundo fantasma.
        """
        datos = dict(TABLA_SINT)
        datos["duraciones_min"] = [0.3, 90.0]
        self._mutada(datos, "radar_invalida.json")
        micro_paradas._CACHE.clear()
        mundo = generar_mundo(self.datos, SEED, "normal", SimConfig())
        engine = Engine(mundo, GreedyBaselinePolicy(), TablaMedianasPredictor(self.datos),
                        cfg=SimConfig())
        with self.assertRaises(ValueError):
            RadarDelDia(engine, cadencia_por_camion={}, paso_s=60, coords=self.coords)


class TestSyntheticContratoV2(unittest.TestCase):
    """El generador de CI (`sim.synthetic`) debe emitir el **contrato version 2** del campo.

    Por que importa (P1, Flaco 21-12): el artefacto vigente del campo es `version: 2` (pool B de
    trafico puro), y `cargar_desde_entorno` **pausa** el default-ON con `version < 2`. Con el generador
    en v1, el job `ci-campo-on-default` de Safari encendia la feature en el papel y la corria apagada:
    CI verde sobre un mundo que no es el de entrenamiento. Estos tests atan el generador al contrato.

    Ademas cuidan que lo sintetico sea del **orden** de lo observado: un perfil 40x mas denso que el
    campo haria que los tests ejercitaran un regimen que produccion nunca ve.
    """

    def setUp(self):
        micro_paradas._CACHE.clear()
        self._dir = Path(tempfile.mkdtemp(prefix="micro-synth-test-"))
        self.addCleanup(micro_paradas._CACHE.clear)
        self.addCleanup(shutil.rmtree, self._dir, True)
        self._env_previo = os.environ.get(ENV_MICRO)
        self._campo_previo = os.environ.get("SOPTRALOC_CAMPO_DIR")
        os.environ.pop(ENV_MICRO, None)
        os.environ.pop("SOPTRALOC_CAMPO_DIR", None)
        self.addCleanup(self._restaurar_env)

    def _restaurar_env(self):
        for var, previo in ((ENV_MICRO, self._env_previo),
                            ("SOPTRALOC_CAMPO_DIR", self._campo_previo)):
            if previo is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = previo

    def _datos(self, semilla: int = 7) -> dict:
        from sim.synthetic import escribir_micro_paradas_sinteticas
        ruta = escribir_micro_paradas_sinteticas(self._dir / f"s{semilla}", seed=semilla)
        return json.loads(ruta.read_text(encoding="utf-8"))

    def test_emite_version_2_con_las_claves_del_contrato(self):
        datos = self._datos()
        self.assertEqual(datos["version"], 2, "CI no puede generar un perfil que el default-ON pausa")
        for clave in ("cortes", "cadencia_mediana_s", "muestra", "duraciones_min",
                      "descartes_declarados", "ventana_por_pierna", "km_por_pierna",
                      "n_micro_por_pierna", "perfil_B", "perfil_B_completo_sin_cortes", "sha256_body"):
            self.assertIn(clave, datos, f"falta la clave del contrato v2: {clave}")
        # los cortes son el contrato: mismos nombres que el artefacto del campo
        self.assertEqual(
            set(datos["cortes"]),
            {"ruido_max_min", "micro_max_min", "cola_larga_min", "gap_max_s", "pierna_min_km",
             "ventana_predio_min", "hueco_corte_min"})
        self.assertEqual(len(datos["ventana_por_pierna"]), len(datos["km_por_pierna"]),
                         "el cargador exige cuentas == ventanas == km")
        self.assertEqual(len(datos["n_micro_por_pierna"]), len(datos["ventana_por_pierna"]))

    def test_sha256_body_se_puede_verificar(self):
        """`sha256_body` es la firma del cuerpo SIN ese campo: si no verifya, la trazabilidad miente."""
        import hashlib
        datos = self._datos()
        cuerpo = {k: v for k, v in datos.items() if k != "sha256_body"}
        esperado = hashlib.sha256(json.dumps(cuerpo, ensure_ascii=False).encode("utf-8")).hexdigest()
        self.assertEqual(esperado, datos["sha256_body"])

    def test_percentiles_declarados_coinciden_con_lo_sorteado(self):
        """`perfil_B` se calcula de las duraciones, no va pegado a mano (si diverge, el JSON miente)."""
        datos = self._datos()
        dur = sorted(float(x) for x in datos["duraciones_min"])
        self.assertEqual(datos["perfil_B"]["n"], len(dur))
        self.assertAlmostEqual(datos["perfil_B"]["mediana"], dur[len(dur) // 2], places=3)
        self.assertEqual(datos["perfil_B_completo_sin_cortes"]["n"], datos["muestra"]["pool_B"])
        n_desc = datos["descartes_declarados"]["debajo_del_piso_del_cargador"]["n"]
        self.assertEqual(datos["muestra"]["pool_B"], len(dur) + n_desc,
                         "las descartadas tienen que cuadrar con las brutales")

    def test_densidad_del_orden_del_campo(self):
        """Anclado al CONTRATO pool B v2 (dictamen 34): 0,152 paradas/pierna = 1,44 r/100 km."""
        datos = self._datos()
        cuentas = datos["n_micro_por_pierna"]
        media = sum(cuentas) / len(cuentas)
        self.assertTrue(0.05 <= media <= 0.30,
                        f"media sintetica {media:.3f} paradas/pierna fuera del contrato "
                        "(medida 0,152; banda de sanidad anti-10x)")
        self.assertGreater(sum(cuentas), 0, "un perfil sin ninguna parada no ejercita el codigo")
        med = sorted(float(x) for x in datos["duraciones_min"])[len(datos["duraciones_min"]) // 2]
        self.assertTrue(0.2 <= med <= 2.0, f"mediana sintetica fuera del orden del campo: {med}")

    def test_densidad_fiel_100km(self):
        """Blanco del contrato publicado por el propio sorteo: 1,44 ± 1,0 r/100 km."""
        datos = self._datos()
        r100 = datos["rachas_100km"]
        self.assertTrue(0.44 <= r100 <= 2.44,
                        f"rachas_100km {r100} fuera de la banda del contrato (1,44 ± 1,0)")
        self.assertEqual(datos["blanco_contrato"]["rachas_100km"], 1.44)

    def test_pierna_km_min_realista(self):
        """Relación km/min de las piernas = marginales MEDIDAS (p25/50/75 = 0,627/1,001/1,259).

        CORRECCIÓN de banda (dictamen 34 §3 venía [0,25; 0,73], y esa banda hubiera BLINDADO un
        error de unidades: la medición real del lomo es 1,001 km/min = 60 km/h, por encima del
        techo de esa banda). Medida > propuesta a ojo: la banda va anclada a los nudos medidos.
        """
        datos = self._datos()
        ventanas, kms = datos["ventana_por_pierna"], datos["km_por_pierna"]
        rel = sorted(k / max(v, 1e-9) for k, v in zip(kms, ventanas))
        med = rel[len(rel) // 2]
        self.assertTrue(0.60 <= med <= 1.35, f"km/min mediano {med:.3f} fuera de los nudos medidos")

    def test_misma_semilla_misma_firma(self):
        self.assertEqual(self._datos(11)["sha256_body"], self._datos(11)["sha256_body"])
        self.assertNotEqual(self._datos(11)["sha256_body"], self._datos(12)["sha256_body"])

    def test_el_default_del_campo_no_se_pausa_con_lo_sintetico(self):
        """El camino del job `ci-campo-on-default`: sin ruta explícita, desde CAMPO_DIR, enciende."""
        from sim.synthetic import ARCHIVO_MICRO_SINTETICO
        datos = self._datos()
        campo = self._dir / "campo_ci"
        campo.mkdir()
        (campo / micro_paradas.ARCHIVO).write_text(json.dumps(datos, ensure_ascii=False),
                                                   encoding="utf-8")
        self.assertEqual(ARCHIVO_MICRO_SINTETICO, micro_paradas.ARCHIVO,
                         "el generado de CI debe llamarse como lo busca el cargador")
        os.environ["SOPTRALOC_CAMPO_DIR"] = str(campo)
        micro_paradas._CACHE.clear()
        import io
        import contextlib
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            tabla = cargar_desde_entorno()
        self.assertIsNotNone(tabla, "el default-ON se pausó sobre el perfil de CI")
        self.assertNotIn("PAUSADO", err.getvalue())
        self.assertGreaterEqual(tabla.version, 2)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
