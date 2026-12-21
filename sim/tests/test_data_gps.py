"""Pruebas de `sim/data_gps.py` con fixture propio: no tocan los archivos privados del tenant.

Lo que se prueba es lo que importa del pacto con Safari (20-12):
  * el mundo GPS esta APAGADO si nadie lo pide (`SOPTRALOC_MUNDO_GPS`);
  * cero geometria inventada: un par sin traza es T3 y `geometria()` rechaza en vez de dibujar;
  * la divisoria de vasos: los TIEMPOS se estiman solo con el corpus de desarrollo, asi que un par
    visto unicamente en dias held-out existe como geometria pero no entra al mundo asignable;
  * determinismo: dos cargas del mismo fixture dan el mismo `sha_mundo`;
  * el meta publica los TRES denominadores siempre juntos (ninguno se elige favorable).
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import pytest

from sim import data_gps as dg


# --------------------------------------------------------------------------------- fixture
def _encode(pts) -> str:
    """Codificador polyline estilo Google (el inverso de `_decodificar_polyline`)."""
    out = []
    prev_lat = prev_lng = 0
    for lat, lng in pts:
        d_lat = round(lat * 1e5) - prev_lat
        d_lng = round(lng * 1e5) - prev_lng
        prev_lat, prev_lng = round(lat * 1e5), round(lng * 1e5)
        for d in (d_lat, d_lng):
            n = ~(d << 1) if d < 0 else (d << 1)
            while n >= 0x20:
                out.append(chr((0x20 | (n & 0x1F)) + 63))
                n >>= 5
            out.append(chr(n + 63))
    return "".join(out)


def _cuadrado(lat: float, lng: float, lado_m: float = 300.0):
    d = lado_m / 111_320.0
    dl = lado_m / (111_320.0 * math.cos(math.radians(lat)))
    return [(lat, lng), (lat + d, lng), (lat + d, lng + dl), (lat, lng + dl)]


GEOCERCAS = {
    "g_base": ("BASE", -33.4757, -70.7711),
    "g_p2": ("P2", -33.5442, -70.7187),
    "g_p3": ("P3", -33.0690, -71.6349),
    "g_corredor": ("CORREDOR", -33.30, -70.90),  # diagonal enorme: NO es predio
}


def _lugar(gid: str) -> str:
    """Misma regla que `21_dia_real.py`: sha256("geo:<gid>")[:10] con prefijo LUG-."""
    return "LUG-" + hashlib.sha256(f"geo:{gid}".encode("utf-8")).hexdigest()[:10]


def _dia(fecha: str, filas) -> dict:
    """filas: [(camion, gid_o_None, t0_min, dur_min, lat, lng)] -> estancias + piernas encadenadas."""
    est, pie = [], []
    por_camion: dict[str, tuple] = {}
    t = 0.0
    for camion, gid, t0, dur, lat, lng in filas:
        est.append({
            "camion": camion, "t0": t0, "t1": t0 + dur * 60.0, "min": dur,
            "lat": lat, "lng": lng,
            "lugar": _lugar(gid) if gid else "LUG-cluster-01",
            "con_geocerca": bool(gid),
        })
        if gid and camion in por_camion:
            g_prev, lat_prev, lng_prev = por_camion[camion]
            if g_prev != gid:
                km = math.hypot((lat - lat_prev) * 111.32, (lng - lng_prev) * 111.32 * 105) / 100.0
                pie.append({
                    "camion": camion, "origen": _lugar(g_prev), "destino": _lugar(gid),
                    "t0": t, "t1": t + 20, "min": 20.0, "distancia_km": max(km, 0.5),
                    "vel_media_kmh": 40.0, "puntos": 12, "puntos_en_movimiento": 10,
                })
        if gid:
            por_camion[camion] = (gid, lat, lng)
        t += dur * 60.0 + 1200
    return {"dia": fecha, "n_camiones": 2, "n_piernas": len(pie), "estancias": est, "piernas": pie}


BASE_COORD = GEOCERCAS["g_base"][1:]
P2_COORD = GEOCERCAS["g_p2"][1:]
P3_COORD = GEOCERCAS["g_p3"][1:]


@pytest.fixture()
def mundo_dir(tmp_path: Path, monkeypatch):
    """Un campo falso: geocercas codificadas, dos dias (desarrollo y held-out) y sus CELDAS.

    Las celdas materializadas son obligatorias en modo mundo GPS (no hay geometria de respaldo),
    asi que el fixture tiene que darlas: se escriben con la identidad `LUG-` del fixture, en las
    DOS direcciones, y se apuntan por `CELDAS_POR_DEFECTO` para no depender del artefacto real.
    """
    items = []
    for gid, (_nombre, lat, lng) in GEOCERCAS.items():
        lado = 300.0 if gid != "g_corredor" else 40_000.0
        items.append({"_id": gid, "name": _nombre, "address": "privado",
                      "polyline": _encode(_cuadrado(lat, lng, lado))})
    geo = tmp_path / "geocercas.json"
    geo.write_text(json.dumps({"items": items}))

    campo = tmp_path / "campo"
    campo.mkdir()
    # 2026-12-01 = corpus de desarrollo. 2026-12-20 = dia nuevo (held-out).
    dev = _dia("2026-12-01", [
        ("PT-A", "g_base", 0, 60.0, *BASE_COORD),
        ("PT-A", "g_p2", 120, 30.0, *P2_COORD),
        ("PT-A", "g_base", 240, 45.0, *BASE_COORD),
        ("PT-B", "g_base", 0, 60.0, *BASE_COORD),
        ("PT-B", "g_p2", 120, 30.0, *P2_COORD),
        ("PT-B", "g_base", 240, 45.0, *BASE_COORD),
    ])
    nuevo = _dia("2026-12-20", [
        ("PT-A", "g_base", 0, 60.0, *BASE_COORD),
        ("PT-A", "g_p3", 120, 30.0, *P3_COORD),      # par nuevo, solo visto en held-out
        ("PT-A", "g_base", 240, 45.0, *BASE_COORD),
        ("PT-B", "g_base", 0, 60.0, *BASE_COORD),
        ("PT-B", None, 120, 30.0, -33.60, -70.80),      # sin geocerca: segunda clase declarada
    ])
    (campo / "dia_real_2026-12-01_v1.json").write_text(json.dumps(dev))
    (campo / "dia_real_2026-12-20_v1.json").write_text(json.dumps(nuevo))
    celdas = _celdas_fixture(tmp_path)
    monkeypatch.setattr(dg, "CELDAS_POR_DEFECTO", str(celdas))
    return geo, campo


def _celdas_fixture(tmp_path: Path, ruta: str = "celdas_fixture.parquet") -> Path:
    """Celdas materializadas del fixture: cadena recta en las DOS direcciones de cada par observado.

    Mismo esquema que `36_celdas_por_arista.py` (columnas y `seq` 0..n-1). Solo coordenadas
    generadas: no hay dato de cliente aca.
    """
    import pandas as pd

    coordenadas = {"g_base": BASE_COORD, "g_p2": P2_COORD, "g_p3": P3_COORD}
    filas = []
    for ga in ("g_base", "g_p2", "g_p3"):
        for gb in ("g_base", "g_p2", "g_p3"):
            if ga == gb:
                continue
            (la, ln), (ma, mn) = coordenadas[ga], coordenadas[gb]
            for i in range(6):
                f = i / 5.0
                filas.append({
                    "origen_lug": _lugar(ga), "destino_lug": _lugar(gb), "seq": i,
                    "h3": f"{ga}{gb}{i}", "lat": round(la + (ma - la) * f, 6),
                    "lng": round(ln + (mn - ln) * f, 6), "resolucion": 8, "travesias": 2,
                    "fraccion_travesias": 1.0, "tramos_descartados": 0,
                })
    destino = tmp_path / ruta
    pd.DataFrame(filas).to_parquet(destino)
    return destino


# --------------------------------------------------------------------------------------- tests
def test_apagado_sin_activador(mundo_dir):
    geo, campo = mundo_dir
    with pytest.raises(dg.MundoGPSInvalido, match="APAGADO por defecto"):
        dg.cargar_mundo_gps(campo_dir=campo, geocercas=geo, exigir_activacion=True)


def test_carga_y_los_tres_denominadores_juntos(mundo_dir, monkeypatch):
    monkeypatch.setenv(dg.ENV_ACTIVA, "1")
    geo, campo = mundo_dir
    m = dg.cargar_mundo_gps(campo_dir=campo, geocercas=geo)
    for clave in ("cobertura_paradas_pct", "cobertura_travesias_pct", "cobertura_lugares_pct"):
        assert clave in m.meta, f"falta el denominador {clave}"
    assert m.meta["piernas_compuestas"] == 0
    assert m.meta["regla_geometria"].startswith("solo traza observada")
    linea = dg.resumen(m.meta)
    assert "paradas" in linea and "travesias" in linea and "lugares" in linea, "el resumen debe publicar los tres"


def test_el_corredor_no_es_predio(mundo_dir, monkeypatch):
    """Una geocerca de 40 km de diagonal es un corredor de transito: no puede ser nodo."""
    monkeypatch.setenv(dg.ENV_ACTIVA, "1")
    geo, campo = mundo_dir
    predios = dg.cargar_predios(geo)
    assert "g_corredor" not in {g for g in predios}
    assert {"g_base", "g_p2"} <= set(predios)


def test_estratos_y_cero_geometria_inventada(mundo_dir, monkeypatch):
    monkeypatch.setenv(dg.ENV_ACTIVA, "1")
    geo, campo = mundo_dir
    m = dg.cargar_mundo_gps(campo_dir=campo, geocercas=geo)
    estratos = {a.estrato for a in m.aristas.values()}
    assert estratos <= {"T1", "T2"}                       # T3 no existe como arista
    base = m.meta["base_pseudo"]
    con_par = next(iter(m.aristas))
    raro = (base, "LUG-inexistente")
    with pytest.raises(dg.MundoGPSInvalido, match="T3"):
        m.geometria(*raro)
    assert m.geometria(*con_par) is not None              # lo observado sí se puede pedir


def test_tiempos_solo_del_corpus_de_desarrollo(mundo_dir, monkeypatch):
    """El par que solo aparecio en el dia held-out NO entra al mundo asignable (vaso 2)."""
    monkeypatch.setenv(dg.ENV_ACTIVA, "1")
    geo, campo = mundo_dir
    m = dg.cargar_mundo_gps(campo_dir=campo, geocercas=geo)
    p3 = dg.pseudo_predio("g_p3")
    sin_dev = [a for a in m.aristas.values() if a.sin_parametro_dev]
    assert sin_dev, "el fixture tiene un par visto solo en held-out y deberia estar marcado"
    assert all(a.min_med == 0.0 for a in sin_dev), "un par held-out no puede traer tiempo estimado"
    assert p3 not in m.topologia.nodos, "un predio sin tiempo estimado limpiamente no es asignable"
    assert m.meta["aristas_sin_parametro_dev"] >= 1


def test_determinismo_por_fixture(mundo_dir, monkeypatch):
    monkeypatch.setenv(dg.ENV_ACTIVA, "1")
    geo, campo = mundo_dir
    a = dg.cargar_mundo_gps(campo_dir=campo, geocercas=geo)
    b = dg.cargar_mundo_gps(campo_dir=campo, geocercas=geo)
    assert a.meta["sha_mundo"] == b.meta["sha_mundo"]


def test_sin_cache_de_geocercas_rechaza(tmp_path: Path, monkeypatch):
    monkeypatch.setenv(dg.ENV_ACTIVA, "1")
    campo = tmp_path / "campo"
    campo.mkdir()
    with pytest.raises(dg.MundoGPSInvalido):
        dg.cargar_mundo_gps(campo_dir=campo, geocercas=tmp_path / "no-existe.json")


# ------------------------------------------------------- eleccion del mundo de la corrida (cableado)
def test_el_selector_no_toca_el_mundo_sin_activador(monkeypatch):
    """Sin `SOPTRALOC_MUNDO_GPS` la corrida usa `cargar_datos` de siempre y no publica aviso."""
    monkeypatch.delenv(dg.ENV_ACTIVA, raising=False)
    marker = object()
    visto = {}

    def fake_cargar_datos(data_dir=None, **kw):
        visto["data_dir"] = data_dir
        return marker

    monkeypatch.setattr(dg, "cargar_datos", fake_cargar_datos)
    datos, aviso = dg.datos_de_corrida("DIR_DE_SIEMPRE")
    assert datos is marker, "sin activador debe quedar el mundo de siempre"
    assert aviso == "", "sin activador no hay que anunciar mundo GPS"
    assert visto["data_dir"] == "DIR_DE_SIEMPRE"


def test_el_selector_publica_qc_cuando_el_mundo_es_gps(mundo_dir, monkeypatch):
    """Con activador, el `Datos` lleva el QC de geometria: el informe sale con cobertura y techos."""
    monkeypatch.setenv(dg.ENV_ACTIVA, "1")
    geo, campo = mundo_dir
    datos, aviso = dg.datos_de_corrida(None, campo_dir=campo, geocercas=geo)
    assert "GPS observado" in aviso, f"el aviso debe nombrar el mundo: {aviso!r}"
    for clave in ("cobertura_geometria", "techos", "hueco_de_asignacion", "sha_mundo"):
        assert clave in datos.meta, f"falta {clave} en el meta publicado por la corrida"
    # C2: el hueco hub-centrico tiene nombre y deuda explícita, no se tapa
    h = datos.meta["hueco_de_asignacion"]
    assert h["nombre"] == "hueco_de_asignacion"
    assert h["prohibido_tapar_con"] == "geometria inventada ni nodos duplicados por gid"


def test_techo_de_segunda_clase_roto_no_publica_el_mundo(mundo_dir, monkeypatch):
    """C3: romper un techo numerico es un fallo duro, no un aviso al pie del informe."""
    monkeypatch.setenv(dg.ENV_ACTIVA, "1")
    geo, campo = mundo_dir
    monkeypatch.setattr(dg, "SEGUNDA_CLASE_MAX", 0.0)
    with pytest.raises(dg.MundoGPSInvalido, match="techos de QC rotos"):
        dg.cargar_mundo_gps(campo_dir=campo, geocercas=geo)


# ------------------------------------------------- celdas materializadas (geometria del mundo GPS)
def test_las_celdas_se_enlazan_por_direccion(mundo_dir, monkeypatch):
    """(a->b) y (b->a) son caminos distintos: invertir el unico sentido observado esta prohibido."""
    import pandas as pd
    monkeypatch.setenv(dg.ENV_ACTIVA, "1")
    geo, campo = mundo_dir
    m = dg.cargar_mundo_gps(campo_dir=campo, geocercas=geo)
    base = m.meta["base_pseudo"]
    p2, p3 = dg.pseudo_predio("g_p2"), dg.pseudo_predio("g_p3")
    # se borra el sentido p3->base (p3 no es asignable igual, asi que la topologia no se mueve):
    # lo que se prueba es que el sentido que queda NO puede usarse para dibujar el otro.
    crudo = pd.read_parquet(dg.CELDAS_POR_DEFECTO)
    sin_un_sentido = campo.parent / "celdas_un_sentido.parquet"
    crudo[~((crudo["origen_lug"] == p3) & (crudo["destino_lug"] == base))].to_parquet(sin_un_sentido)
    m2 = dg.cargar_mundo_gps(campo_dir=campo, geocercas=geo, celdas_aristas=sin_un_sentido)
    assert m2.meta["nodos_al_mundo"] == m.meta["nodos_al_mundo"], "el hueco no debe cambiar la topologia"
    assert len(m2.celdas_de(base, p3)) >= 2, "el sentido observado si se puede dibujar"
    with pytest.raises(dg.MundoGPSInvalido, match="sin celdas materializadas"):
        m2.celdas_de(p3, base)


def test_sin_camino_de_regreso_el_predio_no_entra_al_mundo(mundo_dir, monkeypatch):
    """Un nodo sin camino medido de vuelta no es asignable: el mundo se niega, no lo dibuja a mano."""
    import pandas as pd
    monkeypatch.setenv(dg.ENV_ACTIVA, "1")
    geo, campo = mundo_dir
    crudo = pd.read_parquet(dg.CELDAS_POR_DEFECTO)
    p2 = dg.pseudo_predio("g_p2")
    sin_regreso = campo.parent / "celdas_sin_regreso.parquet"
    crudo[~((crudo["origen_lug"] == p2) & (crudo["destino_lug"] != p2))].to_parquet(sin_regreso)
    with pytest.raises(dg.MundoGPSInvalido, match="no conectivo"):
        dg.cargar_mundo_gps(campo_dir=campo, geocercas=geo, celdas_aristas=sin_regreso)


def test_sha_mundo_cubre_las_celdas(mundo_dir, monkeypatch):
    """Determinismo de la GEOMETRIA: cambiar una celda cambia la huella del mundo."""
    import pandas as pd
    monkeypatch.setenv(dg.ENV_ACTIVA, "1")
    geo, campo = mundo_dir
    a = dg.cargar_mundo_gps(campo_dir=campo, geocercas=geo)
    b = dg.cargar_mundo_gps(campo_dir=campo, geocercas=geo)
    assert a.meta["sha_mundo"] == b.meta["sha_mundo"]
    movido = campo.parent / "celdas_movidas.parquet"
    crudo = pd.read_parquet(dg.CELDAS_POR_DEFECTO)
    crudo.loc[crudo.index[0], "lat"] = float(crudo.loc[crudo.index[0], "lat"]) + 0.01
    crudo.to_parquet(movido)
    c = dg.cargar_mundo_gps(campo_dir=campo, geocercas=geo, celdas_aristas=movido)
    assert c.meta["sha_mundo"] != a.meta["sha_mundo"], "la geometria materializada no entra en sha_mundo"


def test_meta_publica_la_ruta_no_la_carga(mundo_dir, monkeypatch):
    """`meta` dice DONDE esta la geometria; la secuencia no viaja en el meta (informes legibles)."""
    monkeypatch.setenv(dg.ENV_ACTIVA, "1")
    geo, campo = mundo_dir
    m = dg.cargar_mundo_gps(campo_dir=campo, geocercas=geo)
    qc = m.meta["geometria_celdas"]
    assert qc["ruta"].endswith("celdas_fixture.parquet")
    assert qc["pares"] >= 1 and qc["celdas"] >= 2
    assert "celdas_od" not in m.meta, "la carga no debe viajar en el meta"


def test_techo_roto_se_declara_en_modo_demostracion(mundo_dir, monkeypatch):
    """DEMOSTRACION no borra el techo roto: lo escribe en el meta con el sello puesto."""
    monkeypatch.setenv(dg.ENV_ACTIVA, "1")
    monkeypatch.setenv(dg.ENV_DEMOSTRACION, "1")
    geo, campo = mundo_dir
    monkeypatch.setattr(dg, "SEGUNDA_CLASE_MAX", 0.0)
    m = dg.cargar_mundo_gps(campo_dir=campo, geocercas=geo)
    assert m.meta["modo"] == "DEMOSTRACION"
    assert m.meta["techos_rotos_declarados"], "el techo roto tiene que quedar declarado"


def test_lo_estructural_no_lo_cubre_ninguna_demostracion(mundo_dir, monkeypatch):
    """Sin ninguna cadena medida el mundo NO se publica ni en DEMOSTRACION:ahi se inventaria."""
    import pandas as pd
    monkeypatch.setenv(dg.ENV_ACTIVA, "1")
    monkeypatch.setenv(dg.ENV_DEMOSTRACION, "1")
    geo, campo = mundo_dir
    vacio = campo.parent / "celdas_sin_predios.parquet"
    crudo = pd.read_parquet(dg.CELDAS_POR_DEFECTO)
    ajeno = crudo.copy()
    grupos = {k: i for i, k in enumerate(sorted(set(zip(crudo["origen_lug"], crudo["destino_lug"]))))}
    ajeno["origen_lug"] = ["LUG-ajeno%05d" % grupos[(o, d)] for o, d in
                           zip(crudo["origen_lug"], crudo["destino_lug"])]
    ajeno["destino_lug"] = ["LUG-otro%05d" % grupos[(o, d)] for o, d in
                            zip(crudo["origen_lug"], crudo["destino_lug"])]
    ajeno.to_parquet(vacio)
    with pytest.raises(dg.MundoGPSInvalido, match="no conectivo"):
        dg.cargar_mundo_gps(campo_dir=campo, geocercas=geo, celdas_aristas=vacio)
