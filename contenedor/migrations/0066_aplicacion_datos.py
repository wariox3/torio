"""
Las 8 aplicaciones, que después mantiene el catálogo `10_aplicacion.json`.

Van acá porque las migraciones que siguen ya las referencian por FK, y
`cargar_geodata` corre después de `migrate`. Los ids son los de los grupos del
producto (`seguridad/grupos.py`).
"""
from django.db import migrations

APLICACIONES = {
    1: 'Venta',
    2: 'Compra',
    3: 'Tesoreria',
    4: 'Cartera',
    5: 'Inventario',
    6: 'Humano',
    7: 'Contabilidad',
    8: 'Turno',
}


def crear_aplicaciones(apps, schema_editor):
    CtnAplicacion = apps.get_model('contenedor', 'CtnAplicacion')
    CtnAplicacion.objects.bulk_create(
        [CtnAplicacion(id=pk, nombre=nombre) for pk, nombre in APLICACIONES.items()],
        ignore_conflicts=True,
    )


class Migration(migrations.Migration):

    dependencies = [
        ('contenedor', '0065_invitacion_aplicacion'),
    ]

    operations = [
        migrations.RunPython(crear_aplicaciones, migrations.RunPython.noop),
    ]
