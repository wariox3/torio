from django.db import models


class GenSeguridadPermiso(models.Model):
    """
    Catálogo de lo que se permite con un sí o un no: informes, tarjetas,
    utilidades, procesos y funciones. Los modelos no van acá, sino en `GenModelo`, porque se
    permiten por acción (leer, crear, editar, eliminar).

    El código identifica el permiso desde las vistas junto con la aplicación y `tipo`: una
    vez publicado no se cambia.
    """

    class Tipo(models.TextChoices):
        INFORME = 'I', 'Informe'
        TARJETA = 'T', 'Tarjeta'
        UTILIDAD = 'U', 'Utilidad'
        PROCESO = 'P', 'Proceso'
        # Un trabajo por etapas que no es un documento (`docs/arquitectura_funcional.md`).
        # Quien lo tiene hace todo en sus rutas (`permiso_seguridad` en la vista).
        FUNCION = 'F', 'Función'

    id = models.BigIntegerField(primary_key=True)
    codigo = models.CharField(max_length=100)
    nombre = models.CharField(max_length=100)
    tipo = models.CharField(max_length=1, choices=Tipo.choices)
    orden = models.IntegerField(default=0, db_default=0)
    aplicacion = models.ForeignKey('general.GenAplicacion', on_delete=models.PROTECT)

    class Meta:
        db_table = 'gen_seguridad_permiso'
        ordering = ['aplicacion_id', 'tipo', 'orden']
        verbose_name = 'Permiso'
        verbose_name_plural = 'Permisos'
        constraints = [
            models.UniqueConstraint(
                fields=['aplicacion', 'tipo', 'codigo'],
                name='gen_seguridad_permiso_unico',
            ),
        ]

    def __str__(self):
        return f'{self.app}.{self.tipo}.{self.codigo}'

    @property
    def app(self):
        """Etiqueta de la app de Django. Precargar `aplicacion` si se recorren varias filas."""
        return self.aplicacion.codigo
