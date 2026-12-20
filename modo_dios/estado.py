"""Coordenadas privadas y exportador de estado para el RADAR.

El esquema EXACTO de cada snapshot esta documentado en `modo_dios/ESTADO_SCHEMA.md`.
Las coordenadas se leen de un CSV privado apuntado por la variable de entorno
`SOPTRALOC_SIM_COORDS` (columnas: destino_pseudo, lat, lng, tipo, volumen). Si un nodo no
esta en el CSV (o la variable no existe), sus coordenadas van `null`.
"""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ENV_COORDS = "SOPTRALOC_SIM_COORDS"
ENV_OUT = "SOPTRALOC_MODO_DIOS_OUT"

REPO_ROOT = Path(__file__).resolve().parents[1]


class Coordenadas:
    """Mapa nodo -> (lat, lng) leido de un CSV privado. Tolerante a filas invalidas."""

    def __init__(self, ruta: Optional[str | Path] = None):
        self.ruta = Path(ruta).expanduser() if ruta else None
        self.mapa: Dict[str, Tuple[float, float]] = {}
        self.meta: Dict[str, Dict[str, Any]] = {}
        if self.ruta is not None and self.ruta.exists():
            self._cargar(self.ruta)

    def _cargar(self, ruta: Path) -> None:
        with ruta.open(newline="", encoding="utf-8") as fh:
            for fila in csv.DictReader(fh):
                nodo = (fila.get("destino_pseudo") or "").strip()
                if not nodo:
                    continue
                try:
                    lat = float(fila.get("lat"))
                    lng = float(fila.get("lng"))
                except (TypeError, ValueError):
                    continue
                if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
                    continue
                self.mapa[nodo] = (lat, lng)
                self.meta[nodo] = {
                    "tipo": (fila.get("tipo") or "").strip(),
                    "volumen": _a_numero(fila.get("volumen")),
                }

    @classmethod
    def desde_entorno(cls) -> "Coordenadas":
        return cls(os.environ.get(ENV_COORDS))

    def nodo(self, nodo: Optional[str]) -> Optional[Tuple[float, float]]:
        if nodo is None:
            return None
        return self.mapa.get(str(nodo))

    def __len__(self) -> int:
        return len(self.mapa)


def _a_numero(valor: Any) -> Optional[float]:
    try:
        return float(valor)
    except (TypeError, ValueError):
        return None


def directorio_trabajo() -> Path:
    """Directorio privado de salida (700), SIEMPRE fuera del repo publico.

    Orden: `SOPTRALOC_MODO_DIOS_OUT` | hermano `../soptraloc-arch-privado/modo_dios_work`.
    El default se calcula relativo al repo para no escribir rutas absolutas de la maquina.
    """
    env = os.environ.get(ENV_OUT)
    if env:
        ruta = Path(env).expanduser()
    else:
        ruta = REPO_ROOT.parent / "soptraloc-arch-privado" / "modo_dios_work"
    ruta = ruta.resolve()
    if ruta == REPO_ROOT or ruta.is_relative_to(REPO_ROOT):
        raise ValueError("el directorio de salida de modo_dios no puede estar dentro del repo")
    return ruta


def asegurar_directorio(ruta: Path, permisos: int = 0o700) -> Path:
    ruta.mkdir(parents=True, exist_ok=True)
    try:
        ruta.chmod(permisos)
    except OSError:
        pass
    return ruta


# ---------------------------------------------------------------------------------------
# Esquema
# ---------------------------------------------------------------------------------------
TIPOS_EVENTO = ("falla", "atasco", "no_show", "huelga", "corte", "urgente", "cierre")
ESTADOS_CAMION = ("en_ruta", "en_cd", "libre", "falla")
ESTADOS_SERVICIO = ("programado", "asignado", "en_ruta", "entregado", "atrasado")


def validar_estado(doc: Dict[str, Any]) -> List[str]:
    """Devuelve errores de esquema (lista vacia = documento valido)."""
    errores: List[str] = []
    if not isinstance(doc, dict):
        return ["snapshot no es un objeto"]
    for clave in ("t_min", "hora", "camiones", "servicios", "eventos", "pivotes"):
        if clave not in doc:
            errores.append(f"falta {clave}")
    for k, c in enumerate(doc.get("camiones", []) or []):
        for campo in ("id", "lat", "lng", "estado", "servicio", "factor"):
            if campo not in c:
                errores.append(f"camiones[{k}] sin {campo}")
        if c.get("estado") not in ESTADOS_CAMION:
            errores.append(f"camiones[{k}] estado invalido: {c.get('estado')!r}")
        if c.get("lat") is not None and not isinstance(c.get("lat"), (int, float)):
            errores.append(f"camiones[{k}] lat no numerica")
        if c.get("lng") is not None and not isinstance(c.get("lng"), (int, float)):
            errores.append(f"camiones[{k}] lng no numerica")
    for k, s in enumerate(doc.get("servicios", []) or []):
        for campo in ("id", "destino", "lat", "lng", "ventana", "eta_min", "estado",
                      "critico", "expo", "camion"):
            if campo not in s:
                errores.append(f"servicios[{k}] sin {campo}")
        if s.get("estado") not in ESTADOS_SERVICIO:
            errores.append(f"servicios[{k}] estado invalido: {s.get('estado')!r}")
        v = s.get("ventana")
        if not (isinstance(v, list) and len(v) == 2):
            errores.append(f"servicios[{k}] ventana no es [inicio, fin]")
        if not isinstance(s.get("critico"), bool):
            errores.append(f"servicios[{k}] critico no es bool")
        if not isinstance(s.get("expo"), bool):
            errores.append(f"servicios[{k}] expo no es bool")
    for k, e in enumerate(doc.get("eventos", []) or []):
        for campo in ("t_min", "tipo", "objetivo", "origen"):
            if campo not in e:
                errores.append(f"eventos[{k}] sin {campo}")
    for k, p in enumerate(doc.get("pivotes", []) or []):
        for campo in ("t_min", "servicio", "de", "a"):
            if campo not in p:
                errores.append(f"pivotes[{k}] sin {campo}")
    return errores


def nombre_archivo_estado(indice: int, snapshot: Dict[str, Any]) -> str:
    t = int(round(float(snapshot.get("t_min", 0))))
    return f"estado_{indice:04d}_t{t:04d}.json"


def exportar_snapshots(snapshots: Iterable[Dict[str, Any]], out_dir: Path,
                       prefijo: str = "") -> List[Path]:
    """Escribe un JSON por snapshot en `out_dir` (privado). Devuelve las rutas."""
    out_dir = Path(out_dir).resolve()
    if out_dir == REPO_ROOT or out_dir.is_relative_to(REPO_ROOT):
        raise ValueError("los snapshots de estado no se escriben dentro del repo publico")
    asegurar_directorio(out_dir)
    escritos: List[Path] = []
    for i, snap in enumerate(snapshots):
        errores = validar_estado(snap)
        if errores:
            raise ValueError("snapshot invalido: " + "; ".join(errores[:5]))
        nombre = nombre_archivo_estado(i, snap)
        if prefijo:
            nombre = f"{prefijo}_{nombre}"
        ruta = out_dir / nombre
        ruta.write_text(json.dumps(snap, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        escritos.append(ruta)
    return escritos
