from django.db import models


class GenSeguridadUsuarioModelo(models.Model):
    """
    Lo que un usuario puede hacer sobre un modelo, además de lo que le den sus
    grupos. Los permisos se suman: un `False` no quita lo que tenga por un grupo.

    `usuario_id` es el id de `SegUsuario`, que vive en el público: va sin FK, así que
    estas filas no se borran solas cuando el usuario sale del contenedor.
    """

    usuario_id = models.BigIntegerField()
    leer = models.BooleanField(default=False, db_default=False)
    crear = models.BooleanField(default=False, db_default=False)
    editar = models.BooleanField(default=False, db_default=False)
    eliminar = models.BooleanField(default=False, db_default=False)
    modelo = models.ForeignKey('general.GenModelo', on_delete=models.PROTECT)

    class Meta:
        db_table = 'gen_seguridad_usuario_modelo'
        verbose_name = 'Usuario modelo'
        verbose_name_plural = 'Usuario modelos'
        constraints = [
            models.UniqueConstraint(
                fields=['usuario_id', 'modelo'],
                name='gen_seguridad_usuario_modelo_unico',
            ),
        ]

    def __str__(self):
        return f'{self.usuario_id} - {self.modelo_id}'
