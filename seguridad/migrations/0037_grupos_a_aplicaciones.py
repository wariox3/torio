"""
Da a cada membresía las aplicaciones de los grupos que ya tiene (mismos ids), hereden
permisos o no: es lo que veía en el menú y en los pendientes. Los grupos no se tocan.
"""
from django.db import migrations


def pasar_grupos(apps, schema_editor):
    CtnAplicacion = apps.get_model('contenedor', 'CtnAplicacion')
    SegUsuarioClienteGrupo = apps.get_model('seguridad', 'SegUsuarioClienteGrupo')
    SegUsuarioClienteAplicacion = apps.get_model('seguridad', 'SegUsuarioClienteAplicacion')

    # Un grupo creado fuera de `seguridad/grupos.py` no es una aplicación.
    aplicaciones = list(CtnAplicacion.objects.values_list('id', flat=True))
    SegUsuarioClienteAplicacion.objects.bulk_create(
        [
            SegUsuarioClienteAplicacion(
                usuario_cliente_id=usuario_cliente_id, aplicacion_id=grupo_id,
            )
            for usuario_cliente_id, grupo_id in SegUsuarioClienteGrupo.objects.filter(
                grupo_id__in=aplicaciones,
            ).values_list('usuario_cliente_id', 'grupo_id')
        ],
        ignore_conflicts=True,
        batch_size=1000,
    )


class Migration(migrations.Migration):

    dependencies = [
        ('contenedor', '0066_aplicacion_datos'),
        ('seguridad', '0036_usuario_cliente_aplicacion'),
    ]

    operations = [
        migrations.RunPython(pasar_grupos, migrations.RunPython.noop),
    ]
