from django.db import models


class GenSeguridadGrupoPermiso(models.Model):
    """
    Los informes, tarjetas, utilidades y procesos que un grupo permite. Los permisos
    se suman: un `False` no quita lo que el usuario tenga por otro grupo o por sus
    permisos propios.
    """

    permitir = models.BooleanField(default=False, db_default=False)
    grupo = models.ForeignKey(
        'general.GenSeguridadGrupo', on_delete=models.CASCADE, related_name='permisos',
    )
    permiso = models.ForeignKey('general.GenSeguridadPermiso', on_delete=models.PROTECT)

    class Meta:
        db_table = 'gen_seguridad_grupo_permiso'
        verbose_name = 'Grupo permiso'
        verbose_name_plural = 'Grupo permisos'
        constraints = [
            models.UniqueConstraint(
                fields=['grupo', 'permiso'],
                name='gen_seguridad_grupo_permiso_unico',
            ),
        ]

    def __str__(self):
        return f'{self.grupo_id} - {self.permiso_id}'
