"""Guard de vitrina pública para `panel/` (ENC4 Fase 1 — dictamen 27/39).

El panel se publica en GitHub Pages, o sea al mundo. `.github/workflows/anti-fuga.yml` escanea
`apps templates scripts config` y NO mira `panel/`, así que este test es el guardarrail de esa
carpeta: replica los mismos patrones del job (nombres de clientes, credenciales literales, rutas
privadas) y le suma lo propio del panel:

* `estado_dia.js` tiene que declarar `es_simulacion: true` (el HTML se autodestruye si no).
* Ningún valor puede ser un string que no sea seudónimo conocido (mismo predicado del exportador).
* Cero rutas absolutas de la caja (revelan usuario de la máquina).

Unidades: ninguna — son guardas de texto. PII-clean por construcción + verificado acá.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PANEL = REPO / "panel"
ARCHIVOS = sorted(p for p in PANEL.glob("*") if p.is_file() and p.suffix in {".html", ".js", ".py", ".md"})

# Mismos patrones del job anti-fuga (no se amplía el vocabulario acá: se copia del guard canonico).
NOMBRES_REALES = re.compile(r"\b(REDBULL|WALMART|TOTTUS|FALABELLA|RHEEM|MEDLOG|AGUNSA|SITRANS|TERCOP|CONT?OPSA)\b", re.I)
CREDENCIAL = re.compile(r"(password|passwd|api[_-]?key|secret|token)\s*=\s*['\"][^'\"]{8,}['\"]", re.I)
RUTA_PRIVADA = re.compile(r"/home/[a-z0-9._-]+/|/Users/[a-z0-9._-]+/|[A-Z]:\\Users\\")
PREDIO_OPERATIVO = re.compile(r"Agricultores|Maip[uú]", re.I)      # la base real del operador
CONTENEDOR_ISO = re.compile(r"\b[A-Z]{4}[0-9]{7}\b")               # formato real, sin prefijo SIM-


@pytest.mark.skipif(not PANEL.is_dir(), reason="panel/ no existe en este checkout")
def test_existen_los_archivos_del_panel():
    nombres = {p.name for p in ARCHIVOS}
    assert "index.html" in nombres, "el panel no puede publicarse sin su HTML"
    assert "estado_dia.js" in nombres, "falta el artefacto de datos del panel"
    assert "README.md" in nombres, "la vitrina pública necesita su letra: qué es y que es simulación"


@pytest.mark.skipif(not PANEL.is_dir(), reason="panel/ no existe en este checkout")
@pytest.mark.parametrize("archivo", ARCHIVOS, ids=lambda p: p.name)
def test_sin_nombres_reales_ni_credenciales(archivo: Path):
    texto = archivo.read_text(encoding="utf-8", errors="replace")
    assert not NOMBRES_REALES.search(texto), f"{archivo.name}: nombre real de cliente"
    assert not CREDENCIAL.search(texto), f"{archivo.name}: credencial literal"
    assert not RUTA_PRIVADA.search(texto), f"{archivo.name}: ruta privada de la caja"
    assert not PREDIO_OPERATIVO.search(texto), f"{archivo.name}: nombre del predio operativo real"
    # un contenedor ISO de 11 sin prefijo SIM- es formato real
    malos = [c for c in CONTENEDOR_ISO.findall(texto) if not c.startswith("SIM")]
    assert not malos, f"{archivo.name}: patrón de contenedor ISO real {malos[:3]}"


@pytest.mark.skipif(not PANEL.is_dir(), reason="panel/ no existe en este checkout")
def test_estado_decla_simulacion_dura():
    js = (PANEL / "estado_dia.js").read_text(encoding="utf-8")
    assert js.startswith("window.ESTADO = "), "formato esperado: window.ESTADO = {...}"
    est = json.loads(js[len("window.ESTADO = "):].rstrip().rstrip(";"))
    assert est.get("es_simulacion") is True, "el artefacto debe declararse simulación (True literal)"
    assert est.get("semilla"), "sin semilla no es reproducible"
    assert est.get("servicios") and est.get("frames"), "artefacto vacío: el panel no tiene nada que mostrar"


@pytest.mark.skipif(not PANEL.is_dir(), reason="panel/ no existe en este checkout")
def test_todos_los_ids_del_estado_son_seudonimos():
    """Mismo predicado del exportador: toda string del artefacto es seudónimo con forma conocida."""
    js = (PANEL / "estado_dia.js").read_text(encoding="utf-8")
    est = json.loads(js[len("window.ESTADO = "):].rstrip().rstrip(";"))
    permitido = re.compile(
        r"^(S\d+|T\d+|C\d+|HUB|CNT-[0-9a-f]+|PT-[0-9a-f]+|DRV-[0-9a-f]+|CD-[0-9a-f]+|LUG-[0-9a-f]+"
        r"|deadhead|imp|expo|llegada|desvio|enumerado|programado|llegado|no_entregado|interpolado"
        r"|campo|sintetico|falla|atasco|no-show|\d{4}-\d{2}-\d{2})$")
    esquema = {"fuentes"}          # prosa nuestra (rutas de código), declarada en el exportador
    malos: list[str] = []

    def caminar(x, ruta=""):
        if isinstance(x, dict):
            for k, v in x.items():
                if k in esquema:
                    continue
                caminar(v, f"{ruta}.{k}")
        elif isinstance(x, list):
            for i, v in enumerate(x):
                caminar(v, f"{ruta}[{i}]")
        elif isinstance(x, str) and not permitido.match(x):
            malos.append(f"{ruta}={x[:40]}")

    caminar(est)
    assert not malos, f"string que no es seudónimo en el artefacto público: {malos[:5]}"


@pytest.mark.skipif(not PANEL.is_dir(), reason="panel/ no existe en este checkout")
def test_html_no_puede_mostrar_produccion():
    """El sello no es decorativo: el HTML aborta si es_simulacion no es True literal."""
    html = (PANEL / "index.html").read_text(encoding="utf-8")
    assert "es_simulacion !== true" in html, "el guard duro del HTML desapareció"
    assert "SIMULACIÓN" in html and "NUNCA PRODUCCIÓN" in html, "el sello visible desapareció"
    # token de mapa en un Pages público = credencial expuesta (dictamen 39). Se busca el SDK y el
    # token, no la palabra: el comentario que explica por qué NO va menciona Mapbox por nombre.
    for veneno in ("api.mapbox.com", "mapbox-gl", "accessToken", "pk.", "MAPBOX_"):
        assert veneno not in html, f"prohibido SDK/token de mapa en Pages: {veneno}"
