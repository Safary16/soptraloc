"""Tests del radar (sim/radar.py): observador crudo sobre el motor de un dia.

Dos clases:
* ``RadarPoolsTest`` — mundo sintetico SIN campo (truth=pools, coordenadas por
  parametro): corre en cualquier entorno (CI de Django incluida). Cubre los 6
  tests obligatorios de docs/ESPEC_RADAR.md sobre la geometria de interpolacion.
* ``RadarCampoTest`` — con campo sintetico (route_cells con celdas h3 reales
  generadas sobre coordenadas genericas de Santiago, sin datos de cliente) y
  truth=campo: cubre la geometria de celdas, el reescalado exacto a D y la
  cobertura enlace/interp. Requiere h3 + pyarrow (venv de ML); si faltan,
  SKIP con motivo explicito (no falso verde).

Higiene: clave de anon de TEST, directorio privado temporal, nada toca
``~/.config`` ni datos reales.
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import re
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from sim import anon_bridge
from sim.config import SimConfig
from sim.data import HUB, Topologia, cargar_datos
from sim.engine import Engine
from sim.policies import GreedyBaselinePolicy
from sim.predictors import TablaMedianasPredictor
from sim.radar import (CADENCIA_PASO_S, RadarDelDia, _CADENCIA_CUANTILES_S,
                       _cadencia_cuantil, _grilla_de_fijos)
from sim.scenarios import generar_mundo
from sim.synthetic import escribir_datos_sinteticos

SEED = 20261220
_EPS = 1e-9
_RE_CAMION = re.compile(r"^T\d{2,}$")
# El HUB se publica como BASE-<hash> (es el predio donde duerme la flota, no un punto de
# entrega). El hash es el mismo seudonimo de siempre: cambia el canasto, no la identidad.
_RE_PSEUDO = re.compile(r"^(CD|BASE)-[0-9a-f]{12}$")
_RE_SERVICIO = re.compile(r"^S\d{3,}$")

_CLAVE_TEST = "clave-solo-tests-radar-no-es-la-real"


def _haversine_km(lat1: float, lon1: float, lat2: float, lng2: float) -> float:
    """Formula independiente de la del radar: verificar sin reusar su codigo."""
    rad = math.pi / 180.0
    dp = (lat2 - lat1) * rad
    dl = (lng2 - lon1) * rad
    a = math.sin(dp / 2.0) ** 2 + math.cos(lat1 * rad) * math.cos(lat2 * rad) * math.sin(dl / 2.0) ** 2
    return 2.0 * 6371.0088 * math.asin(min(1.0, math.sqrt(a)))



def _perfil_no_uniforme_activo() -> bool:
    """Micro-paradas o campo de velocidades: cualquiera de las dos rompe la uniformidad del
    tramo, y los tests de velocidad instantanea uniforme tienen que saberlo.

    **Se pregunta al cargador, no al entorno.** Desde el 20-12 el perfil puede venir encendido por
    el directorio de campo (`SOPTRALOC_CAMPO_DIR`) sin que exista `SOPTRALOC_MICRO_PARADAS`; leer
    la variable devolviera `False` con el radar parado en medio del tramo y el test exigiria una
    velocidad uniforme que el mundo ya no produce. El cargador es la misma fuente de verdad que
    usó `RadarDelDia` al construirse.
    """
    return _micro_paradas_activo() or _campo_velocidades_activo()


def _fijar_perfil_micro(radar, tabla):
    """Cuelga un perfil de micro-paradas al radar, vaciando la cache por intervalo (`iv.micro` se
    muestrea una sola vez). Devuelve el perfil previo para RESTITUIR igual de limpio. (La primera
    version de este fix paso aislado y fallaba en suite: los intervalos ya venian cacheados con el
    perfil generico de los tests anteriores.)"""
    previa = radar._micro
    radar._micro = tabla
    for iv in radar._intervalos:
        iv.micro = None
    return previa


def _micro_paradas_activo() -> bool:
    """Solo la feature de micro-paradas. Distingue 'hay paradas que ver' de 'el perfil no es uniforme'.

    Con velocidades por campo ON y micro OFF el perfil tampoco es uniforme, pero NO hay ninguna
    parada que buscar: exigir paradas ahi seria un falso fallo de la suite.
    """
    from sim.micro_paradas import cargar_desde_entorno
    return cargar_desde_entorno() is not None


def _campo_velocidades_activo() -> bool:
    """Si el perfil viene de velocidades reales por celda, la forma del tramo NO es uniforme.

    Distingue dos casos que antes eran uno solo:
      - micro ON / campo OFF: todas las celdas del tramo comparten la misma velocidad latente, asi que
        el reescalado que paga la parada deja cada punto en movimiento por encima de la media de la
        ruta (ahi la desigualdad del test es valida);
      - campo ON: hay celdas genuinamente lentas y rapidas medidas en la calle. Un punto en movimiento
        PUEDE ir bajo la media de la ruta sin estar mal: lo que no puede es no llegar a tiempo. Por eso
        aca se exige avance y cierre en el minuto prometido, no la desigualdad.
    """
    from sim.velocidades import cargar_desde_entorno as cargar_vel
    return cargar_vel() is not None

def _grilla_coords(topo: Topologia) -> Dict[str, Tuple[float, float]]:
    """Grilla sintetica pseudo -> (lat, lng) para TODOS los nodos (sin PII)."""
    coords = {}
    for k, (nodo, info) in enumerate(sorted(topo.nodos.items())):
        coords[info.pseudo] = (-33.0 - 0.05 * k, -70.6 + 0.017 * k)
    return coords


def _escribir_campo(directorio: Path, topo: Topologia) -> Path:
    """Campo sintetico minimo: rutas hub->cada nodo con 4 celdas h3 REALES en linea,
    un supersegmento por ruta (mu global uniforme => perfil constante tras reescalar)."""
    import h3
    import pandas as pd

    directorio.mkdir(parents=True, exist_ok=True)
    (directorio / "field_config.json").write_text(json.dumps({
        "format_version": 1,
        "k": {"fine": 5.0, "15min": 10.0, "60min": 20.0, "cell": 30.0},
    }), encoding="utf-8")
    pd.DataFrame([{"slot": 32, "dow": 2, "w_n": 10.0, "stat_mean": 50.0, "stat_var": 200.0}]
                 ).to_parquet(directorio / "prior_global_time.parquet", index=False)
    dummy = [{"h3": f"celda-ajena-{i}", "dir": 1, "w_n": 5.0, "stat_mean": 40.0, "stat_var": 90.0}
             for i in range(2)]
    pd.DataFrame(dummy).to_parquet(directorio / "prior_cell_dir.parquet", index=False)
    pd.DataFrame([{k2: r[k2] for k2 in ("h3", "w_n", "stat_mean", "stat_var")} for r in dummy]
                 ).to_parquet(directorio / "prior_cell.parquet", index=False)
    pd.DataFrame([{**r, "hour": 8, "dow_type": 0} for r in dummy]
                 ).to_parquet(directorio / "prior_60min.parquet", index=False)
    pd.DataFrame([{**r, "slot": 32, "dow_type": 0} for r in dummy]
                 ).to_parquet(directorio / "prior_15min.parquet", index=False)
    pd.DataFrame([{**r, "slot": 32, "dow": 2} for r in dummy]
                 ).to_parquet(directorio / "observed_15min.parquet", index=False)

    hub_pseudo = topo.nodos[HUB].pseudo
    filas = []
    for k, (nodo, info) in enumerate(sorted(topo.nodos.items())):
        if nodo == HUB:
            continue
        lat0, lng0 = -33.0 - 0.05 * k, -70.6 + 0.017 * k
        for i in range(4):
            filas.append({
                "route_key": f"ROUTE_RADAR_{k:02d}",
                "origen_pseudo": hub_pseudo,
                "destino_pseudo": info.pseudo,
                "segment_seq": i,
                "supersegment_id": f"SS_RADAR_{k:02d}",
                "h3": h3.latlng_to_cell(lat0 + 0.01 * i, lng0, 8),
                "dir": 1,
                "distance_m": 1000.0,
            })
    pd.DataFrame(filas).to_parquet(directorio / "route_cells.parquet", index=False)
    return directorio


def _tiene_h3_y_pyarrow() -> Tuple[bool, str]:
    import importlib

    for modulo in ("h3", "pyarrow"):
        try:
            importlib.import_module(modulo)
        except ImportError as exc:
            return False, (
                f"{modulo} no disponible en este entorno ({exc}); "
                "correr con ~/.venvs/soptraloc-ml/bin/python"
            )
    return True, ""


class _BaseRadar(unittest.TestCase):
    """Montaje comun: datos sinteticos + env aislado + un dia corrido con radar."""

    radar: Optional[RadarDelDia] = None
    engine: Optional[Engine] = None
    _tmp: Optional[tempfile.TemporaryDirectory] = None
    _env_prev: Dict[str, Optional[str]] = {}

    @classmethod
    def _montar(cls, cfg: SimConfig, *, con_campo: bool, con_coords: bool,
                cadencia_medida: bool = False):
        cls._tmp = tempfile.TemporaryDirectory(prefix="radar_test_")
        cls._env_prev = {}
        cambios = {
            anon_bridge.ENV_SECRET: _CLAVE_TEST,
            anon_bridge.ENV_PRIVATE_DIR: str(Path(cls._tmp.name) / "privado"),
        }
        sint = escribir_datos_sinteticos(Path(cls._tmp.name) / "datos")
        cls.sensibles = sint["sensibles"]
        cls.datos = cargar_datos(sint["dir"])
        if con_campo:
            cambios["SOPTRALOC_CAMPO_DIR"] = str(_escribir_campo(Path(cls._tmp.name) / "campo",
                                                                 cls.datos.topologia))
        for clave, valor in cambios.items():
            cls._env_prev[clave] = os.environ.get(clave)
            os.environ[clave] = valor
        cls.mundo = generar_mundo(cls.datos, SEED, "normal", cfg)
        coords = _grilla_coords(cls.datos.topologia) if con_coords else None
        cls.engine = Engine(cls.mundo, GreedyBaselinePolicy(), TablaMedianasPredictor(cls.datos), cfg=cfg)
        cls.cadencias = {cam.id: (15 if i % 2 == 0 else 300)
                         for i, cam in enumerate(cls.mundo.camiones)}
        cls.n_camiones = len(cls.mundo.camiones)
        cls.radar = RadarDelDia(cls.engine, cadencia_por_camion={} if cadencia_medida else cls.cadencias,
                                paso_s=60, coords=coords)
        resultado = cls.engine.run()
        assert resultado["metricas"]["n_servicios"] > 0

    @classmethod
    def tearDownClass(cls):
        if cls.radar is not None:
            cls.radar.desmontar()
        for clave, previo in cls._env_prev.items():
            if previo is None:
                os.environ.pop(clave, None)
            else:
                os.environ[clave] = previo
        if cls._tmp is not None:
            cls._tmp.cleanup()

    def _serial(self, obs) -> str:
        return json.dumps(dataclasses.asdict(obs), sort_keys=True)


class RadarPoolsTest(_BaseRadar):
    """Los 6 tests obligatorios de la spec, sobre interpolacion (sin campo)."""

    @classmethod
    def setUpClass(cls):
        cls._montar(SimConfig(), con_campo=False, con_coords=True)

    # ---------------------------------------------------------------- 3. sin puntos ciegos
    def test_toda_la_flota_en_cada_tick(self):
        ids = {f"T{i:02d}" for i in range(1, self.n_camiones + 1)}
        n_ticks = 0
        for obs in self.radar.tick_desde(0.0):
            n_ticks += 1
            self.assertEqual(len(obs.puntos), self.n_camiones)
            self.assertEqual({p.camion for p in obs.puntos}, ids)
            for p in obs.puntos:
                self.assertLessEqual(p.t, obs.t + _EPS)  # el fijo nunca es del futuro
                self.assertTrue(math.isfinite(p.lat) and math.isfinite(p.lng))
                self.assertGreaterEqual(p.velocidad_kmh, 0.0)
                self.assertTrue(0.0 <= p.rumbo < 360.0)
                self.assertIn(p.origen_dato, ("campo", "interp"))
        self.assertGreater(n_ticks, 100)

    # ---------------------------------------------------------------- 2. camion quieto
    def test_camion_quieto_cero_velocidad_y_geocerca(self):
        quietos = []
        for obs in self.radar.tick_desde(0.0):
            quietos.extend((obs.t, p) for p in obs.puntos if not p.encendido)
        self.assertTrue(quietos)
        for _t, p in quietos:
            self.assertEqual(p.velocidad_kmh, 0.0)
            self.assertEqual(p.rumbo, 0.0)
            self.assertIsNotNone(p.geocerca)
            self.assertRegex(p.geocerca, _RE_PSEUDO)
        # quieto en el mismo nodo conserva la posicion EXACTA entre ticks
        por_camion = {}
        for _t, p in quietos:
            clave = (p.camion, p.geocerca)
            if clave in por_camion:
                prev = por_camion[clave]
                self.assertEqual((prev.lat, prev.lng), (p.lat, p.lng))
            por_camion[clave] = p

    # ---------------------------------------------------------------- 1. coherencia con el motor
    def test_arrival_en_exactamente_la_duracion_comprometida(self):
        coords = _grilla_coords(self.datos.topologia)
        cob = self.radar.cobertura()
        self.assertGreater(cob["n_intervalos_movimiento"], 0)
        for fila in cob["detalle"]:
            camion, destino, t0, t1 = fila["camion"], fila["destino"], fila["t0"], fila["t1"]
            self.assertGreater(t1 - t0, 0.0)
            lat_b, lng_b = coords[self.datos.topologia.nodos[destino].pseudo]
            p_fin = self.radar.punto_en(camion, t1 - 1e-6)
            self.assertLess(_haversine_km(p_fin.lat, p_fin.lng, lat_b, lng_b), 1e-4)
            p_previo = self.radar.punto_en(camion, t1 - 1.0)
            self.assertGreater(_haversine_km(p_previo.lat, p_previo.lng, lat_b, lng_b),
                               _haversine_km(p_fin.lat, p_fin.lng, lat_b, lng_b))

    def test_intervalos_calzan_con_la_contabilidad_del_motor(self):
        """t_inicio/llegada_cd del engine aparecen como extremos de intervalos del radar."""
        motor = self.engine
        cob = self.radar.cobertura()
        carrys = [f for f in cob["detalle"] if f["fase"] == "carry"]
        deads = [f for f in cob["detalle"] if f["fase"] == "deadhead"]
        self.assertTrue(carrys and deads)
        llegadas = {round(s.llegada_cd, 6) for s in motor.servicios if s.llegada_cd is not None}
        inicios = {round(s.t_inicio, 6) for s in motor.servicios if s.t_inicio is not None}
        self.assertTrue(any(f["t1"] in llegadas for f in carrys))
        self.assertTrue(any(f["t0"] in inicios for f in deads))

    def test_velocidad_interp_coherente_con_distancia_y_duracion(self):
        """v = distancia/(D/60): el tiempo acumulado del radar ES la D del motor.

        Con `SOPTRALOC_MICRO_PARADAS` encendida la velocidad INSTANTANEA ya no es uniforme dentro del
        tramo (ahi esta el sentido de la feature: semaforos y atascos). Lo que sigue siendo exacto es
        el promedio: el tramo recorre la misma distancia en la misma duracion, y eso lo prueban
        `test_arrival_en_exactamente_la_duracion_comprometida` y `test_continuidad_entre_ruta_y_dwell`
        (que siguen exigidos con la feature ON). El caso apagado sigue pidiendo igualdad exacta.
        """
        variado = _perfil_no_uniforme_activo()
        micro = _micro_paradas_activo()
        if micro:
            # COBERTURA EXPLÍCITA (doctrina del explícito + de bandas): el perfil genérico del
            # contrato sortea ~85 % de piernas SIN paradas (densidad honesta 0,152/pierna) y el
            # forzado 1-cada-3 que garantizaba este test se BORRÓ por ley (dictamen 35). El test
            # necesita VER paradas en SUS tramos: se le cuelga a su radar un perfil EXPLÍCITO con
            # cuentas/duraciones que cubren la pierna (fraccion_max 0,6 de tapa) y se RESTITUYE al
            # salir (addCleanup corre aunque falle): cobertura para el test, no mundo endulzado.
            from sim.micro_paradas import MicroParadas
            previa = _fijar_perfil_micro(self.radar, MicroParadas({
                "version": 2,
                "fuente": "test: perfil explicito de cobertura (cuentas garantizadas; no observacion)",
                "duraciones_min": [1.0, 2.0],
                "n_micro_por_pierna": [9, 9, 9],
                "ventana_por_pierna": [1.0, 15.0, 90.0],
                "km_por_pierna": [0.1, 1.5, 9.0],
                "muestra": {"sintetico": True, "camiones": 1},
                "cortes": {},
                "fraccion_parado_p95": 0.6,
            }, "(test-cobertura-micro)"))
            self.addCleanup(_fijar_perfil_micro, self.radar, previa)
        uniforme_por_celda = not _campo_velocidades_activo()
        coords = _grilla_coords(self.datos.topologia)
        cob = self.radar.cobertura()
        paradas_vistas = 0
        for fila in cob["detalle"]:
            pa = self.datos.topologia.nodos[fila["origen"]].pseudo
            pb = self.datos.topologia.nodos[fila["destino"]].pseudo
            dist_km = _haversine_km(*coords[pa], *coords[pb])
            v_esperada = dist_km / ((fila["t1"] - fila["t0"]) / 60.0)
            p_medio = self.radar.punto_en(fila["camion"], (fila["t0"] + fila["t1"]) / 2.0)
            if not variado:
                self.assertAlmostEqual(p_medio.velocidad_kmh, v_esperada, delta=1e-3,
                                       msg=f"{fila['camion']} {fila['fase']} "
                                           f"{fila['origen']}->{fila['destino']}")
            elif uniforme_por_celda:
                # parado (0) o moviendose MAS rapido que el promedio, nunca mas lento. Solo vale con
                # micro ON y campo OFF: ahi todas las celdas comparten velocidad y el reescalado que
                # paga la parada deja cada movido sobre la media.
                self.assertTrue(p_medio.velocidad_kmh == 0.0 or p_medio.velocidad_kmh >= v_esperada - 1e-3,
                                msg=f"{fila['camion']} {fila['fase']} v={p_medio.velocidad_kmh} "
                                    f"esperada>={v_esperada}")
            if micro:
                # la parada puede caer en cualquier parte del tramo: se barren varios tau, no solo el
                # medio (contar solo el punto medio hacia que el test dependa de donde cae la parada)
                for frac in (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9):
                    p = self.radar.punto_en(fila["camion"], fila["t0"] + frac * (fila["t1"] - fila["t0"]))
                    paradas_vistas += 1 if p.velocidad_kmh == 0.0 else 0
        if micro:
            self.assertGreater(paradas_vistas, 0, "con micro-paradas ON deberia haber paradas en el tramo")

    # ---------------------------------------------------------------- 4. determinismo
    def test_misma_semilla_radar_identico(self):
        mundo2 = generar_mundo(self.datos, SEED, "normal", SimConfig())
        engine2 = Engine(mundo2, GreedyBaselinePolicy(), TablaMedianasPredictor(self.datos))
        radar2 = RadarDelDia(engine2, cadencia_por_camion=self.cadencias, paso_s=60,
                             coords=_grilla_coords(self.datos.topologia))
        engine2.run()
        ticks1 = [self._serial(o) for o in self.radar.tick_desde(0.0)]
        ticks2 = [self._serial(o) for o in radar2.tick_desde(0.0)]
        self.assertEqual(ticks1, ticks2)
        radar2.desmontar()

    # ---------------------------------------------------------------- 5. cero nombres crudos
    def test_cero_nombres_crudos(self):
        stream = [self._serial(o) for o in self.radar.tick_desde(0.0)]
        joined = "\n".join(stream)
        for obs in self.radar.tick_desde(0.0):
            for p in obs.puntos:
                self.assertRegex(p.camion, _RE_CAMION)
                self.assertIn(p.origen_dato, ("campo", "interp"))
                if p.geocerca is not None:
                    self.assertRegex(p.geocerca, _RE_PSEUDO)
            for sid, _restante, _ventana in obs.promesas:
                self.assertRegex(sid, _RE_SERVICIO)
        for valor in self.sensibles:
            self.assertNotIn(valor, joined)

    # ---------------------------------------------------------------- 6. time-to-promise
    def test_promesas_presentes_para_cada_servicio_activo(self):
        motor = self.engine
        principales = [s for s in motor.servicios if s.parent is None]
        n_con_promesa = 0
        for obs in self.radar.tick_desde(0.0):
            esperados = {
                s.id for s in principales
                if s.creado_t <= obs.t + _EPS and (s.t_entrega is None or obs.t < s.t_entrega - _EPS)
            }
            vistos = {sid for sid, _r, _v in obs.promesas}
            self.assertEqual(vistos, esperados, f"t={obs.t}")
            for sid, restante, ventana in obs.promesas:
                self.assertAlmostEqual(restante, ventana[0] - obs.t, places=9)
                self.assertLess(ventana[0], ventana[1])
            n_con_promesa += len(obs.promesas)
        self.assertGreater(n_con_promesa, 0)

    # ---------------------------------------------------------------- cadencia heterogenea
    def test_cadencia_heterogenea_conserva_el_ultimo_fijo(self):
        for cid, cad_s in self.cadencias.items():
            cad = cad_s / 60.0
            for t_obs in (137.3, 512.7, 1023.9):
                obs = self.radar.en(t_obs)
                p = next(q for q in obs.puntos if q.camion == cid)
                t_fijo = math.floor(t_obs / cad + _EPS) * cad
                self.assertAlmostEqual(p.t, t_fijo, places=9, msg=f"{cid} en {t_obs}")
                exacto = self.radar.punto_en(cid, t_fijo)
                self.assertEqual((p.lat, p.lng, p.velocidad_kmh),
                                 (exacto.lat, exacto.lng, exacto.velocidad_kmh))


class RadarCampoTest(_BaseRadar):
    """Geometria de celdas + reescalado exacto (requiere h3 y pyarrow)."""

    @classmethod
    def setUpClass(cls):
        ok, motivo = _tiene_h3_y_pyarrow()
        if not ok:
            raise unittest.SkipTest(motivo)
        cls._montar(SimConfig(truth="campo"), con_campo=True, con_coords=False)

    def test_cobertura_enlace_e_interp(self):
        cob = self.radar.cobertura()
        self.assertGreater(cob["n_campo"], 0, "debe haber fases con enlace hub->nodo")
        # VARIACION DECLARADA (r20, P1/P2 — decision Safari 23-12): los pares no-hub sin enlace ya
        # NO se dibujan en recta inventada ("interp"). Con malla viva esos tramos son HUECO
        # DECLARADO (contrato del hueco: la pierna no existe en el dia, 0 km inventados). Lo que se
        # conserva del contrato original es que el DIA sigue teniendo ESAS fases (visibles en
        # `detalle`): solo cambia que su geometria se declara en vez de inventarse.
        self.assertGreater(cob["n_interp"] + cob["n_hueco_declarado"], 0,
                           "debe haber fases de pares no-hub sin enlace (recta de spec o hueco declarado)")
        self.assertEqual(cob["n_interp_sin_h3"], 0, "con h3 disponible ninguna fase con enlace cae a interp")
        for fila in cob["detalle"]:
            if fila["origen_dato"] == "campo":
                self.assertEqual(fila["n_celdas"], 4)
                self.assertAlmostEqual(fila["distancia_m"], 4000.0, places=3)

    def test_reescalado_exacto_a_la_duracion_del_motor(self):
        """Perfil uniforme (mu global, un latente por ruta): v_obs = L / (D/60) EXACTO.

        Con micro-paradas ON la instantanea no es uniforme, pero el **recorrido acumulado al cerrar el
        tramo** si es exacto: se exige llegar al destino en el minuto prometido (con 1e-4 km de
        tolerancia). El caso apagado sigue pidiendo igualdad exacta punto por punto.

        Con el campo de velocidades real ON se suma una segunda fuente de no-uniformidad, y es del
        mundo y no del reescalado: una celda medida puede ir bajo la media de la ruta. Ahi la
        desigualdad de velocidad instantanea no aplica (ver `_campo_velocidades_activo`); lo que se
        cobra igual es avanzar y cerrar en el minuto prometido, que es la promesa del motor.
        """
        variado = _perfil_no_uniforme_activo()
        uniforme_por_celda = not _campo_velocidades_activo()
        cob = self.radar.cobertura()
        revisados = 0
        for fila in cob["detalle"]:
            if fila["origen_dato"] != "campo":
                continue
            dur = fila["t1"] - fila["t0"]
            v_esperada = (fila["distancia_m"] / 1000.0) / (dur / 60.0)
            # donde aparca apenas cierra el tramo: el punto al que hay que llegar en el minuto t1
            p_quieto = self.radar.punto_en(fila["camion"], fila["t1"] + 0.5)
            distancia_restante: List[float] = []
            for tau in (dur / 4.0, dur / 2.0, 3.0 * dur / 4.0):
                p = self.radar.punto_en(fila["camion"], fila["t0"] + tau)
                distancia_restante.append(
                    _haversine_km(p.lat, p.lng, p_quieto.lat, p_quieto.lng))
                if not variado:
                    self.assertAlmostEqual(p.velocidad_kmh, v_esperada, delta=1e-3,
                                           msg=f"{fila['camion']} {fila['fase']} tau={tau}")
                elif uniforme_por_celda:
                    # Micro ON y campo OFF: todas las celdas del tramo comparten la misma velocidad
                    # latente, asi que el reescalado que paga la parada deja cada movido sobre la media.
                    self.assertTrue(p.velocidad_kmh == 0.0 or p.velocidad_kmh >= v_esperada - 1e-3,
                                    msg=f"{fila['camion']} {fila['fase']} tau={tau}")
            if variado:
                # Con velocidades por celda NO se puede cotizar la instantanea (hay celdas medidas mas
                # lentas que la media de la ruta), pero si se puede exigir lo que al motor le importa:
                # que el camion se acerca monotonicamente y cierra en el sitio prometido.
                self.assertLessEqual(distancia_restante[1], distancia_restante[0] + 1e-6,
                                     msg=f"{fila['camion']} {fila['fase']} retrocede a media ruta")
                self.assertLessEqual(distancia_restante[2], distancia_restante[1] + 1e-6,
                                     msg=f"{fila['camion']} {fila['fase']} retrocede sobre el final")
                # al cerrar el tramo hay que estar en el MISMO sitio que ocupa el dwell justo despues
                # (en esta clase la geometria sale de centros de celda, no de la grilla del test: la
                # comparacion contra la grilla daria un falso positivo de kilometros)
                p_fin = self.radar.punto_en(fila["camion"], fila["t1"] - 1e-6)
                self.assertLess(_haversine_km(p_fin.lat, p_fin.lng, p_quieto.lat, p_quieto.lng), 1e-6,
                                msg=f"{fila['camion']} no termina donde empieza su dwell")
            revisados += 1
        self.assertGreater(revisados, 0)

    def test_continuidad_entre_ruta_y_dwell(self):
        """Al terminar la fase de celdas, la posicion quieta siguiente es la MISMA."""
        cob = self.radar.cobertura()
        verificados = 0
        for fila in cob["detalle"]:
            if fila["origen_dato"] != "campo":
                continue
            p_llegada = self.radar.punto_en(fila["camion"], fila["t1"] - 1e-6)
            p_quieto = self.radar.punto_en(fila["camion"], fila["t1"] + 0.5)
            self.assertLess(_haversine_km(p_llegada.lat, p_llegada.lng, p_quieto.lat, p_quieto.lng), 1e-6)
            verificados += 1
            if verificados >= 5:
                break
        self.assertGreater(verificados, 0)

    def test_coordenadas_del_csv_cuando_falta_ancla_de_campo(self):
        """Nodo sin ancla de campo debe salir del CSV (camino del ~70 % de las fases reales).

        Aqui es donde el radar moria con `'NoneType' object is not callable`: el atributo de
        cache `_coords_csv` tapaba al metodo del mismo nombre.
        """
        radar = self.radar
        anclas = radar._anclas_del_campo()
        self.assertTrue(anclas, "el campo sintetico deberia dejar anclas")
        pseudo, coordenada = sorted(anclas.items())[0]
        nodo = next(k for k, v in self.datos.topologia.nodos.items() if v.pseudo == pseudo)

        csv = Path(self._tmp.name) / "coords.csv"
        csv.write_text(f"destino_pseudo,lat,lng\n{pseudo},-33.5,-70.6\n", encoding="utf-8")
        prev = os.environ.get("SOPTRALOC_RADAR_COORDS")
        os.environ["SOPTRALOC_RADAR_COORDS"] = str(csv)
        try:
            radar._coords_csv_cache = None
            anclas.pop(pseudo)                    # simulamos un nodo sin ancla (lo comun)
            got, fuente = radar._coords_de_nodo(nodo)
            self.assertEqual(fuente, "interp")
            self.assertEqual(got, (-33.5, -70.6))
        finally:
            if prev is None:
                os.environ.pop("SOPTRALOC_RADAR_COORDS", None)
            else:
                os.environ["SOPTRALOC_RADAR_COORDS"] = prev
            radar._anclas_campo = None            # dejo el montaje como estaba
            radar._coords_csv_cache = None

    def test_origen_dato_y_flota_completa(self):
        # VARIACION DECLARADA (r20, P1 feed-gap — decision Safari 23-12): con malla viva, los
        # tramos no dibujables NO generan ticks (feed-gap = caida real de señal), asi que durante un
        # hueco declarado la cinta puede traer menos camiones que la flota. Fuera del hueco y en modo
        # spec (sin malla) la flota completa emite igual que siempre: el contrato "sin puntos
        # ciegos" de la spec se valida en los 6 tests obligatorios sin-campo, intactos.
        n = 0
        for obs in self.radar.tick_desde(0.0):
            self.assertLessEqual(len(obs.puntos), self.n_camiones)
            for p in obs.puntos:
                self.assertIn(p.origen_dato, ("campo", "interp", "hueco_declarado", "traza"))
            n += 1
        self.assertGreater(n, 100)


class CadenciaMedidaTest(unittest.TestCase):
    """La cadencia por defecto sale de la distribucion MEDIDA del GPS, no de un paso fijo.

    Antes de esto el radar emitia cada 60 s para todos: la mediana real medida es 12 s y el
    94,8 % de los huecos reales dura <= 16 s. Este test fija ese suelo empirico.
    """

    def test_cuantiles_monotonicos_y_acotados(self):
        xs = [g for _q, g in _CADENCIA_CUANTILES_S]
        self.assertEqual(xs, sorted(xs))
        self.assertGreaterEqual(xs[0], 1.0)
        self.assertLessEqual(xs[-1], 320.0)

    def test_cuantil_extremos(self):
        self.assertAlmostEqual(_cadencia_cuantil(0.0), 1.0, places=6)
        self.assertAlmostEqual(_cadencia_cuantil(0.50), 12.0, places=6)
        self.assertAlmostEqual(_cadencia_cuantil(1.0), 303.0, places=6)
        for u in (0.0, 0.13, 0.5, 0.77, 0.999):
            self.assertGreaterEqual(_cadencia_cuantil(u), 1.0)

    def test_rejilla_reproduce_la_distribucion_medida(self):
        huecos = []
        for i in range(120):
            rejilla = _grilla_de_fijos(f"T{i:03d}", 1440.0)
            self.assertGreater(len(rejilla), 1000, "un dia debe tener miles de fijos, no decenas")
            self.assertEqual(rejilla[0], 0.0)
            self.assertEqual(rejilla, sorted(rejilla))
            self.assertLessEqual(rejilla[-1], 1440.0)
            huecos.extend((b - a) * 60.0 for a, b in zip(rejilla, rejilla[1:]))
        huecos.sort()
        n = len(huecos)
        mediana = huecos[n // 2]
        self.assertGreaterEqual(mediana, 6.0, f"mediana {mediana:.1f} s demasiado rapida")
        self.assertLessEqual(mediana, 20.0, f"mediana {mediana:.1f} s demasiado lenta")
        frac_corta = sum(1 for x in huecos if x <= 16.0) / n
        self.assertGreater(frac_corta, 0.85, f"solo {frac_corta:.1%} de huecos <= 16 s")
        self.assertLessEqual(huecos[-1], 305.0, "hueco por encima del maximo observado")

    def test_rejilla_es_determinista_por_camion(self):
        self.assertEqual(_grilla_de_fijos("T001", 600.0), _grilla_de_fijos("T001", 600.0))
        self.assertNotEqual(_grilla_de_fijos("T001", 600.0), _grilla_de_fijos("T002", 600.0))

    def test_default_del_radar_es_la_cadencia_medida(self):
        self.assertEqual(CADENCIA_PASO_S, 15)


class RadarCadenciaMedidaIntegrationTest(_BaseRadar):
    """Construido SIN cadencia explicita: los fijos que salen no son multiplos del paso.

    Si el radar volviera a un paso uniforme, todos los `p.t` serian multiplos de 60 s y el
    test cae. Es el guardagan del hallazgo del GATE R-0 (cadencia simulada 400 % demasiado lenta).
    """

    @classmethod
    def setUpClass(cls):
        cls._montar(SimConfig(), con_campo=False, con_coords=True, cadencia_medida=True)

    def test_fijos_no_son_rejilla_uniforme(self):
        vistos = set()
        for obs in self.radar.tick_desde(0.0):
            for p in obs.puntos:
                vistos.add((p.camion, round(p.t, 6)))
        self.assertGreater(len(vistos), self.n_camiones, "cada camion debe emitir en su propio tiempo")
        # con cadencia medida hay fijos fuera de la rejilla de 60 s del observador
        fuera = [t for (_c, t) in vistos if abs(t / 1.0 - round(t)) > 1e-6]
        self.assertTrue(fuera, "todos los fijos caen en segundos exactos: cadencia uniforme")

    def test_dos_radares_iguales_dan_los_mismos_fijos(self):
        primera = [(p.camion, round(p.t, 9)) for p in self.radar.en(300.0).puntos]
        segunda = [(p.camion, round(p.t, 9)) for p in self.radar.en(300.0).puntos]
        self.assertEqual(primera, segunda)


if __name__ == "__main__":
    unittest.main()


class RumboVentanaTest(unittest.TestCase):
    """El rumbo del radar tiene que ser la direccion en que el camion va, no el zig-zag de celdas.

    Medido contra GPS real: con rumbo por segmento instantaneo la mediana de diferencia contra el
    desplazamiento efectivo era 43,9 grados (20,25 % de los puntos casi opuestos). Ver
    `reportes/origen_radar_m5.md`.
    """

    def _ruta_zigzag_al_este(self):
        """Seis celdas de ~300 m avanzando al Este con zig-zag de +-100 m de latitud."""
        from sim.radar import _Geometria, _bearing, _haversine_km
        anclas = []
        lat0, lng0 = -33.5, -70.6
        for i in range(7):
            lat = lat0 + (0.0009 if i % 2 else -0.0009)
            anclas.append((lat, lng0 + i * 0.00379))          # ~300 m por paso al este
        largos = [_haversine_km(anclas[i][0], anclas[i][1], anclas[i + 1][0], anclas[i + 1][1]) * 1000.0
                  for i in range(len(anclas) - 1)]
        dists, acc = [0.0], 0.0
        for l in largos:
            acc += l
            dists.append(acc)
        vels = [30.0] * len(largos)
        geo = _Geometria("traza", anclas, dists, [0.0] + dists[1:-1], largos, vels)
        return geo, _bearing

    def test_rumbo_es_el_azimut_de_la_ventana_declara(self):
        """El rumbo reportado es el azimut entre las posiciones a tau +- `_RUMBO_VENTANA_S`.

        La ventana esta FIJA en 15 s por la cadencia medida del receptor real (mediana 13 s,
        p75 15 s), no por la metrica. Esta prueba es un candado de definicion: si alguien mueve la
        ventana o la formula, esto se rompe y se discute en el review.
        """
        from sim.radar import _RUMBO_VENTANA_S
        self.assertEqual(_RUMBO_VENTANA_S, 15.0, "la ventana del rumbo se cambia con dictamen, no aqui")
        geo, _bearing = self._ruta_zigzag_al_este()
        tau = geo.t_total / 2.0
        dt = _RUMBO_VENTANA_S / 60.0
        lat_a, lng_a, _va = geo._posicion(tau - dt)
        lat_b, lng_b, _vb = geo._posicion(tau + dt)
        esperado = _bearing(lat_a, lng_a, lat_b, lng_b)
        _lat, _lng, _v, rumbo = geo.pos(tau)
        self.assertAlmostEqual(rumbo, esperado, places=6)

    def test_pierna_degenerada_no_revienta_ni_inventa_rumbo(self):
        """Dos nodos en la misma ancla (distancia 0, velocidad 0): no es ZeroDivisionError."""
        from sim.radar import _Geometria
        geo = _Geometria("interp", [(-33.5, -70.6), (-33.5, -70.6)], [0.0, 1e-9],
                         [0.0], [1e-9], [0.0], enlace=False)
        self.assertEqual(geo.t_total, 0.0)
        _lat, _lng, v, rumbo = geo.pos(3.0)
        self.assertEqual(v, 0.0)
        self.assertEqual(rumbo, 0.0, "sin desplazamiento el rumbo no se inventa")


class AnclajeModoGpsTest(unittest.TestCase):
    """Decreto 10 de anclaje: donde se estaciona la flota simulada en el mundo GPS observado.

    El estado QUIETO sale de la posicion observada de la parada (fix verificado por geocerca); sin
    fix vale el porton efectivo (mediana de los extremos de las cadenas medidas del predio). Si no
    hay ninguna de las dos, la corrida se rechaza: publicar un centroide o una grilla sintetica
    falsea el estado que ve la politica. Medido (21-12): con el anclaje viejo (ancla de calle) el
    0,11 % de los quietos caia dentro de una geocelda; con el fix de parada, el 100,00 %.
    """

    def _radar(self, celdas_od, coords_csv=None, paradas_gps=None):
        from types import SimpleNamespace
        from sim.radar import RadarDelDia
        r = RadarDelDia.__new__(RadarDelDia)
        nodos = {n: SimpleNamespace(pseudo=p) for n, p in
                 {"N1": "LUG-uno", "N2": "LUG-dos", "N3": "LUG-tres"}.items()}
        r._topo = SimpleNamespace(nodos=nodos)
        r._celdas_od = celdas_od
        r._anclas_mundo_cache = None
        r._coords_csv_cache = dict(coords_csv or {})
        r._paradas_gps = dict(paradas_gps or {})
        return r

    def test_la_parada_observada_manda_sobre_todo(self):
        """Peldano 1 del decreto 10 (enmendado): el fix quieto de ESA geocerca es el estado quieto."""
        r = self._radar({"LUG-uno>LUG-dos": ((-33.50, -70.60), (-33.51, -70.61))},
                        coords_csv={"LUG-uno": (-33.999, -70.999)},
                        paradas_gps={"LUG-uno": (-33.4757, -70.7711)})
        (lat, lng), origen = r._coords_de_nodo("N1")
        self.assertEqual(origen, "gps_parada")
        self.assertAlmostEqual(lat, -33.4757, places=6,
                               msg="la parada observada del mundo manda sobre el CSV parametrico")

    def test_sin_fix_el_nodo_es_el_porton_efectivo(self):
        # dos cadenas que SALN de LUG-uno: sus extremos son donde la flota midio al salir
        r = self._radar({"LUG-uno>LUG-dos": ((-33.50, -70.60), (-33.51, -70.61)),
                         "LUG-uno>LUG-tres": ((-33.52, -70.62), (-33.53, -70.63))})
        (lat, lng), origen = r._coords_de_nodo("N1")
        self.assertEqual(origen, "gps_porton")
        self.assertAlmostEqual(lat, -33.51, places=6, msg="debe ser la mediana de los extremos")
        self.assertAlmostEqual(lng, -70.61, places=6)

    def test_el_fix_de_parada_manda_sobre_el_porton(self):
        r = self._radar({"LUG-uno>LUG-dos": ((-33.50, -70.60), (-33.51, -70.61))},
                        coords_csv={"LUG-uno": (-33.475762, -70.771098)})
        (lat, lng), origen = r._coords_de_nodo("N1")
        self.assertEqual(origen, "gps_parada", "la posicion observada de la parada es la mejor")
        self.assertAlmostEqual(lat, -33.475762, places=6)

    def test_sin_fix_y_sin_cadena_no_se_inventa(self):
        r = self._radar({"LUG-dos>LUG-tres": ((-33.50, -70.60), (-33.51, -70.61))})
        with self.assertRaises(RuntimeError) as ctx:
            r._coords_de_nodo("N1")
        self.assertIn("hueco de ancla declarado", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
