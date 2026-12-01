from django.db import models


class GenSeguridadPermiso(models.Model):
    """
    Catálogo de lo que se permite con un sí o un no: informes, tarjetas,
    utilidades y procesos. Los modelos no van acá, sino en `GenModelo`, porque se
    permiten por acción (leer, crear, editar, eliminar).

    El código identifica el permiso desde las vistas junto con `app` y `tipo`: una
    vez publicado no se cambia.
    """

    class Tipo(models.TextChoices):
        INFORME = 'I', 'Informe'
        TARJETA = 'T', 'Tarjeta'
        UTILIDAD = 'U', 'Utilidad'
        PROCESO = 'P', 'Proceso'

    id = models.BigIntegerField(primary_key=True)
    app = models.CharField(max_length=50)
    codigo = models.CharField(max_length=100)
    nombre = models.CharField(max_length=100)
    tipo = models.CharField(max_length=1, choices=Tipo.choices)
    orden = models.IntegerField(default=0, db_default=0)

    class Meta:
        db_table = 'gen_seguridad_permiso'
        ordering = ['app', 'tipo', 'orden']
        verbose_name = 'Permiso'
        verbose_name_plural = 'Permisos'
        constraints = [
            models.UniqueConstraint(
                fields=['app', 'tipo', 'codigo'],
                name='gen_seguridad_permiso_unico',
            ),
        ]

    def __str__(self):
        return f'{self.app}.{self.tipo}.{self.codigo}'
