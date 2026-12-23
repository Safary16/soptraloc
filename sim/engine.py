"""Motor de simulacion por eventos discretos (heapq) de UN dia de SOPTRALOC.

Ciclo de vida de un servicio (imp / expo), ejecutado por UN camion (par patente-conductor):

    deadhead (ubic -> P, vacio) -> dwell_P (carga en el retiro) -> carry (P -> D, cargado)
    -> [llegada al CD: se mide la ventana] -> espera (si llego antes de abrir) -> dwell_D
    (permanencia en el CD: la fuente de error grande) -> ENTREGADO
    -> retorno_vacio AUTOMATICO (hijo creado por el motor): retorno (D -> R, vacio) -> dwell_R

* Tiempos: la verdad se muestrea de forma PEREZOSA al empezar cada fase (`timemodel.TruthModel`),
  con numeros aleatorios por clave (servicio, fase): sin flujo secuencial => determinista y
  comparable entre politicas. La politica NUNCA ve duraciones futuras (solo `Estado`).
* Eventos aleatorios por servicio (probabilidades parametrizables): no_llega (el conductor no se
  presenta; se detecta tras `no_llega_deteccion_min`, el camion queda ausente y su cola vuelve al
  pool), camion_falla (reparacion que alarga un tramo; el camion lo reporta), atasco (retardo
  extra no observable salvo por el progreso). Shocks de cisne negro: huelga / corte de ruta.
* Politica enchufable (`Policy`): `assign` (asignacion; solo se aplica con confianza >=
  conf_asignar=0,65, el resto va al operador humano de respaldo) y `repivot` (cambios ante
  alertas del detector). Las reglas duras (EXPO inmutable, cooldown, max re_pivotes, ABA,
  conf_pivot=0,45) las impone `GuardRails` AQUI, no la politica.
* Modos de pivote: 'active' aplica, 'shadow' registra sugerencias sin aplicar (resultados
  identicos a 'off'), 'off' desactiva el detector.
"""

from __future__ import annotations

import heapq
import json
import math
import os
from typing import Any, Dict, List, Optional, Tuple

from .config import SimConfig
from .detector import Detector, GuardRails
from .interfaces import Asignacion, Cambio, CamionView, Estado, Policy, ServicioView, TimePredictor
from .world import Mundo

# tipos de evento (el valor numerico ES la prioridad a igual instante)
E_FIN, E_FALLA, E_SHOCK, E_NOSHOW, E_LLEGADA, E_KICK, E_ASIGNAR, E_TICK = range(8)

_EPS = 1e-9


class _Servicio:
    __slots__ = (
        "idx", "id", "contenedor", "tipo_mov", "origen", "destino", "retorno", "creado_t", "ready_t",
        "ventana", "ventana_original", "estado", "camion", "re_pivotes", "ultimo_pivote_t",
        "camiones_previos", "reprogramado", "pendiente_desde", "llegada_cd", "conocido", "intentos",
        "ev", "parent", "modo_asig", "conf_asig", "eta_pred_asig", "pivot_ts", "pivot_log", "t_inicio",
        "t_entrega", "con_evento", "req_humano", "n_sug", "ult_sug_t",
    )

    def __init__(self, idx: int, id_: str, tipo_mov: str, origen: str, destino: str, retorno: str,
                 creado_t: float, ready_t: float, ventana: Tuple[float, float], contenedor: str = "",
                 parent: "Optional[_Servicio]" = None):
        self.idx = idx
        self.id = id_
        self.contenedor = contenedor
        self.tipo_mov = tipo_mov
        self.origen = origen
        self.destino = destino
        self.retorno = retorno
        self.creado_t = creado_t
        self.ready_t = ready_t
        self.ventana = ventana
        self.ventana_original = ventana
        self.estado = "futuro"
        self.camion: Optional[str] = None
        self.re_pivotes = 0
        self.ultimo_pivote_t: Optional[float] = None
        self.camiones_previos: List[str] = []
        self.reprogramado = False
        self.pendiente_desde: Optional[float] = None
        self.llegada_cd: Optional[float] = None
        self.conocido = False
        self.intentos = 0
        self.ev: Optional[Dict[str, Any]] = None
        self.parent = parent
        self.modo_asig: Optional[str] = None
        self.conf_asig: Optional[float] = None
        self.eta_pred_asig: Optional[float] = None
        self.pivot_ts: List[float] = []
        self.pivot_log: List[Dict[str, Any]] = []
        self.t_inicio: Optional[float] = None
        self.t_entrega: Optional[float] = None
        self.con_evento = False
        self.req_humano = False
        self.n_sug = 0
        self.ult_sug_t: Optional[float] = None


class _Camion:
    __slots__ = (
        "idx", "id", "patente", "conductor", "factor", "loc", "actual", "cola", "bloqueado", "en_falla",
        "falla_desde", "fase", "fase_inicio", "fase_origen", "fase_destino", "token", "n_servicios", "kick_t",
    )

    def __init__(self, idx: int, spec):
        self.idx = idx
        self.id = spec.id
        self.patente = spec.patente
        self.conductor = spec.conductor
        self.factor = spec.factor
        self.loc = spec.ubicacion0
        self.actual: Optional[_Servicio] = None
        self.cola: List[int] = []  # indices de servicios asignados que aun no parten
        self.bloqueado = False
        self.en_falla = False
        self.falla_desde: Optional[float] = None
        self.fase: Optional[str] = None
        self.fase_inicio: Optional[float] = None
        self.fase_origen: Optional[str] = None
        self.fase_destino: Optional[str] = None
        self.token = 0
        self.n_servicios = 0
        self.kick_t: Optional[float] = None

    @property
    def estado(self) -> str:
        if self.bloqueado:
            return "ausente"
        return "en_servicio" if self.actual is not None else "libre"


def _gini(valores: List[float]) -> float:
    v = sorted(valores)
    n = len(v)
    s = sum(v)
    if n == 0 or s <= 0:
        return 0.0
    return sum((2 * (i + 1) - n - 1) * x for i, x in enumerate(v)) / (n * s)


class Engine:
    def __init__(self, mundo: Mundo, policy: Policy, predictor: TimePredictor, *,
                 cfg: Optional[SimConfig] = None, trace: bool = False, max_traza: int = 20000):
        self.m = mundo
        self.cfg = cfg or mundo.cfg
        if self.cfg.modo_pivote not in ("active", "shadow", "off"):
            raise ValueError(f"modo_pivote invalido: {self.cfg.modo_pivote!r}")
        self.policy = policy
        self.predictor = predictor
        self._nowcast_activo = False
        nowcast_spec = os.environ.get("SOPTRALOC_SIM_NOWCAST", "").strip()
        if nowcast_spec and nowcast_spec.lower() not in ("off", "0"):
            from .nowcast import NowcastPredictor

            if nowcast_spec.lower() == "on":
                params: Dict[str, Any] = {}
            else:
                with open(nowcast_spec, encoding="utf-8") as fh:
                    params = json.load(fh)
            self.predictor = NowcastPredictor(predictor, **params)
            self._nowcast_activo = True
            self.m.info["creencia"] = "nowcast"
        self.guard = GuardRails(self.cfg)
        self.detector = Detector(self.cfg, self.guard)
        self.trace = trace
        self.max_traza = max_traza
        self.traza: List[Dict[str, Any]] = []

        self.t = 0.0
        self._heap: List[Tuple[float, int, int, int, int]] = []
        self._seq = 0
        self._asig_pedidos: set = set()
        self._falla_pendiente: Optional[float] = None

        self.camiones = [_Camion(i, c) for i, c in enumerate(mundo.camiones)]
        self.cam_by_id = {c.id: c for c in self.camiones}
        self.servicios: List[_Servicio] = []
        for sp in mundo.servicios:
            s = _Servicio(len(self.servicios), sp.id, sp.tipo_mov, sp.origen, sp.destino, sp.retorno,
                          sp.creado_t, sp.ready_t, sp.ventana, sp.contenedor)
            self.servicios.append(s)
        self.n_main = len(self.servicios)
        self.svc_by_id = {s.id: s for s in self.servicios}

        # contadores
        self.min_vacio = 0.0
        self.min_carga = 0.0
        self.viajes_vacio = 0
        self.n_pivotes = 0
        self.n_sugerencias = 0
        self.n_asig_auto = 0
        self.n_asig_manual = 0
        self.n_asig_bajo_umbral = 0
        self.n_asig_invalidas = 0
        self.n_orfanos = 0
        self.n_no_llega = 0
        self.n_fallas = 0
        self.n_atascos = 0
        self.bloqueos: Dict[str, int] = {}
        self.serv_alertados: set = set()
        self.serv_alerta_alta: set = set()
        self.sugerencias: List[Dict[str, Any]] = []
        self._corrido = False

    # ================================================================= infraestructura
    def _push(self, t: float, kind: int, a: int = 0, b: int = 0) -> None:
        self._seq += 1
        heapq.heappush(self._heap, (t, kind, self._seq, a, b))

    def _log(self, evento: str, **kw: Any) -> None:
        if self.trace and len(self.traza) < self.max_traza:
            self.traza.append({"t": round(self.t, 3), "evento": evento, **kw})

    def _pedir_asignar(self, t: float) -> None:
        if t not in self._asig_pedidos:
            self._asig_pedidos.add(t)
            self._push(t, E_ASIGNAR)

    # ================================================================= vistas (solo lectura)
    def _vista_servicio(self, s: _Servicio) -> ServicioView:
        return ServicioView(
            id=s.id, contenedor=s.contenedor, tipo_mov=s.tipo_mov, origen=s.origen, destino=s.destino,
            retorno=s.retorno, creado_t=s.creado_t, ready_t=s.ready_t, ventana=s.ventana,
            ventana_original=s.ventana_original, estado=s.estado, camion=s.camion, re_pivotes=s.re_pivotes,
            ultimo_pivote_t=s.ultimo_pivote_t, camiones_previos=tuple(s.camiones_previos),
            reprogramado=s.reprogramado, pendiente_desde=s.pendiente_desde, llegada_cd=s.llegada_cd,
        )

    def _vista_camion(self, c: _Camion) -> CamionView:
        return CamionView(
            id=c.id, conductor=c.conductor, patente=c.patente, ubicacion=c.loc, estado=c.estado,
            en_falla=c.en_falla, falla_desde=c.falla_desde,
            servicio_actual=c.actual.id if c.actual is not None else None, fase=c.fase,
            fase_inicio=c.fase_inicio, fase_origen=c.fase_origen, fase_destino=c.fase_destino,
            cola=tuple(self.servicios[i].id for i in c.cola), n_servicios=c.n_servicios,
        )

    def _snapshot(self) -> Estado:
        activos = tuple(
            self._vista_servicio(s) for s in self.servicios
            if s.conocido and s.estado in ("pendiente", "asignado", "en_curso")
        )
        return Estado(
            ahora=self.t, dow=self.m.dow, camiones=tuple(self._vista_camion(c) for c in self.camiones),
            servicios=activos, cfg=self.cfg, predictor=self.predictor,
        )

    # ================================================================= ciclo principal
    def run(self) -> Dict[str, Any]:
        if self._corrido:
            raise RuntimeError("un Engine se ejecuta una sola vez")
        self._corrido = True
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

        heap = self._heap
        while heap:
            t, kind, _seq, a, b = heapq.heappop(heap)
            if t > cfg.t_max:
                break
            self.t = t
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
                self._asig_pedidos.discard(t)
                self._h_asignar()
            else:
                self._h_tick()
        return self._resultado()

    # ================================================================= handlers
    def _h_llegada(self, idx: int) -> None:
        s = self.servicios[idx]
        s.conocido = True
        s.estado = "pendiente"
        s.pendiente_desde = self.t
        self._log("llegada_servicio", servicio=s.id)
        self._pedir_asignar(self.t)

    def _h_asignar(self) -> None:
        if not any(s.estado == "pendiente" and s.conocido and s.parent is None for s in self.servicios):
            return
        estado = self._snapshot()
        for a in self.policy.assign(estado):
            self._aplicar_asignacion(a)

    def _aplicar_asignacion(self, a: Asignacion) -> None:
        s = self.svc_by_id.get(a.servicio_id)
        c = self.cam_by_id.get(a.camion_id)
        if s is None or c is None or s.estado != "pendiente" or not s.conocido or s.parent is not None or c.bloqueado:
            self.n_asig_invalidas += 1
            return
        conf = a.confianza
        if conf is None or not math.isfinite(conf):
            conf = 0.0
        conf = min(1.0, max(0.0, float(conf)))
        if conf + 1e-12 < self.cfg.conf_asignar:
            self.n_asig_bajo_umbral += 1
            self._log("asignacion_bajo_umbral", servicio=s.id, camion=c.id, conf=round(conf, 4))
            return
        self._colocar(s, c, a.posicion, "auto", conf, a.eta_cd_min)
        self.n_asig_auto += 1

    def _colocar(self, s: _Servicio, c: _Camion, pos: Optional[int], modo: str,
                 conf: Optional[float], eta: Optional[float]) -> None:
        s.estado = "asignado"
        s.camion = c.id
        s.modo_asig = modo
        s.conf_asig = conf
        s.eta_pred_asig = eta
        if pos is None or pos >= len(c.cola):
            c.cola.append(s.idx)
        else:
            c.cola.insert(max(0, int(pos)), s.idx)
        self._log("asignado", servicio=s.id, camion=c.id, modo=modo, conf=None if conf is None else round(conf, 4))
        self._kick(c)

    def _elegir_manual(self) -> Optional[_Camion]:
        mejor = None
        for c in self.camiones:
            if c.bloqueado:
                continue
            k = (len(c.cola) + (1 if c.actual is not None else 0), c.idx)
            if mejor is None or k < mejor[0]:
                mejor = (k, c)
        return mejor[1] if mejor else None

    def _manual(self) -> None:
        if not self.cfg.operador_respaldo:
            return
        pend = [s for s in self.servicios if s.estado == "pendiente" and s.conocido and s.parent is None]
        for s in sorted(pend, key=lambda x: (x.ventana[1], x.idx)):
            if self.t - (s.pendiente_desde or 0.0) < self.cfg.manual_delay_min - _EPS:
                continue
            c = self._elegir_manual()
            if c is None:
                return
            self._colocar(s, c, None, "manual", None, None)
            self.n_asig_manual += 1

    def _h_tick(self) -> None:
        self._h_asignar()
        self._manual()
        if self.cfg.modo_pivote != "off":
            self._detectar_y_pivotear()
        if self._sigue_vivo():
            self._push(self.t + self.cfg.monitor_min, E_TICK)

    def _sigue_vivo(self) -> bool:
        for s in self.servicios:
            if s.estado in ("futuro", "pendiente", "asignado", "en_curso"):
                return True
        return False

    # ----------------------------------------------------------------- detector / pivote
    def _detectar_y_pivotear(self) -> None:
        estado = self._snapshot()
        alertas = self.detector.evaluar(estado)
        if not alertas:
            return
        for a in alertas:
            self.serv_alertados.add(a.servicio_id)
            if a.severidad == "alta":
                self.serv_alerta_alta.add(a.servicio_id)
        for ch in self.policy.repivot(estado, alertas):
            self._procesar_cambio(ch, {a.servicio_id: a for a in alertas})

    def _bloquear(self, motivo: str, s: Optional[_Servicio]) -> None:
        self.bloqueos[motivo] = self.bloqueos.get(motivo, 0) + 1
        if s is not None and motivo == "MAX_RE_PIVOTES":
            s.req_humano = True
        self._log("cambio_bloqueado", servicio=None if s is None else s.id, motivo=motivo)

    def _procesar_cambio(self, ch: Cambio, alertas: Dict[str, Any]) -> None:
        s = self.svc_by_id.get(ch.servicio_id)
        if s is None or not s.conocido:
            self._bloquear("CAMBIO_INVALIDO", None)
            return
        c_dest = self.cam_by_id.get(ch.camion_id) if ch.camion_id else None
        motivo = self.guard.validar_cambio(s, ch, c_dest, self.t)
        if motivo is not None:
            self._bloquear(motivo, s)
            return
        al = alertas.get(s.id)
        if self.cfg.modo_pivote == "shadow":
            # sugiere sin aplicar; el tope/cooldown se cuentan sobre las sugerencias aceptadas
            s.re_pivotes += 1
            s.ultimo_pivote_t = self.t
            s.pivot_ts.append(self.t)
            if ch.tipo == "reasignar" and ch.camion_id:
                s.camiones_previos.append(ch.camion_id)  # no repetir el mismo destino sugerido
            self.n_sugerencias += 1
            self.sugerencias.append({
                "t": round(self.t, 3), "servicio": s.id, "tipo": ch.tipo, "de": s.camion, "a": ch.camion_id,
                "conf": round(float(ch.confianza), 4), "p_ok_antes": None if al is None else round(al.p_ok, 4),
            })
            self._log("sugerencia", servicio=s.id, tipo=ch.tipo, a=ch.camion_id)
            return
        self._aplicar_pivote(s, ch, c_dest, al)

    def _aplicar_pivote(self, s: _Servicio, ch: Cambio, c_dest: Optional[_Camion], alerta: Any) -> None:
        if ch.tipo == "reasignar":
            old = self.cam_by_id[s.camion] if s.camion else None
            if old is not None and s.idx in old.cola:
                old.cola.remove(s.idx)
            if old is not None:
                s.camiones_previos.append(old.id)
            pos = ch.posicion
            if pos is None or pos >= len(c_dest.cola):
                c_dest.cola.append(s.idx)
            else:
                c_dest.cola.insert(max(0, int(pos)), s.idx)
            s.camion = c_dest.id
            s.modo_asig = "auto"
            s.conf_asig = float(ch.confianza)
            s.eta_pred_asig = None
            s.pivot_log.append({"t": self.t, "tipo": "reasignar", "de": None if old is None else old.id, "a": c_dest.id})
            self._log("pivote", servicio=s.id, tipo="reasignar", de=None if old is None else old.id, a=c_dest.id)
            if old is not None:
                self._kick(old)
            self._kick(c_dest)
        else:
            s.ventana = (float(ch.nueva_ventana[0]), float(ch.nueva_ventana[1]))
            s.reprogramado = True
            s.pivot_log.append({"t": self.t, "tipo": "reprogramar", "ventana": s.ventana})
            self._log("pivote", servicio=s.id, tipo="reprogramar", ventana=s.ventana)
        s.re_pivotes += 1
        s.ultimo_pivote_t = self.t
        s.pivot_ts.append(self.t)
        self.n_pivotes += 1

    # ----------------------------------------------------------------- camiones y fases
    def _kick(self, c: _Camion) -> None:
        if c.bloqueado or c.actual is not None or not c.cola:
            return
        s = self.servicios[c.cola[0]]
        if self.t + _EPS >= s.ready_t:
            self._iniciar(c, s)
        elif c.kick_t != s.ready_t:
            c.kick_t = s.ready_t
            self._push(s.ready_t, E_KICK, c.idx)

    def _eventos(self, s: _Servicio) -> Dict[str, Any]:
        rng, p, cfg = self.m.rng, self.m.probs, self.cfg
        k = (s.id, s.intentos)
        sev = self.m.sev_atasco
        falla = rng.u("ev_f", *k) < p.get("camion_falla", 0.0)
        atasco = rng.u("ev_a", *k) < p.get("atasco", 0.0)
        return {
            "no_llega": rng.u("ev_nl", *k) < p.get("no_llega", 0.0),
            "falla_leg": rng.choice(("deadhead", "carry"), "ev_fl", *k) if falla else None,
            "falla_frac": rng.uniform(0.2, 0.9, "ev_ff", *k),
            "repair": rng.uniform(cfg.falla_reparacion_min[0], cfg.falla_reparacion_min[1], "ev_fr", *k),
            "falla_aplicada": False,
            "atasco_leg": rng.choice(("deadhead", "carry", "retorno"), "ev_al", *k) if atasco else None,
            "atasco_extra": max(5.0, rng.lognormal_mean_sd(
                cfg.atasco_extra_media_min * sev, cfg.atasco_extra_sd_min * sev, "ev_ae", *k)),
            "atasco_aplicado": False,
        }

    def _iniciar(self, c: _Camion, s: _Servicio) -> None:
        now = self.t
        c.cola.pop(0)
        s.estado = "en_curso"
        s.t_inicio = now
        c.actual = s
        s.ev = self._eventos(s)
        self._log("inicio_servicio", servicio=s.id, camion=c.id)
        if s.ev["no_llega"]:
            self.n_no_llega += 1
            s.con_evento = True
            c.fase, c.fase_inicio, c.fase_origen, c.fase_destino = "deadhead", now, c.loc, s.origen
            c.token += 1
            self._push(now + self.cfg.no_llega_deteccion_min, E_NOSHOW, c.idx, s.idx)
            return
        self._comenzar_fase(c, s, "deadhead")

    def _mult_shock(self, now: float) -> float:
        mult = 1.0
        for sh in self.m.shocks:
            if sh.tipo == "corte_ruta" and sh.t_ini <= now < sh.t_fin:
                mult *= 1.0 + sh.magnitud
        return mult

    def _conduccion(self, c: _Camion, root: _Servicio, leg: str, a: str, b: str, key: Tuple) -> float:
        now = self.t
        d = self.m.truth.tramo(a, b, now, key + (leg,)) * c.factor * self._mult_shock(now)
        ev = root.ev
        if ev is not None:
            if ev["atasco_leg"] == leg and not ev["atasco_aplicado"]:
                ev["atasco_aplicado"] = True
                d += ev["atasco_extra"]
                self.n_atascos += 1
                root.con_evento = True
            if ev["falla_leg"] == leg and not ev["falla_aplicada"]:
                ev["falla_aplicada"] = True
                self._falla_pendiente = now + ev["falla_frac"] * d
                d += ev["repair"]
                self.n_fallas += 1
                root.con_evento = True
        return d

    def _comenzar_fase(self, c: _Camion, s: _Servicio, fase: str) -> None:
        now = self.t
        root = s.parent or s
        key = (root.id, root.intentos)
        truth = self.m.truth
        self._falla_pendiente = None
        if fase == "deadhead":
            a, b = c.loc, s.origen
            if a == b:
                self._comenzar_fase(c, s, "dwell_P")
                return
            dur = self._conduccion(c, root, "deadhead", a, b, key)
            self.min_vacio += dur
            self.viajes_vacio += 1
        elif fase == "dwell_P":
            a = b = s.origen
            dur = truth.dwell(s.origen, now, key + ("dwell_P",))
        elif fase == "carry":
            a, b = s.origen, s.destino
            dur = self._conduccion(c, root, "carry", a, b, key)
            self.min_carga += dur
        elif fase == "espera":
            a = b = s.destino
            dur = max(0.0, s.ventana[0] - now)
        elif fase == "dwell_D":
            a = b = s.destino
            dur = truth.dwell(s.destino, now, key + ("dwell_D",))
        elif fase == "retorno":
            a, b = s.destino, s.retorno
            dur = self._conduccion(c, root, "retorno", a, b, key)
            self.min_vacio += dur
            self.viajes_vacio += 1
        else:  # dwell_R
            a = b = s.retorno
            dur = truth.dwell(s.retorno, now, key + ("dwell_R",))
        c.fase, c.fase_inicio, c.fase_origen, c.fase_destino = fase, now, a, b
        c.token += 1
        if self._falla_pendiente is not None:
            self._push(self._falla_pendiente, E_FALLA, c.idx, c.token)
            self._falla_pendiente = None
        self._push(now + dur, E_FIN, c.idx, c.token)

    def _h_falla(self, ci: int, token: int) -> None:
        c = self.camiones[ci]
        if c.token == token and c.actual is not None:
            c.en_falla = True
            c.falla_desde = self.t
            self._log("falla", camion=c.id, servicio=c.actual.id)

    def _h_fin(self, ci: int, token: int) -> None:
        c = self.camiones[ci]
        if c.token != token or c.actual is None:
            return
        s = c.actual
        fase = c.fase
        fase_inicio = c.fase_inicio
        fase_origen = c.fase_origen
        fase_destino = c.fase_destino
        now = self.t
        observar = getattr(self.predictor, "observar", None)
        if (observar is not None and fase != "espera" and not c.en_falla
                and fase_inicio is not None):
            from .planning import features

            if fase in ("deadhead", "carry", "retorno"):
                feats = features(
                    fase, fase_inicio,
                    origen=fase_origen, destino=fase_destino,
                    servicio_id=s.id, tipo_mov=s.tipo_mov,
                    conductor=c.conductor, patente=c.patente, dow=self.m.dow,
                )
            else:
                feats = features(
                    fase, fase_inicio, nodo=fase_origen,
                    servicio_id=s.id, tipo_mov=s.tipo_mov,
                    conductor=c.conductor, patente=c.patente, dow=self.m.dow,
                )
            observar(feats, real_min=now - fase_inicio, t=now)
        if c.en_falla:
            c.en_falla = False
            c.falla_desde = None
        if fase == "deadhead":
            c.loc = s.origen
            self._comenzar_fase(c, s, "dwell_P")
        elif fase == "dwell_P":
            self._comenzar_fase(c, s, "carry")
        elif fase == "carry":
            c.loc = s.destino
            s.llegada_cd = now
            self._log("llegada_cd", servicio=s.id, camion=c.id,
                      atraso=round(max(0.0, now - s.ventana_original[1]), 3))
            self._comenzar_fase(c, s, "espera")
        elif fase == "espera":
            self._comenzar_fase(c, s, "dwell_D")
        elif fase == "dwell_D":
            s.estado = "entregado"
            s.t_entrega = now
            c.n_servicios += 1
            hijo = _Servicio(len(self.servicios), s.id + "r", "retorno_vacio", s.destino, s.destino, s.retorno,
                             now, now, (0.0, 0.0), s.contenedor, parent=s)
            hijo.conocido = True
            hijo.estado = "en_curso"
            hijo.camion = c.id
            hijo.t_inicio = now
            self.servicios.append(hijo)
            self.svc_by_id[hijo.id] = hijo
            c.actual = hijo
            self._log("entregado", servicio=s.id, camion=c.id)
            self._comenzar_fase(c, hijo, "retorno")
        elif fase == "retorno":
            c.loc = s.retorno
            self._comenzar_fase(c, s, "dwell_R")
        else:  # dwell_R: termina el retorno de vacio y el camion queda libre
            c.loc = s.retorno
            s.estado = "completado"
            c.actual = None
            c.fase = c.fase_inicio = c.fase_origen = c.fase_destino = None
            self._kick(c)

    def _orfanar_cola(self, c: _Camion) -> None:
        for i in list(c.cola):
            q = self.servicios[i]
            q.estado = "pendiente"
            q.camion = None
            q.pendiente_desde = self.t
            q.modo_asig = None
            q.conf_asig = None
            q.eta_pred_asig = None
            self.n_orfanos += 1
        c.cola.clear()

    def _h_noshow(self, ci: int, si: int) -> None:
        c, s = self.camiones[ci], self.servicios[si]
        if c.actual is not s or s.estado != "en_curso" or not s.ev or not s.ev["no_llega"]:
            return
        c.bloqueado = True
        c.actual = None
        c.token += 1
        c.fase = c.fase_inicio = c.fase_origen = c.fase_destino = None
        self._orfanar_cola(c)
        s.estado = "pendiente"
        s.camion = None
        s.pendiente_desde = self.t
        s.intentos += 1
        s.ev = None
        s.modo_asig = None
        s.conf_asig = None
        s.eta_pred_asig = None
        s.t_inicio = None
        self.n_orfanos += 1
        self._log("no_show_detectado", camion=c.id, servicio=s.id)
        self._pedir_asignar(self.t)

    def _h_huelga(self, k: int) -> None:
        sh = self.m.shocks[k]
        for cid in sh.camiones:
            c = self.cam_by_id.get(cid)
            if c is None or c.bloqueado:
                continue
            c.bloqueado = True  # termina lo que lleva, no toma nada nuevo
            self._orfanar_cola(c)
        self._log("huelga", n_camiones=len(sh.camiones))
        self._pedir_asignar(self.t)

    # ================================================================= resultados
    def resumen_servicios(self) -> List[Dict[str, Any]]:
        """Estado final por servicio principal (ids locales, sin PII). Para tests y depuracion."""
        out = []
        for s in self.servicios:
            if s.parent is not None:
                continue
            out.append({
                "id": s.id, "tipo_mov": s.tipo_mov, "estado": s.estado, "camion": s.camion,
                "re_pivotes": s.re_pivotes, "camiones_previos": list(s.camiones_previos),
                "ventana_original": s.ventana_original, "ventana": s.ventana, "reprogramado": s.reprogramado,
                "llegada_cd": s.llegada_cd, "pivot_ts": list(s.pivot_ts), "modo_asig": s.modo_asig,
                "pivot_log": [dict(p) for p in s.pivot_log], "req_humano": s.req_humano,
                "tiene_retorno": any(h.parent is s for h in self.servicios[self.n_main:]),
            })
        return out

    def _resultado(self) -> Dict[str, Any]:
        cfg = self.cfg
        main = self.servicios[: self.n_main]
        n = len(main)
        llegadas = [s for s in main if s.llegada_cd is not None]
        en_vent = [s for s in llegadas if s.llegada_cd <= s.ventana_original[1] + _EPS]
        en_vent_ef = [s for s in llegadas if s.llegada_cd <= s.ventana[1] + _EPS]
        atrasos = [max(0.0, s.llegada_cd - s.ventana_original[1]) for s in llegadas]
        tarde = [a for a in atrasos if a > _EPS]
        # Regla del CD (Seba 23-12): atraso >= umbral sobre la ventana original = servicio rechazado.
        # `perdida_atraso_eq` = servicios-equivalentes perdidos por atraso: cada llegada resta
        # min(atraso / umbral, 1) y cada servicio no entregado resta 1 (perdido igual que un rechazo).
        u_rech = max(float(cfg.umbral_rechazo_min), 1e-9)
        rechazados = [a for a in atrasos if a >= u_rech - _EPS]
        n_no_ent = n - len(llegadas)
        # Folio anclado en la CITA (Seba 23-12 09:39: "desde la hora de programacion"): el cliente programa
        # una hora; en el simulador es el INICIO de la ventana original (antes no se descarga). El cierre de
        # la ventana es un supuesto del simulador que no existe en la operacion.
        atrasos_cita = [max(0.0, s.llegada_cd - s.ventana_original[0]) for s in llegadas]
        rechazados_cita = [a for a in atrasos_cita if a >= u_rech - _EPS]
        expo = [s for s in main if s.tipo_mov == "expo"]
        expo_ok = [s for s in expo if s.llegada_cd is not None and s.llegada_cd <= s.ventana_original[1] + _EPS]
        pivoteados = [s for s in main if s.re_pivotes > 0] if cfg.modo_pivote == "active" else []
        piv_ok = [s for s in pivoteados if s in en_vent]
        eta_err = [s.llegada_cd - s.eta_pred_asig for s in llegadas
                   if s.modo_asig == "auto" and s.eta_pred_asig is not None and not s.pivot_log]
        calib = [(s.conf_asig, 1 if s in en_vent else 0) for s in main
                 if s.modo_asig == "auto" and s.conf_asig is not None and not s.reprogramado]
        n_eventos = sum(1 for s in main if s.con_evento)
        cargas = [float(c.n_servicios) for c in self.camiones]
        vacio_total = self.min_vacio + self.min_carga

        def _media(xs: List[float]) -> Optional[float]:
            return (sum(xs) / len(xs)) if xs else None

        met: Dict[str, Optional[float]] = {
            "n_servicios": n,
            "n_imp": sum(1 for s in main if s.tipo_mov == "imp"),
            "n_expo": len(expo),
            "n_camiones": len(self.camiones),
            "n_camiones_usados": sum(1 for c in self.camiones if c.n_servicios > 0),
            "n_llegadas": len(llegadas),
            "n_no_entregados": n - len(llegadas),
            "n_en_ventana": len(en_vent),
            "pct_en_ventana": (len(en_vent) / n) if n else None,
            "pct_en_ventana_efectiva": (len(en_vent_ef) / n) if n else None,
            "atraso_medio_min": _media(atrasos),
            "atraso_medio_tarde_min": _media(tarde),
            "atraso_max_min": max(atrasos) if atrasos else None,
            "n_rechazados": len(rechazados),
            "n_perdidos": len(rechazados) + n_no_ent,
            "perdida_atraso_eq": sum(min(a, u_rech) for a in atrasos) / u_rech + n_no_ent,
            "n_en_hora": sum(1 for a in atrasos_cita if a <= _EPS),
            "atraso_cita_medio_min": _media(atrasos_cita),
            "n_tarde_30_cita": sum(1 for a in atrasos_cita if _EPS < a <= 30.0 + _EPS),
            "n_rechazados_cita": len(rechazados_cita),
            "n_perdidos_cita": len(rechazados_cita) + n_no_ent,
            "perdida_cita_eq": sum(min(a, u_rech) for a in atrasos_cita) / u_rech + n_no_ent,
            "expo_n": len(expo),
            "expo_en_ventana": len(expo_ok),
            "expo_pct_en_ventana": (len(expo_ok) / len(expo)) if expo else None,
            "expo_fallidos": len(expo) - len(expo_ok),
            "n_reprogramados": sum(1 for s in main if s.reprogramado),
            "viajes_vacio": self.viajes_vacio,
            "min_vacio": self.min_vacio,
            "min_carga": self.min_carga,
            "km_vacio_est": self.min_vacio * cfg.vel_media_kmh / 60.0,
            "frac_vacio": (self.min_vacio / vacio_total) if vacio_total > 0 else None,
            "n_pivotes": self.n_pivotes,
            "n_servicios_pivoteados": len(pivoteados),
            "n_re_pivotes": self.n_pivotes - len(pivoteados),
            "max_re_pivotes_servicio": max((s.re_pivotes for s in main), default=0),
            "n_sugerencias": self.n_sugerencias,
            "n_pivot_en_ventana": len(piv_ok),
            "pivot_en_ventana_rate": (len(piv_ok) / len(pivoteados)) if pivoteados else None,
            "n_serv_alertados": len(self.serv_alertados),
            "n_serv_alerta_alta": len(self.serv_alerta_alta),
            "n_req_humano": sum(1 for s in main if s.req_humano),
            "n_asig_auto": self.n_asig_auto,
            "n_asig_manual": self.n_asig_manual,
            "pct_auto": (self.n_asig_auto / (self.n_asig_auto + self.n_asig_manual))
            if (self.n_asig_auto + self.n_asig_manual) else None,
            "n_asig_bajo_umbral": self.n_asig_bajo_umbral,
            "n_asig_invalidas": self.n_asig_invalidas,
            "n_orfanos": self.n_orfanos,
            "n_no_llega": self.n_no_llega,
            "n_fallas": self.n_fallas,
            "n_atascos": self.n_atascos,
            "frac_servicios_con_evento": (n_eventos / n) if n else None,
            "eta_mae_min": _media([abs(e) for e in eta_err]),
            "eta_bias_min": _media(eta_err),
            "n_eta": len(eta_err),
            "gini_carga": _gini(cargas),
        }
        out = {"metricas": met, "bloqueos": dict(sorted(self.bloqueos.items())), "calib": calib,
               "sugerencias": self.sugerencias, "traza": self.traza}
        if self._nowcast_activo:
            out["creencia"] = "nowcast"
        return out


def correr_rollout(mundo: Mundo, policy: Policy, predictor: TimePredictor, *,
                   cfg: Optional[SimConfig] = None, trace: bool = False) -> Dict[str, Any]:
    """Atajo: ejecuta un rollout y devuelve el resultado (metricas + bloqueos + calibracion)."""
    return Engine(mundo, policy, predictor, cfg=cfg, trace=trace).run()
