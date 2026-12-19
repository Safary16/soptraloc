"""Cero PII en las salidas: ningun nombre / RUT / patente / contenedor / CD crudo del JSON de entrada."""

from __future__ import annotations

import json
import os
import stat

import pytest

from sim import anon_bridge
from sim.eval_runner import evaluar, main

from .conftest import REPO, hallazgos, valores_sensibles_reales


def test_sintetico_json_de_salida_sin_pii(sint, tmp_path):
    out = tmp_path / "o.json"
    assert main(["--rollouts", "12", "--seed", "3", "--bootstrap", "50", "--data-dir", str(sint["dir"]),
                 "--out", str(out), "--quiet"]) == 0
    texto = out.read_text()
    assert len(sint["sensibles"]) > 100
    assert hallazgos(texto, sint["sensibles"]) == []


def test_sintetico_stdout_sin_pii(sint, capsys):
    main(["--rollouts", "8", "--seed", "3", "--bootstrap", "50", "--data-dir", str(sint["dir"])])
    cap = capsys.readouterr()
    assert hallazgos(cap.out + cap.err, sint["sensibles"]) == []


def test_datos_cargados_no_retienen_valores_crudos(datos_sinteticos, sint):
    topo = datos_sinteticos.topologia
    volcado = repr(topo.nodos) + repr(topo.franja_global) + repr(datos_sinteticos.dias)
    volcado += repr(datos_sinteticos.pool_pares) + json.dumps(datos_sinteticos.meta, default=str)
    assert hallazgos(volcado, sint["sensibles"]) == []
    # lo que si hay son pseudonimos de anon.py
    s = next(iter(datos_sinteticos.dias.values()))[0]
    assert s.contenedor.startswith("CNT-") and s.destino.startswith("CD-")
    assert s.par_t1[0].startswith("PT-") and s.par_t1[1].startswith("DRV-")


def test_columnas_sensibles_del_csv_no_se_leen(sint, datos_sinteticos):
    # el CSV sintetico trae imei/patente/vehiculo falsos: no deben aparecer en NINGUN objeto de Datos
    topo = datos_sinteticos.topologia
    volcado = "".join(repr(n.ruta) for n in topo.nodos.values())
    for falso in ("999000111222333", "ZZTEST99", "TEST-V1"):
        assert falso not in volcado


def test_salida_dentro_del_repo_se_rechaza(sint):
    with pytest.raises(SystemExit):
        main(["--rollouts", "4", "--bootstrap", "10", "--data-dir", str(sint["dir"]),
              "--out", str(REPO / "sim_salida_prohibida.json"), "--quiet"])
    assert not (REPO / "sim_salida_prohibida.json").exists()


def test_directorio_privado_dentro_del_repo_se_rechaza(monkeypatch):
    monkeypatch.setenv(anon_bridge.ENV_PRIVATE_DIR, str(REPO / "sim" / "privado_malo"))
    with pytest.raises(RuntimeError):
        anon_bridge.private_dir()
    assert not (REPO / "sim" / "privado_malo").exists()


def test_clave_y_mapa_con_permisos_privados(datos_sinteticos):
    priv = anon_bridge.private_dir()
    modo = stat.S_IMODE(os.stat(priv / anon_bridge.MAP_NAME).st_mode)
    assert modo == 0o600, f"mapa tiene permisos {oct(modo)}"
    assert stat.S_IMODE(os.stat(priv).st_mode) == 0o700


def test_puente_sin_clave_falla_sin_crear_archivos(monkeypatch, tmp_path):
    mod = anon_bridge.load_anon_module()
    monkeypatch.delenv(anon_bridge.ENV_SECRET, raising=False)
    monkeypatch.setattr(mod, "SECRET_PATH", tmp_path / "canonico_ausente")
    monkeypatch.setenv(anon_bridge.ENV_PRIVATE_DIR, str(tmp_path / "privado"))
    with pytest.raises(mod.AnonKeyMissing):
        anon_bridge.ensure_secret()
    assert list(tmp_path.iterdir()) == [], "ensure_secret no debe crear clave, mapa ni directorio"


# ----------------------------------------------------------------------------- datos REALES
def test_real_json_de_salida_sin_pii(entorno_real, tmp_path):
    vals = valores_sensibles_reales(entorno_real)
    out = tmp_path / "real.json"
    main(["--rollouts", "20", "--seed", "20261219", "--bootstrap", "50", "--data-dir", str(entorno_real),
          "--out", str(out), "--quiet"])
    assert len(vals["completos"]) > 100 and len(vals["tokens"]) > 100  # el escaneo busca de verdad
    assert hallazgos(out.read_text(), vals["completos"], vals["tokens"]) == []


def test_real_traza_y_vistas_sin_pii(entorno_real, datos_reales):
    """Ni la traza del motor ni las vistas de estado exponen valores crudos."""
    from sim.config import SimConfig
    from sim.engine import Engine
    from sim.policies import GreedyBaselinePolicy
    from sim.predictors import TablaMedianasPredictor
    from sim.scenarios import generar_mundo

    vals = valores_sensibles_reales(entorno_real)
    cfg = SimConfig()
    m = generar_mundo(datos_reales, 777, "extremo", cfg)
    eng = Engine(m, GreedyBaselinePolicy(), TablaMedianasPredictor(datos_reales), cfg=cfg, trace=True)
    res = eng.run()
    texto = json.dumps(res["traza"]) + json.dumps(res["metricas"]) + json.dumps(eng.resumen_servicios(), default=str)
    texto += repr(m.info) + repr(m.plan) + repr(m.servicios[:3])
    assert hallazgos(texto, vals["completos"], vals["tokens"]) == []


def test_real_codigo_fuente_sin_valores_reales(entorno_real):
    """El repo es PUBLICO: ningun valor real completo (>= 8 caracteres) puede estar en sim/ (codigo ni tests)."""
    vals = [v for v in valores_sensibles_reales(entorno_real)["completos"] if len(v) >= 8]
    assert len(vals) > 100
    fuente = "".join(p.read_text(encoding="utf-8") for p in (REPO / "sim").rglob("*.py"))
    fuente += "".join(p.read_text(encoding="utf-8") for p in (REPO / "sim").rglob("*.md"))
    assert hallazgos(fuente, vals) == []
