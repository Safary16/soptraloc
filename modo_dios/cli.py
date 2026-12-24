"""CLI del modo Dios: REPL de torre de control + modo batch.

REPL (`python -m modo_dios`):
    escenario <nombre>        carga un escenario (lista con `escenarios`)
    politica greedy|rollout   cambia la politica (reproduce el guion y lo ya inyectado)
    hasta 14:30               corre hasta una hora absoluta
    avanza 30                 corre N minutos mas
    falla C07 120             falla de camion (duracion en minutos)
    atasco CD-xx 40           atasco de nodo (o corredor A>B) +N min
    urgente <destino> <ventana>   servicio urgente nuevo
    estado | criticos | pivotes
    examen | visor | salir
    (extra) no_show C07 | huelga C07 C08 | corte 120 0.6 | cierre NODO 60

Batch:
    python -m modo_dios --escenario X --politica rollout --hasta 18:00 --visor
    python -m modo_dios --escenario X --politica greedy --radar-estado <RUTA_PRIVADA>/estado.json
    python -m modo_dios --examen
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from .escenarios import (
    cargar_escenario,
    datos_cache,
    ejecutar,
    eventos_norm,
    listar_escenarios,
    preparar_motor,
    spec_politica,
)
from .estado import asegurar_directorio, directorio_trabajo, exportar_snapshots
from .examen import correr_examen, formatear_tarjeta
from .motor import fmt_hora, parse_hora
from .radar import EscritorRadar
from .visor import escribir_visor


def _resumen_estado(motor, *, detalle: bool = False) -> str:
    snap = motor.snapshot_visor()
    m = motor.metricas()
    pct = "—" if m["pct_en_ventana"] is None else f"{m['pct_en_ventana']:.1f}%"
    atr = "—" if m["atraso_medio_min"] is None else f"{m['atraso_medio_min']:.1f}"
    lineas = [
        f"[{snap['hora']}] t={snap['t_min']}  servicios={m['total']} en_ventana={pct} "
        f"atraso_medio={atr} criticos={m['criticos']} pivotes={m['pivotes']} re-pivotes={m['re_pivotes']}",
        "camiones: " + " | ".join(
            f"{c['id']} {c['estado']}"
            + (f" {c['servicio']}" if c["servicio"] else "")
            + (f" ({c['fase']})" if detalle and c.get("fase") else "")
            + f" x{c['factor']:.2f}"
            for c in snap["camiones"]
        ),
    ]
    if detalle:
        activos = [s for s in snap["servicios"] if s["estado"] not in ("entregado",)]
        lineas.append("activos: " + " | ".join(
            f"{s['id']} {s['estado']} {s['camion'] or '-'} ->{s['destino']} [{s['ventana'][0]}-{s['ventana'][1]}]"
            for s in activos
        ))
    return "\n".join(lineas)


class Sesion:
    def __init__(self, out_dir: Optional[Path] = None):
        self.out_dir = Path(out_dir).resolve() if out_dir else directorio_trabajo()
        self.esc: Optional[Dict[str, Any]] = None
        self.nombre: Optional[str] = None
        self.politica: str = "greedy"
        self.motor = None
        self.sesion_eventos: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------ carga
    def cargar(self, nombre: str) -> str:
        esc = cargar_escenario(nombre)
        self.esc, self.nombre = esc, nombre
        self.sesion_eventos = []
        self.motor = preparar_motor(esc, self.politica, datos=datos_cache())
        return (
            f"escenario {nombre} cargado (estrato={esc.get('estrato')} seed={esc.get('seed')} "
            f"politica={self.politica} hasta={fmt_hora(parse_hora(esc.get('hasta', 1440)))}\n"
            f"  {esc.get('titulo', '')}\n  {esc.get('descripcion', '')}\n"
            f"  camiones={len(self.motor.camiones)} servicios={len(self.motor.servicios)} "
            f"eventos_guion={len(eventos_norm(esc))}"
        )

    def _todos_eventos(self, hasta_t: float) -> List[Dict[str, Any]]:
        todos = []
        if self.esc is not None:
            todos.extend(eventos_norm(self.esc))
        todos.extend(dict(e) for e in self.sesion_eventos)
        todos = [e for e in todos if e["t_min"] <= hasta_t + 1e-9]
        todos.sort(key=lambda e: e["t_min"])
        return todos

    def cambiar_politica(self, nueva: str) -> str:
        if self.esc is None:
            raise RuntimeError("primero cargue un escenario")
        spec_politica(nueva)
        t_now = self.motor.t if self.motor is not None else self.motor_inicio()
        eng = preparar_motor(self.esc, nueva, datos=datos_cache())
        for ev in self._todos_eventos(t_now):
            eng.run_until(max(ev["t_min"], eng.t))
            eng.aplicar_evento(ev)
            eng._procesar_hasta(eng.t)
        eng.run_until(t_now)
        self.motor, self.politica = eng, nueva
        return f"politica={nueva} reinstalada en t={fmt_hora(t_now)} (guion + {len(self.sesion_eventos)} inyecciones reproducidas)"

    def motor_inicio(self) -> float:
        return 300.0

    def _registrar_inyeccion(self, spec: Dict[str, Any]) -> Dict[str, Any]:
        spec = dict(spec)
        spec["t_min"] = float(self.motor.t)
        self.sesion_eventos.append(spec)
        return spec

    # ------------------------------------------------------------------ comandos
    def cmd_estado(self) -> str:
        return _resumen_estado(self.motor)

    def cmd_criticos(self) -> str:
        snap = self.motor.snapshot_visor()
        crit = [s for s in snap["servicios"] if s["critico"]]
        if not crit:
            return "sin criticos (atraso > 30 min): no hay incendios"
        lineas = [f"[{snap['hora']}] CRITICOS: {len(crit)}"]
        for s in sorted(crit, key=lambda x: (-(x.get("atraso_min") or 0), x["id"])):
            lineas.append(
                f"  {s['id']} {s['estado']} camion={s['camion']} destino={s['destino']} "
                f"ventana={s['ventana']} eta={s['eta_min']} atraso={s.get('atraso_min')}"
            )
        return "\n".join(lineas)

    def cmd_pivotes(self) -> str:
        snap = self.motor.snapshot_visor()
        piv = snap["pivotes"]
        m = self.motor.metricas()
        if not piv:
            return f"sin pivotes (pivotes={m['pivotes']} re-pivotes={m['re_pivotes']})"
        lineas = [f"pivotes={len(piv)} servicios_pivoteados={m['pivotes']} re-pivotes={m['re_pivotes']}"]
        for p in piv:
            destino = p["a"] if p["a"] else "reprograma"
            lineas.append(f"  {fmt_hora(p['t_min'])} {p['servicio']}: {p['de']} -> {destino}")
        return "\n".join(lineas)

    def cmd_visor(self) -> str:
        if self.esc is None:
            raise RuntimeError("primero cargue un escenario")
        hasta = self.motor.t
        res = ejecutar(self.esc, self.politica, hasta=hasta, snapshots=True, paso=5.0,
                       datos=datos_cache(), eventos_extra=self.sesion_eventos)
        ruta = escribir_visor(self.esc, self.politica, res["snapshots_visor"], out_dir=self.out_dir)
        return f"visor escrito: {ruta} ({len(res['snapshots'])} snapshots, hasta {fmt_hora(hasta)})"


def _parsear_falla(partes: List[str], ses: Sesion) -> str:
    if len(partes) < 2:
        return "uso: falla <camion> [duracion_min]"
    dur = float(partes[2]) if len(partes) > 2 else 120.0
    ev = ses.motor.inyectar_falla(partes[1], dur)
    ses._registrar_inyeccion({"tipo": "falla", "objetivo": partes[1], "duracion": dur})
    return f"falla inyectada: {ev['objetivo']} por {dur:g} min (t={fmt_hora(ev['t_min'])})"


def _parsear_atasco(partes: List[str], ses: Sesion) -> str:
    if len(partes) < 3:
        return "uso: atasco <nodo|A>B> <minutos>"
    ev = ses.motor.inyectar_atasco(partes[1], float(partes[2]))
    ses._registrar_inyeccion({"tipo": "atasco", "objetivo": partes[1], "minutos": float(partes[2])})
    return f"atasco inyectado: {ev['objetivo']} +{float(partes[2]):g} min (t={fmt_hora(ev['t_min'])})"


def _parsear_urgente(partes: List[str], ses: Sesion) -> str:
    if len(partes) < 3:
        return "uso: urgente <destino> <ventana_min>"
    ev = ses.motor.inyectar_urgente(partes[1], float(partes[2]))
    ses._registrar_inyeccion({"tipo": "urgente", "objetivo": partes[1], "minutos": float(partes[2])})
    return f"urgente inyectado: {ev['servicio_nuevo']} -> {partes[1]} ventana {float(partes[2]):g} min"


def procesar_comando(linea: str, ses: Sesion) -> Optional[str]:
    partes = shlex.split(linea)
    if not partes:
        return None
    cmd, args = partes[0].lower(), partes[1:]
    if cmd in ("salir", "exit", "quit", "q"):
        return "__SALIR__"
    if cmd in ("ayuda", "help", "?"):
        return (
            "comandos: escenarios | escenario <nombre> | politica greedy|rollout|planner|cerebro | hasta HH:MM | "
            "avanza N | falla C07 120 | atasco NODO 40 | urgente DEST VENTANA | estado | criticos | "
            "pivotes | examen | visor | salir\n"
            "extra: no_show C07 | huelga C07 C08 | corte 120 0.6 | cierre NODO 60"
        )
    if cmd == "escenarios":
        return "escenarios: " + ", ".join(listar_escenarios())
    if cmd == "escenario":
        if not args:
            return "uso: escenario <nombre>"
        return ses.cargar(args[0])
    if cmd == "politica":
        if not args:
            return f"politica actual: {ses.politica}"
        return ses.cambiar_politica(args[0].lower())
    if ses.motor is None:
        return "primero cargue un escenario (escenario <nombre>)"
    if cmd == "hasta":
        if not args:
            return "uso: hasta HH:MM"
        ses.motor.run_until(args[0])
        return _resumen_estado(ses.motor)
    if cmd == "avanza":
        if not args:
            return "uso: avanza <minutos>"
        ses.motor.avanzar(float(args[0]))
        return _resumen_estado(ses.motor)
    if cmd == "falla":
        return _parsear_falla(partes, ses)
    if cmd == "atasco":
        return _parsear_atasco(partes, ses)
    if cmd == "urgente":
        return _parsear_urgente(partes, ses)
    if cmd == "no_show":
        if not args:
            return "uso: no_show <camion>"
        ev = ses.motor.inyectar_no_show(args[0])
        ses._registrar_inyeccion({"tipo": "no_show", "objetivo": args[0]})
        return f"no-show inyectado: {ev['objetivo']}"
    if cmd == "huelga":
        if not args:
            return "uso: huelga <camion> [camion...]"
        ev = ses.motor.inyectar_huelga(args)
        ses._registrar_inyeccion({"tipo": "huelga", "camiones": list(args)})
        return f"huelga inyectada: {ev['objetivo']}"
    if cmd == "corte":
        dur = float(args[0]) if args else 120.0
        mag = float(args[1]) if len(args) > 1 else 0.6
        ev = ses.motor.inyectar_corte(dur, mag)
        ses._registrar_inyeccion({"tipo": "corte", "duracion": dur, "magnitud": mag})
        return f"corte de ruta inyectado: {dur:g} min, magnitud {mag:g}"
    if cmd == "cierre":
        if len(args) < 2:
            return "uso: cierre <nodo> <minutos>"
        ev = ses.motor.inyectar_cierre(args[0], float(args[1]))
        ses._registrar_inyeccion({"tipo": "cierre", "objetivo": args[0], "minutos": float(args[1])})
        return f"cierre inyectado: {ev['objetivo']} {float(args[1]):g} min"
    if cmd == "estado":
        return _resumen_estado(ses.motor, detalle=True)
    if cmd == "criticos":
        return ses.cmd_criticos()
    if cmd == "pivotes":
        return ses.cmd_pivotes()
    if cmd == "examen":
        ex = correr_examen(datos=datos_cache())
        return formatear_tarjeta(ex)
    if cmd == "visor":
        return ses.cmd_visor()
    return f"comando desconocido: {cmd!r} (pruebe 'ayuda')"


def repl(out_dir: Optional[Path] = None) -> int:
    ses = Sesion(out_dir=out_dir)
    print("MODO DIOS · torre de control. Escriba 'escenarios' y luego 'escenario <nombre>'. 'ayuda' para comandos.")
    if not sys.stdin.isatty():
        print("(stdin no interactivo: leyendo comandos hasta EOF)")
    for linea in sys.stdin:
        linea = linea.strip()
        if not linea:
            continue
        try:
            salida = procesar_comando(linea, ses)
        except Exception as exc:  # noqa: BLE001 - el REPL no muere por un comando malo
            print(f"error: {type(exc).__name__}: {exc}")
            continue
        if salida == "__SALIR__":
            break
        if salida:
            print(salida)
    return 0


# ---------------------------------------------------------------------------------------
# Batch
# ---------------------------------------------------------------------------------------
def _batch(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else directorio_trabajo()
    asegurar_directorio(out_dir)
    datos = datos_cache()
    if args.examen:
        ex = correr_examen(datos=datos)
        print(formatear_tarjeta(ex))
        destino = Path(args.examen_out).expanduser().resolve() if args.examen_out else out_dir / "examen_modo_dios.json"
        destino.write_text(json.dumps(ex, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"examen json: {destino}")
        return 0
    if not args.escenario:
        print("modo batch necesita --escenario o --examen", file=sys.stderr)
        return 2
    esc = cargar_escenario(args.escenario)
    politica = args.politica
    escritor_radar = EscritorRadar(args.radar_estado) if args.radar_estado else None
    necesita_snaps = bool(args.visor or args.exportar_estado or escritor_radar)
    res = ejecutar(esc, politica, hasta=args.hasta, snapshots=necesita_snaps,
                   paso=args.paso, datos=datos,
                   al_snapshot=escritor_radar.publicar if escritor_radar else None)
    motor = res["motor"]
    m = motor.metricas()
    pct = "—" if m["pct_en_ventana"] is None else f"{m['pct_en_ventana']:.1f}%"
    atr = "—" if m["atraso_medio_min"] is None else f"{m['atraso_medio_min']:.1f}"
    print(
        f"{args.escenario} · {politica} · hasta {fmt_hora(res['hasta'])} · "
        f"en_ventana={pct} atraso_medio={atr} criticos={m['criticos']} "
        f"pivotes={m['pivotes']} re-pivotes={m['re_pivotes']}"
    )
    if args.visor:
        ruta = escribir_visor(esc, politica, res["snapshots_visor"], out_dir=out_dir)
        print(f"visor: {ruta}")
    if args.exportar_estado:
        dir_estado = out_dir / f"estado_{args.escenario}_{politica}"
        rutas = exportar_snapshots(res["snapshots"], dir_estado)
        print(f"estado: {len(rutas)} snapshots en {dir_estado}")
    if escritor_radar:
        print(f"radar: {escritor_radar.publicaciones} publicaciones en {escritor_radar.ruta}")
    return 0


def construir_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m modo_dios", description="MODO DIOS: simulador de torre de control")
    p.add_argument("--escenario", help="escenario a correr en modo batch")
    p.add_argument("--politica", default="greedy", choices=("greedy", "rollout", "planner", "cerebro"))
    p.add_argument("--hasta", default=None, help="hora de cierre HH:MM (default: la del escenario)")
    p.add_argument("--visor", action="store_true", help="genera visor HTML en el directorio privado")
    p.add_argument("--exportar-estado", action="store_true", help="exporta un JSON por snapshot")
    p.add_argument("--radar-estado", default=None,
                   help="publica atomicamente el estado actual en este JSON privado para el RADAR")
    p.add_argument("--paso", type=float, default=5.0, help="paso de snapshots en minutos (default 5)")
    p.add_argument("--examen", action="store_true", help="corre el examen de los 5 escenarios")
    p.add_argument("--examen-out", default=None, help="ruta del JSON del examen")
    p.add_argument("--out-dir", default=None, help="directorio privado de salida")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = construir_parser()
    args = parser.parse_args(argv)
    batch = (args.examen or args.escenario or args.visor or args.exportar_estado or args.radar_estado)
    if batch:
        return _batch(args)
    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else None
    return repl(out_dir=out_dir)


if __name__ == "__main__":
    raise SystemExit(main())
