"""Exporta historia agregada a CSV/JSON privado, nunca puntos GPS crudos."""
from datetime import datetime, time, timedelta

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.drivers.sector_speeds import export_speed_facts


def parse_bound(value, *, end=False):
    """Acepta ISO-8601; fecha sola cubre el día completo en el límite final."""
    value = value.strip()
    try:
        if len(value) == 10:
            day = datetime.strptime(value, "%Y-%m-%d").date()
            if end:
                day += timedelta(days=1)
            result = datetime.combine(day, time.min)
        else:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CommandError(f"Fecha inválida: {value}") from exc
    if timezone.is_naive(result):
        result = timezone.make_aware(result, timezone.get_current_timezone())
    return result


class Command(BaseCommand):
    help = (
        "Agrega DriverLocation a geohash6 × dir8 × franja15min × dow. "
        "Intervalo [desde, hasta); fecha final YYYY-MM-DD incluye ese día. "
        "Salida absoluta CSV/JSON fuera del repo, directorio 700 y archivo 600."
    )

    def add_arguments(self, parser):
        parser.add_argument("--desde", required=True, help="Inicio ISO-8601 o YYYY-MM-DD")
        parser.add_argument("--hasta", required=True, help="Fin ISO-8601 o YYYY-MM-DD inclusivo")
        parser.add_argument("--salida", required=True, help="Ruta absoluta privada .csv o .json")
        parser.add_argument("--min-muestras", type=int, default=5, help="Mínimo de segmentos por grupo (default 5)")
        parser.add_argument("--min-conductores", type=int, default=2, help="Mínimo k de unidades por grupo (default 2)")
        parser.add_argument("--precision", type=int, default=6, choices=range(5, 10), help="Geohash 5..9; 6 equivale en área a H3 res8")
        parser.add_argument("--max-accuracy-m", type=float, default=100.0, help="Descarta puntos menos precisos; 0 desactiva este filtro")

    def handle(self, *args, **options):
        desde = parse_bound(options["desde"])
        hasta = parse_bound(options["hasta"], end=True)
        if desde >= hasta:
            raise CommandError("--desde debe ser anterior a --hasta")
        max_accuracy = options["max_accuracy_m"]
        if max_accuracy < 0:
            raise CommandError("--max-accuracy-m no puede ser negativo")
        try:
            result = export_speed_facts(
                desde,
                hasta,
                options["salida"],
                min_samples=options["min_muestras"],
                min_drivers=options["min_conductores"],
                precision=options["precision"],
                max_accuracy_m=max_accuracy or None,
            )
        except ValidationError as exc:
            raise CommandError("; ".join(exc.messages)) from exc
        self.stdout.write(self.style.SUCCESS(
            f"Exportados {result.rows_written} grupos a {result.output_path}"
        ))
        self.stdout.write(
            f"Puntos leídos: {result.points_read}; segmentos válidos: {result.segments_used}; "
            f"nocturnos sin identidad: {result.night_segments}; "
            f"grupos suprimidos por umbral k: {result.groups_suppressed}."
        )
