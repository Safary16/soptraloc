"""Reclasa viajes sintéticos históricos sin modificar nada salvo que se solicite."""

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q

from apps.programaciones.models import TiempoViaje


class Command(BaseCommand):
    help = "Marca como simulados los viajes con conductores o contenedores sintéticos (DRY-RUN por defecto)"

    def add_arguments(self, parser):
        parser.add_argument(
            "--aplicar",
            action="store_true",
            help="Aplica la reclasificación; sin esta opción solo informa cuántos viajes serían actualizados",
        )

    def handle(self, *args, **options):
        candidatos = TiempoViaje.objects.filter(es_simulacion=False).filter(
            Q(conductor__nombre__startswith="SIM ")
            | Q(programacion__container__referencia__startswith="SIM-")
        )
        total = candidatos.count()
        if not options["aplicar"]:
            self.stdout.write(f"DRY-RUN: {total} viajes serían marcados como simulados; use --aplicar para confirmar")
            return
        with transaction.atomic():
            actualizados = candidatos.update(es_simulacion=True)
        self.stdout.write(self.style.SUCCESS(f"{actualizados} viajes marcados como simulados"))
