from django.db import models


class GenSeguridadGrupoModelo(models.Model):
    """
    Lo que un grupo permite sobre un modelo. Los permisos se suman: un `False` no
    quita lo que el usuario tenga por otro grupo o por sus permisos propios.
    """

    leer = models.BooleanField(default=False, db_default=False)
    crear = models.BooleanField(default=False, db_default=False)
    editar = models.BooleanField(default=False, db_default=False)
    eliminar = models.BooleanField(default=False, db_default=False)
    grupo = models.ForeignKey(
        'general.GenSeguridadGrupo', on_delete=models.CASCADE, related_name='modelos',
    )
    modelo = models.ForeignKey('general.GenModelo', on_delete=models.PROTECT)

    class Meta:
        db_table = 'gen_seguridad_grupo_modelo'
        verbose_name = 'Grupo modelo'
        verbose_name_plural = 'Grupo modelos'
        constraints = [
            models.UniqueConstraint(
                fields=['grupo', 'modelo'],
                name='gen_seguridad_grupo_modelo_unico',
            ),
        ]

    def __str__(self):
        return f'{self.grupo_id} - {self.modelo_id}'
