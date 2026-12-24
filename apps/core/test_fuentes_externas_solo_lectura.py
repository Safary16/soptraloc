"""Blindaje permanente de las fuentes operativas externas.

Regla literal del dueño: 'planillas del mes intocables; réplicas anónimas solo para
entrenamiento; escribir solo en soptraloc'.

Las fuentes externas (Drive, Drivetech y TMS ajenos) son SOLO-LECTURA ABSOLUTA.
Este test prohíbe en ``apps/`` y ``sim/`` los verbos HTTP de escritura mediante
clientes de red y las escrituras de SDK/planillas identificables. Las escrituras
ORM sobre la base propia de soptraloc sí están permitidas. Las réplicas anónimas
para entrenamiento se materializan fuera del repo y nunca reescriben su origen.
"""
from __future__ import annotations

import ast
from pathlib import Path

from django.test import SimpleTestCase

_RAIZ = Path(__file__).resolve().parents[2]
_HTTP_CLIENTES = {"requests", "httpx", "aiohttp"}
_CONSTRUCTORES_HTTP = {
    "requests.session", "httpx.client", "httpx.asyncclient", "aiohttp.clientsession",
}
_VERBOS_HTTP = {"post", "put", "patch", "delete"}
_VERBOS_FUENTE = {
    "post", "put", "patch", "delete", "create", "update", "append", "insert",
    "batchupdate", "save", "savetimestamp", "write_text", "write_bytes",
}
_MARCAS_FUENTE = {
    "drive", "drivetech", "tms", "ziyu", "planilla", "planillas", "spreadsheet",
    "spreadsheets", "googleapis", "gspread",
}


def _puntos(nodo: ast.AST) -> str:
    if isinstance(nodo, ast.Name):
        return nodo.id
    if isinstance(nodo, ast.Attribute):
        base = _puntos(nodo.value)
        return f"{base}.{nodo.attr}" if base else nodo.attr
    if isinstance(nodo, ast.Call):
        return _puntos(nodo.func)
    return ""


def _tokens_fuente(texto: str) -> set[str]:
    limpio = "".join(caracter if caracter.isalnum() else " " for caracter in texto.lower())
    return set(limpio.split()).intersection(_MARCAS_FUENTE)


def escanear_escrituras_externas(fuente: str) -> list[str]:
    """Devuelve llamadas de escritura externa; una lista vacía es el gate."""
    arbol = ast.parse(fuente)
    aliases: dict[str, str] = {}
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.Import):
            for alias in nodo.names:
                aliases[alias.asname or alias.name.split(".")[0]] = alias.name
        elif isinstance(nodo, ast.ImportFrom) and nodo.module:
            for alias in nodo.names:
                aliases[alias.asname or alias.name] = f"{nodo.module}.{alias.name}"

    def resolver(nodo: ast.AST) -> str:
        puntos = _puntos(nodo)
        raiz, separador, resto = puntos.partition(".")
        if raiz in aliases:
            puntos = aliases[raiz] + (separador + resto if separador else "")
        return puntos.lower()

    clientes: set[str] = set()
    fuentes: set[str] = set()
    for nodo in ast.walk(arbol):
        asignaciones: list[ast.AST] = []
        valor: ast.AST | None = None
        if isinstance(nodo, (ast.Assign, ast.AnnAssign)):
            asignaciones = list(nodo.targets) if isinstance(nodo, ast.Assign) else [nodo.target]
            valor = nodo.value
        elif isinstance(nodo, ast.withitem) and nodo.optional_vars is not None:
            asignaciones = [nodo.optional_vars]
            valor = nodo.context_expr
        if valor is None:
            continue
        llamada = resolver(valor.func) if isinstance(valor, ast.Call) else ""
        for destino in asignaciones:
            if isinstance(destino, ast.Name):
                if llamada in _CONSTRUCTORES_HTTP:
                    clientes.add(destino.id)
                texto = ast.dump(valor, include_attributes=False).lower()
                if _tokens_fuente(texto):
                    fuentes.add(destino.id)

    padres = {
        hijo: padre for padre in ast.walk(arbol) for hijo in ast.iter_child_nodes(padre)
    }

    def escritura_interna_permitida(nodo: ast.Call) -> bool:
        """Única excepción preexistente: el cliente del OpenClaw propio, no una fuente."""
        argumento = nodo.args[0] if nodo.args else next(
            (keyword.value for keyword in nodo.keywords if keyword.arg == "url"), None
        )
        if argumento is not None and "openclaw" in ast.dump(argumento, include_attributes=False).lower():
            return True
        actual: ast.AST | None = nodo
        while actual is not None:
            if isinstance(actual, ast.ClassDef) and actual.name == "OpenClawService":
                return True
            actual = padres.get(actual)
        return False

    hallazgos: list[str] = []
    for nodo in ast.walk(arbol):
        if not isinstance(nodo, ast.Call):
            continue
        completo = resolver(nodo.func)
        cliente_http = completo.startswith(tuple(f"{lib}." for lib in _HTTP_CLIENTES))
        if isinstance(nodo.func, ast.Attribute):
            metodo = nodo.func.attr.lower()
            receptor = _puntos(nodo.func.value)
            raiz_receptor = receptor.partition(".")[0]
            cliente_http = cliente_http or raiz_receptor in clientes
        else:
            metodo = completo.rpartition(".")[2]
            receptor = completo
            raiz_receptor = ""
        externo = _tokens_fuente(receptor) or bool(raiz_receptor and raiz_receptor in fuentes)
        if metodo in _VERBOS_HTTP and cliente_http and not escritura_interna_permitida(nodo):
            hallazgos.append(f"línea {nodo.lineno}: HTTP de escritura {receptor}.{metodo}")
        if isinstance(nodo.func, ast.Attribute) and metodo in _VERBOS_FUENTE and externo:
            hallazgos.append(f"línea {nodo.lineno}: fuente mutable {receptor}.{metodo}")
    return hallazgos


class FuentesExternasSoloLecturaTests(SimpleTestCase):
    def test_fuentes_externas_solo_lectura(self):
        """Falla si una modificación reintroduce escritura Drive/Drivetech/TMS."""
        hallazgos: list[str] = []
        for carpeta in ("apps", "sim"):
            for ruta in sorted((_RAIZ / carpeta).rglob("*.py")):
                for hallazgo in escanear_escrituras_externas(ruta.read_text(encoding="utf-8")):
                    hallazgos.append(f"{ruta.relative_to(_RAIZ)}:{hallazgo}")
        self.assertEqual(hallazgos, [])

    def test_guarda_detecta_reintentos_tipicos(self):
        intentos = (
            "import requests\nrequests.post('https://drivetech.invalid/api', data={})",
            "from httpx import put\nput('https://drive.invalid/planilla')",
            "import requests\ns = requests.Session()\ns.delete('https://tms.invalid/1')",
            "import os, requests\nu = os.getenv('DRIVETECH_URL')\nrequests.post(u, data={})",
            "import requests\nurl = input()\nrequests.post(url, data={})",
            "planilla_mes.save('origen.xlsx')",
            "from googleapiclient.discovery import build\nsvc = build('drive', 'v3')\nsvc.files().update(fileId='x')",
        )
        for intento in intentos:
            with self.subTest(intento=intento):
                self.assertTrue(escanear_escrituras_externas(intento))

    def test_guarda_permite_lectura_y_base_propia(self):
        permitido = """
import requests
respuesta = requests.get('https://drivetech.invalid/gps')
requests.post('https://openclaw.invalid/message', json={'aviso': 'interno'})
Driver.objects.create(nombre='DRV-sintetico')
programacion.save(update_fields=['driver'])
"""
        self.assertEqual(escanear_escrituras_externas(permitido), [])
