"""El visor genera HTML valido, autocontenido y con los elementos del juego."""

from __future__ import annotations

from html.parser import HTMLParser

from modo_dios.escenarios import cargar_escenario, ejecutar
from modo_dios.visor import generar_html


class _Chequeo(HTMLParser):
    def __init__(self):
        super().__init__()
        self.etiquetas = []
        self.errores = []

    def handle_starttag(self, tag, attrs):
        self.etiquetas.append(tag)

    def handle_endtag(self, tag):
        pass

    def error(self, message):  # pragma: no cover - solo versiones antiguas
        self.errores.append(message)


def test_visor_html_valido_y_autocontenido(datos_sint):
    esc = cargar_escenario("dia_normal")
    res = ejecutar(esc, "greedy", hasta="10:00", snapshots=True, paso=30, datos=datos_sint)
    assert len(res["snapshots"]) >= 5
    html = generar_html(esc, "greedy", res["snapshots"])

    assert html.startswith("<!DOCTYPE html>")
    assert "<style>" in html and "<script>" in html
    assert "http://" not in html and "https://" not in html
    assert "<link" not in html and "<img" not in html
    assert "cdn" not in html.lower()
    for marca in ("timeline", "play", "gantt", "criticos", "factor", "pivote"):
        assert marca in html
    p = _Chequeo()
    p.feed(html)
    assert "script" in p.etiquetas and "style" in p.etiquetas
    assert "html" in p.etiquetas and "body" in p.etiquetas
    assert not p.errores
