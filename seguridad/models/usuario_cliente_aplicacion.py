from django.db import models


class SegUsuarioClienteAplicacion(models.Model):
    """
    Las aplicaciones (`CtnAplicacion`) de un miembro en un contenedor: los módulos
    que ve en el menú y de los que ve pendientes. No da permisos: lo que puede hacer dentro de cada una se decide en el
    contenedor (`GenSeguridadUsuario*`). Cuelga de la membresía: al salir del
    contenedor se borran con ella.
    """

    usuario_cliente = models.ForeignKey(
        'seguridad.SegUsuarioCliente', on_delete=models.CASCADE, related_name='aplicaciones',
    )
    aplicacion = models.ForeignKey('contenedor.CtnAplicacion', on_delete=models.PROTECT)

    class Meta:
        db_table = 'seg_usuario_cliente_aplicacion'
        verbose_name = 'Usuario-Cliente-Aplicación'
        verbose_name_plural = 'Usuario-Cliente-Aplicaciones'
        constraints = [
            models.UniqueConstraint(
                fields=['usuario_cliente', 'aplicacion'],
                name='seg_usuario_cliente_aplicacion_unico',
            ),
        ]

    def __str__(self):
        return f'{self.usuario_cliente_id} - {self.aplicacion_id}'
