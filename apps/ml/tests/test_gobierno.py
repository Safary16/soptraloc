"""Pruebas SEMÁNTICAS del gobierno de ML (G0 de la deliberación V6, 20-12-2026).

Demuestran lo que pide el gate de saneamiento: entrenar no promueve, ninguna
feature ve el futuro y una anomalía larga válida permanece en el score. Cada
prueba falla con el código anterior: promoción incondicional, cola ±60 y
tope de 1440 min.

Son ``unittest.TestCase`` a propósito. El CI corre ``manage.py test``, que
descubre por unittest e ignora las funciones sueltas de pytest; estas sí corren
ahí. Todos los datos son sintéticos y ningún registry toca el real.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import io
import json
import os
import random
import shutil
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import numpy as np

from apps.ml import cli
from apps.ml.features import (
    FEATURE_SPEC_VERSION,
    FeatureEncoder,
    LoadReport,
    TripRecord,
    add_queue_features,
    decision_instant,
    load_trips_csv,
)
from apps.ml.gobierno import (
    GATE_VERSION,
    PROMOTORES_ENV,
    compare_target,
    day_block_bootstrap,
    decide,
)
from apps.ml.models import (
    TrainingOptions,
    evaluate_artifact,
    holdout_start_after_training,
    long_tail_strata,
    regression_metrics,
    train_models,
)
from apps.ml.multisource import _optional_float
from apps.ml.registry import REPO_ROOT, ModelRegistry

FAST = TrainingOptions(
    num_boost_round=120, early_stopping_rounds=20, num_leaves=15,
    min_data_in_leaf=8, num_threads=1, seed=19,
)
PROMOTOR = "promotor-de-prueba"


def _temp_root() -> Path:
    """Directorio temporal FUERA del repo (el registry rechaza rutas internas)."""
    base = Path(tempfile.gettempdir()).resolve()
    if base == REPO_ROOT or REPO_ROOT in base.parents:
        base = Path("/tmp")
    return Path(tempfile.mkdtemp(prefix="soptraloc-ml-gobierno-", dir=base))


def _trips(n_days: int = 90, per_day: int = 8, seed: int = 20261220, long_dwell: int = 0) -> list[TripRecord]:
    """Viajes sintéticos; ``long_dwell`` fuerza estadías largas en los últimos días."""
    rng = np.random.default_rng(seed)
    start = datetime(2026, 1, 5, 6, 0)
    records = []
    for day in range(n_days):
        for slot in range(per_day):
            departure = start + timedelta(days=day, minutes=95 * slot + int(rng.integers(0, 20)))
            destination = (day + slot) % 4
            travel = max(5.0, 30.0 + 8.0 * destination + float(rng.normal(0.0, 8.0)))
            dwell = max(5.0, 40.0 + 12.0 * destination + float(rng.normal(0.0, 12.0)))
            records.append(TripRecord(
                origen=f"SYN-OR-{slot % 3}", destino=f"SYN-CD-{destination}", tipo_destino="cd",
                origen_tipo="hub", camion=f"SYN-PT-{(day * per_day + slot) % 15}",
                conductor=f"SYN-DRV-{slot % 6}", salida_origen=departure,
                llegada_destino=departure + timedelta(minutes=travel),
                viaje_min=travel, estadia_min=dwell, grupo_id=f"S{day:03d}{slot:02d}",
            ))
    for idx in range(long_dwell):
        # Estadías de pernocta/huelga (hasta ~19 días) en la cola del período: holdout.
        position = len(records) - 1 - 5 * idx
        records[position] = replace(records[position], estadia_min=600.0 + 1300.0 * idx)
    return add_queue_features(records)


class EntrenarNoPromueveTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = _temp_root()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.records = _trips()

    def _train(self) -> dict:
        report = LoadReport(len(self.records), len(self.records), 0, 0, False)
        fast_train = lambda records, **kwargs: train_models(records, options=FAST, **kwargs)  # noqa: E731
        args = argparse.Namespace(data="sintetico.csv", out=str(self.root), holdout_start=None)
        with mock.patch.object(cli, "_load_anonymized", return_value=(self.records, report, "sha-sintetico")), \
                mock.patch.object(cli, "train_models", fast_train), \
                contextlib.redirect_stdout(io.StringIO()):
            return cli.train_command(args)

    def test_train_sin_champion_no_crea_champion(self) -> None:
        summary = self._train()
        registry = ModelRegistry(self.root)
        self.assertFalse(summary["promoted"])
        self.assertIsNone(registry.current_champion())
        self.assertFalse((self.root / "champion.json").exists())
        self.assertEqual(registry.resolve("challenger"), summary["version"])
        gate = registry.load_gate(summary["version"])
        self.assertEqual(gate["challenger_version"], summary["version"])
        self.assertEqual(gate["referencia"]["tipo"], "tabla_jerarquica")
        self.assertEqual(registry.promotion_log(), [])

    def test_train_con_champion_lo_deja_intacto(self) -> None:
        registry = ModelRegistry(self.root)
        legacy = registry.save(train_models(self.records, options=FAST), version="legacy_v0")
        # Champion pre-gobierno escrito a mano, como el del registry real.
        (self.root / "champion.json").write_text(json.dumps({"version": legacy}), encoding="utf-8")
        before = (self.root / "champion.json").read_bytes()
        summary = self._train()
        self.assertEqual((self.root / "champion.json").read_bytes(), before)
        self.assertEqual(registry.current_champion(), legacy)
        self.assertEqual(registry.resolve("challenger"), summary["version"])
        gate = registry.load_gate(summary["version"])
        self.assertEqual(gate["referencia"]["version"], legacy)
        self.assertEqual(gate["motivos_comparacion_no_limpia"], [])

    def test_bandera_promote_antigua_falla_antes_de_entrenar(self) -> None:
        args = argparse.Namespace(promote=True, out=str(self.root))
        with self.assertRaises(SystemExit):
            cli.train_multisource_command(args)
        self.assertFalse((self.root / "versions").exists())


class PromocionGobernadaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.artifact = train_models(_trips(n_days=40), options=FAST)

    def setUp(self) -> None:
        self.root = _temp_root()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.registry = ModelRegistry(self.root)
        self.v1 = self.registry.save(self.artifact, version="syn_v1")
        self.v2 = self.registry.save(self.artifact, version="syn_v2")

    def _gate(self, version: str, reference: str | None, eligible: bool = True) -> None:
        criteria = {name: eligible for name in ("evaluable", "comparacion_limpia", "mejora_significativa")}
        self.registry.save_gate(version, {
            "gate_version": GATE_VERSION, "eligible": eligible, "criterios": criteria,
            "veredicto": "ELEGIBLE" if eligible else "NO_ELEGIBLE: sintetico",
            "referencia": {"tipo": "modelo" if reference else "tabla_jerarquica", "version": reference},
        })

    def _promote(self, version: str, **kwargs):
        options = {"autorizado_por": PROMOTOR, "motivo": "prueba", "promotores": [PROMOTOR], **kwargs}
        return self.registry.promote_champion(version, **options)

    def test_sin_gate_persistido_no_hay_promocion(self) -> None:
        with self.assertRaises(PermissionError):
            self._promote(self.v1)
        self.assertIsNone(self.registry.current_champion())

    def test_gate_no_elegible_no_promueve(self) -> None:
        self._gate(self.v1, None, eligible=False)
        with self.assertRaises(PermissionError):
            self._promote(self.v1)
        self.assertIsNone(self.registry.current_champion())

    def test_autorizacion_cerrada_por_defecto_y_exigente(self) -> None:
        self._gate(self.v1, None)
        with mock.patch.dict(os.environ, {PROMOTORES_ENV: ""}):
            with self.assertRaisesRegex(PermissionError, "CERRADA"):
                self.registry.promote_champion(self.v1, autorizado_por=PROMOTOR, motivo="prueba")
        with self.assertRaises(PermissionError):
            self._promote(self.v1, autorizado_por="otra-persona")
        with self.assertRaises(PermissionError):
            self._promote(self.v1, motivo="   ")
        self.assertIsNone(self.registry.current_champion())
        with mock.patch.dict(os.environ, {PROMOTORES_ENV: f"alguien, {PROMOTOR.upper()}"}):
            self.registry.promote_champion(self.v1, autorizado_por=PROMOTOR, motivo="prueba")
        self.assertEqual(self.registry.current_champion(), self.v1)

    def test_gate_obsoleto_contra_otra_referencia_no_sirve(self) -> None:
        self._gate(self.v1, None)
        self._promote(self.v1)
        self._gate(self.v2, None)  # medido contra la tabla, pero ya hay champion v1
        with self.assertRaisesRegex(PermissionError, "obsoleto"):
            self._promote(self.v2)
        self.assertEqual(self.registry.current_champion(), self.v1)

    def test_version_sin_features_causales_no_promueve(self) -> None:
        metadata_path = self.root / "versions" / self.v1 / "metadata.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata.pop("feature_spec")
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        self._gate(self.v1, None)
        with self.assertRaisesRegex(PermissionError, "causales"):
            self._promote(self.v1)

    def test_promocion_auditada_y_rollback(self) -> None:
        self._gate(self.v1, None)
        first = self._promote(self.v1)
        self._gate(self.v2, self.v1)
        self._promote(self.v2)
        pointer = json.loads((self.root / "champion.json").read_text(encoding="utf-8"))
        self.assertEqual((pointer["version"], pointer["previous_version"]), (self.v2, self.v1))
        self.assertEqual(len(first["gate_sha256"]), 64)
        self.registry.rollback_champion(autorizado_por=PROMOTOR, motivo="prueba", promotores=[PROMOTOR])
        pointer = json.loads((self.root / "champion.json").read_text(encoding="utf-8"))
        self.assertEqual((pointer["version"], pointer["previous_version"]), (self.v1, None))
        self.assertEqual(
            [entry["evento"] for entry in self.registry.promotion_log()],
            ["promocion", "promocion", "rollback"],
        )

    def test_cli_promote_rechaza_sin_gate_y_devuelve_codigo_2(self) -> None:
        argv = ["promote", "--version", self.v1, "--autorizado-por", PROMOTOR, "--motivo", "x", "--out", str(self.root)]
        with mock.patch.dict(os.environ, {PROMOTORES_ENV: PROMOTOR}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(argv), 2)
        self.assertIsNone(self.registry.current_champion())


def _days(n_days: int, per_day: int) -> list[str]:
    return [f"2026-03-{1 + day:02d}" for day in range(n_days) for _ in range(per_day)]


def _predictions(y: np.ndarray, sigma: float, rng: np.random.Generator, band: float | None = None):
    p50 = y + rng.normal(0.0, sigma, size=y.size)
    # p50 + 1,2816·sigma es el P90 exacto del error normal: cobertura ~90 %.
    return p50, p50 + (1.2815515655446004 * sigma if band is None else band)


class GateTest(unittest.TestCase):
    def _per_target(self, challenger, reference, y, days, seed=0):
        return compare_target(y, challenger, reference, days, seed=seed)

    def _two_targets(self, row):
        return {"viaje_min": row, "estadia_min": row}

    def test_mejor_mae_con_cobertura_fuera_de_banda_no_es_elegible(self) -> None:
        rng = np.random.default_rng(1)
        y = rng.gamma(9.0, 7.0, size=1400)
        days = _days(20, 70)
        row = self._per_target(_predictions(y, 8.0, rng, band=0.0), _predictions(y, 20.0, rng), y, days)
        self.assertLess(row["delta_mae"]["ic95"][1], 0.0)  # MAE claramente mejor...
        self.assertFalse(row["cobertura_en_banda"])  # ...pero el P90 cubre ~50 %
        verdict = decide(self._two_targets(row), clean_comparison=True, causal_features=True)
        self.assertFalse(verdict["eligible"])
        self.assertIn("cobertura_en_banda", verdict["veredicto"])

    def test_mejora_sin_significancia_no_es_elegible(self) -> None:
        rng = np.random.default_rng(2)
        y = rng.gamma(9.0, 7.0, size=1400)
        days = _days(20, 70)
        reference = _predictions(y, 20.0, rng)
        nudge = rng.normal(0.0, 0.5, size=y.size)
        challenger = (reference[0] + nudge, reference[1] + nudge)
        row = self._per_target(challenger, reference, y, days)
        self.assertFalse(row["mejora_significativa"])
        verdict = decide(self._two_targets(row), clean_comparison=True, causal_features=True)
        self.assertFalse(verdict["eligible"])

    def test_mejora_significativa_calibrada_es_elegible(self) -> None:
        rng = np.random.default_rng(3)
        y = rng.gamma(9.0, 7.0, size=1400)
        days = _days(20, 70)
        row = self._per_target(_predictions(y, 8.0, rng), _predictions(y, 20.0, rng), y, days)
        self.assertTrue(row["cobertura_en_banda"])
        self.assertTrue(row["mejora_significativa"])
        verdict = decide(self._two_targets(row), clean_comparison=True, causal_features=True)
        self.assertTrue(verdict["eligible"], verdict["veredicto"])
        # Y nada de esto vale si la comparación no fue limpia o las features no son causales.
        self.assertFalse(decide(self._two_targets(row), clean_comparison=False, causal_features=True)["eligible"])
        self.assertFalse(decide(self._two_targets(row), clean_comparison=True, causal_features=False)["eligible"])

    def test_pocos_dias_es_inconcluso(self) -> None:
        rng = np.random.default_rng(4)
        y = rng.gamma(9.0, 7.0, size=400)
        days = _days(5, 80)  # muchas filas, pocos días: no son 400 muestras independientes
        row = self._per_target(_predictions(y, 8.0, rng), _predictions(y, 20.0, rng), y, days)
        verdict = decide(self._two_targets(row), clean_comparison=True, causal_features=True)
        self.assertFalse(verdict["eligible"])
        self.assertTrue(verdict["veredicto"].startswith("INCONCLUSO"))

    def test_falta_un_target_no_es_elegible(self) -> None:
        rng = np.random.default_rng(5)
        y = rng.gamma(9.0, 7.0, size=1400)
        row = self._per_target(_predictions(y, 8.0, rng), _predictions(y, 20.0, rng), y, _days(20, 70))
        verdict = decide({"viaje_min": row}, clean_comparison=True, causal_features=True)
        self.assertFalse(verdict["eligible"])

    def test_regresion_significativa_en_cola_larga_bloquea_aunque_el_global_mejore(self) -> None:
        rng = np.random.default_rng(6)
        normal = 60.0 + rng.normal(0.0, 15.0, size=2000)
        tail = rng.uniform(400.0, 1500.0, size=40)
        y = np.concatenate([normal, tail])
        days = _days(20, 100) + [f"2026-03-{1 + (idx % 10):02d}" for idx in range(tail.size)]
        c50 = np.concatenate([normal + rng.normal(0.0, 5.0, size=normal.size), tail - 100.0])
        challenger = (c50, c50 + 6.4)
        reference = _predictions(y, 20.0, rng)
        row = self._per_target(challenger, reference, y, days)
        self.assertTrue(row["sin_regresion"])  # el global mejora...
        self.assertTrue(row["cobertura_en_banda"])
        self.assertTrue(row["cola_larga"]["evaluable"])
        self.assertFalse(row["cola_larga"]["sin_regresion_significativa"])  # ...a costa de la cola
        verdict = decide(self._two_targets(row), clean_comparison=True, causal_features=True)
        self.assertFalse(verdict["eligible"])
        self.assertIn("cola_larga_sin_regresion_significativa", verdict["veredicto"])

    def test_el_bootstrap_remuestrea_dias_no_filas(self) -> None:
        rng = np.random.default_rng(7)
        per_day = rng.normal(-1.0, 3.0, size=20)
        one = day_block_bootstrap(per_day, _days(20, 1))
        # 50 copias idénticas por día no son 50 veces más evidencia: el IC no cambia.
        many = day_block_bootstrap(np.repeat(per_day, 50), _days(20, 50))
        self.assertEqual(one["ic95"], many["ic95"])
        self.assertEqual(many["dias"], 20)


def _record(truck: str, departure: datetime, travel: float, destination: str = "SYN-CD") -> TripRecord:
    return TripRecord(
        origen="SYN-OR", destino=destination, tipo_destino="cd", origen_tipo="hub",
        camion=truck, conductor="SYN-DRV", salida_origen=departure,
        llegada_destino=departure + timedelta(minutes=travel), viaje_min=travel, estadia_min=30.0,
    )


class CausalidadTest(unittest.TestCase):
    def test_ninguna_feature_ve_el_futuro(self) -> None:
        """Calcular con TODO el dataset o solo con lo disponible en t da lo mismo."""
        rng = random.Random(20261220)
        base = datetime(2026, 5, 4, 5, 0)
        records = [
            _record(f"SYN-T{rng.randrange(12)}", base + timedelta(minutes=rng.uniform(0, 2 * 1440)),
                    rng.uniform(10, 180), f"SYN-CD-{rng.randrange(3)}")
            for _ in range(300)
        ]
        full = add_queue_features(records)
        encoder = FeatureEncoder().fit(full)
        for focal in rng.sample(range(len(records)), 60):
            for target in ("viaje_min", "estadia_min"):
                instant = decision_instant(records[focal], target)
                visible = [records[focal]] + [
                    rec for idx, rec in enumerate(records)
                    if idx != focal and rec.llegada_destino < instant
                ]
                past_only = add_queue_features(visible)[0]
                self.assertEqual(
                    encoder.raw_mapping(full[focal], target),
                    encoder.raw_mapping(past_only, target),
                    f"la feature de {target} cambió al quitar información posterior a t",
                )

    def test_viaje_se_ancla_en_la_salida_y_estadia_en_la_llegada(self) -> None:
        ten = datetime(2026, 5, 4, 10, 0)
        focal = _record("SYN-FOCAL", ten, 60.0)  # sale 10:00, llega 11:00
        others = [
            _record("SYN-A", ten - timedelta(minutes=60), 30.0),  # llega 09:30
            _record("SYN-B", ten - timedelta(minutes=45), 30.0),  # llega 09:45
            _record("SYN-C", ten, 30.0),                           # llega 10:30
            _record("SYN-D", ten + timedelta(minutes=40), 30.0),  # llega 11:10 (futuro)
        ]
        result = add_queue_features([focal, *others])[0]
        self.assertEqual(result.cola_cd_60_salida, 2)  # [09:00, 10:00): A y B
        self.assertEqual(result.cola_cd_60, 1)  # [10:00, 11:00): solo C; D es futuro
        encoder = FeatureEncoder().fit([result])
        self.assertEqual(encoder.raw_mapping(result, "viaje_min")["cola_cd_60"], 2)
        self.assertEqual(encoder.raw_mapping(result, "estadia_min")["cola_cd_60"], 1)

    def test_llegada_simultanea_y_propio_camion_no_cuentan(self) -> None:
        ten = datetime(2026, 5, 4, 10, 0)
        focal = _record("SYN-FOCAL", ten, 60.0)  # llega 11:00
        same_instant = _record("SYN-X", ten + timedelta(minutes=30), 30.0)  # llega 11:00 justo
        own_earlier = _record("SYN-FOCAL", ten - timedelta(minutes=10), 30.0)  # el mismo camión, 10:20
        result = add_queue_features([focal, same_instant, own_earlier])[0]
        self.assertEqual(result.cola_cd_60, 0)

    def test_hora_y_dia_salen_del_instante_de_decision(self) -> None:
        monday_night = datetime(2026, 5, 4, 23, 50)
        rec = add_queue_features([_record("SYN-T", monday_night, 30.0)])[0]  # llega martes 00:20
        encoder = FeatureEncoder().fit([rec])
        travel = encoder.raw_mapping(rec, "viaje_min")
        dwell = encoder.raw_mapping(rec, "estadia_min")
        self.assertEqual((travel["dia_semana"], round(travel["hora"], 2)), (0, 23.83))
        self.assertEqual((dwell["dia_semana"], round(dwell["hora"], 2)), (1, 0.33))

    def test_el_modelo_declara_su_contrato_causal(self) -> None:
        artifact = train_models(_trips(n_days=40), options=FAST)
        self.assertEqual(artifact.metadata["feature_spec"]["version"], FEATURE_SPEC_VERSION)


class AnomaliaLargaPermaneceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = _temp_root()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_loader_retiene_extremos_y_excluye_solo_por_integridad(self) -> None:
        path = self.root / "viajes.csv"
        rows = [
            ("2026-05-04 08:00:00", "2026-05-04 08:40:00", "40", "35"),       # normal
            ("2026-05-04 09:00:00", "2026-05-04 09:30:00", "30", "27700"),    # estadía de ~19 días
            ("2026-05-04 10:00:00", "2026-05-05 19:20:00", "2000", "50"),     # viaje larguísimo
            ("2026-05-04 12:00:00", "2026-05-04 11:00:00", "60", "30"),       # cronología invertida
            ("2026-05-04 13:00:00", "2026-05-04 13:40:00", "nan", "30"),      # no finito
            ("2026-05-04 14:00:00", "2026-05-04 14:00:20", "0.3", "30"),      # bajo resolución
            ("no-es-fecha", "2026-05-04 15:40:00", "40", "30"),              # no parseable
        ]
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["origen", "destino", "patente", "salida_origen", "llegada_destino", "tramo_min", "permanencia_min"])
            for idx, (departure, arrival, travel, dwell) in enumerate(rows):
                writer.writerow(["SYN-OR", "SYN-CD", f"SYN-T{idx}", departure, arrival, travel, dwell])
        records, report = load_trips_csv(path)
        self.assertIn(27700.0, [rec.estadia_min for rec in records])
        self.assertIn(2000.0, [rec.viaje_min for rec in records])
        self.assertEqual(report.rows_used, 3)
        self.assertEqual(report.discarded_range, 2)
        self.assertEqual(report.discarded_parse, 2)
        self.assertEqual(report.exclusion_reasons, {
            "bajo_resolucion": 1, "cronologia_invertida": 1, "no_finito": 1, "no_parseable": 1,
        })
        self.assertEqual(report.retained_long, {
            "estadia_min>1440": 1, "estadia_min>240": 1, "viaje_min>1440": 1, "viaje_min>240": 1,
        })

    def test_multisource_conserva_duraciones_largas(self) -> None:
        from collections import Counter

        stats: Counter[str] = Counter()
        self.assertEqual(_optional_float("27700", stats, "estadia_min"), 27700.0)
        self.assertIsNone(_optional_float("0.2", stats, "estadia_min"))
        self.assertIsNone(_optional_float("nan", stats, "estadia_min"))
        self.assertEqual(stats, Counter({"estadia_min_bajo_resolucion": 1, "estadia_min_no_finito": 1}))

    def test_la_anomalia_cuenta_en_el_global_y_en_su_estrato(self) -> None:
        y = np.array([40.0, 55.0, 70.0, 27700.0])
        p50 = np.array([45.0, 50.0, 65.0, 120.0])
        p90 = p50 + 30.0
        overall = regression_metrics(y, p50, p90)
        without = regression_metrics(y[:3], p50[:3], p90[:3])
        self.assertEqual(overall["n"], 4)
        # La estadía extrema domina el MAE global: no se diluye ni se esconde.
        self.assertGreater(overall["mae_min"], without["mae_min"] + 6000.0)
        strata = long_tail_strata(y, p50, p90)
        self.assertTrue(strata["global_incluye_cola_larga"])
        self.assertEqual((strata["n_total"], strata["n_cola_larga"]), (4, 1))
        self.assertEqual(strata["cola_larga"]["n"], 1)
        self.assertGreater(strata["pct_error_abs_en_cola_larga"], 99.0)

    def test_entrenar_y_evaluar_no_pierden_las_estadias_largas(self) -> None:
        records = _trips(n_days=40, long_dwell=6)
        artifact = train_models(records, options=FAST)
        start = artifact.metadata["split"]["test_start_index"]
        ordered = sorted(records, key=lambda rec: (rec.salida_origen, rec.llegada_destino, rec.grupo_id))
        holdout = ordered[start:]
        long_rows = sum(rec.estadia_min > 240.0 for rec in holdout)
        self.assertEqual(long_rows, 6)
        metrics = artifact.metadata["metrics"]["estadia_min"]
        self.assertEqual(metrics["lightgbm"]["n"], len(holdout))
        self.assertEqual(metrics["estratos"]["n_cola_larga"], long_rows)
        evaluated = evaluate_artifact(artifact, records)["estadia_min"]
        self.assertEqual(evaluated["lightgbm"]["n"], len(holdout))
        self.assertEqual(evaluated["estratos"]["n_cola_larga"], long_rows)

    def test_recargar_con_extremos_no_filtra_train_al_holdout(self) -> None:
        """Un modelo viejo evaluado sobre el CSV recargado (ahora con extremos que
        antes se borraban) no puede usar su índice guardado: se correría."""
        records = _trips(n_days=40)
        artifact = train_models(records, options=FAST)
        last_train = datetime.fromisoformat(artifact.metadata["split"]["train_last_departure"])
        recovered = [  # estadías largas del período de entrenamiento que el tope borraba
            replace(records[idx], estadia_min=3000.0, grupo_id=f"L{idx:04d}") for idx in (10, 50, 90)
        ]
        reloaded = sorted(
            add_queue_features(records + recovered),
            key=lambda rec: (rec.salida_origen, rec.llegada_destino, rec.grupo_id),
        )
        stale = artifact.metadata["split"]["test_start_index"]
        self.assertLessEqual(reloaded[stale].salida_origen, last_train)  # el índice viejo filtra train
        start = holdout_start_after_training(artifact, reloaded)
        self.assertTrue(all(rec.salida_origen > last_train for rec in reloaded[start:]))
        self.assertEqual(len(reloaded) - start, artifact.metadata["split"]["test"])


if __name__ == "__main__":
    unittest.main()
