from django.db import models


class GenSeguridadUsuarioDocumento(models.Model):
    """
    Lo que un usuario puede hacer sobre los documentos de un tipo, además de lo que le
    den sus grupos. Los permisos se suman: un `False` no quita lo que tenga por un grupo.

    `GenDocumento` es un solo modelo para facturas, compras, egresos y nóminas: por eso
    se permite por tipo y no con `GenSeguridadUsuarioModelo`.

    `usuario_id` es el id de `SegUsuario`, que vive en el público: va sin FK, así que
    estas filas no se borran solas cuando el usuario sale del contenedor.
    """

    usuario_id = models.BigIntegerField()
    leer = models.BooleanField(default=False, db_default=False)
    crear = models.BooleanField(default=False, db_default=False)
    editar = models.BooleanField(default=False, db_default=False)
    eliminar = models.BooleanField(default=False, db_default=False)
    # También emitir y notificar.
    aprobar = models.BooleanField(default=False, db_default=False)
    # También desaprobar.
    anular = models.BooleanField(default=False, db_default=False)
    documento_tipo = models.ForeignKey('general.GenDocumentoTipo', on_delete=models.PROTECT)

    class Meta:
        db_table = 'gen_seguridad_usuario_documento'
        verbose_name = 'Usuario documento'
        verbose_name_plural = 'Usuario documentos'
        constraints = [
            models.UniqueConstraint(
                fields=['usuario_id', 'documento_tipo'],
                name='gen_seguridad_usuario_documento_unico',
            ),
        ]

    def __str__(self):
        return f'{self.usuario_id} - {self.documento_tipo_id}'
