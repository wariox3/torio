from django.db import migrations


def grupos_a_aplicaciones(apps, schema_editor):
    """
    Una invitación pendiente enviada antes de las aplicaciones solo trae grupos, que
    tienen los mismos ids. Se pasan a aplicaciones antes de quitar `grupos`, para que
    al aceptarla el invitado reciba lo que se le ofreció.
    """
    CtnInvitacion = apps.get_model('contenedor', 'CtnInvitacion')
    CtnInvitacionAplicacion = apps.get_model('contenedor', 'CtnInvitacionAplicacion')
    CtnAplicacion = apps.get_model('contenedor', 'CtnAplicacion')

    existentes = set(CtnAplicacion.objects.values_list('pk', flat=True))
    pendientes = CtnInvitacion.objects.filter(estado='P', aplicaciones__isnull=True)
    CtnInvitacionAplicacion.objects.bulk_create(
        [
            CtnInvitacionAplicacion(invitacion_id=invitacion.pk, aplicacion_id=grupo_id)
            for invitacion in pendientes.prefetch_related('grupos')
            for grupo_id in {grupo.pk for grupo in invitacion.grupos.all()} & existentes
        ],
        ignore_conflicts=True,
    )


class Migration(migrations.Migration):

    dependencies = [
        ('contenedor', '0067_pendiente_tipo_aplicacion'),
    ]

    operations = [
        migrations.RunPython(grupos_a_aplicaciones, migrations.RunPython.noop),
    ]
