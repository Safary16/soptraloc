"""EngineDios: el motor del gimnasio con reloj controlable e inyeccion de caos.

Subclase de `sim.engine.Engine` (NO se modifica sim/):
  * `run_until(t_min)` / `avanzar(minutos)`: corre el heap hasta un minuto y se detiene.
  * `snapshot()`: estado observable en el esquema EXACTO del RADAR (ver ESTADO_SCHEMA.md).
  * inyecciones deterministas en cualquier minuto: falla de camion, atasco de nodo o corredor,
    no-show, huelga, corte de ruta, servicio urgente nuevo y cierre temporal de CD.

Los handlers existentes del motor se reutilizan donde sirven (asignacion, detector, pivotes,
orquestacion de colas). La inyeccion de falla reutiliza la orquestacion de `_orfanar_cola` y
la restauracion se agenda como evento propio (E_DIOS) dentro del mismo heap.

Determinismo: misma seed + mismos eventos inyectados + misma politica => mismo resultado.
"""

from __future__ import annotations

import heapq
from dataclasses import replace
from typing import Any, Dict, List, Optional, Tuple

from sim.config import SimConfig
from sim.data import HUB
from sim.detector import proyectar_en_curso
from sim.engine import (
    E_ASIGNAR,
    E_FALLA,
    E_FIN,
    E_KICK,
    E_LLEGADA,
    E_NOSHOW,
    E_SHOCK,
    E_TICK,
    Engine,
    _EPS,
    _Servicio,
)
from sim.planning import cola_de, proyectar_cola
from sim.world import CamionSpec, Mundo, Shock

from .estado import Coordenadas

# Prioridad nueva: se procesa despues de los eventos base a igual instante.
E_DIOS = 8
DIOS_FIN_FALLA = 1

UMBRAL_CRITICO_MIN = 30.0


# ---------------------------------------------------------------------------------------
# utilidades de tiempo / ids
# ---------------------------------------------------------------------------------------
def parse_hora(valor: Any) -> float:
    """'14:30' -> 870.0; numeros se devuelven tal cual (minutos desde 00:00)."""
    if isinstance(valor, (int, float)):
        return float(valor)
    texto = str(valor).strip()
    if ":" in texto:
        h, m = texto.split(":", 1)
        return int(h) * 60.0 + int(m)
    return float(texto)


def fmt_hora(t_min: float) -> str:
    t = float(t_min)
    h = int(t // 60)
    m = int(round(t - h * 60))
    if m == 60:
        h, m = h + 1, 0
    return f"{h % 24:02d}:{m:02d}"


def _num(x: float) -> Any:
    """Numero limpio para JSON: int si es entero, si no 1 decimal."""
    if abs(x - round(x)) < 1e-6:
        return int(round(x))
    return round(float(x), 1)


def renombrar_camiones(mundo: Mundo) -> Mundo:
    """Renombra los camiones del mundo T01.. -> C01.. (ids del modo Dios).

    Es consistente con el plan nominal y los shocks del mundo (misma sustitucion).
    """
    def _ren(cid: str) -> str:
        if len(cid) == 3 and cid[0] in ("T", "C") and cid[1:].isdigit():
            return "C" + cid[1:]
        return cid

    camiones = [
        CamionSpec(_ren(c.id), c.patente, c.conductor, c.factor, c.ubicacion0)
        for c in mundo.camiones
    ]
    plan = {sid: _ren(cid) for sid, cid in mundo.plan.items()}
    shocks = [
        Shock(sh.tipo, sh.t_ini, sh.t_fin, sh.magnitud, tuple(_ren(x) for x in sh.camiones))
        for sh in mundo.shocks
    ]
    return replace(mundo, camiones=camiones, plan=plan, shocks=shocks)


class EngineDios(Engine):
    def __init__(self, mundo: Mundo, policy: Any, predictor: Any, *, cfg: Optional[SimConfig] = None,
                 trace: bool = False, max_traza: int = 20000,
                 coords: Optional[Coordenadas] = None):
        super().__init__(mundo, policy, predictor, cfg=cfg, trace=trace, max_traza=max_traza)
        self._iniciado = False
        self._fin_prog: Dict[int, Tuple[float, int]] = {}
        self._atascos_nodo: Dict[str, float] = {}
        self._atascos_corredor: Dict[Tuple[str, str], float] = {}
        self._cierres: Dict[str, float] = {}
        self._urgente_n = 0
        self.eventos_inyectados: List[Dict[str, Any]] = []
        self.historial: List[Dict[str, Any]] = []
        self.coords = coords if coords is not None else Coordenadas.desde_entorno()
        self._arrancar()
        self._procesar_hasta(self.cfg.t_inicio)

    # =============================================================== reloj e infraestructura
    def _arrancar(self) -> None:
        if self._iniciado:
            return
        self._iniciado = True
        self._corrido = True  # bloquea Engine.run; el modo Dios usa su propio loop
        cfg = self.cfg
        for s in self.servicios:
            if s.creado_t <= cfg.t_plan + _EPS:
                s.conocido = True
                s.estado = "pendiente"
                s.pendiente_desde = cfg.t_plan
            else:
                self._push(s.creado_t, E_LLEGADA, s.idx)
        self._pedir_asignar(cfg.t_plan)
        for k, sh in enumerate(self.m.shocks):
            if sh.tipo == "huelga":
                self._push(sh.t_ini, E_SHOCK, k)
        self._push(cfg.t_inicio, E_TICK)

    def _push(self, t: float, kind: int, a: int = 0, b: int = 0) -> None:
        if kind == E_FIN:
            c = self.camiones[a] if 0 <= a < len(self.camiones) else None
            if c is not None and c.fase == "espera":
                fin = self._cierres.get(c.fase_destino or "")
                if fin is not None and fin > t:
                    t = fin  # el CD cerrado retiene la espera hasta que reabre
            self._fin_prog[a] = (t, b)
        super()._push(t, kind, a, b)

    def run_until(self, t_min: float) -> Dict[str, Any]:
        self._procesar_hasta(parse_hora(t_min))
        return self.snapshot()

    def avanzar(self, minutos: float) -> Dict[str, Any]:
        return self.run_until(self.t + float(minutos))

    def run(self) -> Dict[str, Any]:  # noqa: D401 - firma compatible con Engine
        self._procesar_hasta(self.cfg.t_max)
        return self._resultado()

    def _procesar_hasta(self, t_obj: float) -> None:
        self._arrancar()
        t_obj = float(t_obj)
        if t_obj > self.cfg.t_max:
            t_obj = self.cfg.t_max
        if t_obj < self.t - 1e-9:
            return
        heap = self._heap
        while heap and heap[0][0] <= t_obj + _EPS:
            t, kind, _seq, a, b = heapq.heappop(heap)
            if t > self.cfg.t_max:
                break
            self.t = t
            self._despachar(kind, a, b)
        if t_obj > self.t:
            self.t = t_obj

    def _despachar(self, kind: int, a: int, b: int) -> None:
        if kind == E_FIN:
            self._h_fin(a, b)
        elif kind == E_FALLA:
            self._h_falla(a, b)
        elif kind == E_SHOCK:
            self._h_huelga(a)
        elif kind == E_NOSHOW:
            self._h_noshow(a, b)
        elif kind == E_LLEGADA:
            self._h_llegada(a)
        elif kind == E_KICK:
            self._kick(self.camiones[a])
        elif kind == E_ASIGNAR:
            self._asig_pedidos.discard(self.t)
            self._h_asignar()
        elif kind == E_DIOS:
            self._h_dios(a, b)
        else:
            self._h_tick()

    def _h_dios(self, ci: int, codigo: int) -> None:
        if codigo == DIOS_FIN_FALLA:
            c = self.camiones[ci]
            c.bloqueado = False
            c.en_falla = False
            c.falla_desde = None
            self._log("dios_falla_fin", camion=c.id)
            self._kick(c)
            self._pedir_asignar(self.t)

    # =============================================================== historial de decisiones
    def _colocar(self, s, c, pos, modo, conf, eta) -> None:
        antes = s.camion
        super()._colocar(s, c, pos, modo, conf, eta)
        self.historial.append({"t": round(self.t, 3), "servicio": s.id, "de": antes,
                               "a": c.id, "tipo": "asignar"})

    def _aplicar_pivote(self, s, ch, c_dest, alerta) -> None:
        antes = s.camion
        super()._aplicar_pivote(s, ch, c_dest, alerta)
        self.historial.append({
            "t": round(self.t, 3), "servicio": s.id, "de": antes,
            "a": c_dest.id if (ch.tipo == "reasignar" and c_dest is not None) else None,
            "tipo": ch.tipo,
        })

    # =============================================================== caos inyectado
    def _camion(self, camion_id: str):
        cid = str(camion_id).strip()
        c = self.cam_by_id.get(cid)
        if c is None and len(cid) == 3 and cid[0] in ("C", "T") and cid[1:].isdigit():
            c = self.cam_by_id.get(("C" if cid[0] == "T" else "T") + cid[1:])
        return c

    def _principales(self) -> List[_Servicio]:
        return [s for s in self.servicios if s.parent is None and s.tipo_mov in ("imp", "expo")]

    def _servicios_de_camion(self, c) -> List[str]:
        out: List[str] = []
        if c.actual is not None and c.actual.parent is None:
            out.append(c.actual.id)
        for i in c.cola:
            q = self.servicios[i]
            if q.parent is None:
                out.append(q.id)
        return out

    def _registrar(self, tipo: str, objetivo: str, *, duracion: Optional[float] = None,
                   afectados: Optional[List[str]] = None,
                   servicio_nuevo: Optional[str] = None) -> Dict[str, Any]:
        ev: Dict[str, Any] = {
            "t_min": round(self.t, 3), "tipo": tipo, "objetivo": objetivo, "origen": "inyectado",
            "duracion": None if duracion is None else float(duracion),
            "afectados": sorted(set(afectados or [])),
        }
        if servicio_nuevo:
            ev["servicio_nuevo"] = servicio_nuevo
        self.eventos_inyectados.append(ev)
        self._log("dios_evento", tipo=tipo, objetivo=objetivo)
        return ev

    def _abortar_actual(self, c) -> None:
        """Saca al camion de su servicio en curso; el servicio vuelve al pool si es principal."""
        s = c.actual
        if s is None:
            return
        c.actual = None
        c.token += 1
        c.fase = c.fase_inicio = c.fase_origen = c.fase_destino = None
        if s.parent is not None:
            s.estado = "completado"  # retorno vacio: no se reasigna
            return
        s.estado = "pendiente"
        s.camion = None
        s.pendiente_desde = self.t
        s.intentos += 1
        s.ev = None
        s.modo_asig = None
        s.conf_asig = None
        s.eta_pred_asig = None
        s.t_inicio = None
        s.llegada_cd = None

    def _extender_fase(self, c, nueva_fin: float) -> None:
        old = self._fin_prog.get(c.idx)
        if old is None or nueva_fin <= old[0] + 1e-9:
            return
        c.token += 1
        self._push(nueva_fin, E_FIN, c.idx, c.token)

    def _fin_de(self, c) -> float:
        return self._fin_prog.get(c.idx, (self.t, 0))[0]

    def _conduccion(self, c, root, leg, a, b, key) -> float:
        d = super()._conduccion(c, root, leg, a, b, key)
        extra = self._atascos_nodo.get(a, 0.0) + self._atascos_nodo.get(b, 0.0)
        extra += self._atascos_corredor.get((a, b), 0.0) + self._atascos_corredor.get((b, a), 0.0)
        if extra:
            d += extra
        return d

    def inyectar_falla(self, camion_id: str, duracion: float = 120.0) -> Dict[str, Any]:
        c = self._camion(camion_id)
        if c is None:
            raise ValueError(f"camion desconocido: {camion_id}")
        duracion = float(duracion)
        if duracion <= 0:
            raise ValueError("la duracion de la falla debe ser > 0")
        if c.bloqueado:
            raise ValueError(f"camion no disponible: {c.id}")
        afectados = self._servicios_de_camion(c)
        self._abortar_actual(c)
        c.bloqueado = True
        c.en_falla = True
        c.falla_desde = self.t
        self._orfanar_cola(c)
        self._push(self.t + duracion, E_DIOS, c.idx, DIOS_FIN_FALLA)
        self._pedir_asignar(self.t)
        return self._registrar("falla", c.id, duracion=duracion, afectados=afectados)

    def inyectar_no_show(self, camion_id: str) -> Dict[str, Any]:
        c = self._camion(camion_id)
        if c is None:
            raise ValueError(f"camion desconocido: {camion_id}")
        if c.bloqueado:
            raise ValueError(f"camion no disponible: {c.id}")
        afectados = self._servicios_de_camion(c)
        self._abortar_actual(c)
        c.bloqueado = True
        c.actual = None
        self._orfanar_cola(c)
        self._pedir_asignar(self.t)
        return self._registrar("no_show", c.id, afectados=afectados)

    def inyectar_huelga(self, camiones: List[str]) -> Dict[str, Any]:
        ids: List[str] = []
        afectados: List[str] = []
        for cid in camiones:
            c = self._camion(cid)
            if c is None:
                raise ValueError(f"camion desconocido: {cid}")
            ids.append(c.id)
            afectados.extend(self._servicios_de_camion(c))
            if not c.bloqueado:
                c.bloqueado = True  # termina lo que lleva, no toma nada nuevo
                self._orfanar_cola(c)
        if not ids:
            raise ValueError("huelga sin camiones")
        self._pedir_asignar(self.t)
        return self._registrar("huelga", ",".join(ids), afectados=afectados)

    def inyectar_corte(self, duracion: float = 120.0, magnitud: float = 0.6) -> Dict[str, Any]:
        duracion, magnitud = float(duracion), float(magnitud)
        if duracion <= 0:
            raise ValueError("la duracion del corte debe ser > 0")
        self.m.shocks.append(Shock("corte_ruta", self.t, self.t + duracion, magnitud=magnitud))
        afectados = [s.id for s in self._principales() if s.estado in ("asignado", "en_curso")]
        return self._registrar("corte", "ruta", duracion=duracion, afectados=afectados)

    def inyectar_urgente(self, destino: str, ventana_min: float = 60.0) -> Dict[str, Any]:
        destino = str(destino).strip()
        ventana_min = float(ventana_min)
        if ventana_min <= 0:
            raise ValueError("la ventana del urgente debe ser > 0")
        self._urgente_n += 1
        sid = f"U{self._urgente_n:03d}"
        idx = len(self.servicios)
        s = _Servicio(idx, sid, "imp", HUB, destino, HUB, self.t, self.t,
                      (self.t, self.t + ventana_min))
        s.conocido = True
        s.estado = "pendiente"
        s.pendiente_desde = self.t
        self.servicios.append(s)
        self.svc_by_id[sid] = s
        self._pedir_asignar(self.t)
        return self._registrar("urgente", destino, duracion=ventana_min,
                               afectados=[sid], servicio_nuevo=sid)

    def inyectar_cierre(self, nodo: str, minutos: float = 60.0) -> Dict[str, Any]:
        nodo = str(nodo).strip()
        minutos = float(minutos)
        if minutos <= 0:
            raise ValueError("el cierre debe durar > 0")
        fin = self.t + minutos
        self._cierres[nodo] = max(self._cierres.get(nodo, 0.0), fin)
        afectados = [s.id for s in self._principales()
                     if s.estado in ("pendiente", "asignado", "en_curso") and s.destino == nodo]
        for c in self.camiones:
            if c.actual is not None and c.fase == "espera" and c.fase_destino == nodo:
                self._extender_fase(c, max(self._fin_de(c), fin))
        return self._registrar("cierre", nodo, duracion=minutos, afectados=afectados)

    def inyectar_atasco(self, objetivo: str, minutos: float = 40.0) -> Dict[str, Any]:
        objetivo = str(objetivo).strip()
        minutos = float(minutos)
        if minutos <= 0:
            raise ValueError("el atasco debe sumar > 0 minutos")
        if ">" in objetivo:
            a, b = (x.strip() for x in objetivo.split(">", 1))
            if not a or not b:
                raise ValueError("corredor invalido (use A>B)")
            self._atascos_corredor[(a, b)] = self._atascos_corredor.get((a, b), 0.0) + minutos
            toca = lambda x, y: (x == a and y == b) or (x == b and y == a)  # noqa: E731
            objetivo_txt = f"{a}>{b}"
        else:
            self._atascos_nodo[objetivo] = self._atascos_nodo.get(objetivo, 0.0) + minutos
            toca = lambda x, y: x == objetivo or y == objetivo  # noqa: E731
            objetivo_txt = objetivo
        afectados: List[str] = []
        for c in self.camiones:
            if c.actual is None or c.fase not in ("deadhead", "carry", "retorno"):
                continue
            if toca(c.fase_origen or "", c.fase_destino or ""):
                self._extender_fase(c, self._fin_de(c) + minutos)
                if c.actual.parent is None:
                    afectados.append(c.actual.id)
        # el atasco es persistente: todo servicio activo que toque el nodo/corredor queda afectado
        for s in self._principales():
            if s.estado not in ("pendiente", "asignado", "en_curso"):
                continue
            pares = ((s.origen, s.destino), (s.destino, s.retorno))
            if any(toca(a, b) for a, b in pares):
                afectados.append(s.id)
        return self._registrar("atasco", objetivo_txt, duracion=minutos, afectados=afectados)

    def aplicar_evento(self, ev: Dict[str, Any]) -> Dict[str, Any]:
        """Aplica un evento de guion: {t, tipo, objetivo, ...} en el minuto actual."""
        tipo = str(ev.get("tipo", "")).strip().lower()
        objetivo = ev.get("objetivo", "")
        if tipo == "falla":
            dur = ev.get("duracion", ev.get("minutos", 120))
            return self.inyectar_falla(str(objetivo), float(dur))
        if tipo == "atasco":
            return self.inyectar_atasco(str(objetivo), float(ev.get("minutos", ev.get("duracion", 40))))
        if tipo == "no_show":
            return self.inyectar_no_show(str(objetivo))
        if tipo == "huelga":
            cams = ev.get("camiones")
            if cams is None:
                cams = [x.strip() for x in str(objetivo).split(",") if x.strip()]
            return self.inyectar_huelga(list(cams))
        if tipo == "corte":
            return self.inyectar_corte(float(ev.get("duracion", 120)),
                                       float(ev.get("magnitud", 0.6)))
        if tipo == "urgente":
            return self.inyectar_urgente(str(objetivo),
                                         float(ev.get("minutos", ev.get("ventana", 60))))
        if tipo == "cierre":
            return self.inyectar_cierre(str(objetivo),
                                        float(ev.get("minutos", ev.get("duracion", 60))))
        raise ValueError(f"tipo de evento desconocido: {tipo!r}")

    # =============================================================== snapshot / estado
    def _proyecciones(self) -> Dict[str, Any]:
        estado = self._snapshot()
        proy: Dict[str, Any] = {}
        for c in estado.camiones:
            pe = proyectar_en_curso(estado, c)
            if pe is not None:
                proy[pe.servicio_id] = pe
            if c.cola:
                cola = cola_de(estado, c)
                for s, pr in zip(cola, proyectar_cola(estado, c, cola)):
                    proy[s.id] = pr
        return proy

    def _eta_de(self, s: _Servicio, proy: Dict[str, Any]) -> Optional[float]:
        if s.llegada_cd is not None:
            return float(s.llegada_cd)
        if s.estado in ("entregado", "completado"):
            return None if s.t_entrega is None else float(s.t_entrega)
        pr = proy.get(s.id)
        if pr is not None:
            return float(pr.eta_cd)
        return None

    def _atraso_de(self, s: _Servicio, eta: Optional[float]) -> Optional[float]:
        if s.estado in ("entregado", "completado"):
            base = s.llegada_cd if s.llegada_cd is not None else s.t_entrega
            if base is None:
                return None
            return float(base) - float(s.ventana_original[1])
        if eta is not None:
            return float(eta) - float(s.ventana[1])
        if self.t > s.ventana[1]:
            return float(self.t - s.ventana[1])
        return None

    def _estado_camion(self, c) -> str:
        if c.bloqueado or c.en_falla:
            return "falla"
        if c.actual is None:
            return "libre"
        if c.fase in ("deadhead", "carry", "retorno"):
            return "en_ruta"
        return "en_cd"

    def _estado_servicio(self, s: _Servicio) -> str:
        if s.estado in ("entregado", "completado"):
            return "entregado"
        if s.estado in ("futuro", "pendiente"):
            return "programado"
        if self.t > s.ventana[1] + _EPS:
            return "atrasado"
        if s.estado == "asignado":
            return "asignado"
        if s.estado == "en_curso":
            return "en_ruta"
        return "programado"

    def _coord_camion(self, c) -> Tuple[Optional[float], Optional[float]]:
        if c.fase in ("deadhead", "carry", "retorno") and c.fase_origen and c.fase_destino:
            a = self.coords.nodo(c.fase_origen)
            b = self.coords.nodo(c.fase_destino)
            if a is None or b is None:
                return None, None
            ini = c.fase_inicio if c.fase_inicio is not None else self.t
            fin = self._fin_de(c)
            frac = 0.0 if fin <= ini else (self.t - ini) / (fin - ini)
            frac = min(1.0, max(0.0, frac))
            lat = a[0] + (b[0] - a[0]) * frac
            lng = a[1] + (b[1] - a[1]) * frac
            return round(lat, 6), round(lng, 6)
        p = self.coords.nodo(c.loc)
        if p is None:
            return None, None
        return p[0], p[1]

    def _eventos_export(self) -> List[Dict[str, Any]]:
        return [
            {"t_min": _num(e["t_min"]), "tipo": e["tipo"], "objetivo": e["objetivo"],
             "origen": e["origen"]}
            for e in self.eventos_inyectados
        ]

    def _pivotes_export(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for s in self._principales():
            for p in s.pivot_log:
                if p.get("tipo") == "reasignar":
                    out.append({"t_min": _num(p["t"]), "servicio": s.id,
                                "de": p.get("de"), "a": p.get("a")})
                else:
                    out.append({"t_min": _num(p["t"]), "servicio": s.id,
                                "de": s.camion, "a": None})
        out.sort(key=lambda x: (x["t_min"], x["servicio"]))
        return out

    def snapshot(self) -> Dict[str, Any]:
        """Estado observable actual con el esquema EXACTO del RADAR."""
        return self._snapshot_estado(detallado=False)

    def snapshot_visor(self) -> Dict[str, Any]:
        """Snapshot enriquecido para el visor (incluye fase, ventana original, llegada, etc.)."""
        return self._snapshot_estado(detallado=True)

    def _snapshot_estado(self, *, detallado: bool) -> Dict[str, Any]:
        proy = self._proyecciones()
        camiones: List[Dict[str, Any]] = []
        for c in self.camiones:
            lat, lng = self._coord_camion(c)
            servicio = None
            if c.actual is not None:
                servicio = c.actual.id if c.actual.parent is None else None
            elif c.cola:
                servicio = self.servicios[c.cola[0]].id
            fila: Dict[str, Any] = {
                "id": c.id, "lat": lat, "lng": lng, "estado": self._estado_camion(c),
                "servicio": servicio, "factor": round(float(c.factor), 4),
            }
            if detallado:
                fila["fase"] = c.fase
                fila["loc"] = c.loc
                fila["en_falla"] = bool(c.en_falla)
                fila["n_servicios"] = c.n_servicios
                fila["cola"] = [self.servicios[i].id for i in c.cola]
            camiones.append(fila)

        servicios: List[Dict[str, Any]] = []
        for s in self._principales():
            if not s.conocido:
                continue
            eta = self._eta_de(s, proy)
            atraso = self._atraso_de(s, eta)
            critico = atraso is not None and atraso > UMBRAL_CRITICO_MIN
            p = self.coords.nodo(s.destino)
            fila = {
                "id": s.id, "destino": s.destino,
                "lat": None if p is None else p[0], "lng": None if p is None else p[1],
                "ventana": [_num(s.ventana[0]), _num(s.ventana[1])],
                "eta_min": None if eta is None else _num(eta),
                "estado": self._estado_servicio(s), "critico": bool(critico),
                "expo": s.tipo_mov == "expo", "camion": s.camion,
            }
            if detallado:
                fila.update({
                    "origen": s.origen, "retorno": s.retorno, "tipo_mov": s.tipo_mov,
                    "ventana_original": [_num(s.ventana_original[0]), _num(s.ventana_original[1])],
                    "llegada_cd": None if s.llegada_cd is None else _num(s.llegada_cd),
                    "t_inicio": None if s.t_inicio is None else _num(s.t_inicio),
                    "t_entrega": None if s.t_entrega is None else _num(s.t_entrega),
                    "re_pivotes": s.re_pivotes, "atraso_min": None if atraso is None else _num(atraso),
                    "programado": bool(s.estado == "programado"),
                })
            servicios.append(fila)

        return {
            "t_min": _num(self.t),
            "hora": fmt_hora(self.t),
            "camiones": camiones,
            "servicios": servicios,
            "eventos": self._eventos_export(),
            "pivotes": self._pivotes_export(),
        }

    # =============================================================== metricas propias
    def metricas(self) -> Dict[str, Any]:
        """Metricas de la tarjeta de examen (incluye urgentes inyectados)."""
        proy = self._proyecciones()
        principales = [s for s in self._principales() if s.conocido]
        total = len(principales)
        llegadas = [s for s in principales if s.llegada_cd is not None]
        en_ventana = [s for s in llegadas if s.llegada_cd <= s.ventana_original[1] + _EPS]
        atrasos = [max(0.0, s.llegada_cd - s.ventana_original[1]) for s in llegadas]
        incendiados: List[str] = []
        for s in principales:
            eta = self._eta_de(s, proy)
            atraso = self._atraso_de(s, eta)
            if atraso is not None and atraso > UMBRAL_CRITICO_MIN:
                incendiados.append(s.id)
            elif s.estado in ("entregado", "completado") and s.llegada_cd is not None \
                    and s.llegada_cd - s.ventana_original[1] > UMBRAL_CRITICO_MIN:
                incendiados.append(s.id)
        pivotados = [s for s in principales if s.re_pivotes > 0]
        re_pivotes = sum(max(0, s.re_pivotes - 1) for s in principales)
        return {
            "total": total,
            "llegadas": len(llegadas),
            "no_entregados": total - len(llegadas),
            "pct_en_ventana": (100.0 * len(en_ventana) / total) if total else None,
            "atraso_medio_min": (sum(atrasos) / len(atrasos)) if atrasos else None,
            "atraso_max_min": max(atrasos) if atrasos else None,
            "criticos": len(incendiados),
            "incendiados": sorted(incendiados),
            "pivotes": len(pivotados),
            "re_pivotes": re_pivotes,
            "n_pivotes_total": self.n_pivotes,
            "n_asig_auto": self.n_asig_auto,
            "n_asig_manual": self.n_asig_manual,
        }

    def reaccion_a_evento(self, ev: Dict[str, Any]) -> Optional[float]:
        """Minuto (absoluto) de la primera decision de la politica atribuible al evento.

        Se considera reaccion el primer cambio (asignacion a otro camion, pivot o reprogramacion)
        posterior a `t_min` sobre alguno de los servicios afectados por la inyeccion.
        Devuelve None si la politica no reacciono.
        """
        t0 = float(ev["t_min"])
        afectados = set(ev.get("afectados") or [])
        nuevo = ev.get("servicio_nuevo")
        if nuevo:
            afectados.add(nuevo)
        if not afectados:
            return None
        for h in self.historial:
            if h["t"] + 1e-9 < t0:
                continue
            if h["servicio"] not in afectados:
                continue
            if h["tipo"] == "reprogramar" or h.get("a") != h.get("de"):
                return float(h["t"])
        return None
