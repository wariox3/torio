from django.db import models


class GenAplicacion(models.Model):
    """
    Las aplicaciones (módulos) de torio, dentro del contenedor: de cuál es cada modelo,
    permiso y tipo de documento.

    Es el espejo de `CtnAplicacion`, que vive en el público, **con los mismos ids**: así
    `aplicacion_id` significa lo mismo en la membresía, en las plantillas de permisos y
    acá. La única de más es General (100), lo común a todas: no se le asigna a nadie, y su
    id va lejos para no chocar con una aplicación futura.

    `codigo` es la etiqueta de la app de Django (`general`, `venta`…). De él salen los
    permisos que pregunta `has_perm` y con él los declaran las vistas: no se cambia.
    """

    id = models.BigIntegerField(primary_key=True)
    codigo = models.CharField(max_length=50, unique=True)
    nombre = models.CharField(max_length=100)

    class Meta:
        db_table = 'gen_aplicacion'
        ordering = ['id']
        verbose_name = 'Aplicación'
        verbose_name_plural = 'Aplicaciones'

    def __str__(self):
        return self.nombre
