from django.db import models


class SegUsuarioClienteGrupo(models.Model):
    """
    Grupos (`auth.Group`) de un miembro en un contenedor. Ya no dan permisos: los lee
    `SegUsuario.has_perm()` de las tablas del contenedor (`GenSeguridad*`). Se conserva
    hasta pasar lo que tenían los miembros y retirarlo. Cuelga de la membresía: al salir
    del contenedor se borran con ella.

    El menú y los pendientes tampoco salen de acá, sino de `SegUsuarioClienteAplicacion`.
    """

    heredar_permisos = models.BooleanField(default=True, db_default=True)
    usuario_cliente = models.ForeignKey(
        'seguridad.SegUsuarioCliente', on_delete=models.CASCADE, related_name='grupos',
    )
    grupo = models.ForeignKey('auth.Group', on_delete=models.CASCADE)

    class Meta:
        db_table = 'seg_usuario_cliente_grupo'
        verbose_name = 'Usuario-Cliente-Grupo'
        verbose_name_plural = 'Usuario-Cliente-Grupos'
        constraints = [
            models.UniqueConstraint(
                fields=['usuario_cliente', 'grupo'], name='seg_usuario_cliente_grupo_unico',
            ),
        ]

    def __str__(self):
        return f'{self.usuario_cliente_id} - {self.grupo_id}'
