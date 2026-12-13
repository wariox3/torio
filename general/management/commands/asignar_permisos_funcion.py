from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django_tenants.utils import schema_context

from contenedor.models import CtnCliente
from general.models import (
    GenSeguridadGrupoModelo,
    GenSeguridadGrupoPermiso,
    GenSeguridadPermiso,
    GenSeguridadUsuarioModelo,
    GenSeguridadUsuarioPermiso,
)
from general.servicios.seguridad import ACCIONES, FUNCIONES


class Command(BaseCommand):
    """
    Las funciones se permitían por modelo y ahora tienen un permiso único que da todo.
    Pasa a ese permiso a quien tenía las cuatro acciones sobre el modelo y borra la fila,
    que ya no cuenta.

    A quien tenía solo algunas no se lo da: sería darle más de lo que tenía. Lo muestra
    para que lo decida el propietario.
    """

    help = 'Pasa al permiso de función a los usuarios y grupos que lo tenían todo sobre su modelo'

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

        clase_de = {permiso: clase for clase, permiso in FUNCIONES.items()}
        pasados = 0
        sin_catalogo = []
        for cliente in clientes:
            self.stdout.write(f'\n=== {cliente.schema_name} ===')
            with schema_context(cliente.schema_name), transaction.atomic():
                permisos = {
                    clase_de[p.app, p.tipo, p.codigo]: p
                    for p in GenSeguridadPermiso.objects.select_related('aplicacion').filter(
                        tipo=GenSeguridadPermiso.Tipo.FUNCION,
                    )
                    if (p.app, p.tipo, p.codigo) in clase_de
                }
                if len(permisos) < len(FUNCIONES):
                    sin_catalogo.append(cliente.schema_name)
                    self.stdout.write(self.style.ERROR('  Faltan catálogos: se omite.'))
                    continue
                for etiqueta, modelo, destino, campo in (
                    ('usuario', GenSeguridadUsuarioModelo, GenSeguridadUsuarioPermiso, 'usuario_id'),
                    ('grupo', GenSeguridadGrupoModelo, GenSeguridadGrupoPermiso, 'grupo_id'),
                ):
                    filas = modelo.objects.select_related('modelo').filter(
                        modelo__clase__in=permisos,
                    ).order_by(campo, 'modelo_id')
                    for fila in filas:
                        pasados += self._pasar(
                            etiqueta, fila, destino, campo, permisos[fila.modelo.clase], aplicar,
                        )

        self.stdout.write(self.style.SUCCESS(f'\nPermisos {"pasados" if aplicar else "por pasar"}: {pasados}'))
        if not aplicar:
            self.stdout.write('No se guardó nada: repetir con --aplicar.')
        if sin_catalogo:
            raise CommandError(
                'Sin catálogos al día (correr antes cargar_datos_tenant): ' + ', '.join(sin_catalogo)
            )

    def _pasar(self, etiqueta, fila, destino, campo, permiso, aplicar):
        """Pasa una fila por modelo al permiso, o solo lo muestra. Devuelve 1 si corresponde."""
        dueno = getattr(fila, campo)
        tiene = [accion for accion in ACCIONES if getattr(fila, accion)]
        if len(tiene) < len(ACCIONES):
            if tiene:
                self.stdout.write(self.style.WARNING(
                    f'  {etiqueta} {dueno}: {permiso.nombre} solo con {", ".join(tiene)}, queda sin ella'
                ))
            return 0
        if aplicar:
            destino.objects.get_or_create(
                **{campo: dueno}, permiso=permiso, defaults={'permitir': True},
            )
            fila.delete()
        self.stdout.write(f'  {etiqueta} {dueno}: {permiso.nombre}')
        return 1
