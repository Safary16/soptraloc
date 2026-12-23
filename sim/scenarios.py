"""Generacion de un DIA por rollout (el "mundo") a partir de los datos reales anonimizados.

Que viene de los datos reales y que es SUPUESTO (declarado en `SimConfig`):

REAL (datos de marzo, ya pseudonimizados): el dia plantilla (cantidad de servicios, que camiones
trabajaron y cuantos servicios hizo cada uno), el roster de camiones logicos (par
patente-conductor), la distribucion de nodos de retiro (terminales ponderadas por viajes GPS) y
los tiempos (modelo de verdad, `timemodel`).

SUPUESTO (la fuente no lo trae): hora/ventana de cada servicio (`fecha` viene sin hora), tipo
EXPO (todos los datos son importacion), servicios que aparecen durante el dia, camiones de
reserva, ausencias y los parametros de cada escenario.

Ventanas FACTIBLES POR CONSTRUCCION: para cada camion-dia real se arma la secuencia nominal de
sus servicios (misma cadena que ejecuta el motor, con medianas de la tabla) y la ventana de cada
uno se fabrica alrededor de su llegada nominal. Existe, por lo tanto, un plan nominal (el
"plan humano") que cumple ~100 % sin ruido; sobre ese plan actuan los tiempos estocasticos, la
varianza de dia/ruta, los eventos y los shocks. `Mundo.plan` lo guarda para referencia (oculto
a las politicas).
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Tuple

from .config import ESCENARIOS, SimConfig
from .data import HUB, Datos, ServicioAnon, franja_de
from .jornada import Jornada, cargar_desde_entorno as cargar_jornada
from .rng import KeyedRNG
from .timemodel import NominalModel, TruthModel
from .world import CamionSpec, Mundo, ServicioSpec, Shock


def _ceil5(x: float) -> float:
    return 5.0 * math.ceil(x / 5.0 - 1e-9)


def _pares_dia(svc: List[ServicioAnon]) -> List[Tuple[str, str]]:
    vistos, out = set(), []
    for s in svc:
        # La cadena simulada ejecuta terminal -> CD: corresponde al segundo tramo.
        p = s.par_t2 or s.par_t1
        if p not in vistos:
            vistos.add(p)
            out.append(p)
    return out


def generar_mundo(
    datos: Datos,
    seed: int,
    estrato: str,
    cfg: Optional[SimConfig] = None,
    *,
    determinista: bool = False,
) -> Mundo:
    """Construye el mundo de UN rollout. Funcion pura de (datos, seed, estrato, cfg)."""
    cfg = cfg or SimConfig()
    esc = ESCENARIOS[estrato]
    rng = KeyedRNG(seed)
    topo = datos.topologia
    nominal = NominalModel(topo, cfg.detour)
    pool_idx = {p: i for i, p in enumerate(datos.pool_pares)}

    # Perfil de JORNADA medido en el GPS (arranque, ventana activa, posicion de cada servicio dentro
    # de la jornada). `None` = sin perfil, y entonces el generador hace EXACTAMENTE lo de siempre.
    # Con `determinista=True` tampoco se usa: ese modo tiene que seguir siendo reproducible sin
    # depender de que exista un archivo privado al lado.
    jornada: Optional[Jornada] = None if determinista else cargar_jornada()

    # ------------------------------------------------------------------ dia plantilla
    dias = datos.dias_validos(cfg.min_servicios_dia)
    if not dias:
        raise ValueError(f"no hay dias plantilla con >= {cfg.min_servicios_dia} servicios")
    fecha = rng.choice(dias, "dia")
    reales = datos.dias[fecha]
    dow = reales[0].dow

    # ------------------------------------------------------------------ roster
    pares_dia = _pares_dia(reales)
    en_dia = set(pares_dia)
    resto = [p for p in datos.pool_pares if p not in en_dia]
    n_res = max(cfg.reserva_min, int(round(cfg.reserva_frac * len(pares_dia))))
    reserva = rng.sample(resto, n_res, "reserva")
    reserva_set = set(reserva)
    pares = pares_dia + [p for p in resto if p in reserva_set]
    frac_ind = 0.0 if determinista else rng.uniform(esc.indisponibles[0], esc.indisponibles[1], "ind")
    n_ind = int(round(frac_ind * len(pares)))
    ausentes = set(rng.sample(pares, n_ind, "ausentes"))
    roster = [p for p in pares if p not in ausentes]
    camiones: List[CamionSpec] = []
    cam_de_par: Dict[Tuple[str, str], str] = {}
    for i, p in enumerate(roster, start=1):
        cid = f"T{i:02d}"
        cam_de_par[p] = cid
        factor = 1.0 if determinista else rng.lognormal_factor(cfg.sigma_conductor, "drv", pool_idx[p])
        camiones.append(CamionSpec(cid, p[0], p[1], factor))

    # ------------------------------------------------------------------ servicios reales + extras
    n_real = len(reales)
    mult = 1.0 if determinista else rng.uniform(esc.demanda[0], esc.demanda[1], "demanda")
    n_total = max(cfg.min_servicios_dia, int(round(n_real * mult)))
    n_extra = max(0, n_total - n_real)

    term = list(topo.terminales)
    term_w = [float(topo.ruta(t).n_obs or 1) for t in term]
    cds_exp = [c for c in topo.cds if c != topo.cd_servicio][:15]
    cds_w = [float(topo.ruta(c).n_obs or 1) for c in cds_exp]

    def _nodos(clave: str) -> Tuple[str, str, str, str]:
        es_expo = rng.u("expo", clave) < cfg.expo_frac and bool(cds_exp)
        if es_expo:
            p = rng.weighted_choice(cds_exp, cds_w, "P", clave)
            d = rng.weighted_choice(term, term_w, "D", clave)
            return "expo", p, d, HUB
        p = rng.weighted_choice(term, term_w, "P", clave)
        # F5 (diag 22-12): la flota real vuelve a la BASE tras cada destino (medido: 84 % de los
        # retornos cierran en la base; retorno x->HUB sin geometria observada). Antes el retorno era
        # un terminal (`prob_retorno_mismo_deposito`), y el motor parte la pierna siguiente desde
        # `c.loc` = ese retorno -> tramos terminal->terminal que la flota no hace.
        return "imp", p, topo.cd_servicio, HUB

    def _ancho(tipo: str, clave: str) -> float:
        tabla = cfg.ancho_ventana_expo if tipo == "expo" else cfg.ancho_ventana_imp
        return float(rng.weighted_choice([a for a, _ in tabla], [w for _, w in tabla], "W", clave))

    plan: Dict[str, str] = {}
    sid = 0

    def _nuevo_id() -> str:
        nonlocal sid
        sid += 1
        return f"S{sid:03d}"

    def _creado(ready: float, clave: str) -> float:
        if ready >= 450.0 and rng.u("din", clave) < cfg.frac_dinamicos:
            return max(cfg.t_plan, ready - rng.uniform(45.0, 180.0, "lead", clave))
        return cfg.t_plan

    def _construir(loc: str, p: str, d: str, r: str, ready: float, tipo: str, clave: str) -> Tuple[Tuple[float, float], float]:
        """Cronologia NOMINAL de un servicio: mismas fases y franja de cada tramo en SU instante de
        inicio (identica al motor). Devuelve (ventana, t_libre). Con tiempos nominales el camion llega
        en eta <= w_ini <= w_fin: el plan nominal cumple por construccion."""
        t = ready + nominal.tramo(loc, p, franja_de(ready / 60.0), "med")[0]
        t += nominal.dwell(p, "med")[0]
        t += nominal.tramo(p, d, franja_de(t / 60.0), "med")[0]
        eta = t
        hol = 0.0 if determinista else rng.uniform(cfg.holgura_min[0], cfg.holgura_min[1], "hol", clave)
        w_ini = _ceil5(eta + hol)
        w_fin = w_ini + _ancho(tipo, clave)
        t = max(eta, w_ini) + nominal.dwell(d, "med")[0]
        t += nominal.tramo(d, r, franja_de(t / 60.0), "med")[0]
        t += nominal.dwell(r, "med")[0]
        return (w_ini, w_fin), t

    def _gap(clave: str) -> float:
        return 0.0 if determinista else rng.uniform(cfg.gap_min[0], cfg.gap_min[1], "gap", clave)

    def _arranque(clave: str) -> float:
        """Corrimiento del primer servicio del camion, del perfil medido o del uniforme de siempre."""
        if jornada is not None:
            return jornada.arranque_min(rng, clave)
        return 0.0 if determinista else rng.uniform(cfg.arranque_turno_min[0],
                                                    cfg.arranque_turno_min[1], "arr", clave)

    def _ventana(jp: int, k: int) -> float:
        """Ventana activa de la cadena: distribucion medida, o 0 (=> comportamiento de siempre)."""
        if jornada is None or determinista or k <= 0:
            return 0.0
        return jornada.ventana_min(rng, f"v{jp}")

    def _posiciones(k: int) -> List[float]:
        if jornada is None or determinista:
            return []
        return jornada.posiciones(k)

    # secuencias nominales por camion-dia (orden del archivo)
    por_camion: Dict[Tuple[str, str], List[int]] = {}
    for j, s in enumerate(reales):
        por_camion.setdefault(s.par_t2 or s.par_t1, []).append(j)

    # (spec, camion_del_plan | None) por indice de servicio real
    construidos: Dict[int, Tuple[ServicioSpec, Optional[str]]] = {}
    desborde: List[int] = []
    for par, js in por_camion.items():
        clave_par = f"c{pool_idx[par]}"
        arr = _arranque(clave_par)
        cursor = cfg.t_inicio + arr
        # Ventana activa del camion (distribucion medida): los k servicios se reparten sobre ESA
        # jornada usando la posicion real de las piernas, en lugar de apelotonarse despues del
        # arranque. Es la palanca de "la jornada del sim se cierra 4 h antes".
        ventana_cam = _ventana(pool_idx[par], len(js))
        posiciones = _posiciones(len(js))
        loc = HUB
        for orden, j in enumerate(js):
            clave = f"r{j}"
            tipo, p, d, r = _nodos(clave)
            ready = _ceil5(cursor)
            if posiciones:
                objetivo = cfg.t_inicio + arr + ventana_cam * posiciones[orden]
                ready = max(ready, _ceil5(objetivo))
            if ready > cfg.ready_max_min:
                desborde.append(j)  # la cadena nominal no alcanza: pasa a camiones de reserva
                continue
            ventana, libre = _construir(loc, p, d, r, ready, tipo, clave)
            cursor = libre + _gap(clave)
            loc = HUB   # F5: encadenar via base (antes `loc = r`: terminal->terminal)
            construidos[j] = (
                ServicioSpec("", reales[j].contenedor, tipo, p, d, r, _creado(ready, clave), ready, ventana),
                cam_de_par.get(par),
            )

    # desborde -> cadenas nominales de los camiones de reserva (siguen siendo plan factible)
    res_ids = [cam_de_par[p] for p in reserva if p in cam_de_par]
    cur_res = {cid: cfg.t_inicio + _arranque(f"q{cid}") for cid in res_ids}
    loc_res = {cid: HUB for cid in res_ids}
    for j in desborde:
        clave = f"r{j}"
        tipo, p, d, r = _nodos(clave)
        cid = min(res_ids, key=lambda c: (cur_res[c], c)) if res_ids else None
        if cid is not None and _ceil5(cur_res[cid]) <= cfg.ready_max_min:
            ready = _ceil5(cur_res[cid])
            ventana, libre = _construir(loc_res[cid], p, d, r, ready, tipo, clave)
            cur_res[cid] = libre + _gap(clave)
            loc_res[cid] = r
            construidos[j] = (
                ServicioSpec("", reales[j].contenedor, tipo, p, d, r, _creado(ready, clave), ready, ventana), cid,
            )
        else:  # sin reserva con tiempo: servicio extra sin plan (lo resuelve la politica / el operador)
            ready = _ceil5(rng.uniform(cfg.t_inicio + 30.0, cfg.ready_max_min, "dr", j))
            ventana, _ = _construir(HUB, p, d, r, ready, tipo, clave)
            construidos[j] = (
                ServicioSpec("", reales[j].contenedor, tipo, p, d, r, _creado(ready, clave), ready, ventana), None,
            )

    # extras (sobredemanda): servicios independientes desde el hub, sin plan
    extras: List[ServicioSpec] = []
    for k in range(n_extra):
        clave = f"x{k}"
        base = reales[rng.randint(0, n_real - 1, "xb", k)]
        tipo, p, d, r = _nodos(clave)
        ready = _ceil5(rng.uniform(cfg.t_inicio + 30.0, cfg.ready_max_min, "xr", k))
        ventana, _ = _construir(HUB, p, d, r, ready, tipo, clave)
        extras.append(ServicioSpec("", base.contenedor, tipo, p, d, r, _creado(ready, clave), ready, ventana))

    # ids definitivos por orden de aparicion (ready_t, luego indice): estable y sin PII
    pendientes: List[Tuple[float, int, ServicioSpec, Optional[str]]] = []
    for j, (sp, cid) in construidos.items():
        pendientes.append((sp.ready_t, j, sp, cid))
    for k, sp in enumerate(extras):
        pendientes.append((sp.ready_t, 10_000 + k, sp, None))
    pendientes.sort(key=lambda x: (x[0], x[1]))
    servicios: List[ServicioSpec] = []
    for _ready, _i, sp, cid in pendientes:
        nid = _nuevo_id()
        servicios.append(ServicioSpec(nid, sp.contenedor, sp.tipo_mov, sp.origen, sp.destino, sp.retorno,
                                      sp.creado_t, sp.ready_t, sp.ventana))
        if cid is not None:
            plan[nid] = cid

    # ------------------------------------------------------------------ eventos y shocks
    mult_ev = 0.0 if determinista else esc.mult_eventos * rng.uniform(0.8, 1.2, "mev")
    probs = {k: min(0.9, float(v) * mult_ev) for k, v in cfg.eventos.items()}
    shocks: List[Shock] = []
    if esc.shock and not determinista:
        tipo = rng.choice(("huelga", "corte_ruta"), "shock")
        if tipo == "huelga":
            n_h = int(round(rng.uniform(0.30, 0.50, "hn") * len(camiones)))
            ids = tuple(c.id for c in rng.sample(camiones, n_h, "hc"))
            shocks.append(Shock("huelga", rng.uniform(540.0, 720.0, "ht"), cfg.t_max, camiones=ids))
        else:
            t0 = rng.uniform(480.0, 720.0, "ct")
            shocks.append(Shock("corte_ruta", t0, t0 + rng.uniform(120.0, 240.0, "cd"), magnitud=rng.uniform(0.6, 1.2, "cm")))

    truth = TruthModel(topo, cfg, rng.child("truth"), esc, deterministic=determinista, dow=dow)
    info = {
        "n_camiones": float(len(camiones)),
        "n_servicios": float(len(servicios)),
        "n_ausentes_inicio": float(n_ind),
        "n_reserva": float(len(reserva)),
        "n_expo": float(sum(1 for s in servicios if s.tipo_mov == "expo")),
        "n_dinamicos": float(sum(1 for s in servicios if s.creado_t > cfg.t_plan)),
        "mult_eventos": float(mult_ev),
        "n_planificados": float(len(plan)),
        # QC de la jornada medida: si el perfil esta puesto tiene que leerse, no suppose. La bandera
        # va como numero porque `info` es un diccionario de escalares.
        "jornada_activada": 1.0 if jornada is not None else 0.0,
        "jornada_ventana_mediana_min": (float(jornada.resumen()["ventana_mediana_min"])
                                        if jornada is not None else 0.0),
        "jornada_arranques_recortados": (float(jornada.resumen()["cadenas_con_arranque_recortado"])
                                         if jornada is not None else 0.0),
    }
    return Mundo(
        seed=seed, estrato=estrato, dow=dow, cfg=cfg, topo=topo, camiones=camiones, servicios=servicios,
        plan=plan, shocks=shocks, probs=probs, sev_atasco=esc.sev_atasco, rng=rng, truth=truth, info=info,
    )
