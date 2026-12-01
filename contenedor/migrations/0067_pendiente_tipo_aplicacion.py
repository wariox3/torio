import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('contenedor', '0066_aplicacion_datos'),
    ]

    operations = [
        migrations.AddField(
            model_name='ctnpendientetipo',
            name='aplicacion',
            # El default solo llena el tipo que ya exista: 1 «Periodo anterior
            # abierto» → 7 Contabilidad. El campo queda sin default.
            field=models.ForeignKey(
                default=7, on_delete=django.db.models.deletion.PROTECT,
                to='contenedor.ctnaplicacion',
            ),
            preserve_default=False,
        ),
        migrations.RemoveField(
            model_name='ctnpendientetipo',
            name='grupo',
        ),
    ]
