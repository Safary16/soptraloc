"""Importador de libro mensual (servicios bi-tramo) con anonimización total.

Capas, de la más pura a la más impura:
- normalizar_hoja(): PURA respecto de BD y archivos. Recibe encabezado, filas y un ``Anon``
  inyectado. Toda PII sale pseudonimizada vía apps.core.anon: conductor, RUT, patente,
  contenedor, CD y cliente. El RUT y la placa crudos nunca se devuelven.
- leer_hoja(): única función con E/S. Abre el libro en SOLO LECTURA (openpyxl read_only).
- verificar_encabezado(): guardia por POSICIÓN. No hay lookup por nombre porque el libro tiene
  encabezados duplicados ('CONDUCTOR' / 'CONDUCTOR ' y 'RUT'). Falla cerrado.
- sin_auto_asignacion(): context manager que desconecta los receptores post_save que reaccionan
  a Programacion/Container (lista RECEPTORES_SUPRIMIDOS) y los reconecta al salir.
- crear_servicios_sin_autoasignacion(): crea Container, Programacion y Driver dentro de
  sin_auto_asignacion(). En este cambio no se ejecuta contra ninguna base real: lo ejercitan
  solo los tests, en base de datos de prueba en memoria.

Conductores creados por el importador: activo=False, presente=False, excluir_ml=True y sin RUT.
Son pseudónimos de simulación: no deben asignarse en operación ni alimentar el aprendizaje.

Códigos de anomalía (sin valores de personas): tipo_desconocido (bloquea la creación),
tipo_20hc_sin_equivalente, peso_invalido, status_no_mapeado (bloquea la creación), cliente_vacio,
patente_tN_vacia, patente_tN_formato, conductor_tN_vacio, rut_tN_formato (el RUT no se usa),
rut_tN_dv (el RUT sí se usa, pero el dígito verificador no calza).
"""
from __future__ import annotations

import datetime
import os
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal

import openpyxl
from django.db import transaction
from django.db.models.signals import post_save
from django.utils import timezone

from apps.cds.models import CD
from apps.containers.models import Container
from apps.containers.signals import (
    alertar_demurrage_cercano,
    crear_programacion_automatica,
    manejar_vacios_automaticamente,
    sincronizar_estado_con_programacion,
)
from apps.core.anon import Anon
from apps.drivers.models import Driver
from apps.programaciones.models import Programacion
from apps.programaciones.signals import trigger_automatic_assignment

# Nombre de la hoja del libro mensual: dato operativo privado. Se configura por entorno o por
# argumento; el repo es público y no nombra clientes.
HOJA = os.environ.get("SOPTRALOC_INGEST_HOJA", "")

# Índices LITERALES (0-based). Nunca se busca una columna por nombre de encabezado.
IDX_CLIENTE = 1
IDX_ETA = 3
IDX_CONTENEDOR = 4
IDX_STATUS = 5
IDX_MED = 6
IDX_PESO = 7
IDX_FECHA_PROGRAMA = 9
IDX_CD = 10
IDX_PATENTE_T1 = 13      # RETIRA REGION: formato 'CÓDIGO (PLACA)'
IDX_CONDUCTOR_T1 = 14
IDX_RUT_T1 = 15
IDX_PATENTE_T2 = 16      # ENTREGA EN CD
IDX_CONDUCTOR_T2 = 17    # encabezado 'CONDUCTOR ' (con espacio final)
IDX_RUT_T2 = 18

# Guardia de posición: encabezado EXACTO, incluido el espacio final de 'CONDUCTOR '.
ENCABEZADOS_ESPERADOS = {
    IDX_CLIENTE: "Cliente",
    IDX_ETA: "Eta",
    IDX_CONTENEDOR: "Contenedor",
    IDX_STATUS: "Status",
    IDX_MED: "Med",
    IDX_PESO: "Peso",
    IDX_FECHA_PROGRAMA: "Fecha Programa",
    IDX_CD: "CD",
    IDX_PATENTE_T1: "PATENTE RETIRA REGION",
    IDX_CONDUCTOR_T1: "CONDUCTOR",
    IDX_RUT_T1: "RUT",
    IDX_PATENTE_T2: "PATENTE ENTREGA EN CD",
    IDX_CONDUCTOR_T2: "CONDUCTOR ",
    IDX_RUT_T2: "RUT",
}

# Med del libro -> Container.TIPOS ('20', '40', '40HC', '45').
TIPO_POR_MED = {
    "20": "20",
    "20 ST": "20",
    "20 HC": "20",  # no existe '20HC': se importa como '20' con anomalía
    "40": "40",
    "40 ST": "40",
    "40 HC": "40HC",
    "40HC": "40HC",
    "45": "45",
}

# Status del libro -> estado del Container. Solo lo mapeado se importa.
ESTADO_POR_STATUS = {"FINALIZADO": "entregado"}

_RUT_RE = re.compile(r"^\d{7,8}-[0-9K]$")
_PLACA_RE = re.compile(r"^(?:[A-Z]{4}\d{2}|[A-Z]{2}\d{4})$")
_PARENTESIS_RE = re.compile(r"\(([^()]*)\)")


class EncabezadoInesperado(ValueError):
    """La hoja no tiene las columnas esperadas en sus posiciones. Falla cerrado."""


@dataclass
class ResultadoNormalizacion:
    servicios: list[dict] = field(default_factory=list)
    descartes: Counter = field(default_factory=Counter)
    anomalias: Counter = field(default_factory=Counter)
    filas_leidas: int = 0
    filas_mes: int = 0

    def descartar(self, motivo: str) -> None:
        self.descartes[motivo] += 1


def _vacio(valor) -> bool:
    return valor is None or (isinstance(valor, str) and not valor.strip())


def _texto(valor) -> str:
    return "" if valor is None else " ".join(str(valor).split())


def _celda(fila: Sequence, idx: int):
    return fila[idx] if idx < len(fila) else None


def _rut(valor) -> str | None:
    """RUT normalizado (sin puntos ni espacios, en mayúsculas) si el formato calza; None si no."""
    if _vacio(valor):
        return None
    limpio = re.sub(r"[.\s]", "", str(valor)).upper()
    return limpio if _RUT_RE.match(limpio) else None


def _rut_dv_ok(rut: str) -> bool:
    cuerpo, dv = rut.split("-")
    suma, factor = 0, 2
    for digito in reversed(cuerpo):
        suma += int(digito) * factor
        factor = factor + 1 if factor < 7 else 2
    resto = 11 - suma % 11
    esperado = "0" if resto == 11 else "K" if resto == 10 else str(resto)
    return dv == esperado


def _placa(valor) -> str | None:
    """Placa tomada del paréntesis si existe ('CÓDIGO (PLACA)'); None si no calza AAAA99/AA9999."""
    if _vacio(valor):
        return None
    coincidencia = _PARENTESIS_RE.search(str(valor))
    candidata = (coincidencia.group(1) if coincidencia else str(valor)).strip().upper().replace(" ", "")
    return candidata if _PLACA_RE.match(candidata) else None


def _tipo(valor) -> tuple[str | None, str | None]:
    med = _texto(valor).upper()
    tipo = TIPO_POR_MED.get(med)
    if tipo is None:
        return None, "tipo_desconocido"
    if med == "20 HC":
        return tipo, "tipo_20hc_sin_equivalente"
    return tipo, None


def _peso(valor):
    if isinstance(valor, bool) or not isinstance(valor, (int, float)) or valor <= 0:
        return None
    return valor


def _tramo(fila, idx_patente, idx_conductor, idx_rut, sufijo, anon: Anon, anomalias: list[str]) -> dict:
    celda_patente = _celda(fila, idx_patente)
    celda_rut = _celda(fila, idx_rut)
    nombre = _texto(_celda(fila, idx_conductor))

    placa = _placa(celda_patente)
    if _vacio(celda_patente):
        anomalias.append(f"patente_{sufijo}_vacia")
    elif placa is None:
        anomalias.append(f"patente_{sufijo}_formato")

    rut = _rut(celda_rut)
    if not _vacio(celda_rut) and rut is None:
        anomalias.append(f"rut_{sufijo}_formato")
    elif rut is not None and not _rut_dv_ok(rut):
        anomalias.append(f"rut_{sufijo}_dv")

    if not nombre:
        anomalias.append(f"conductor_{sufijo}_vacio")

    return {
        "patente": anon.pseudonym_patente(placa) if placa else None,
        "driver": anon.pseudonym_driver(nombre, rut or "") if nombre else None,
    }


def verificar_encabezado(encabezado: Sequence) -> None:
    """Compara el encabezado por POSICIÓN. No imprime el contenido de la celda."""
    for idx, esperado in ENCABEZADOS_ESPERADOS.items():
        if _celda(encabezado, idx) != esperado:
            raise EncabezadoInesperado(
                f"columna {idx}: se esperaba el encabezado {esperado!r} y no coincide. "
                "No se importa nada: revisar la hoja."
            )


def normalizar_hoja(
    encabezado: Sequence,
    filas: Iterable[Sequence],
    *,
    anon: Anon,
    mes: tuple[int, int] | None = None,
) -> ResultadoNormalizacion:
    """Convierte las filas de la hoja en servicios bi-tramo anonimizados. PURA: sin BD ni archivos.

    El único efecto es el mapa de ``anon`` (inyectado). ``mes`` = (año, mes) filtra por Fecha Programa.
    Cada servicio: contenedor, tipo, peso_kg, status, eta, fecha_programada, cliente, cd,
    tipo_movimiento, driver, patente, bi_tramo, driver2, patente2, anomalias, fila.
    """
    verificar_encabezado(encabezado)
    res = ResultadoNormalizacion()
    contenedores_vistos: set[str] = set()

    for indice, fila in enumerate(filas):
        res.filas_leidas += 1
        if all(_vacio(c) for c in fila):
            res.descartar("fila_vacia")
            continue
        fecha = _celda(fila, IDX_FECHA_PROGRAMA)
        if not isinstance(fecha, datetime.datetime):
            res.descartar("sin_fecha")
            continue
        if mes is not None and (fecha.year, fecha.month) != tuple(mes):
            res.descartar("fuera_de_mes")
            continue
        res.filas_mes += 1

        contenedor = _texto(_celda(fila, IDX_CONTENEDOR))
        if not contenedor:
            res.descartar("sin_contenedor")
            continue
        cd_nombre = _texto(_celda(fila, IDX_CD))
        if not cd_nombre:
            res.descartar("sin_cd")
            continue
        cont_p = anon.pseudonym_container(contenedor)
        if cont_p in contenedores_vistos:
            res.descartar("contenedor_repetido")
            continue
        contenedores_vistos.add(cont_p)

        anomalias: list[str] = []
        tipo, anomalia_tipo = _tipo(_celda(fila, IDX_MED))
        if anomalia_tipo:
            anomalias.append(anomalia_tipo)
        peso = _peso(_celda(fila, IDX_PESO))
        if peso is None:
            anomalias.append("peso_invalido")
        status = _texto(_celda(fila, IDX_STATUS))
        if status not in ESTADO_POR_STATUS:
            anomalias.append("status_no_mapeado")
        cliente = _texto(_celda(fila, IDX_CLIENTE))
        if not cliente:
            anomalias.append("cliente_vacio")

        tramo1 = _tramo(fila, IDX_PATENTE_T1, IDX_CONDUCTOR_T1, IDX_RUT_T1, "t1", anon, anomalias)
        bi_tramo = any(not _vacio(_celda(fila, i)) for i in (IDX_PATENTE_T2, IDX_CONDUCTOR_T2, IDX_RUT_T2))
        if bi_tramo:
            tramo2 = _tramo(fila, IDX_PATENTE_T2, IDX_CONDUCTOR_T2, IDX_RUT_T2, "t2", anon, anomalias)
        else:
            tramo2 = {"patente": None, "driver": None}

        eta = _celda(fila, IDX_ETA)
        res.servicios.append({
            "fila": indice + 2,  # la fila 1 de la hoja es el encabezado
            "contenedor": cont_p,
            "tipo": tipo,
            "peso_kg": peso,
            "status": status,
            "eta": eta if isinstance(eta, datetime.datetime) else None,
            "fecha_programada": fecha,
            "cliente": anon.pseudonym_cliente(cliente) if cliente else "",
            "cd": anon.pseudonym_cd(cd_nombre),
            "tipo_movimiento": "imp",  # supuesto: el libro no trae importación/exportación/retorno
            "driver": tramo1["driver"],
            "patente": tramo1["patente"],
            "bi_tramo": bi_tramo,
            "driver2": tramo2["driver"],
            "patente2": tramo2["patente"],
            "anomalias": anomalias,
        })
        res.anomalias.update(anomalias)

    return res


def leer_hoja(ruta, hoja: str | None = None) -> tuple[tuple, list[tuple]]:
    """Devuelve (encabezado, filas) de la hoja. Solo lectura: openpyxl read_only, valores calculados."""
    hoja = hoja or HOJA
    if not hoja:
        raise ValueError("Falta el nombre de la hoja: pásalo como argumento o define SOPTRALOC_INGEST_HOJA.")
    libro = openpyxl.load_workbook(ruta, read_only=True, data_only=True)
    try:
        iterador = libro[hoja].iter_rows(values_only=True)
        encabezado = tuple(next(iterador))
        filas = [tuple(f) for f in iterador]
    finally:
        libro.close()
    return encabezado, filas


# Receptores post_save que reaccionan a Programacion/Container. Lista explícita: cualquier otro
# receptor sigue activo. Motivo de cada uno:
#   trigger_automatic_assignment: dispara AssignmentService (on_commit) y cambia el estado del
#       contenedor a 'programado'. Importar histórico no debe asignar conductores.
#   sincronizar_estado_con_programacion: sincroniza el estado del contenedor con la programación.
#   manejar_vacios_automaticamente: incrementa el inventario de vacíos del CD.
#   crear_programacion_automatica: crea una Programacion si el contenedor queda 'programado'
#       (duplicaría la programación que crea el importador).
#   alertar_demurrage_cercano: alertas por demurrage, sin sentido para datos históricos.
RECEPTORES_SUPRIMIDOS = (
    (Programacion, trigger_automatic_assignment),
    (Container, sincronizar_estado_con_programacion),
    (Container, manejar_vacios_automaticamente),
    (Container, crear_programacion_automatica),
    (Container, alertar_demurrage_cercano),
)


@contextmanager
def sin_auto_asignacion():
    """Desconecta RECEPTORES_SUPRIMIDOS y los reconecta al salir (también ante excepción).

    Solo reconecta lo que este bloque desconectó, así que es anidable. Limitación: la desconexión
    es global al proceso, no por hilo; no usar mientras la operación web escribe contenedores.
    """
    desconectados = []
    try:
        for sender, receptor in RECEPTORES_SUPRIMIDOS:
            if post_save.disconnect(receiver=receptor, sender=sender):
                desconectados.append((sender, receptor))
        yield
    finally:
        for sender, receptor in reversed(desconectados):
            post_save.connect(receptor, sender=sender)


def _conductor_importado(nombre: str | None, resumen: Counter) -> Driver | None:
    if not nombre:
        return None
    conductor = Driver.objects.filter(nombre=nombre).first()
    if conductor is None:
        conductor = Driver.objects.create(nombre=nombre, activo=False, presente=False, excluir_ml=True)
        resumen["conductores_creados"] += 1
    return conductor


def mapa_cds_por_pseudonimo(anon: Anon, cds: Iterable[CD]) -> dict[str, CD]:
    """Mapa pseudónimo de CD -> CD real. Lo arma el llamador con los CD reales.

    Así el nombre real del CD nunca entra a los servicios normalizados: el servicio solo lleva el
    pseudónimo, y la resolución ocurre fuera de la normalización.
    """
    return {anon.pseudonym_cd(cd.nombre): cd for cd in cds}


def crear_servicios_sin_autoasignacion(servicios: Iterable[dict], cds: Mapping[str, CD]) -> Counter:
    """Crea Container, Programacion y Driver a partir de servicios normalizados.

    ``cds`` resuelve el pseudónimo del CD (campo 'cd') al CD real; construirlo con mapa_cds_por_pseudonimo().

    Corre dentro de sin_auto_asignacion(): ningún receptor post_save actúa sobre los objetos creados.
    Omite (y cuenta) los servicios sin tipo, con status no mapeado, sin CD existente o ya importados.
    """
    resumen: Counter = Counter()
    zona = timezone.get_current_timezone()
    with sin_auto_asignacion():
        for s in servicios:
            if s.get("tipo") is None:
                resumen["omitido_tipo_invalido"] += 1
                continue
            estado = ESTADO_POR_STATUS.get(s.get("status"))
            if estado is None:
                resumen["omitido_status_no_mapeado"] += 1
                continue
            cd = cds.get(s["cd"])
            if cd is None:
                resumen["omitido_cd_inexistente"] += 1
                continue
            if Container.objects.filter(container_id=s["contenedor"]).exists():
                resumen["omitido_contenedor_existente"] += 1
                continue
            with transaction.atomic():
                container = Container.objects.create(
                    container_id=s["contenedor"],
                    tipo=s["tipo"],
                    peso_carga=Decimal(str(s["peso_kg"])) if s.get("peso_kg") is not None else None,
                    fecha_eta=timezone.make_aware(s["eta"], zona) if s.get("eta") else None,
                    cliente=s.get("cliente") or None,
                    estado=estado,
                    cd_entrega=cd,
                )
                Programacion.objects.create(
                    container=container,
                    cd=cd,
                    fecha_programada=timezone.make_aware(s["fecha_programada"], zona),
                    cliente=s.get("cliente") or "",
                    driver=_conductor_importado(s.get("driver"), resumen),
                    driver2=_conductor_importado(s.get("driver2"), resumen),
                    tipo_movimiento=s.get("tipo_movimiento", "imp"),
                )
            resumen["creados"] += 1
    return resumen
