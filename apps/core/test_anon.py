"""Tests de anonimización TOTAL (contenedores + CD + personas + empresa).

REGLA: solo datos SINTÉTICOS (el repo es público). Mapas temporales: nunca el mapa real.
Clave de test propia vía env: nunca la clave real.
"""
import json
import os
import stat
import tempfile
from pathlib import Path

os.environ.setdefault("SOPTRALOC_ANON_SECRET", "clave-solo-para-tests-no-es-la-real")

from apps.core import anon as anon_mod  # noqa: E402
from apps.core.anon import Anon  # noqa: E402


def _anon() -> Anon:
    return Anon(map_path=Path(tempfile.mkdtemp(prefix="anon-test-")) / "anon_map.json")


def test_anon_total_pii_fuera_pero_geom_conservado():
    out = Anon.anonymize_service({
        "contenedor": "TSTU1234565", "destino": "CD Sintetico Norte", "cliente": "Cliente Sintetico",
        "conductor": "PERSONA SINTETICA UNO", "rut": "11111111-1", "patente": "ZZZZ99",
        "peso": 7046.5, "lat": -33.4518, "lng": -70.6721,
    }, anon=_anon())
    assert out["contenedor_pseudo"].startswith("CNT-")
    assert out["destino_pseudo"].startswith("CD-")
    texto = str(out)
    for crudo in ("TSTU1234565", "PERSONA", "11111111", "ZZZZ99", "Cliente Sintetico", "Sintetico Norte"):
        assert crudo not in texto, f"[{crudo}] debe salir anonimizado"
    assert out["lat"] == -33.4518 and out["lng"] == -70.6721
    assert out["peso"] == 7046.5


def test_pseud_determinista_y_normalizado():
    a, b = _anon(), _anon()
    assert a.pseudonym_container("TSTU1234565") == b.pseudonym_container("tstu 1234565 ")


def test_extras_descartados_sin_inventar():
    out = Anon.anonymize_service({"contenedor": "TSTU1234565", "extra_secreto": "no-presente"}, anon=_anon())
    assert "extra_secreto" in out["_extra_descartado"]
    assert "no-presente" not in str(out)


def test_sin_clave_falla_fuerte():
    viejo_env = os.environ.pop("SOPTRALOC_ANON_SECRET", None)
    viejo_path = anon_mod.SECRET_PATH
    anon_mod.SECRET_PATH = Path(tempfile.mkdtemp(prefix="anon-test-")) / "no-existe"
    try:
        try:
            anon_mod._secret_key()
        except anon_mod.AnonKeyMissing:
            pass
        else:
            raise AssertionError("sin clave, anon debe fallar fuerte (nunca usar una clave adivinable)")
    finally:
        anon_mod.SECRET_PATH = viejo_path
        if viejo_env is not None:
            os.environ["SOPTRALOC_ANON_SECRET"] = viejo_env


def test_clave_distinta_cambia_seudonimo():
    viejo_env = os.environ.get("SOPTRALOC_ANON_SECRET")
    try:
        os.environ["SOPTRALOC_ANON_SECRET"] = "clave-test-A"
        p1 = _anon().pseudonym_patente("ZZZZ99")
        os.environ["SOPTRALOC_ANON_SECRET"] = "clave-test-B"
        p2 = _anon().pseudonym_patente("ZZZZ99")
        assert p1 != p2
    finally:
        if viejo_env is not None:
            os.environ["SOPTRALOC_ANON_SECRET"] = viejo_env


def test_persistencia_atomica_corrige_mapa_preexistente_0644(tmp_path, monkeypatch):
    path = tmp_path / "mapa.json"
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o644)
    observado = {}
    replace_real = anon_mod.os.replace

    def replace_verificado(origen, destino):
        # El PII nuevo solo puede existir en el temporal, ya con modo 0600.
        observado["modo_temporal"] = stat.S_IMODE(os.stat(origen).st_mode)
        observado["contenido_anterior"] = Path(destino).read_text(encoding="utf-8")
        return replace_real(origen, destino)

    monkeypatch.setattr(anon_mod.os, "replace", replace_verificado)
    crudo = "CLIENTE SINTETICO PARA PERMISOS"
    Anon(path).pseudonym_cliente(crudo)
    assert observado["modo_temporal"] == 0o600
    assert crudo not in observado["contenido_anterior"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o700


def test_mapa_reverso_distingue_tipo_y_sobrevive_recarga(tmp_path):
    path = tmp_path / "mapa.json"
    anon = Anon(path)
    crudo = "MISMO DESTINO SINTETICO"
    cliente = anon.pseudonym_cliente(crudo)
    cd = anon.pseudonym_cd(crudo)
    assert cliente != cd

    recargado = Anon(path)
    assert recargado.pseudonym_cliente(crudo) == cliente
    assert recargado.pseudonym_cd(crudo) == cd
    assert recargado._cache[f"CV|{crudo}"] == cliente
    assert recargado._cache[f"CD|{crudo}"] == cd


def test_mapa_reverso_v1_sigue_leyendose(tmp_path):
    crudo = "CLIENTE SINTETICO LEGADO"
    canon = crudo.upper().strip()
    original = Anon(tmp_path / "original.json").pseudonym_cliente(crudo)
    path = tmp_path / "legado.json"
    path.write_text(json.dumps({canon: original}), encoding="utf-8")

    recargado = Anon(path)
    assert recargado.pseudonym_cliente(crudo) == original
    assert recargado._cache[f"CV|{canon}"] == original
