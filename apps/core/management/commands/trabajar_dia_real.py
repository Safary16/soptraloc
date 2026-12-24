"""Ejecuta un ciclo del día real anónimo; no instala cron ni escribe fuera de soptraloc."""
import json
from datetime import datetime

from django.core.management.base import BaseCommand, CommandError

from apps.dia.caliente import CalienteError, caliente_habilitado, trabajar_dia_real


class Command(BaseCommand):
    help = "Ciclo caliente opt-in; sin SOPTRALOC_CALIENTE=on es un no-op de cero escrituras"

    def add_arguments(self, parser):
        parser.add_argument("--dataset", default=None)
        parser.add_argument("--fecha", default=None)
        parser.add_argument("--ahora", default=None, help="ISO 8601; defecto reloj local actual")

    def handle(self, *args, **options):
        # No parsear fechas ni leer paths antes de esta guarda: el default OFF es idéntico al actual.
        if not caliente_habilitado():
            self.stdout.write(json.dumps(trabajar_dia_real(), sort_keys=True))
            return
        try:
            ahora = datetime.fromisoformat(options["ahora"]) if options["ahora"] else None
            resultado = trabajar_dia_real(options["dataset"], options["fecha"], ahora)
        except (CalienteError, PermissionError, OSError, ValueError, RuntimeError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(resultado, sort_keys=True))
