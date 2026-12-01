from django.db import models


class GenSeguridadUsuarioGrupo(models.Model):
    """
    Los grupos de permisos de la empresa (`GenSeguridadGrupo`) que tiene un usuario.
    Sus permisos se suman a los propios del usuario. No es `SegUsuarioClienteGrupo`,
    en el público, que decide los módulos del menú y los pendientes.

    `usuario_id` es el id de `SegUsuario`, que vive en el público: va sin FK, así que
    estas filas no se borran solas cuando el usuario sale del contenedor
    (`eliminar_permisos_usuario`).
    """

    usuario_id = models.BigIntegerField()
    grupo = models.ForeignKey(
        'general.GenSeguridadGrupo', on_delete=models.PROTECT, related_name='usuarios',
    )

    class Meta:
        db_table = 'gen_seguridad_usuario_grupo'
        verbose_name = 'Usuario grupo'
        verbose_name_plural = 'Usuario grupos'
        constraints = [
            models.UniqueConstraint(
                fields=['usuario_id', 'grupo'],
                name='gen_seguridad_usuario_grupo_unico',
            ),
        ]

    def __str__(self):
        return f'{self.usuario_id} - {self.grupo_id}'
