from django.db import models


class InvExistenciaLote(models.Model):
    """
    Saldo de un lote de un item en un almacén.

    Es el desglose de `InvExistencia` para los items con `maneja_lote`: los
    mueve la misma transacción, así que la suma de sus lotes da el saldo del
    almacén.

    No hay un maestro de lotes: el lote es su código y las fechas se repiten en
    cada almacén donde esté. `general.servicios.documento_lote` las mantiene
    iguales. La fila en cero se conserva porque guarda esas fechas.
    """

    lote = models.CharField(max_length=50)
    fecha_vence = models.DateField(null=True)
    fecha_fabricacion = models.DateField(null=True)
    existencia = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    remision = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    disponible = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    item = models.ForeignKey(
        'general.GenItem', on_delete=models.PROTECT,
        related_name='existencias_lotes_item_rel',
    )
    almacen = models.ForeignKey(
        'inventario.InvAlmacen', on_delete=models.PROTECT,
        related_name='existencias_lotes_almacen_rel',
    )

    class Meta:
        db_table = 'inv_existencia_lote'
        ordering = ['-id']
        verbose_name = 'Existencia lote'
        verbose_name_plural = 'Existencias lotes'
        constraints = [
            models.UniqueConstraint(
                fields=['item', 'almacen', 'lote'],
                name='inv_existencia_lote_item_almacen_lote_unico',
            ),
        ]

    def __str__(self):
        return f'{self.item_id} - {self.almacen_id} - {self.lote}: {self.existencia}'
