"""Visor HTML AUTOCONTENIDO (CSS y JS inline, sin CDN ni recursos externos).

Muestra, para un escenario y una politica:
  * Gantt por camion con los servicios coloreados segun su estado;
  * factor de rendimiento de cada camion;
  * eventos inyectados marcados sobre la linea de tiempo;
  * flechas de pivote entre filas;
  * CRITICOS en rojo parpadeante 🔥 (atraso critico > 30 min);
  * linea de tiempo con play/pausa sobre los snapshots.

El HTML SIEMPRE se escribe en el directorio privado de trabajo, nunca dentro del repo.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from .estado import asegurar_directorio, directorio_trabajo

UMBRAL_CRITICO_MIN = 30.0


def _tramos(snapshots: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    series: Dict[str, List[Dict[str, Any]]] = {}
    for snap in snapshots:
        for s in snap.get("servicios") or []:
            series.setdefault(s["id"], []).append({
                "t": float(snap["t_min"]), "camion": s.get("camion"),
                "estado": s.get("estado"), "critico": bool(s.get("critico")),
            })
    tramos: List[Dict[str, Any]] = []
    for sid, serie in series.items():
        cur: Optional[Dict[str, Any]] = None
        for item in serie:
            clave = (item["camion"], item["estado"])
            if cur is None or clave != (cur["camion"], cur["estado"]):
                if cur is not None:
                    cur["t1"] = item["t"]
                    tramos.append(cur)
                cur = {"sid": sid, "camion": item["camion"], "t0": item["t"],
                       "t1": item["t"], "estado": item["estado"], "critico": item["critico"]}
            cur["critico"] = cur["critico"] or item["critico"]
            cur["t1"] = item["t"]
        if cur is not None:
            tramos.append(cur)
    # los tramos de duracion cero se ensanchan al paso minimo para que se vean
    for tr in tramos:
        if tr["t1"] <= tr["t0"]:
            tr["t1"] = tr["t0"] + 1.0
    tramos.sort(key=lambda x: (x["t0"], x["sid"]))
    return tramos


def construir_datos(escenario: Dict[str, Any], politica: str,
                    snapshots: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not snapshots:
        raise ValueError("el visor necesita al menos un snapshot")
    primeros = snapshots[0]
    camiones = [{"id": c["id"], "factor": c.get("factor", 1.0)} for c in primeros.get("camiones") or []]
    meta: Dict[str, Dict[str, Any]] = {}
    for snap in snapshots:
        for s in snap.get("servicios") or []:
            if s["id"] not in meta:
                meta[s["id"]] = {
                    "destino": s.get("destino"), "expo": bool(s.get("expo")),
                    "ventana": s.get("ventana"),
                    "ventana_original": s.get("ventana_original", s.get("ventana")),
                }
    slim = []
    for snap in snapshots:
        slim.append({
            "t": snap["t_min"], "hora": snap["hora"],
            "camiones": [[c["id"], c["estado"], c.get("servicio")] for c in snap.get("camiones") or []],
            "servicios": [[s["id"], s.get("camion"), s.get("estado"), 1 if s.get("critico") else 0,
                           s.get("eta_min"), s.get("atraso_min")] for s in snap.get("servicios") or []],
            "eventos": len(snap.get("eventos") or []),
            "pivotes": len(snap.get("pivotes") or []),
        })
    tramos = _tramos(snapshots)
    filas = [c["id"] for c in camiones]
    if any(tr.get("camion") is None for tr in tramos):
        filas.append("__pool__")
    return {
        "titulo": escenario.get("nombre", "escenario"),
        "subtitulo": escenario.get("descripcion", ""),
        "politica": politica,
        "t_ini": snapshots[0]["t_min"],
        "t_fin": snapshots[-1]["t_min"],
        "camiones": camiones,
        "filas": filas,
        "servicios": meta,
        "tramos": tramos,
        "eventos": [dict(e) for e in (snapshots[-1].get("eventos") or [])],
        "pivotes": [dict(p) for p in (snapshots[-1].get("pivotes") or [])],
        "snapshots": slim,
    }


_PLANTILLA = """<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MODO DIOS - __TITULO__</title>
<style>
:root { --bg:#0d1117; --panel:#161b22; --line:#30363d; --txt:#e6edf3; --muted:#8b949e; }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--txt); font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; font-size:13px; }
header { padding:14px 18px 6px; }
h1 { margin:0; font-size:20px; letter-spacing:.5px; }
h1 span { color:#f85149; }
.sub { color:var(--muted); max-width:1100px; margin-top:4px; line-height:1.35; }
.panel { background:var(--panel); border:1px solid var(--line); border-radius:8px; margin:10px 18px; padding:10px 12px; }
.controls { display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
button { background:#238636; color:#fff; border:0; border-radius:6px; padding:7px 14px; font-size:14px; cursor:pointer; }
button:hover { filter:brightness(1.1); }
input[type=range] { flex:1; min-width:240px; accent-color:#f85149; }
.clock { font-variant-numeric:tabular-nums; font-weight:700; font-size:16px; min-width:64px; text-align:center; }
.cards { display:flex; gap:10px; flex-wrap:wrap; margin:10px 18px; }
.card { background:var(--panel); border:1px solid var(--line); border-radius:8px; padding:8px 12px; min-width:120px; }
.card .k { color:var(--muted); font-size:11px; text-transform:uppercase; letter-spacing:.6px; }
.card .v { font-size:18px; font-weight:700; }
.gantt-wrap { display:flex; gap:8px; }
.labels { width:118px; flex:0 0 118px; }
.label-row { height:26px; display:flex; align-items:center; justify-content:flex-end; gap:6px; padding-right:6px; white-space:nowrap; font-weight:600; }
.label-row .fac { color:var(--muted); font-weight:400; font-size:11px; }
.chart { position:relative; flex:1; overflow:hidden; border-left:1px solid var(--line); }
.track { position:relative; height:26px; border-bottom:1px solid #21262d; }
.bar { position:absolute; top:4px; height:18px; border-radius:3px; opacity:.95; overflow:hidden; font-size:10px; line-height:18px; padding-left:3px; white-space:nowrap; color:#0d1117; font-weight:700; cursor:default; }
.bar.futuro { opacity:.10; }
.st-programado { background:#6e7681; }
.st-asignado { background:#58a6ff; }
.st-en_ruta { background:#39c5cf; }
.st-entregado { background:#3fb950; }
.st-atrasado { background:#d29922; }
.bar.critico { background:#f85149; }
.bar.fuego { background:#ff2d2d; animation:fuego .9s infinite alternate; box-shadow:0 0 8px #ff2d2d; }
@keyframes fuego { from { filter:brightness(1); } to { filter:brightness(1.55); } }
.axis { position:relative; height:20px; color:var(--muted); font-size:10px; border-bottom:1px solid var(--line); }
.tick { position:absolute; top:3px; transform:translateX(-50%); }
.now { position:absolute; top:0; bottom:0; width:2px; background:#f0f6fc; z-index:5; pointer-events:none; }
.evline { position:absolute; top:0; bottom:0; width:0; border-left:2px dashed #ff7b72; z-index:4; pointer-events:none; }
.evtag { position:absolute; top:2px; transform:translateX(3px); background:#3d1d1d; color:#ffb3ad; border:1px solid #f85149; border-radius:4px; padding:1px 4px; font-size:10px; z-index:6; white-space:nowrap; }
.evtag.futuro { opacity:.25; }
.legend { display:flex; gap:12px; flex-wrap:wrap; color:var(--muted); font-size:11px; margin-top:8px; }
.dot { display:inline-block; width:10px; height:10px; border-radius:2px; margin-right:4px; vertical-align:middle; }
.cols { display:flex; gap:10px; margin:10px 18px; align-items:flex-start; flex-wrap:wrap; }
.col { flex:1; min-width:280px; }
.list { max-height:220px; overflow:auto; }
.list table { width:100%; border-collapse:collapse; font-size:12px; }
.list td, .list th { text-align:left; padding:3px 6px; border-bottom:1px solid #21262d; }
.fire { color:#ff6b61; font-weight:700; animation:fuego .9s infinite alternate; }
.muted { color:var(--muted); }
code { background:#21262d; padding:0 4px; border-radius:3px; }
</style>
</head>
<body>
<header>
  <h1>MODO DIOS · <span>__TITULO__</span> <small class="muted">· politica __POLITICA__</small></h1>
  <div class="sub" id="subtitulo"></div>
</header>
<div class="panel controls">
  <button id="play" type="button">▶ Play</button>
  <input id="timeline" type="range" min="0" max="0" value="0">
  <div class="clock" id="clock">--:--</div>
  <span class="muted" id="contador"></span>
</div>
<div class="cards" id="cards"></div>
<div class="panel">
  <div class="gantt-wrap">
    <div class="labels" id="labels"></div>
    <div class="chart" id="gantt">
      <div class="axis" id="axis"></div>
      <div id="rows"></div>
      <div class="now" id="nowline"></div>
    </div>
  </div>
  <div class="legend">
    <span><i class="dot st-programado"></i>programado</span>
    <span><i class="dot st-asignado"></i>asignado</span>
    <span><i class="dot st-en_ruta"></i>en_ruta</span>
    <span><i class="dot st-entregado"></i>entregado</span>
    <span><i class="dot st-atrasado"></i>atrasado</span>
    <span><i class="dot bar critico" style="display:inline-block;width:10px;height:10px;top:0;position:static"></i>critico 🔥</span>
  </div>
</div>
<div class="cols">
  <div class="col panel"><b>🔥 CRITICOS AHORA</b><div class="list" id="criticos"></div></div>
  <div class="col panel"><b>Eventos inyectados</b><div class="list" id="eventos"></div></div>
  <div class="col panel"><b>Pivotes</b><div class="list" id="pivotes"></div></div>
</div>
<script>
const DATA = __DATA__;
const ROWS = DATA.filas;
const PX_PER_ROW = 26;
const span = Math.max(1, DATA.t_fin - DATA.t_ini);
function pct(t) { return ((t - DATA.t_ini) / span) * 100; }
function el(tag, cls, txt) { const e = document.createElement(tag); if (cls) e.className = cls; if (txt !== undefined) e.textContent = txt; return e; }
function hhmm(t) { const h = Math.floor(t / 60) % 24; const m = Math.round(t % 60); return String(h).padStart(2, "0") + ":" + String(m).padStart(2, "0"); }

document.getElementById("subtitulo").textContent = DATA.subtitulo;

// etiquetas
const labels = document.getElementById("labels");
labels.appendChild(el("div", "axis"));
DATA.camiones.forEach(function (c) {
  const r = el("div", "label-row");
  r.appendChild(document.createTextNode(c.id));
  r.appendChild(el("span", "fac", "x" + Number(c.factor).toFixed(3)));
  labels.appendChild(r);
});
if (ROWS.indexOf("__pool__") >= 0) {
  labels.appendChild(el("div", "label-row muted", "sin asignar"));
}

// eje de tiempo
const axis = document.getElementById("axis");
const startTick = Math.ceil(DATA.t_ini / 60) * 60;
for (let t = startTick; t <= DATA.t_fin; t += 60) {
  const tk = el("div", "tick", hhmm(t)); tk.style.left = pct(t) + "%"; axis.appendChild(tk);
}

// filas + barras
const rowsDiv = document.getElementById("rows");
const rowIndex = {};
ROWS.forEach(function (id, i) {
  rowIndex[id] = i;
  const tr = el("div", "track"); tr.dataset.row = id; rowsDiv.appendChild(tr);
});
const bars = [];
DATA.tramos.forEach(function (tr) {
  const rowId = tr.camion || "__pool__";
  if (rowIndex[rowId] === undefined) return;
  const track = rowsDiv.children[rowIndex[rowId]];
  const b = el("div", "bar st-" + tr.estado + (tr.critico ? " critico" : ""));
  b.style.left = pct(tr.t0) + "%";
  b.style.width = Math.max(0.35, pct(tr.t1) - pct(tr.t0)) + "%";
  const meta = DATA.servicios[tr.sid] || {};
  b.title = tr.sid + " · " + (meta.destino || "") + " · " + tr.estado + (tr.critico ? " 🔥" : "");
  b.dataset.sid = tr.sid; b.dataset.t0 = tr.t0; b.dataset.t1 = tr.t1;
  track.appendChild(b);
  bars.push(b);
});

// eventos inyectados (lineas verticales + etiqueta)
const gantt = document.getElementById("gantt");
const evTags = [];
DATA.eventos.forEach(function (ev) {
  const linea = el("div", "evline"); linea.style.left = pct(ev.t_min) + "%"; gantt.appendChild(linea);
  const tag = el("div", "evtag", ev.hora + " " + ev.tipo + " " + ev.objetivo + (ev.origen ? " · " + ev.origen : ""));
  tag.style.left = pct(ev.t_min) + "%"; tag.dataset.t = ev.t_min; gantt.appendChild(tag);
  evTags.push(tag);
});

// flechas de pivote (SVG overlay)
const svgNS = "http" + "://www.w3.org/2000/svg";
const svg = document.createElementNS(svgNS, "svg");
svg.setAttribute("viewBox", "0 0 1000 1000");
svg.setAttribute("preserveAspectRatio", "none");
svg.style.position = "absolute"; svg.style.left = "0"; svg.style.top = "0";
svg.style.width = "100%"; svg.style.height = "100%"; svg.style.pointerEvents = "none"; svg.style.zIndex = "3";
const defs = document.createElementNS(svgNS, "defs");
const marker = document.createElementNS(svgNS, "marker");
marker.setAttribute("id", "arrow"); marker.setAttribute("markerWidth", "6"); marker.setAttribute("markerHeight", "6");
marker.setAttribute("refX", "5"); marker.setAttribute("refY", "3"); marker.setAttribute("orient", "auto");
const head = document.createElementNS(svgNS, "path");
head.setAttribute("d", "M0,0 L6,3 L0,6 z"); head.setAttribute("fill", "#ffa657");
marker.appendChild(head); defs.appendChild(marker); svg.appendChild(defs);
const nRows = ROWS.length;
function yRow(id) { const i = rowIndex[id]; return ((i + 0.5) / nRows) * 1000; }
DATA.pivotes.forEach(function (p) {
  if (!p.de || !p.a) return;
  if (rowIndex[p.de] === undefined || rowIndex[p.a] === undefined) return;
  const x = pct(p.t_min) * 10;
  const y1 = yRow(p.de), y2 = yRow(p.a);
  const line = document.createElementNS(svgNS, "line");
  line.setAttribute("x1", x); line.setAttribute("y1", y1);
  line.setAttribute("x2", x); line.setAttribute("y2", y2);
  line.setAttribute("stroke", "#ffa657"); line.setAttribute("stroke-width", "3");
  line.setAttribute("marker-end", "url(#arrow)");
  line.setAttribute("vector-effect", "non-scaling-stroke");
  svg.appendChild(line);
});
gantt.appendChild(svg);

// listas estaticas de eventos y pivotes
const evDiv = document.getElementById("eventos");
if (!DATA.eventos.length) evDiv.appendChild(el("div", "muted", "sin eventos"));
DATA.eventos.forEach(function (ev) {
  evDiv.appendChild(el("div", "", ev.hora + " · " + ev.tipo + " · " + ev.objetivo + " (" + ev.origen + ")"));
});
const pivDiv = document.getElementById("pivotes");
if (!DATA.pivotes.length) pivDiv.appendChild(el("div", "muted", "sin pivotes"));
DATA.pivotes.forEach(function (p) {
  pivDiv.appendChild(el("div", "", hhmm(p.t_min) + " · " + p.servicio + ": " + (p.de || "—") + " → " + (p.a || "reprograma")));
});

// linea de tiempo
const slider = document.getElementById("timeline");
const nowline = document.getElementById("nowline");
const clock = document.getElementById("clock");
const contador = document.getElementById("contador");
const criticosDiv = document.getElementById("criticos");
const cardsDiv = document.getElementById("cards");
slider.max = String(DATA.snapshots.length - 1);
let idx = 0, timer = null;

function pintar(i) {
  idx = Math.max(0, Math.min(DATA.snapshots.length - 1, i));
  const snap = DATA.snapshots[idx];
  const t = snap.t;
  slider.value = String(idx);
  clock.textContent = snap.hora;
  contador.textContent = "snapshot " + (idx + 1) + " / " + DATA.snapshots.length + " · t=" + t;
  nowline.style.left = pct(t) + "%";
  const crit = {};
  snap.servicios.forEach(function (s) { if (s[3]) crit[s[0]] = s; });
  let activos = 0;
  bars.forEach(function (b) {
    const t0 = Number(b.dataset.t0), t1 = Number(b.dataset.t1);
    const futuro = t0 > t;
    b.classList.toggle("futuro", futuro);
    const activo = !futuro && t1 >= t;
    const esCrit = !!crit[b.dataset.sid];
    b.classList.toggle("fuego", activo && esCrit);
    if (activo) activos += 1;
  });
  evTags.forEach(function (tag) { tag.classList.toggle("futuro", Number(tag.dataset.t) > t); });
  // panel criticos
  criticosDiv.textContent = "";
  const claves = Object.keys(crit).filter(function (k) {
    const s = crit[k]; return s[2] !== "entregado";
  });
  if (!claves.length) criticosDiv.appendChild(el("div", "muted", "sin incendios ahora"));
  claves.sort();
  claves.forEach(function (k) {
    const s = crit[k];
    const fila = el("div", "fire");
    const atr = s[5];
    fila.textContent = "🔥 " + s[0] + " · " + (s[1] || "sin camion") + " · atraso " + (atr === null ? "?" : Number(atr).toFixed(1)) + " min";
    criticosDiv.appendChild(fila);
  });
  // tarjetas
  cardsDiv.textContent = "";
  function card(k, v) { const c = el("div", "card"); c.appendChild(el("div", "k", k)); c.appendChild(el("div", "v", v)); cardsDiv.appendChild(c); }
  const deliv = snap.servicios.filter(function (s) { return s[2] === "entregado"; }).length;
  card("servicios visibles", String(snap.servicios.length));
  card("entregados", String(deliv));
  card("barras activas", String(activos));
  card("criticos ahora", String(claves.length));
}
slider.addEventListener("input", function () { pintar(Number(slider.value)); });
document.getElementById("play").addEventListener("click", function () {
  const btn = this;
  if (timer) { clearInterval(timer); timer = null; btn.textContent = "▶ Play"; return; }
  if (idx >= DATA.snapshots.length - 1) idx = 0;
  btn.textContent = "⏸ Pausa";
  timer = setInterval(function () {
    if (idx >= DATA.snapshots.length - 1) { clearInterval(timer); timer = null; btn.textContent = "▶ Play"; return; }
    pintar(idx + 1);
  }, 220);
});
pintar(0);
</script>
</body>
</html>
"""


def generar_html(escenario: Dict[str, Any], politica: str,
                 snapshots: List[Dict[str, Any]]) -> str:
    data = construir_datos(escenario, politica, snapshots)
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    titulo = html.escape(str(data["titulo"]))
    politica_txt = html.escape(str(politica))
    return (
        _PLANTILLA.replace("__DATA__", blob)
        .replace("__TITULO__", titulo)
        .replace("__POLITICA__", politica_txt)
    )


def escribir_visor(escenario: Dict[str, Any], politica: str,
                   snapshots: List[Dict[str, Any]], out_dir: Optional[Path] = None,
                   nombre_archivo: Optional[str] = None) -> Path:
    out_dir = Path(out_dir) if out_dir is not None else directorio_trabajo() / "visores"
    asegurar_directorio(out_dir)
    nombre = nombre_archivo or f"visor_{escenario.get('nombre', 'escenario')}_{politica}.html"
    ruta = out_dir / nombre
    ruta.write_text(generar_html(escenario, politica, snapshots), encoding="utf-8")
    return ruta
