"""
`GenModelo.app` y `GenSeguridadPermiso.app` pasan de texto a FK `aplicacion`.

`GenAplicacion` gana `codigo`, que es ese mismo texto (la etiqueta de la app de Django
con la que `has_perm` arma los permisos), y la fila «General». Las aplicaciones se crean
acá y no se esperan del catálogo: las filas que ya existen necesitan a qué apuntar.

Sin reversa: volver a `app` exigiría llenarla de nuevo desde `aplicacion`.
"""

import django.db.models.deletion
from django.db import migrations, models

APLICACIONES = [
    (1, 'venta', 'Venta'),
    (2, 'compra', 'Compra'),
    (3, 'tesoreria', 'Tesoreria'),
    (4, 'cartera', 'Cartera'),
    (5, 'inventario', 'Inventario'),
    (6, 'humano', 'Humano'),
    (7, 'contabilidad', 'Contabilidad'),
    (8, 'turno', 'Turno'),
    (100, 'general', 'General'),
]


def pasar_a_aplicacion(apps, schema_editor):
    # Sin esto los UPDATE dejan verificaciones de FK pendientes y Postgres rechaza los
    # ALTER TABLE que siguen en la misma transacción.
    schema_editor.execute('SET CONSTRAINTS ALL IMMEDIATE')

    aplicacion = apps.get_model('general', 'GenAplicacion')
    for pk, codigo, nombre in APLICACIONES:
        aplicacion.objects.update_or_create(id=pk, defaults={'codigo': codigo, 'nombre': nombre})

    conocidas = [codigo for _, codigo, _ in APLICACIONES]
    for nombre_modelo in ('GenModelo', 'GenSeguridadPermiso'):
        modelo = apps.get_model('general', nombre_modelo)
        for pk, codigo, _ in APLICACIONES:
            modelo.objects.filter(app=codigo).update(aplicacion_id=pk)
        otras = sorted(set(modelo.objects.exclude(app__in=conocidas).values_list('app', flat=True)))
        if otras:
            raise RuntimeError(
                f'{nombre_modelo}: hay filas con una app que no es ninguna aplicación: {otras}'
            )


def _fk(**opciones):
    return models.ForeignKey(
        on_delete=django.db.models.deletion.PROTECT, to='general.genaplicacion', **opciones,
    )


class Migration(migrations.Migration):

    dependencies = [
        ('general', '0124_aplicacion'),
    ]

    operations = [
        migrations.AddField(
            model_name='genaplicacion',
            name='codigo',
            field=models.CharField(max_length=50, null=True),
        ),
        migrations.AddField(
            model_name='genmodelo', name='aplicacion', field=_fk(null=True),
        ),
        migrations.AddField(
            model_name='genseguridadpermiso', name='aplicacion', field=_fk(null=True),
        ),
        migrations.RunPython(pasar_a_aplicacion),
        migrations.AlterField(
            model_name='genaplicacion',
            name='codigo',
            field=models.CharField(max_length=50, unique=True),
        ),
        migrations.AlterField(
            model_name='genmodelo', name='aplicacion', field=_fk(),
        ),
        migrations.AlterField(
            model_name='genseguridadpermiso', name='aplicacion', field=_fk(),
        ),
        migrations.AlterModelOptions(
            name='genmodelo',
            options={
                'ordering': ['aplicacion_id', 'nombre'],
                'verbose_name': 'Modelo',
                'verbose_name_plural': 'Modelos',
            },
        ),
        migrations.AlterModelOptions(
            name='genseguridadpermiso',
            options={
                'ordering': ['aplicacion_id', 'tipo', 'orden'],
                'verbose_name': 'Permiso',
                'verbose_name_plural': 'Permisos',
            },
        ),
        migrations.RemoveConstraint(
            model_name='genseguridadpermiso', name='gen_seguridad_permiso_unico',
        ),
        migrations.AddConstraint(
            model_name='genseguridadpermiso',
            constraint=models.UniqueConstraint(
                fields=('aplicacion', 'tipo', 'codigo'), name='gen_seguridad_permiso_unico',
            ),
        ),
        migrations.RemoveField(model_name='genmodelo', name='app'),
        migrations.RemoveField(model_name='genseguridadpermiso', name='app'),
    ]
