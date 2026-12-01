from django.db import models


class GenSeguridadUsuarioPermiso(models.Model):
    """
    Los informes, tarjetas, utilidades y procesos permitidos a un usuario, además de
    los que le den sus grupos. Los permisos se suman: un `False` no quita lo que
    tenga por un grupo.

    `usuario_id` es el id de `SegUsuario`, que vive en el público: va sin FK, así que
    estas filas no se borran solas cuando el usuario sale del contenedor.
    """

    usuario_id = models.BigIntegerField()
    permitir = models.BooleanField(default=False, db_default=False)
    permiso = models.ForeignKey('general.GenSeguridadPermiso', on_delete=models.PROTECT)

    class Meta:
        db_table = 'gen_seguridad_usuario_permiso'
        verbose_name = 'Usuario permiso'
        verbose_name_plural = 'Usuario permisos'
        constraints = [
            models.UniqueConstraint(
                fields=['usuario_id', 'permiso'],
                name='gen_seguridad_usuario_permiso_unico',
            ),
        ]

    def __str__(self):
        return f'{self.usuario_id} - {self.permiso_id}'
