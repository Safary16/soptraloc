"""El examen produce la tarjeta de notas greedy vs rollout con las mismas seeds."""

from __future__ import annotations

from modo_dios.examen import correr_examen, formatear_tarjeta


def test_examen_produce_tarjeta_de_notas(datos_sint):
    examen = correr_examen(["dia_normal"], datos=datos_sint)
    assert examen["escenarios"] == ["dia_normal"]
    tarjetas = examen["tarjetas"]["dia_normal"]
    assert set(tarjetas) == {"greedy", "rollout"}
    for pol in ("greedy", "rollout"):
        t = tarjetas[pol]
        m = t["metricas"]
        for clave in ("pct_en_ventana", "atraso_medio_min", "criticos", "incendiados",
                      "pivotes", "re_pivotes"):
            assert clave in m
        assert t["politica"] == pol
        assert t["escenario"] == "dia_normal"
        assert isinstance(t["reacciones"], list)
    tabla = formatear_tarjeta(examen)
    assert "| Escenario | Politica | % en ventana |" in tabla
    assert "| dia_normal | greedy |" in tabla
    assert "| dia_normal | rollout |" in tabla
    assert tabla.count("\n") >= 3
