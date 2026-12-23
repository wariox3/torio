from django.core.management.base import BaseCommand, CommandError

from seguridad.models import SegLlaveApi


class Command(BaseCommand):
    help = 'Crea una llave de API para las rutas /integracion/ y la muestra una sola vez.'

    def add_arguments(self, parser):
        parser.add_argument('nombre', help='Qué herramienta la usa, por ejemplo "talio".')
        parser.add_argument('--dias', type=int, default=365, help='Vigencia en días (365 por defecto).')

    def handle(self, *args, **options):
        try:
            llave, credencial = SegLlaveApi.generar(nombre=options['nombre'], dias=options['dias'])
        except ValueError as error:
            raise CommandError(str(error))
        self.stdout.write(f'Llave de "{llave.nombre}", vence el {llave.fecha_vence:%Y-%m-%d}.')
        self.stdout.write('Guárdala ahora, no se puede volver a ver:')
        self.stdout.write(credencial)
