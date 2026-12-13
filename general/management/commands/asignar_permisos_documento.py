from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django_tenants.utils import schema_context

from contenedor.models import CtnCliente
from general.models import (
    GenDocumentoTipo,
    GenSeguridadPermiso,
    GenSeguridadUsuarioDocumento,
    GenSeguridadUsuarioPermiso,
)
from general.servicios.seguridad import asignar_permisos_documento
from seguridad.models import SegUsuarioCliente

# Permisos nuevos de algo que antes se hacía sin un permiso propio: permiso -> su aplicación.
PERMISOS_NUEVOS = {
    24002: 7,  # Contabilizar y descontabilizar
    53001: 5,  # Corregir fechas de lote
    64002: 1,  # Generar recurrentes de venta
    74002: 2,  # Generar recurrentes de compra
    32001: 8,  # Analítica de horas
    34001: 8,  # Regenerar horas
    44001: 6,  # Validar créditos
}


class Command(BaseCommand):
    """
    Los miembros anteriores a los permisos por documento no tienen ninguno, y desde que se
    exigen no verían nada. Les copia la plantilla de los invitados según sus aplicaciones,
    y los `PERMISOS_NUEVOS` de ellas.

    Se salta a quien ya tiene algún permiso por documento: lo suyo ya lo administra el
    propietario, y volver a correrlo no le devuelve lo que le hayan quitado.
    """

    help = 'Da los permisos por documento a los miembros que no tienen ninguno, según sus aplicaciones'

    def add_arguments(self, parser):
        parser.add_argument('--schema', type=str, help='Solo este contenedor (por defecto todos los listos)')
        parser.add_argument('--aplicar', action='store_true', help='Guardar; sin esto solo muestra qué haría')

    def handle(self, *args, **options):
        aplicar = options['aplicar']
        clientes = CtnCliente.objects.exclude(schema_name='public').filter(
            estado=CtnCliente.ESTADO_LISTO,
        ).order_by('id')
        if options['schema']:
            clientes = clientes.filter(schema_name=options['schema'])
            if not clientes:
                raise CommandError(f'No hay un contenedor listo con el schema {options["schema"]}.')

        asignados = 0
        sin_catalogo = []
        for cliente in clientes:
            # Los que tienen todo (propietario, administrador, soporte) no necesitan filas.
            membresias = list(
                SegUsuarioCliente.objects.filter(
                    cliente=cliente, propietario=False, administrador=False, soporte=False,
                ).prefetch_related('aplicaciones').order_by('usuario_id')
            )
            self.stdout.write(f'\n=== {cliente.schema_name} ===')
            with schema_context(cliente.schema_name), transaction.atomic():
                if (
                    GenSeguridadPermiso.objects.filter(pk__in=PERMISOS_NUEVOS).count() < len(PERMISOS_NUEVOS)
                    or not GenDocumentoTipo.objects.exists()
                ):
                    sin_catalogo.append(cliente.schema_name)
                    self.stdout.write(self.style.ERROR('  Faltan catálogos: se omite.'))
                    continue
                for membresia in membresias:
                    asignados += self._asignar(membresia, aplicar)

        resumen = f'\nMiembros {"asignados" if aplicar else "por asignar"}: {asignados}'
        self.stdout.write(self.style.SUCCESS(resumen))
        if not aplicar:
            self.stdout.write('No se guardó nada: repetir con --aplicar.')
        if sin_catalogo:
            raise CommandError(
                'Sin catálogos al día (correr antes cargar_datos_tenant): ' + ', '.join(sin_catalogo)
            )

    def _asignar(self, membresia, aplicar):
        """Asigna a un miembro, o solo lo muestra. Devuelve 1 si le corresponde algo."""
        usuario_id = membresia.usuario_id
        aplicacion_ids = sorted(a.aplicacion_id for a in membresia.aplicaciones.all())
        if GenSeguridadUsuarioDocumento.objects.filter(usuario_id=usuario_id).exists():
            self.stdout.write(f'  usuario {usuario_id}: ya tiene, se omite')
            return 0
        if not aplicacion_ids:
            self.stdout.write(self.style.WARNING(
                f'  usuario {usuario_id}: sin aplicaciones, queda sin documentos (salvo los de sus grupos)'
            ))
            return 0
        if aplicar:
            asignar_permisos_documento(usuario_id, aplicacion_ids)
            for permiso_id, aplicacion_id in PERMISOS_NUEVOS.items():
                if aplicacion_id in aplicacion_ids:
                    GenSeguridadUsuarioPermiso.objects.get_or_create(
                        usuario_id=usuario_id, permiso_id=permiso_id, defaults={'permitir': True},
                    )
        self.stdout.write(f'  usuario {usuario_id}: aplicaciones {aplicacion_ids}')
        return 1
