"""Importa un día anónimo de dataset_v3, únicamente con guardas de simulación.

Uso reproducible (todos obligatorios salvo omisión):
  SOPTRALOC_INGEST_DATASET_V3=/ruta/privada/dataset_v3
  SOPTRALOC_INGEST_FECHA=YYYY-MM-DD
  SOPTRALOC_INGEST_ENTORNO=simulacion
  SOPTRALOC_INGEST_PERMITIR_ESCRITURA=SI
  SOPTRALOC_INGEST_OMITIR_SIN_COORDENADAS=NO  # SI omite explícitamente esos servicios
  python manage.py ingest_dia_anon
"""
import json
import os

from django.core.management.base import BaseCommand, CommandError

from apps.core.services.ingest_dia import (
    ENV_DATASET,
    ENV_ENTORNO,
    ENV_FECHA,
    ENV_OMITIR,
    ENV_PERMITIR,
    IngestDiaError,
    importar_dia,
)


class Command(BaseCommand):
    help = "Carga un día anónimo a la base de simulación; no imprime registros"

    def handle(self, *args, **options):
        dataset = os.environ.get(ENV_DATASET, "").strip()
        fecha = os.environ.get(ENV_FECHA, "").strip()
        entorno = os.environ.get(ENV_ENTORNO, "").strip()
        permitir = os.environ.get(ENV_PERMITIR, "").strip().upper() == "SI"
        if not dataset or not fecha:
            raise CommandError(f"defina {ENV_DATASET} y {ENV_FECHA}")
        if not permitir or entorno.lower() != "simulacion":
            raise CommandError(
                f"escritura bloqueada: {ENV_PERMITIR}=SI y {ENV_ENTORNO}=simulacion son obligatorios"
            )
        omitir = os.environ.get(ENV_OMITIR, "NO").strip().upper() == "SI"
        try:
            resumen = importar_dia(
                dataset, fecha, permitir_escritura=True, entorno=entorno,
                omitir_sin_coordenadas=omitir,
            )
        except (IngestDiaError, PermissionError, OSError, ValueError) as exc:
            # El error nunca incluye registros crudos; los seudónimos sí son seguros.
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(dict(sorted(resumen.items())), sort_keys=True))
