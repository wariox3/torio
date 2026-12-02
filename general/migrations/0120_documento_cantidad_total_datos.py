from django.db import migrations

# Las unidades de los documentos que ya existen: la suma de `cantidad` de sus líneas
# de ítem, lo mismo que deja `GenDocumento.recalcular_totales`. Un solo UPDATE por
# schema; los documentos sin líneas de ítem quedan en el 0 del default.
SQL = """
UPDATE gen_documento AS d
SET cantidad_total = t.cantidad
FROM (
    SELECT documento_id, SUM(cantidad) AS cantidad
    FROM gen_documento_detalle
    WHERE tipo_registro = 'I'
    GROUP BY documento_id
) AS t
WHERE t.documento_id = d.id
"""


class Migration(migrations.Migration):

    dependencies = [
        ('general', '0119_documento_cantidad_total'),
    ]

    operations = [
        migrations.RunSQL(SQL, migrations.RunSQL.noop),
    ]
