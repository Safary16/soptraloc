"""Entrena el cerebro jugando DIAS COMPLETOS en el simulador (estrategias evolutivas, OpenAI-ES).

Por que ES y no gradiente de politica: la consecuencia de una decision aparece horas despues (lo
midio el oraculo del 22-12: ninguna accion se distingue del no-op antes de 125 min), asi que no hay
senal intermedia que propagar. ES optimiza directo la recompensa del DIA (`aptitud_dia`: desde v2.1 la
regla de Seba anclada en la HORA PROGRAMADA: a la hora menos la perdida por atraso desde la cita, con
1 h tarde = rechazado), no necesita derivadas ni torch (solo numpy) y paraleliza por dias.

Cada generacion:
* K dias NUEVOS (semillas que no se repiten entre generaciones), estratificados 40/30/20/10 como el
  evaluador. Todos los miembros juegan los MISMOS K dias (numeros aleatorios comunes).
* P pares antiteticos theta +- sigma*eps. Aptitud = suma de `aptitud_dia` en los K dias. Rangos
  centrados -> gradiente -> Adam. Regularizacion L2 hacia el punto de partida (`--decaimiento`).
* El centro y el greedy juegan los mismos dias: curva de entrenamiento pareada contra el greedy.
* Cada `--val-cada` generaciones: el centro juega `--dias-val` dias FIJOS de validacion (los mismos
  siempre); se guarda el mejor. El veredicto NO sale de aca: sale del examen con semillas que el
  entrenamiento nunca vio (`sim.eval_runner --compare`).

Salida (SIEMPRE fuera del repo, 700/600): estado.json (reanudable con --reanudar), historia.jsonl,
pesos_mejor.json, pesos_ultimo.json.
"""

from __future__ import annotations

import argparse
import json
import os

# MÓDULO DEMOSTRACIÓN (decisión #58 / PR #115): el entreno interno es instrumento del módulo y se
# auto-abre el feature-flag antes de construir Políticas (los workers de forkserver corren ESTE
# archivo como __main__, así heredan el flag). Para invocantes externos el flag es indispensable y
# no se auto-abre jamás (ver politica.ENV_DEMO).
os.environ.setdefault("SOPTRALOC_CEREBRO_DEMO", "on")
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from sim import anon_bridge
from sim.config import SimConfig
from sim.engine import Engine
from sim.eval_runner import _CTX, _cfg_dict_a_config, _init_worker, plan_rollouts
from sim.policies import GreedyBaselinePolicy
from sim.scenarios import generar_mundo

from . import VERSION
from .politica import N_ENTRADAS, CerebroPolicy, cargar_pesos, guardar_pesos, huella, n_parametros, prior


# ---------------------------------------------------------------------------------------
# Un dia (en el worker)
# ---------------------------------------------------------------------------------------
def _jugar(tarea: Tuple[str, Optional[np.ndarray], Tuple[int, str, int]]) -> Tuple[str, int, Dict[str, float]]:
    """Juega UN dia con el cerebro (theta) o con el greedy (theta=None). Mismo camino que `_tarea`."""
    etiqueta, theta, (i, estrato, seed) = tarea
    cfg: SimConfig = _CTX["cfg"]
    mundo = generar_mundo(_CTX["datos"], seed, estrato, cfg)
    politica = GreedyBaselinePolicy() if theta is None else CerebroPolicy(theta=theta)
    predictor = _CTX["predictor"]
    if hasattr(predictor, "set_indice_rollout"):
        predictor.set_indice_rollout(i)
    m = Engine(mundo, politica, predictor, cfg=cfg).run()["metricas"]
    return etiqueta, i, {
        "n_en_ventana": float(m["n_en_ventana"]),
        "n_servicios": float(m["n_servicios"]),
        "n_llegadas": float(m.get("n_llegadas") or 0.0),
        "atraso_medio_min": float(m.get("atraso_medio_min") or 0.0),
        "n_pivotes": float(m.get("n_pivotes") or 0.0),
        "n_asig_manual": float(m.get("n_asig_manual") or 0.0),
        "n_no_entregados": float(m.get("n_no_entregados") or 0.0),
        "n_rechazados": float(m["n_rechazados"]),
        "n_perdidos": float(m["n_perdidos"]),
        "perdida_atraso_eq": float(m["perdida_atraso_eq"]),
        "n_en_hora": float(m["n_en_hora"]),
        "n_rechazados_cita": float(m["n_rechazados_cita"]),
        "n_perdidos_cita": float(m["n_perdidos_cita"]),
        "perdida_cita_eq": float(m["perdida_cita_eq"]),
    }


RECOMPENSAS = ("cita", "rechazo", "ventana")


def aptitud_dia(m: Dict[str, float], lambda_atraso: float = 0.0, recompensa: str = "cita") -> float:
    """Recompensa de UN dia.

    * `cita` (VIGENTE desde v2.1; Seba 23-12: "1 hora atrasado es servicio rechazado" y 09:39 "desde la
      hora de programacion"): servicios que llegan a su HORA PROGRAMADA (cita) MENOS la perdida por
      atraso desde la cita en servicios-equivalentes (`perdida_cita_eq` del motor): cada llegada resta
      min(atraso / umbral, 1) con umbral = 60 min (1 h tarde = rechazado = un servicio perdido) y cada
      servicio no entregado resta 1.
    * `rechazo` (v2): lo mismo pero medido desde el CIERRE de la ventana simulada (supuesto).
    * `ventana` (mision v1, binaria; corridas v1, v1.2 y r01): servicios en ventana original. Con
      `lambda_atraso>0` (experimento r01) resta `lambda` por cada HORA de atraso total del dia.
    """
    if recompensa == "cita":
        return m["n_en_hora"] - m["perdida_cita_eq"]
    if recompensa == "rechazo":
        return m["n_en_ventana"] - m["perdida_atraso_eq"]
    if recompensa != "ventana":
        raise ValueError(f"recompensa desconocida: {recompensa!r} (opciones: {RECOMPENSAS})")
    horas_atraso = m["atraso_medio_min"] * m["n_llegadas"] / 60.0
    return m["n_en_ventana"] - lambda_atraso * horas_atraso


def _rangos_centrados(x: np.ndarray) -> np.ndarray:
    """Rangos en [-0.5, 0.5] (empates -> promedio del rango): robusto a la escala de la aptitud."""
    orden = np.argsort(x, kind="stable")
    r = np.empty(len(x), dtype=float)
    r[orden] = np.arange(len(x), dtype=float)
    for valor in np.unique(x):
        idx = np.where(x == valor)[0]
        r[idx] = r[idx].mean()
    return r / max(1, len(x) - 1) - 0.5


class _Adam:
    def __init__(self, n: int, lr: float, b1: float = 0.9, b2: float = 0.999, eps: float = 1e-8):
        self.lr, self.b1, self.b2, self.eps = lr, b1, b2, eps
        self.m = np.zeros(n)
        self.v = np.zeros(n)
        self.t = 0

    def paso(self, g: np.ndarray) -> np.ndarray:
        self.t += 1
        self.m = self.b1 * self.m + (1 - self.b1) * g
        self.v = self.b2 * self.v + (1 - self.b2) * g * g
        mh = self.m / (1 - self.b1 ** self.t)
        vh = self.v / (1 - self.b2 ** self.t)
        return self.lr * mh / (np.sqrt(vh) + self.eps)

    def a_dict(self) -> Dict[str, Any]:
        return {"m": self.m.tolist(), "v": self.v.tolist(), "t": self.t}

    def desde_dict(self, d: Dict[str, Any]) -> None:
        self.m = np.asarray(d["m"], dtype=float)
        self.v = np.asarray(d["v"], dtype=float)
        self.t = int(d["t"])


def _escribir_json(ruta: Path, doc: Any) -> None:
    tmp = ruta.with_suffix(ruta.suffix + ".parcial")
    tmp.write_text(json.dumps(doc, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    tmp.replace(ruta)


def _fuera_del_repo(ruta: Path) -> Path:
    ruta = ruta.resolve()
    repo = Path(anon_bridge.REPO_ROOT).resolve()
    if ruta == repo or repo in ruta.parents:
        raise SystemExit(f"--out dentro del repo publico ({ruta}): los pesos y la historia van FUERA")
    return ruta


# ---------------------------------------------------------------------------------------
# Bucle
# ---------------------------------------------------------------------------------------
def entrenar(a: argparse.Namespace) -> int:
    if a.recompensa != "ventana" and a.lambda_atraso:
        raise SystemExit("--lambda-atraso es del experimento r01 (--recompensa ventana); con 'cita'/'rechazo' no aplica")
    out = _fuera_del_repo(Path(a.out))
    out.mkdir(parents=True, exist_ok=True)
    os.chmod(out, 0o700)
    ruta_estado = out / "estado.json"
    n = n_parametros()

    cfg = SimConfig().con(truth=a.truth, modo_pivote="active")
    opts = {"data_dir": a.data_dir, "predictor": a.predictor, "model": None, "policy": "greedy",
            "cfg": _cfg_dict_a_config(cfg), "seed": a.semilla_entreno, "randomize_predictor": False}

    theta0 = cargar_pesos(Path(a.inicio)) if a.inicio else prior()
    # Mascara de exploracion: con --solo-lineal solo se perturban el salto lineal y el sesgo
    # (N_ENTRADAS + 1 parametros, al final del vector). Menos dimensiones = gradiente menos ruidoso.
    mascara = np.ones(n)
    if a.solo_lineal:
        mascara[:] = 0.0
        mascara[n - N_ENTRADAS - 1 :] = 1.0
    adam = _Adam(n, a.lr)
    if a.reanudar and ruta_estado.exists():
        est = json.loads(ruta_estado.read_text())
        theta = np.asarray(est["theta"], dtype=float)
        theta0 = np.asarray(est["theta0"], dtype=float)
        adam.desde_dict(est["adam"])
        gen0 = int(est["gen"]) + 1
        mejor = est["mejor"]
        val_greedy = est.get("val_greedy")
        print(f"[cerebro] reanudo en generacion {gen0} (mejor val {mejor.get('val')})", flush=True)
    else:
        theta = theta0.copy()
        gen0 = 0
        mejor = {"val": None, "gen": None, "sha16": None}
        val_greedy = None

    plan_val = plan_rollouts(a.dias_val, a.semilla_val)
    meta = {
        "version": VERSION, "truth": a.truth, "predictor": a.predictor, "n_parametros": n,
        "pares": a.pares, "dias": a.dias, "sigma": a.sigma, "lr": a.lr, "decaimiento": a.decaimiento,
        "semilla_entreno": a.semilla_entreno, "semilla_val": a.semilla_val, "dias_val": a.dias_val,
        "theta0_sha16": huella(theta0), "inicio": a.inicio or "prior()",
        "dims_exploradas": int(mascara.sum()),
        "lambda_atraso": a.lambda_atraso,
        "recompensa": a.recompensa,
        "umbral_rechazo_min": cfg.umbral_rechazo_min,
    }
    (out / "meta.json").write_text(json.dumps(meta, indent=1))
    os.chmod(out / "meta.json", 0o600)
    print(f"[cerebro] {json.dumps(meta)}", flush=True)

    with ProcessPoolExecutor(max_workers=a.workers, initializer=_init_worker, initargs=(opts,)) as ex:

        def jugar_lote(tareas: List[Tuple[str, Optional[np.ndarray], Tuple[int, str, int]]]) -> Dict[str, Dict[int, Dict[str, float]]]:
            res: Dict[str, Dict[int, Dict[str, float]]] = {}
            for etiqueta, i, m in ex.map(_jugar, tareas, chunksize=max(1, len(tareas) // (a.workers * 4))):
                res.setdefault(etiqueta, {})[i] = m
            return res

        if val_greedy is None:
            r = jugar_lote([("greedy", None, it) for it in plan_val])
            val_greedy = sum(aptitud_dia(m, a.lambda_atraso, a.recompensa) for m in r["greedy"].values())
            print(f"[cerebro] validacion: greedy = {val_greedy:.1f} de aptitud ({a.recompensa}) en {a.dias_val} dias", flush=True)

        for gen in range(gen0, a.generaciones):
            t0 = time.time()
            rng = np.random.default_rng([a.semilla_entreno, gen])
            dias = plan_rollouts(a.dias, a.semilla_entreno + 1 + gen)
            eps = rng.standard_normal((a.pares, n)) * mascara
            tareas: List[Tuple[str, Optional[np.ndarray], Tuple[int, str, int]]] = []
            for k in range(a.pares):
                for signo, nombre in ((1.0, f"+{k}"), (-1.0, f"-{k}")):
                    th = theta + signo * a.sigma * eps[k]
                    tareas.extend((nombre, th, it) for it in dias)
            tareas.extend(("centro", theta, it) for it in dias)
            tareas.extend(("greedy", None, it) for it in dias)
            r = jugar_lote(tareas)

            def apt(et: str) -> float:
                return float(sum(aptitud_dia(m, a.lambda_atraso, a.recompensa) for m in r[et].values()))

            mas = np.array([apt(f"+{k}") for k in range(a.pares)])
            menos = np.array([apt(f"-{k}") for k in range(a.pares)])
            rk = _rangos_centrados(np.concatenate([mas, menos]))
            g = ((rk[: a.pares] - rk[a.pares :])[:, None] * eps).sum(axis=0) / (2 * a.pares * a.sigma)
            g = (g - a.decaimiento * (theta - theta0)) * mascara
            theta = theta + adam.paso(g) * mascara

            c, gr = apt("centro"), apt("greedy")
            fila: Dict[str, Any] = {
                "gen": gen, "seg": round(time.time() - t0, 1),
                "centro": c, "greedy": gr, "delta_vs_greedy": c - gr,
                "pob_media": float(np.mean(np.concatenate([mas, menos]))),
                "pob_max": float(np.max(np.concatenate([mas, menos]))),
                # cuantas aptitudes distintas hubo: si son casi todas iguales, sigma no alcanza a mover decisiones
                "aptitudes_distintas": int(len(np.unique(np.concatenate([mas, menos])))),
                "servicios": float(sum(m["n_servicios"] for m in r["centro"].values())),
                "pivotes_centro": float(sum(m["n_pivotes"] for m in r["centro"].values())),
                "pivotes_greedy": float(sum(m["n_pivotes"] for m in r["greedy"].values())),
                "manual_centro": float(sum(m["n_asig_manual"] for m in r["centro"].values())),
                "manual_greedy": float(sum(m["n_asig_manual"] for m in r["greedy"].values())),
                "en_ventana_centro": float(sum(m["n_en_ventana"] for m in r["centro"].values())),
                "en_ventana_greedy": float(sum(m["n_en_ventana"] for m in r["greedy"].values())),
                "perdidos_centro": float(sum(m["n_perdidos"] for m in r["centro"].values())),
                "perdidos_greedy": float(sum(m["n_perdidos"] for m in r["greedy"].values())),
                "norma_paso": float(np.linalg.norm(theta - theta0)),
            }

            if (gen + 1) % a.val_cada == 0 or gen + 1 == a.generaciones:
                rv = jugar_lote([("val", theta, it) for it in plan_val])
                val = float(sum(aptitud_dia(m, a.lambda_atraso, a.recompensa) for m in rv["val"].values()))
                fila["val"] = val
                fila["val_greedy"] = val_greedy
                if mejor["val"] is None or val > mejor["val"]:
                    mejor = {"val": val, "gen": gen, "sha16": huella(theta)}
                    guardar_pesos(out / "pesos_mejor.json", theta, {**meta, "gen": gen, "val": val, "val_greedy": val_greedy})

            guardar_pesos(out / "pesos_ultimo.json", theta, {**meta, "gen": gen})
            with open(out / "historia.jsonl", "a") as fh:
                fh.write(json.dumps(fila) + "\n")
            os.chmod(out / "historia.jsonl", 0o600)
            _escribir_json(ruta_estado, {"gen": gen, "theta": theta.tolist(), "theta0": theta0.tolist(),
                                         "adam": adam.a_dict(), "mejor": mejor, "val_greedy": val_greedy})
            print(f"[cerebro] gen {gen:3d} | centro {c:.1f} vs greedy {gr:.1f} (D {c - gr:+.1f}) | "
                  f"vent {fila['en_ventana_centro']:.0f}/{fila['en_ventana_greedy']:.0f} | "
                  f"perd {fila['perdidos_centro']:.0f}/{fila['perdidos_greedy']:.0f} | "
                  f"pob {fila['pob_media']:.1f}/{fila['pob_max']:.0f} ({fila['aptitudes_distintas']} distintas) | piv {fila['pivotes_centro']:.0f}/{fila['pivotes_greedy']:.0f} | "
                  f"man {fila['manual_centro']:.0f}/{fila['manual_greedy']:.0f} | |dtheta| {fila['norma_paso']:.3f}"
                  + (f" | VAL {fila['val']:.1f} vs greedy {val_greedy:.1f}" if "val" in fila else "")
                  + f" | {fila['seg']:.0f}s", flush=True)
    print(f"[cerebro] fin. mejor val {mejor}", flush=True)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", required=True, help="directorio FUERA del repo")
    ap.add_argument("--truth", choices=("pools", "campo"), default="pools")
    ap.add_argument("--predictor", default="tabla")
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--generaciones", type=int, default=40)
    ap.add_argument("--pares", type=int, default=16)
    ap.add_argument("--dias", type=int, default=12)
    ap.add_argument("--sigma", type=float, default=0.05)
    ap.add_argument("--lr", type=float, default=0.02)
    ap.add_argument("--decaimiento", type=float, default=0.005)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--semilla-entreno", type=int, default=30_000_000)
    ap.add_argument("--semilla-val", type=int, default=20270201)
    ap.add_argument("--dias-val", type=int, default=48)
    ap.add_argument("--val-cada", type=int, default=4)
    ap.add_argument("--inicio", default=None, help="pesos.json de partida (default: prior())")
    ap.add_argument("--reanudar", action="store_true")
    ap.add_argument("--solo-lineal", action="store_true",
                    help="explorar solo el salto lineal + sesgo (la capa oculta queda fija)")
    ap.add_argument("--recompensa", choices=RECOMPENSAS, default="cita",
                    help="cita (vigente: a la hora programada - perdida por atraso desde la cita, 1 h = rechazado) | "
                         "rechazo (v2: desde el cierre de la ventana simulada) | ventana (mision v1 binaria)")
    ap.add_argument("--lambda-atraso", type=float, default=0.0,
                    help="EXPERIMENTO r01 (solo con --recompensa ventana): resta lambda por hora de atraso total del dia")
    a = ap.parse_args(argv)
    return entrenar(a)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
