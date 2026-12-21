"""EvalRunner: N rollouts ESTRATIFICADOS (normal/moderado/extremo/cisne_negro = 40/30/20/10) con IC95.

CLI:
    python -m sim.eval_runner --rollouts 200 --policy greedy --seed 20261219 --out resultado.json

Opciones utiles:
    --pivot-mode active|shadow|off      active aplica pivotes; shadow solo sugiere; off sin detector
    --policy greedy | plan_nominal | paquete.modulo:Clase     (plug-in: Protocol sim.interfaces.Policy)
    --predictor tabla | lightgbm | paquete.modulo:Fabrica      (+ --model modelo.txt)
    --set clave=valor                   cualquier campo de SimConfig (p. ej. conf_asignar=0.7)
    --events no_llega=0.05,camion_falla=0.02,atasco=0.10       probabilidades base de eventos
    --workers N                         procesos en paralelo (resultado identico a --workers 1)
    --randomize-predictor               estresa al predictor con ruido indexado por rollout
    --compare A.json B.json             diferencia pareada B-A con IC95 (mismas seeds)

Las semillas por rollout se derivan de (--seed, estrato, indice): dos politicas evaluadas con la
misma --seed y --rollouts enfrentan los MISMOS dias (comparacion pareada).

La salida JSON contiene SOLO agregados y ids locales (T01/S001): ningun nombre, RUT, patente ni
contenedor. Se rechaza escribir la salida dentro del repo (publico) salvo --allow-repo-out.
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import importlib
import json
import platform
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import __version__, anon_bridge
from .config import ESCENARIOS, ESTRATOS_DEFAULT, SimConfig, asignar_estratos
from .data import Datos
from .data_gps import datos_de_corrida
from .engine import Engine
from .metrics import TITULARES, calibracion, comparar_pareado, hash_canonico, redondear, resumir
from .policies import crear_politica
from .predictors import CampoPosteriorPredictor, LightGBMPredictor, TablaMedianasPredictor, resolver_spec_predictor
from .randomization import DomainRandomizer, RandomizedPredictor
from .rng import KeyedRNG
from .scenarios import generar_mundo

# ---------------------------------------------------------------------------------------
# Contexto por proceso (cada worker lo construye una vez)
# ---------------------------------------------------------------------------------------
_CTX: Dict[str, Any] = {}


def derivar_seed(master: int, estrato: str, k: int) -> int:
    return KeyedRNG(master).child("rollout", estrato, k).seed % (1 << 53)


def plan_rollouts(n: int, master: int, estratos: Tuple[Tuple[str, float], ...] = ESTRATOS_DEFAULT) -> List[Tuple[int, str, int]]:
    """[(indice, estrato, seed)] en orden de estrato; reparto 40/30/20/10 por resto mayor."""
    alloc = asignar_estratos(n, estratos)
    out: List[Tuple[int, str, int]] = []
    i = 0
    for name, _w in estratos:
        for k in range(alloc[name]):
            out.append((i, name, derivar_seed(master, name, k)))
            i += 1
    return out


def crear_predictor(spec: str, datos: Datos, model_path: Optional[str] = None):
    spec = resolver_spec_predictor(spec)
    base = TablaMedianasPredictor(datos)
    if spec in ("tabla", "tabla_medianas"):
        return base
    if spec == "campo":
        return CampoPosteriorPredictor(base, datos)
    if spec == "lightgbm":
        return LightGBMPredictor(base, model_path=model_path)
    if ":" in spec:
        modulo, nombre = spec.split(":", 1)
        fab = getattr(importlib.import_module(modulo), nombre)
        pred = fab(datos)
        if not hasattr(pred, "predict"):
            raise TypeError(f"{spec} no devolvio un TimePredictor (falta predict)")
        return pred
    raise ValueError(f"predictor desconocido: {spec!r} (tabla | lightgbm | modulo:Fabrica)")


def _init_worker(opts: Dict[str, Any]) -> None:
    # El mundo se elige en UN solo lugar (`datos_de_corrida`): sintetico/anomimizado por defecto,
    # mundo GPS observado si `SOPTRALOC_MUNDO_GPS` esta exportado. El aviso va a stderr porque
    # cambiar de mundo tiene que verse en el log de la corrida, no solo dentro del meta.
    datos, aviso = datos_de_corrida(opts["data_dir"])
    if aviso:
        print(f"[eval_runner] {aviso}", file=sys.stderr)
    predictor = crear_predictor(opts["predictor"], datos, opts.get("model"))
    if opts.get("randomize_predictor"):
        predictor = RandomizedPredictor(predictor, DomainRandomizer(opts["seed"]))
    _CTX.clear()
    _CTX.update(
        datos=datos,
        predictor=predictor,
        policy=opts["policy"],
        cfg=SimConfig(**opts["cfg"]) if "cfg" in opts else SimConfig(),
    )


def _tarea(item: Tuple[int, str, int]) -> Dict[str, Any]:
    i, estrato, seed = item
    cfg: SimConfig = _CTX["cfg"]
    mundo = generar_mundo(_CTX["datos"], seed, estrato, cfg)
    policy = crear_politica(_CTX["policy"], mundo)  # una instancia POR rollout
    predictor = _CTX["predictor"]
    if hasattr(predictor, "set_indice_rollout"):
        predictor.set_indice_rollout(i)
    res = Engine(mundo, policy, predictor, cfg=cfg).run()
    if cfg.truth == "campo":
        mundo.info.update(mundo.truth.cobertura_ejecutada())
    return {
        "i": i, "estrato": estrato, "seed": seed, "metricas": res["metricas"],
        "bloqueos": res["bloqueos"], "mundo": mundo.info, "_calib": res["calib"],
    }


# ---------------------------------------------------------------------------------------
# Evaluacion
# ---------------------------------------------------------------------------------------
def _cfg_dict_a_config(cfg: SimConfig) -> Dict[str, Any]:
    d = dataclasses.asdict(cfg)
    return {k: (tuple(map(tuple, v)) if k.startswith("ancho_ventana") else (tuple(v) if isinstance(v, list) else v))
            for k, v in d.items()}


def evaluar(
    *,
    n_rollouts: int = 200,
    seed: int = 20261219,
    policy: str = "greedy",
    pivot_mode: str = "active",
    predictor: str = "tabla",
    model: Optional[str] = None,
    data_dir: Optional[str] = None,
    cfg: Optional[SimConfig] = None,
    workers: int = 1,
    bootstrap: int = 2000,
    randomize_predictor: bool = False,
    quiet: bool = True,
) -> Dict[str, Any]:
    t0 = time.time()
    predictor = resolver_spec_predictor(predictor)
    cfg = (cfg or SimConfig()).con(modo_pivote=pivot_mode)
    opts = {"data_dir": data_dir, "predictor": predictor, "model": model, "policy": policy,
            "cfg": _cfg_dict_a_config(cfg), "seed": seed, "randomize_predictor": randomize_predictor}
    plan = plan_rollouts(n_rollouts, seed)
    filas: List[Dict[str, Any]] = []
    if workers and workers > 1:
        with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker, initargs=(opts,)) as ex:
            for k, fila in enumerate(ex.map(_tarea, plan, chunksize=max(1, len(plan) // (workers * 8)))):
                filas.append(fila)
                if not quiet and (k + 1) % max(1, len(plan) // 10) == 0:
                    print(f"  rollouts {k + 1}/{len(plan)}", file=sys.stderr)
        # el contexto del proceso principal se necesita para meta/predictor
        _init_worker(opts)
    else:
        _init_worker(opts)
        for k, item in enumerate(plan):
            filas.append(_tarea(item))
            if not quiet and (k + 1) % max(1, len(plan) // 10) == 0:
                print(f"  rollouts {k + 1}/{len(plan)}", file=sys.stderr)
    filas.sort(key=lambda f: f["i"])

    pares_global: List[Tuple[float, int]] = []
    pares_h: Dict[str, List[Tuple[float, int]]] = {name: [] for name, _ in ESTRATOS_DEFAULT}
    bloqueos_tot: Dict[str, int] = {}
    rollouts: List[Dict[str, Any]] = []
    for f in filas:
        pares_global.extend(f["_calib"])
        pares_h[f["estrato"]].extend(f["_calib"])
        for k, v in f["bloqueos"].items():
            bloqueos_tot[k] = bloqueos_tot.get(k, 0) + v
        rollouts.append({k: v for k, v in f.items() if k != "_calib"})

    alloc = asignar_estratos(n_rollouts)
    resumen = resumir(rollouts, alloc, B=bootstrap, seed=seed ^ 0xB007)
    calib = {"global": calibracion(pares_global), "por_estrato": {h: calibracion(p) for h, p in pares_h.items()}}
    nucleo = {"rollouts": rollouts, "resumen": resumen, "calibracion": calib, "bloqueos": dict(sorted(bloqueos_tot.items()))}
    pred = _CTX["predictor"]
    datos: Datos = _CTX["datos"]
    meta = {
        "version": __version__,
        "politica": policy,
        "modo_pivote": pivot_mode,
        "predictor": {
            "spec": predictor,
            "nombre": getattr(pred, "nombre", type(pred).__name__),
            "cargado": getattr(pred, "cargado", None),
            "motivo_fallback": getattr(pred, "motivo_fallback", None),
            "diagnostico": pred.diagnostico() if hasattr(pred, "diagnostico") else None,
        },
        "randomizacion_predictor": {"activada": randomize_predictor, "indexada_por_rollout": randomize_predictor},
        "seed": seed,
        "n_rollouts": n_rollouts,
        "estratos": alloc,
        "bootstrap_B": bootstrap,
        "config": cfg.to_dict(),
        "escenarios": {k: dataclasses.asdict(v) for k, v in ESCENARIOS.items()},
        "datos": {k: v for k, v in datos.meta.items()},
        "hash_resultados": hash_canonico(nucleo),
        "tiempo_ejecucion_s": round(time.time() - t0, 3),
        "workers": workers,
        "python": platform.python_version(),
        "fecha_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    return redondear({"meta": meta, **nucleo})


# ---------------------------------------------------------------------------------------
# Presentacion y CLI
# ---------------------------------------------------------------------------------------
def _fmt(v: Optional[float], nd: int = 3) -> str:
    return "  n/d " if v is None else f"{v:.{nd}f}"


def imprimir_resumen(res: Dict[str, Any], out=sys.stdout) -> None:
    m = res["meta"]
    print(f"EvalRunner v{m['version']} | politica={m['politica']} pivote={m['modo_pivote']} "
          f"predictor={m['predictor']['nombre']} truth={m['config']['truth']} | "
          f"{m['n_rollouts']} rollouts {m['estratos']} | seed={m['seed']}", file=out)
    print(f"hash_resultados={m['hash_resultados']} | {m['tiempo_ejecucion_s']} s (workers={m['workers']})", file=out)
    print(f"{'metrica':<26}{'media':>10}   {'IC95':<22}" + "".join(f"{h[:9]:>10}" for h in m["estratos"]), file=out)
    for k in TITULARES:
        r = res["resumen"].get(k)
        if not r:
            continue
        ic = r["ic95"]
        ics = f"[{_fmt(ic[0])}, {_fmt(ic[1])}]" if ic else "n/d"
        por = "".join(f"{_fmt(r['por_estrato'].get(h, {}).get('media')):>10}" for h in m["estratos"])
        print(f"{k:<26}{_fmt(r['media']):>10}   {ics:<22}{por}", file=out)
    c = res["calibracion"]["global"]
    if c["n"]:
        print(f"calibracion confianza de asignacion: n={c['n']} brier={_fmt(c['brier'])} ece={_fmt(c['ece'])} "
              f"corr={_fmt(c['corr'])} (conf media {_fmt(c['conf_media'])} vs exito real {_fmt(c['exito_real'])})", file=out)
    if res["bloqueos"]:
        print(f"bloqueos de guardrails (intentos de la politica rechazados): {res['bloqueos']}", file=out)


def _parse_set(items: Sequence[str]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    campos = {f.name for f in dataclasses.fields(SimConfig)}
    for it in items:
        if "=" not in it:
            raise SystemExit(f"--set espera clave=valor, recibio {it!r}")
        k, v = it.split("=", 1)
        if k not in campos:
            raise SystemExit(f"--set: SimConfig no tiene el campo {k!r}")
        try:
            out[k] = ast.literal_eval(v)
        except (ValueError, SyntaxError):
            out[k] = v
    return out


def _parse_events(txt: str) -> Dict[str, float]:
    ev: Dict[str, float] = {}
    for kv in txt.split(","):
        k, v = kv.split("=", 1)
        ev[k.strip()] = float(v)
    return ev


def _escribir(path: Path, res: Dict[str, Any], permitir_repo: bool) -> None:
    if anon_bridge.dentro_del_repo(path) and not permitir_repo:
        raise SystemExit(f"--out apunta dentro del repo ({path}); el repo es PUBLICO. Use otra ruta o --allow-repo-out")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(res, ensure_ascii=True, indent=1, sort_keys=False) + "\n", encoding="utf-8")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m sim.eval_runner", description=__doc__.split("\n\n")[0])
    ap.add_argument("--rollouts", type=int, default=200)
    ap.add_argument("--policy", default="greedy")
    ap.add_argument("--seed", type=int, default=20261219)
    ap.add_argument("--out", type=str, default=None)
    ap.add_argument("--pivot-mode", choices=("active", "shadow", "off"), default="active")
    ap.add_argument("--predictor", default="tabla")
    ap.add_argument("--model", default=None)
    ap.add_argument("--truth", choices=("campo", "pools"), default="pools")
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--bootstrap", type=int, default=2000)
    ap.add_argument("--randomize-predictor", action="store_true")
    ap.add_argument("--set", action="append", default=[], metavar="CLAVE=VALOR")
    ap.add_argument("--events", default=None)
    ap.add_argument("--compare", nargs=2, metavar=("A.json", "B.json"))
    ap.add_argument("--allow-repo-out", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)

    if a.compare:
        ra = json.loads(Path(a.compare[0]).read_text())
        rb = json.loads(Path(a.compare[1]).read_text())
        comp = comparar_pareado(ra["rollouts"], rb["rollouts"], TITULARES, B=a.bootstrap, seed=a.seed)
        print(f"Diferencia pareada B-A  (A={ra['meta']['politica']}/{ra['meta']['modo_pivote']}, "
              f"B={rb['meta']['politica']}/{rb['meta']['modo_pivote']})")
        for k, r in comp.items():
            ic = r["ic95"]
            ics = f"[{_fmt(ic[0], 4)}, {_fmt(ic[1], 4)}]" if ic else "n/d"
            print(f"  {k:<26}{_fmt(r['media'], 4):>10}  IC95 {ics:<24} {'SIGNIFICATIVA' if r['significativa_95'] else ''}")
        if a.out:
            _escribir(Path(a.out), redondear({"comparacion_pareada_B_menos_A": comp}), a.allow_repo_out)
        return 0

    sets = _parse_set(a.set)
    sets["truth"] = a.truth
    cfg = SimConfig().con(**sets)
    if a.events:
        cfg = cfg.con(eventos=_parse_events(a.events))
    res = evaluar(
        n_rollouts=a.rollouts, seed=a.seed, policy=a.policy, pivot_mode=a.pivot_mode, predictor=a.predictor,
        model=a.model, data_dir=a.data_dir, cfg=cfg, workers=a.workers, bootstrap=a.bootstrap, quiet=a.quiet,
        randomize_predictor=a.randomize_predictor,
    )
    if a.out:
        _escribir(Path(a.out), res, a.allow_repo_out)
    if not a.quiet:
        imprimir_resumen(res)
        if a.out:
            print(f"-> {a.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
