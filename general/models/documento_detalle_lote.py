from django.db import models


class GenDocumentoDetalleLote(models.Model):
    """
    Reparto de una línea en lotes: de 10 unidades, 6 salen de un lote y 4 de otro.

    `cantidad` siempre es positiva; el sentido del movimiento lo pone la línea
    (`operacion_inventario` u `operacion_remision`). Las fechas solo se digitan en
    una entrada: en lo demás valen las de `InvExistenciaLote`.
    """

    lote = models.CharField(max_length=50)
    cantidad = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    fecha_vence = models.DateField(null=True)
    fecha_fabricacion = models.DateField(null=True)
    documento_detalle = models.ForeignKey(
        'general.GenDocumentoDetalle',
        on_delete=models.CASCADE,
        related_name='documentos_detalles_lotes_documento_detalle_rel',
    )

    class Meta:
        db_table = 'gen_documento_detalle_lote'
        ordering = ['id']
        verbose_name = 'Documento detalle lote'
        verbose_name_plural = 'Documentos detalles lotes'
        constraints = [
            # El lote afectado por una nota se busca por (detalle afectado, lote):
            # repetido en la línea, no se sabría cuál de los dos es.
            models.UniqueConstraint(
                fields=['documento_detalle', 'lote'],
                name='gen_documento_detalle_lote_unico',
            ),
        ]

    def __str__(self):
        return f'{self.documento_detalle_id} - {self.lote}: {self.cantidad}'
