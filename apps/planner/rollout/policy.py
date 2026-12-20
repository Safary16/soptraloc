"""Politica rollout: greedy como base, delta-simulacion CRN y mejora significativa.

Todos los parametros tienen default y pueden cambiarse por variables de entorno
ROLLOUT_K, ROLLOUT_F, ROLLOUT_HORIZON_MIN, ROLLOUT_SEED, ROLLOUT_COSTO_CAMBIO
y ROLLOUT_PESO_VENTANA. ROLLOUT_RIESGO activa eventos a tasas base y un shock
de dia; ROLLOUT_GATE_VENTANA exige ademas mejora de tardios mayor que 2 SE.
EXPO nunca participa de alternativas ni de repivotes.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, replace
from time import perf_counter
from typing import Dict, List, Optional, Sequence

import numpy as np

from sim.interfaces import Alerta, Asignacion, Cambio, Estado
from sim.planning import posicion_edf, proyectar_cola
from sim.policies import GreedyBaselinePolicy

from .delta_sim import Accion, DeltaSimulator, evaluar_mejora


@dataclass(frozen=True)
class _Candidato:
    peso: float
    accion: Accion


def _entero_env(nombre: str, default: int) -> int:
    try:
        return int(os.environ.get(nombre, default))
    except ValueError:
        return default


def _flotante_env(nombre: str, default: float) -> float:
    try:
        return float(os.environ.get(nombre, default))
    except ValueError:
        return default


def _booleano_env(nombre: str, default: bool = False) -> bool:
    crudo = os.environ.get(nombre)
    if crudo is None:
        return default
    return crudo.strip().lower() in ("1", "true", "si", "yes", "on")


class RolloutPolicy:
    """Una instancia por rollout; el cargador del gimnasio usa el constructor vacio."""

    nombre = "rollout_delta"

    def __init__(self, *, k: Optional[int] = None, f: Optional[int] = None,
                 horizonte_min: Optional[float] = None, seed: Optional[int] = None,
                 costo_cambio_min: Optional[float] = None,
                 penalizacion_ventana_min: Optional[float] = None,
                 riesgo_base: Optional[bool] = None, sigma_dia: Optional[float] = None,
                 gate_ventana: Optional[bool] = None):
        self.k = min(10, max(1, _entero_env("ROLLOUT_K", 10) if k is None else int(k)))
        self.f = max(2, _entero_env("ROLLOUT_F", 300) if f is None else int(f))
        horizonte = _flotante_env("ROLLOUT_HORIZON_MIN", 90.0) if horizonte_min is None else horizonte_min
        self.seed = _entero_env("ROLLOUT_SEED", 20261219) if seed is None else int(seed)
        self.costo_cambio_min = (
            _flotante_env("ROLLOUT_COSTO_CAMBIO", 20.0)
            if costo_cambio_min is None else float(costo_cambio_min)
        )
        penalizacion = (
            _flotante_env("ROLLOUT_PESO_VENTANA", 60.0)
            if penalizacion_ventana_min is None else float(penalizacion_ventana_min)
        )
        self.penalizacion_ventana_min = float(penalizacion)
        self.riesgo_base = (
            _booleano_env("ROLLOUT_RIESGO", True) if riesgo_base is None else bool(riesgo_base)
        )
        self.gate_ventana = (
            _booleano_env("ROLLOUT_GATE_VENTANA", True) if gate_ventana is None else bool(gate_ventana)
        )
        self.sigma_dia = (
            _flotante_env("ROLLOUT_SIGMA_DIA", 0.10) if sigma_dia is None else float(sigma_dia)
        )
        self.sim = DeltaSimulator(
            horizonte_min=horizonte, penalizacion_ventana_min=penalizacion, seed=self.seed,
            riesgo_base=self.riesgo_base, sigma_dia=self.sigma_dia,
        )
        self.base = GreedyBaselinePolicy()
        self.latencias_ms: List[float] = []
        self.t_f_ms: List[float] = []
        self.historial: List[Dict[str, float]] = []
        self.n_adoptadas = 0
        self._n_evaluadas = 0

    def estadisticas(self) -> Dict[str, object]:
        """Latencias en ms; t_f incluye compilacion amortizada entre k*F futuros."""

        def percentil(xs, q):
            return float(np.percentile(np.asarray(xs, dtype=float), q)) if xs else None

        return {
            "config": {
                "k": self.k, "f": self.f, "costo_cambio_min": self.costo_cambio_min,
                "penalizacion_ventana_min": self.penalizacion_ventana_min,
                "riesgo_base": self.riesgo_base, "sigma_dia": self.sigma_dia,
                "gate_ventana": self.gate_ventana,
            },
            "n_decisiones": len(self.latencias_ms),
            "n_adoptadas": self.n_adoptadas,
            "latencia_p50_ms": percentil(self.latencias_ms, 50),
            "latencia_p95_ms": percentil(self.latencias_ms, 95),
            "t_f_mediano_ms": percentil(self.t_f_ms, 50),
            "historial": list(self.historial),
        }

    def _colas(self, estado: Estado, accion: Accion):
        from .delta_sim import _plan

        return _plan(estado, accion)

    @staticmethod
    def _proyeccion(estado: Estado, camion_id: str, cola, indice: int):
        return proyectar_cola(estado, estado.camion(camion_id), cola)[indice]

    def _simples_asignacion(self, estado: Estado, base: Accion,
                            colas_base) -> List[_Candidato]:
        out: List[_Candidato] = []
        disp = {c.id: c for c in estado.disponibles() if not c.en_falla}
        for indice, a in enumerate(base.asignaciones):
            s = estado.servicio(a.servicio_id)
            if s.tipo_mov == "expo":
                continue
            for cid in sorted(disp):
                if cid == a.camion_id:
                    continue
                cola = list(colas_base[cid])
                pr = self._proyeccion(estado, cid, cola + [s], len(cola))
                if pr.p_ok < estado.cfg.conf_asignar:
                    continue
                eta_base = a.eta_cd_min if a.eta_cd_min is not None else pr.eta_cd
                nuevo = replace(
                    a, camion_id=cid, confianza=pr.p_ok, eta_cd_min=pr.eta_cd,
                    posicion=None, motivo="rollout_camion_alcanzable",
                )
                asignaciones = list(base.asignaciones)
                asignaciones[indice] = nuevo
                out.append(_Candidato(
                    float(eta_base - pr.eta_cd),
                    Accion(f"asignar:{s.id}:{cid}", tuple(asignaciones)),
                ))
        return out

    def _swaps_asignacion(self, estado: Estado, base: Accion) -> List[_Candidato]:
        """Intercambios entre vecinos EDF; como mucho dos vecinos por servicio."""

        out: List[_Candidato] = []
        items = base.asignaciones
        for i, a in enumerate(items):
            sa = estado.servicio(a.servicio_id)
            if sa.tipo_mov == "expo":
                continue
            for j in (i + 1, i + 2):
                if j >= len(items):
                    continue
                b = items[j]
                sb = estado.servicio(b.servicio_id)
                if sb.tipo_mov == "expo" or a.camion_id == b.camion_id:
                    continue
                aa = replace(a, camion_id=b.camion_id, motivo="rollout_intercambio_vecino")
                bb = replace(b, camion_id=a.camion_id, motivo="rollout_intercambio_vecino")
                propuesta = list(items)
                propuesta[i], propuesta[j] = aa, bb
                accion = Accion(f"swap:{sa.id}:{sb.id}", tuple(propuesta))
                colas, _ = self._colas(estado, accion)
                nuevos = []
                factible = True
                mejora_nominal = 0.0
                for indice, original, nuevo in ((i, a, aa), (j, b, bb)):
                    cola = colas[nuevo.camion_id]
                    pos = next(k for k, q in enumerate(cola) if q.id == nuevo.servicio_id)
                    pr = self._proyeccion(estado, nuevo.camion_id, cola, pos)
                    if pr.p_ok < estado.cfg.conf_asignar:
                        factible = False
                        break
                    eta0 = original.eta_cd_min if original.eta_cd_min is not None else pr.eta_cd
                    mejora_nominal += float(eta0 - pr.eta_cd)
                    nuevos.append((indice, replace(
                        nuevo, confianza=pr.p_ok, eta_cd_min=pr.eta_cd,
                    )))
                if factible:
                    for indice, nuevo in nuevos:
                        propuesta[indice] = nuevo
                    out.append(_Candidato(mejora_nominal, replace(accion, asignaciones=tuple(propuesta))))
        return out

    def _simples_repivot(self, estado: Estado, base: Accion, alertas: Sequence[Alerta],
                         colas_base) -> List[_Candidato]:
        out: List[_Candidato] = []
        disp = {c.id: c for c in estado.disponibles() if not c.en_falla}
        base_por_servicio = {ch.servicio_id: ch for ch in base.cambios}
        for a in alertas[:max(3, self.k)]:
            s = estado.servicio(a.servicio_id)
            anterior = base_por_servicio.get(s.id)
            for cid in sorted(disp):
                if cid == s.camion or cid in s.camiones_previos:
                    continue
                if anterior is not None and anterior.camion_id == cid:
                    continue
                cola = [q for q in colas_base[cid] if q.id != s.id]
                pos = posicion_edf(cola, s)
                tentativa = cola[:pos] + [s] + cola[pos:]
                pr = self._proyeccion(estado, cid, tentativa, pos)
                if pr.p_ok < estado.cfg.conf_pivot:
                    continue
                cambio = Cambio(
                    s.id, "reasignar", pr.p_ok, camion_id=cid, posicion=pos,
                    motivo="rollout_camion_alcanzable",
                )
                cambios = [ch for ch in base.cambios if ch.servicio_id != s.id]
                cambios.append(cambio)
                delta_nuevo = pr.eta_cd - s.ventana[1]
                out.append(_Candidato(
                    float(a.delta_min - delta_nuevo),
                    Accion(f"repivot:{s.id}:{cid}", cambios=tuple(cambios)),
                ))
        return out

    def _elige(self, estado: Estado, acciones: Sequence[Accion], tipo: str,
               inicio: float):
        if len(acciones) == 1:
            self.latencias_ms.append((perf_counter() - inicio) * 1000.0)
            return acciones[0]
        self._n_evaluadas += 1
        seed = self.seed + 1000003 * self._n_evaluadas
        resultado = self.sim.evaluar(estado, acciones, f=self.f, seed=seed)
        base = acciones[0]
        mejor_indice = 0
        mejor_delta = 0.0
        mejor_se = 0.0
        for i in range(1, len(acciones)):
            alternativa = acciones[i]
            comp = evaluar_mejora(
                resultado.costos[0], resultado.costos[i],
                costo_base=self.costo_cambio_min * base.n_reasignaciones,
                costo_alternativa=self.costo_cambio_min * alternativa.n_reasignaciones,
            )
            if comp.adopta and self.gate_ventana:
                if resultado.fuera_ventana is None:
                    raise RuntimeError("gate de ventana sin metrica de tardios")
                mejora_ventana = evaluar_mejora(
                    resultado.fuera_ventana[0], resultado.fuera_ventana[i], z=2.0,
                )
                if not mejora_ventana.adopta:
                    continue
            if comp.adopta and comp.delta > mejor_delta:
                mejor_indice, mejor_delta, mejor_se = i, comp.delta, comp.se
        elegida = acciones[mejor_indice]
        if mejor_indice:
            self.n_adoptadas += 1
        latencia_ms = (perf_counter() - inicio) * 1000.0
        t_f_ms = 1000.0 * resultado.segundos / (len(acciones) * self.f)
        self.latencias_ms.append(latencia_ms)
        self.t_f_ms.append(t_f_ms)
        self.historial.append({
            "tipo": tipo, "latencia_ms": latencia_ms, "t_f_ms": t_f_ms,
            "k": len(acciones), "f": self.f, "candidato": mejor_indice,
            "delta": mejor_delta, "se": mejor_se,
            "camiones_simulados": len(resultado.camiones_simulados),
        })
        return elegida

    def assign(self, estado: Estado) -> Sequence[Asignacion]:
        inicio = perf_counter()
        if not estado.pendientes():
            return []
        base = Accion("base", asignaciones=tuple(self.base.assign(estado)))
        if not base.asignaciones or self.k == 1:
            self.latencias_ms.append((perf_counter() - inicio) * 1000.0)
            return base.asignaciones
        colas, _ = self._colas(estado, base)
        alternativas = self._simples_asignacion(estado, base, colas)
        alternativas.extend(self._swaps_asignacion(estado, base))
        alternativas.sort(key=lambda x: (-x.peso, x.accion.nombre))
        acciones = [base] + [x.accion for x in alternativas[:self.k - 1]]
        return self._elige(estado, acciones, "assign", inicio).asignaciones

    def repivot(self, estado: Estado, alertas: Sequence[Alerta]) -> Sequence[Cambio]:
        inicio = perf_counter()
        pivotables = [a for a in alertas if a.pivotable and estado.servicio(a.servicio_id).tipo_mov != "expo"]
        if not pivotables:
            return []
        base = Accion("base", cambios=tuple(self.base.repivot(estado, pivotables)))
        if self.k == 1:
            self.latencias_ms.append((perf_counter() - inicio) * 1000.0)
            return base.cambios
        colas, _ = self._colas(estado, base)
        alternativas = self._simples_repivot(estado, base, pivotables, colas)
        alternativas.sort(key=lambda x: (-x.peso, x.accion.nombre))
        acciones = [base]
        if base.cambios:
            acciones.append(Accion("sin_cambio"))
        cupo = self.k - len(acciones)
        acciones.extend(x.accion for x in alternativas[:cupo])
        return self._elige(estado, acciones, "repivot", inicio).cambios
