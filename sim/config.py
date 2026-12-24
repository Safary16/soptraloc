"""Configuracion del simulador: umbrales, eventos, parametros del mundo y escenarios.

Todo lo que es SUPUESTO del simulador (porque la fuente no lo trae) vive aqui, con nombre y
valor explicito, para que sea auditable y parametrizable. Unidades: minutos desde 00:00 del
dia simulado (270 = 04:30), salvo que se indique otra cosa.
"""

from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass, field
from typing import Any, Dict, Tuple

# Probabilidades base de eventos aleatorios (decision de alcance / SIM_EVENT_PROB, §11.5).
# Semantica (deliberacion v3 §3.2): probabilidad POR SERVICIO ejecutado.
EVENTOS_BASE: Dict[str, float] = {"no_llega": 0.05, "camion_falla": 0.02, "atasco": 0.10}

MODOS_PIVOTE = ("active", "shadow", "off")
TIPOS_MOV = ("imp", "expo", "retorno_vacio")


@dataclass(frozen=True)
class SimConfig:
    # ---- reloj ---------------------------------------------------------------------
    t_plan: float = 270.0        # 04:30 planificacion del dia (primer assign)
    t_inicio: float = 300.0      # 05:00 inicio de turno (camiones en el patio)
    t_max: float = 1800.0        # 30:00 tope duro (06:00 del dia siguiente)

    # ---- detector / guardrails (V3.1, §10.5 y verdict) -----------------------------
    monitor_min: float = 5.0         # cada cuantos minutos corre el detector (polling)
    conf_asignar: float = 0.65       # MIN_CONFIDENCE_AUTO_ASSIGN
    conf_pivot: float = 0.45         # MIN_CONFIDENCE_PIVOT
    cooldown_min: float = 15.0       # minimo entre pivotes del mismo servicio
    max_re_pivotes: int = 2          # tope de pivotes por servicio (anti-loop A->B->A)
    modo_pivote: str = "active"      # 'active' aplica | 'shadow' sugiere sin aplicar | 'off'
    max_reprogramar_min: float = 180.0   # desplazamiento maximo de ventana al reprogramar (imp)
    # Contrato del enchufe CerebroPolicy (1 h tarde = rechazado, regla existente del modulo demo).
    # Greedy, plan nominal, rollout y CP-SAT no leen este campo: no cambia sus decisiones.
    umbral_rechazo_min: float = 60.0
    # Limites duros opcionales por nodo anonimo/local (sin nombres de clientes).
    ventana_fin_max_por_destino: Dict[str, float] = field(default_factory=dict)
    # Regla del CD (Seba, 23-12-2026: "1 hora atrasado es servicio rechazado"; 09:39: "desde la hora de
    # programacion"): llegar >= este atraso sobre la HORA PROGRAMADA (cita = inicio de la ventana
    # ORIGINAL) = servicio rechazado -> metricas `*_cita`. Las metricas v2 sin sufijo (`n_rechazados`,
    # `perdida_atraso_eq`) lo miden desde el cierre de la ventana simulada (supuesto; se conservan para
    # reproducir v2). Hoy solo entra en METRICAS y en la recompensa del cerebro: el motor todavia no
    # devuelve al camion rechazado (limite declarado).
    umbral_rechazo_min: float = 60.0

    # ---- operador humano de respaldo ("lo manual queda de respaldo") ---------------
    operador_respaldo: bool = True
    manual_delay_min: float = 30.0   # espera antes de que el operador asigne lo no-auto

    # ---- eventos aleatorios ---------------------------------------------------------
    eventos: Dict[str, float] = field(default_factory=lambda: dict(EVENTOS_BASE))
    atasco_extra_media_min: float = 25.0     # retardo extra (fuera de la varianza GPS)
    atasco_extra_sd_min: float = 15.0
    falla_reparacion_min: Tuple[float, float] = (60.0, 180.0)   # verdad del simulador
    falla_reparacion_estimada_min: float = 90.0                  # lo que "cree" el planificador
    no_llega_deteccion_min: float = 15.0     # demora en detectar un no-show

    # ---- mundo (SUPUESTOS: la fuente no trae ventanas, tipo_mov ni demanda dinamica) --
    expo_frac: float = 0.15              # fraccion de servicios EXPO (los datos solo traen imp)
    frac_dinamicos: float = 0.20         # servicios que aparecen durante el dia (no en el plan)
    reserva_frac: float = 0.20           # camiones extra disponibles, no usados ese dia en los datos
    reserva_min: int = 2
    min_servicios_dia: int = 10          # dias plantilla con menos servicios se descartan
    vel_media_kmh: float = 40.0          # SOLO para km_vacio_est (no hay distancias en la fuente)
    ancho_ventana_imp: Tuple[Tuple[int, float], ...] = ((60, 0.30), (90, 0.40), (120, 0.30))
    ancho_ventana_expo: Tuple[Tuple[int, float], ...] = ((30, 0.30), (45, 0.40), (60, 0.30))
    holgura_min: Tuple[float, float] = (0.0, 20.0)      # holgura sobre el arribo nominal a CD
    gap_min: Tuple[float, float] = (0.0, 40.0)          # espera entre servicios del mismo camion
    arranque_turno_min: Tuple[float, float] = (0.0, 90.0)  # escalonamiento del primer servicio
    # Horizonte de liberacion (medido 22-12, reportes/medicion_hora_liberacion_20261222.md): 31,1 % de las
    # liberaciones reales ocurre despues de las 14:00 (840 desbordaba a reserva) y la cola cierra p95 19:47
    # (IC95 19:14-20:16). 1200 = 20:00 cubre el 95 %; 1140 queda como contraste de la misma tanda.
    ready_max_min: float = 1200.0        # 20:00: horizonte de liberacion (F-quietud r17)
    prob_retorno_mismo_deposito: float = 0.5

    # ---- modelo de tiempos ----------------------------------------------------------
    detour: float = 0.75                 # t(a,b) = detour*(t(hub,a)+t(hub,b)) si ninguno es el hub
    n_min_empirico: int = 30             # viajes minimos para muestrear el pool empirico del CSV
    sigma_conductor: float = 0.07        # variabilidad estable entre conductores (lognormal)
    sigma_kernel_empirico: float = 0.08  # jitter suave al remuestrear viajes reales
    sigma_fallback_cv: float = 0.35      # CV supuesto cuando el predictor no entrega desviacion
    espera_minima_restante_min: float = 3.0
    truth: str = "pools"                 # 'pools' (actual) | 'campo' (posterior de velocidades)
    # MODELO DE PARADAS en 4 piezas (timemodel, dictamen 23). Explícito-only: default OFF en el
    # repo público (env SOPTRALOC_PARADAS_MODEL=on). Unidades del modelo: min (declaradas en
    # paradas_modelo_v1.json). Con OFF, tramo/dwell son byte-idénticos al modelo sin piezas.
    paradas_model: bool = field(default_factory=lambda: os.environ.get("SOPTRALOC_PARADAS_MODEL", "") == "on")

    def con(self, **cambios: Any) -> "SimConfig":
        return dataclasses.replace(self, **cambios)

    def to_dict(self) -> Dict[str, Any]:
        d = dataclasses.asdict(self)
        d["eventos"] = dict(sorted(self.eventos.items()))
        return d


# ---------------------------------------------------------------------------------------
# Escenarios (domain randomization; verdict V3.1 §1.3/§3.3)
# ---------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Escenario:
    nombre: str
    mult_eventos: float                 # multiplica EVENTOS_BASE (x U(0.8,1.2) por rollout)
    sigma_dia: float                    # sigma log del factor de trafico comun a todo el dia
    sigma_ruta: float                   # jitter por ruta (la tabla del predictor NO lo conoce)
    cv_scale: Tuple[float, float]       # amplifica la dispersion de los tiempos
    demanda: Tuple[float, float]        # multiplicador de servicios del dia
    indisponibles: Tuple[float, float]  # fraccion de camiones ausentes desde el inicio
    sev_atasco: float                   # multiplicador de severidad del atasco
    shock: bool = False                 # cisne negro: huelga / corte de ruta / falla masiva


# Calibracion de estratos contra el rango de "% de servicios tocados por eventos" del verdict:
# normal 0-10 %, moderado 10-25 %, extremo 25-50 %, cisne negro >50 %.
ESCENARIOS: Dict[str, Escenario] = {
    "normal": Escenario("normal", 0.5, 0.06, 0.08, (0.9, 1.1), (1.00, 1.00), (0.00, 0.05), 1.0),
    "moderado": Escenario("moderado", 1.0, 0.10, 0.12, (1.0, 1.3), (1.00, 1.10), (0.05, 0.10), 1.2),
    "extremo": Escenario("extremo", 2.0, 0.15, 0.18, (1.2, 1.6), (1.10, 1.25), (0.10, 0.15), 1.5),
    "cisne_negro": Escenario("cisne_negro", 4.0, 0.22, 0.25, (1.5, 2.0), (1.15, 1.30), (0.15, 0.20), 2.0, True),
}

ESTRATOS_DEFAULT: Tuple[Tuple[str, float], ...] = (
    ("normal", 0.40),
    ("moderado", 0.30),
    ("extremo", 0.20),
    ("cisne_negro", 0.10),
)


def asignar_estratos(n: int, estratos: Tuple[Tuple[str, float], ...] = ESTRATOS_DEFAULT) -> Dict[str, int]:
    """Reparte n rollouts entre estratos con el metodo del resto mayor (determinista).

    n=200 -> normal 80 / moderado 60 / extremo 40 / cisne_negro 20.
    """
    n = int(n)
    total_w = sum(w for _, w in estratos)
    exact = [(name, n * w / total_w) for name, w in estratos]
    base = {name: int(x) for name, x in exact}
    resto = n - sum(base.values())
    orden = sorted(exact, key=lambda kv: (-(kv[1] - int(kv[1])), [e[0] for e in estratos].index(kv[0])))
    for name, _ in orden[:resto]:
        base[name] += 1
    return {name: base[name] for name, _ in estratos}
