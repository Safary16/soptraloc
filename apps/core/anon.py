"""Pseudonimización TOTAL de PII operativa (datos de terceros) antes de que entre a SOPTRALOC.
Requisito: sustituir contenedores y CDs conservando ubicaciones y coherencia para simular un
día de funcionamiento autónomo. Regla completa (v2):
  - SE CONSERVAN: fecha/hora, peso, distancias GPS, lat/lng reales (CD/patio/puerto)
  - SE PSEUDANIMIZAN (HMAC-SHA256 determinista): conductor+rut, patente, cliente,
    contenedor y nombre CD (id). Mapeo reverso se guarda sólo en disco 0o600, jamás en DB/log.
"""
from __future__ import annotations

import hmac
import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any, Dict

MAP_PATH = Path(os.environ.get("SOPTRALOC_ANON_MAP", Path.home() / ".config" / "soptraloc" / "anon_map.json"))
SECRET_PATH = Path(os.environ.get("SOPTRALOC_ANON_SECRET_FILE", Path.home() / ".config" / "soptraloc" / "anon_secret"))
PREFIXES = ("DRV", "PT", "CV", "CNT", "CD")


class AnonKeyMissing(RuntimeError):
    """No hay clave HMAC dedicada: es preferible fallar a seudonimizar con una clave adivinable."""


def _secret_key() -> bytes:
    """Clave HMAC dedicada (v2.1, 19-12-2026). UNA sola clave para todo SOPTRALOC.

    Orden: env SOPTRALOC_ANON_SECRET -> archivo SOPTRALOC_ANON_SECRET_FILE
    (default ~/.config/soptraloc/anon_secret, 0600). Sin respaldo: si falta, falla fuerte.
    Nunca usa SECRET_KEY de Django (rotarla cambiaria todos los seudonimos) ni una clave fija
    en el codigo (el repo es publico: RUT y patentes serian reversibles por diccionario).
    Ningun componente debe generar claves propias.
    """
    env = os.environ.get("SOPTRALOC_ANON_SECRET", "").strip()
    if env:
        return env.encode()
    try:
        val = SECRET_PATH.read_text().strip()
    except OSError:
        val = ""
    if val:
        return val.encode()
    raise AnonKeyMissing(
        "Falta la clave de anonimizacion: define SOPTRALOC_ANON_SECRET o crea "
        f"{SECRET_PATH} (permisos 0600)."
    )


class Anon:
    def __init__(self, map_path: Path = MAP_PATH):
        self._path = Path(map_path)
        self._cache: Dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if self._path.exists():
            try:
                loaded = json.loads(self._path.read_text())
                if not isinstance(loaded, dict):
                    loaded = {}
                # Mapas v1 usaban canon -> pseudonimo. Se normalizan en memoria a
                # prefix|canon -> pseudonimo sin invalidar sus correspondencias.
                self._cache = {}
                for key, pseud in loaded.items():
                    if not isinstance(key, str) or not isinstance(pseud, str):
                        continue
                    prefix = pseud.split("-", 1)[0]
                    if prefix in PREFIXES and not key.startswith(f"{prefix}|"):
                        key = f"{prefix}|{key}"
                    self._cache[key] = pseud
            except Exception:
                self._cache = {}

    def _persist(self) -> None:
        parent = self._path.parent
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(parent, 0o700)
        if stat.S_IMODE(parent.stat().st_mode) != 0o700:
            raise PermissionError("no se pudieron asegurar permisos 0700 del directorio del mapa")
        payload = json.dumps(self._cache, ensure_ascii=False, indent=1).encode()
        fd = -1
        tmp_name = None
        try:
            fd, tmp_name = tempfile.mkstemp(prefix=f".{self._path.name}.", dir=str(parent))
            os.fchmod(fd, 0o600)
            if stat.S_IMODE(os.fstat(fd).st_mode) != 0o600:
                raise PermissionError("no se pudieron asegurar permisos 0600 del mapa temporal")
            pending = payload
            while pending:
                written = os.write(fd, pending)
                if written <= 0:
                    raise OSError("escritura incompleta del mapa temporal")
                pending = pending[written:]
            os.fsync(fd)
            os.close(fd)
            fd = -1
            os.replace(tmp_name, self._path)
            tmp_name = None
        finally:
            if fd >= 0:
                os.close(fd)
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except FileNotFoundError:
                    pass

    def _pseud(self, prefix: str, canon: str) -> str:
        if not canon:
            return f"{prefix}-000000000000"
        token = hmac.new(_secret_key(), f"{prefix}|{canon}".encode(), hashlib.sha256).hexdigest()[:12]
        pseud = f"{prefix}-{token}"
        key = f"{prefix}|{canon}"
        if key not in self._cache:
            legacy = self._cache.get(canon)
            self._cache[key] = legacy if isinstance(legacy, str) and legacy.startswith(f"{prefix}-") else pseud
            self._persist()
        return pseud

    # ---------------------------------------------------------- API pública de mapeo
    def pseudonym_driver(self, nombre: str, rut: str = "") -> str:
        return self._pseud("DRV", f"{(nombre or '').upper().strip()}|{(rut or '').strip().upper()}")

    def pseudonym_patente(self, patente: str) -> str:
        return self._pseud("PT", (patente or "").upper().replace(" ", "").strip())

    def pseudonym_cliente(self, cliente: str) -> str:
        return self._pseud("CV", (cliente or "").upper().strip())

    def pseudonym_container(self, contenedor: str) -> str:
        return self._pseud("CNT", (contenedor or "").upper().replace(" ", "").strip())

    def pseudonym_cd(self, cd_nombre: str) -> str:
        return self._pseud("CD", (cd_nombre or "").upper().strip())

    # ----------------------------------------------------------------- servicio entero
    @classmethod
    def anonymize_service(cls, raw: Dict[str, Any], anon: "Anon | None" = None) -> Dict[str, Any]:
        """Salida SIMU-friendly (4 o + claves sólo): contenedor_pseudo, dest_pseudo,
        lat/lon (si se los pasan), conductor_pseudo, patente_pseudo, cliente_pseudo,
        fecha/hora/peso conservados."""
        me = anon or cls()
        out: Dict[str, Any] = {}
        if raw.get("contenedor"):
            out["contenedor_pseudo"] = me.pseudonym_container(str(raw["contenedor"]))
        if raw.get("destino"):
            out["destino_pseudo"] = me.pseudonym_cd(str(raw["destino"]))
        for src, dst, fn in (("conductor", "conductor_pseudo", lambda v: me.pseudonym_driver(str(v), str(raw.get("rut") or ""))),
                             ("patente", "patente_pseudo", lambda v: me.pseudonym_patente(str(v))),
                             ("cliente", "cliente_pseudo", lambda v: me.pseudonym_cliente(str(v)))):
            if raw.get(src):
                out[dst] = fn(raw[src])
        for keep in ("fecha", "hora", "peso", "lat", "lng", "tipo_mov", "tramo"):
            if raw.get(keep) is not None:
                out[keep] = raw[keep]
        out["_extra_descartado"] = sorted(k for k in raw if k not in {
            "contenedor", "destino", "conductor", "rut", "patente", "cliente"})
        return out


# puntos de entrada simples para CLI/manage.py
def anonymize_service(raw: Dict[str, Any]) -> Dict[str, Any]:
    return Anon.anonymize_service(raw)


def pseudonym_container(cont: str) -> str:
    return Anon().pseudonym_container(cont)


def pseudonym_cd(cd: str) -> str:
    return Anon().pseudonym_cd(cd)
