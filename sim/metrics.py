"""Agregacion de rollouts: medias estratificadas, IC95 por bootstrap, calibracion y hash canonico.

* Unidad de replicacion = un DIA simulado (rollout). La media global pondera los estratos por su
  asignacion (n_h / N); como el muestreo es proporcional (40/30/20/10) coincide con la media simple.
* IC95: bootstrap PERCENTIL ESTRATIFICADO (se remuestrean rollouts DENTRO de cada estrato y se
  recombina con los pesos de asignacion). Semilla propia => IC reproducible. Metricas con
  valores faltantes (p. ej. tasa de pivotes cuando no hubo pivotes) se agregan solo sobre los
  rollouts que las tienen (se informa `n`).
* Calibracion de la confianza de asignacion: diagrama de confiabilidad por 10 bins, Brier, ECE y
  correlacion confianza vs exito real (el verdict V3.1 pide >= 0,6).
* Hash canonico: JSON ordenado, floats a 6 decimales => mismo resultado, mismo hash, en cualquier
  proceso (PYTHONHASHSEED no influye).
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

NDEC = 6

# metricas "titulares" (las que se muestran en consola y se comparan A/B)
TITULARES = (
    "pct_en_ventana",
    "atraso_medio_min",
    "atraso_medio_tarde_min",
    "viajes_vacio",
    "km_vacio_est",
    "frac_vacio",
    "n_pivotes",
    "n_re_pivotes",
    "pivot_en_ventana_rate",
    "expo_pct_en_ventana",
    "eta_mae_min",
    "pct_auto",
    "gini_carga",
)


def redondear(obj: Any, nd: int = NDEC) -> Any:
    """Redondea floats recursivamente (y valida que no haya NaN/inf)."""
    if isinstance(obj, float):
        if not math.isfinite(obj):
            return None
        return round(obj, nd)
    if isinstance(obj, dict):
        return {k: redondear(v, nd) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redondear(v, nd) for v in obj]
    return obj


def hash_canonico(obj: Any) -> str:
    txt = json.dumps(redondear(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(txt.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------------------
# Bootstrap estratificado
# ---------------------------------------------------------------------------------------
def _cuantil(xs_ordenados: Sequence[float], q: float) -> float:
    n = len(xs_ordenados)
    if n == 1:
        return xs_ordenados[0]
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, n - 1)
    return xs_ordenados[lo] + (xs_ordenados[hi] - xs_ordenados[lo]) * (pos - lo)


def _uniformes(estratos: Mapping[str, int], B: int, seed: int) -> Dict[str, List[List[float]]]:
    """B replicas x n_h uniformes por estrato (se reutilizan para todas las metricas)."""
    rnd = random.Random(seed)
    return {h: [[rnd.random() for _ in range(n)] for _ in range(B)] for h, n in estratos.items()}


def _boot_estrato(vals: Sequence[float], U: List[List[float]]) -> List[float]:
    n = len(vals)
    if n == 0:
        return []
    out = []
    for row in U:
        s = 0.0
        for k in range(n):
            s += vals[min(int(row[k] * n), n - 1)]
        out.append(s / n)
    return out


def resumir(
    rollouts: Sequence[Mapping[str, Any]],
    estratos: Mapping[str, int],
    *,
    B: int = 2000,
    seed: int = 1,
    metricas: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Resumen por metrica: media global estratificada + IC95, y lo mismo por estrato."""
    nombres = list(metricas) if metricas is not None else _nombres_numericos(rollouts)
    por_h: Dict[str, List[Mapping[str, Any]]] = {h: [] for h in estratos}
    for r in rollouts:
        por_h[r["estrato"]].append(r)
    N = sum(len(v) for v in por_h.values())
    U = _uniformes({h: len(v) for h, v in por_h.items()}, B, seed) if B > 0 else {}
    out: Dict[str, Any] = {}
    for m in nombres:
        vh = {h: [r["metricas"][m] for r in rs if r["metricas"].get(m) is not None] for h, rs in por_h.items()}
        bh = {h: (_boot_estrato(v, U[h]) if B > 0 else []) for h, v in vh.items()}
        # global: pesos de asignacion renormalizados sobre estratos con dato
        hs = [h for h, v in vh.items() if v]
        if not hs:
            out[m] = {"media": None, "ic95": None, "n": 0, "por_estrato": {}}
            continue
        wsum = sum(len(por_h[h]) for h in hs)
        media = sum(len(por_h[h]) / wsum * (sum(vh[h]) / len(vh[h])) for h in hs)
        ic = None
        if B > 0:
            dist = sorted(sum(len(por_h[h]) / wsum * bh[h][b] for h in hs) for b in range(B))
            ic = [_cuantil(dist, 0.025), _cuantil(dist, 0.975)]
        pe: Dict[str, Any] = {}
        for h, v in vh.items():
            if not v:
                pe[h] = {"media": None, "ic95": None, "n": 0}
                continue
            ic_h = None
            if B > 0:
                d = sorted(bh[h])
                ic_h = [_cuantil(d, 0.025), _cuantil(d, 0.975)]
            pe[h] = {"media": sum(v) / len(v), "ic95": ic_h, "n": len(v)}
        out[m] = {"media": media, "ic95": ic, "n": sum(len(v) for v in vh.values()), "por_estrato": pe}
    return out


def _nombres_numericos(rollouts: Sequence[Mapping[str, Any]]) -> List[str]:
    vistos: Dict[str, None] = {}
    for r in rollouts:
        for k, v in r["metricas"].items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                vistos.setdefault(k, None)
    return list(vistos)


# ---------------------------------------------------------------------------------------
# Calibracion de la confianza
# ---------------------------------------------------------------------------------------
def calibracion(pares: Sequence[Tuple[float, int]], nbins: int = 10) -> Dict[str, Any]:
    n = len(pares)
    if n == 0:
        return {"n": 0, "brier": None, "ece": None, "corr": None, "bins": []}
    bins = [[0, 0.0, 0.0] for _ in range(nbins)]
    for c, o in pares:
        b = min(int(c * nbins), nbins - 1)
        bins[b][0] += 1
        bins[b][1] += c
        bins[b][2] += o
    brier = sum((c - o) ** 2 for c, o in pares) / n
    ece = sum(b[0] / n * abs(b[1] / b[0] - b[2] / b[0]) for b in bins if b[0] > 0)
    mc = sum(c for c, _ in pares) / n
    mo = sum(o for _, o in pares) / n
    sc = math.sqrt(sum((c - mc) ** 2 for c, _ in pares))
    so = math.sqrt(sum((o - mo) ** 2 for _, o in pares))
    corr = (sum((c - mc) * (o - mo) for c, o in pares) / (sc * so)) if sc > 0 and so > 0 else None
    return {
        "n": n,
        "brier": brier,
        "ece": ece,
        "corr": corr,
        "conf_media": mc,
        "exito_real": mo,
        "bins": [
            {"desde": i / nbins, "hasta": (i + 1) / nbins, "n": b[0],
             "conf_media": (b[1] / b[0]) if b[0] else None, "exito_real": (b[2] / b[0]) if b[0] else None}
            for i, b in enumerate(bins)
        ],
    }


# ---------------------------------------------------------------------------------------
# Comparacion pareada A/B (mismas semillas => mismo "clima")
# ---------------------------------------------------------------------------------------
def comparar_pareado(
    a: Sequence[Mapping[str, Any]],
    b: Sequence[Mapping[str, Any]],
    metricas: Iterable[str] = TITULARES,
    *,
    B: int = 2000,
    seed: int = 1,
) -> Dict[str, Any]:
    """Diferencia B - A por rollout (mismo indice y misma seed). IC95 bootstrap pareado por estrato."""
    if len(a) != len(b):
        raise ValueError("los resultados no tienen el mismo numero de rollouts")
    for x, y in zip(a, b):
        if x["seed"] != y["seed"] or x["estrato"] != y["estrato"]:
            raise ValueError("rollouts no apareables: seeds/estratos distintos (use la misma --seed y --rollouts)")
    estratos: Dict[str, int] = {}
    for r in a:
        estratos[r["estrato"]] = estratos.get(r["estrato"], 0) + 1
    diffs = []
    for x, y in zip(a, b):
        d = {}
        for m in metricas:
            vx, vy = x["metricas"].get(m), y["metricas"].get(m)
            d[m] = (vy - vx) if (vx is not None and vy is not None) else None
        diffs.append({"estrato": x["estrato"], "metricas": d})
    res = resumir(diffs, estratos, B=B, seed=seed, metricas=list(metricas))
    for m in res:
        ic = res[m]["ic95"]
        res[m]["significativa_95"] = bool(ic is not None and (ic[0] > 0 or ic[1] < 0))
    return res
