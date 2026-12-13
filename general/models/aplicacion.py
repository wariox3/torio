from django.db import models


class GenAplicacion(models.Model):
    """
    Las aplicaciones (módulos) de torio, dentro del contenedor: de cuál es cada tipo de
    documento.

    Es el espejo de `CtnAplicacion`, que vive en el público, **con los mismos ids**: así
    `aplicacion_id` significa lo mismo en la membresía, en las plantillas de permisos y acá.
    """

    id = models.BigIntegerField(primary_key=True)
    nombre = models.CharField(max_length=100)

    class Meta:
        db_table = 'gen_aplicacion'
        ordering = ['id']
        verbose_name = 'Aplicación'
        verbose_name_plural = 'Aplicaciones'

    def __str__(self):
        return self.nombre
