from django.db import models


class GenSeguridadGrupoDocumento(models.Model):
    """
    Lo que un grupo permite sobre los documentos de un tipo. Los permisos se suman: un
    `False` no quita lo que el usuario tenga por otro grupo o por sus permisos propios.
    """

    leer = models.BooleanField(default=False, db_default=False)
    crear = models.BooleanField(default=False, db_default=False)
    editar = models.BooleanField(default=False, db_default=False)
    eliminar = models.BooleanField(default=False, db_default=False)
    # También emitir y notificar.
    aprobar = models.BooleanField(default=False, db_default=False)
    # También desaprobar.
    anular = models.BooleanField(default=False, db_default=False)
    grupo = models.ForeignKey(
        'general.GenSeguridadGrupo', on_delete=models.CASCADE, related_name='documentos',
    )
    documento_tipo = models.ForeignKey('general.GenDocumentoTipo', on_delete=models.PROTECT)

    class Meta:
        db_table = 'gen_seguridad_grupo_documento'
        verbose_name = 'Grupo documento'
        verbose_name_plural = 'Grupo documentos'
        constraints = [
            models.UniqueConstraint(
                fields=['grupo', 'documento_tipo'],
                name='gen_seguridad_grupo_documento_unico',
            ),
        ]

    def __str__(self):
        return f'{self.grupo_id} - {self.documento_tipo_id}'
