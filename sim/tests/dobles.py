"""Dobles de prueba: politicas ADVERSARIALES que intentan violar los guardrails del motor."""

from __future__ import annotations

from typing import Any, Dict, Optional, Sequence

from sim.config import SimConfig
from sim.engine import Engine
from sim.interfaces import Alerta, Asignacion, Cambio, Estado
from sim.policies import GreedyBaselinePolicy
from sim.scenarios import generar_mundo


class _ConGreedy:
    """Delega assign en el baseline; las subclases solo redefinen repivot."""

    nombre = "doble"

    def __init__(self) -> None:
        self._g = GreedyBaselinePolicy()

    def assign(self, estado: Estado) -> Sequence[Asignacion]:
        return self._g.assign(estado)

    def repivot(self, estado: Estado, alertas: Sequence[Alerta]) -> Sequence[Cambio]:  # pragma: no cover
        return []


class PivotaTodo(_ConGreedy):
    """Propone reasignar Y reprogramar TODO lo visible (EXPO, en curso, retornos...), con confianza 0,99,
    ignorando alertas y `pivotable`. El motor debe contener todo."""

    nombre = "pivota_todo"

    def repivot(self, estado: Estado, alertas: Sequence[Alerta]) -> Sequence[Cambio]:
        out = []
        ids = [c.id for c in estado.camiones]
        for k, s in enumerate(sorted(estado.servicios, key=lambda x: x.id)):
            alt = [c for c in ids if c != s.camion]
            if alt:
                out.append(Cambio(s.id, "reasignar", 0.99, camion_id=alt[(k + int(estado.ahora)) % len(alt)]))
            out.append(Cambio(s.id, "reprogramar", 0.99, nueva_ventana=(s.ventana[0] + 30.0, s.ventana[1] + 30.0)))
        return out


class PingPong(_ConGreedy):
    """Intenta A->B->A: manda cada servicio alertado de vuelta al ultimo camion del que salio."""

    nombre = "ping_pong"

    def repivot(self, estado: Estado, alertas: Sequence[Alerta]) -> Sequence[Cambio]:
        out = []
        for a in alertas:
            s = estado.servicio(a.servicio_id)
            if s.camiones_previos:
                destino: Optional[str] = s.camiones_previos[-1]
            else:
                destino = next((c.id for c in estado.camiones if c.id != s.camion and c.estado != "ausente"), None)
            if destino:
                out.append(Cambio(s.id, "reasignar", 0.99, camion_id=destino))
        return out


class ConfFija:
    """Confianza fija para probar los umbrales: asigna todo al primer camion disponible (cola larga =>
    muchas alertas) y propone reasignar cada alerta pivotable con la confianza dada."""

    nombre = "conf_fija"

    def __init__(self, conf_asignar: float = 0.99, conf_pivot: float = 0.99) -> None:
        self.ca, self.cp = conf_asignar, conf_pivot

    def assign(self, estado: Estado) -> Sequence[Asignacion]:
        disp = estado.disponibles()
        if not disp:
            return []
        return [Asignacion(s.id, disp[0].id, self.ca) for s in estado.pendientes()]

    def repivot(self, estado: Estado, alertas: Sequence[Alerta]) -> Sequence[Cambio]:
        out = []
        for a in alertas:
            if not a.pivotable:
                continue
            s = estado.servicio(a.servicio_id)
            alt = [c.id for c in estado.camiones if c.id != s.camion and c.estado != "ausente" and c.id not in s.camiones_previos]
            if alt:
                out.append(Cambio(s.id, "reasignar", self.cp, camion_id=alt[0]))
        return out


def correr(datos, politica, estrato: str, seed: int, *, predictor, modo: str = "active",
           cfg: Optional[SimConfig] = None, trace: bool = False, determinista: bool = False) -> Dict[str, Any]:
    """Ejecuta un rollout y devuelve {'engine', 'resultado', 'mundo'}."""
    cfg = (cfg or SimConfig()).con(modo_pivote=modo)
    mundo = generar_mundo(datos, seed, estrato, cfg, determinista=determinista)
    pol = politica(mundo) if callable(politica) and not hasattr(politica, "assign") else politica
    eng = Engine(mundo, pol, predictor, cfg=cfg, trace=trace)
    res = eng.run()
    return {"engine": eng, "resultado": res, "mundo": mundo}
