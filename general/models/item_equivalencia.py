from django.db import models


class GenItemEquivalencia(models.Model):
    """
    El ítem de torio que corresponde al código con que un proveedor factura un
    producto. Lo usa la compra desde el XML recibido: cada línea trae el código
    del proveedor y con `(contacto, codigo)` sale el ítem.

    La llave lleva el proveedor porque el código lo pone cada uno: el "A-100" de
    uno y el de otro son productos distintos. Varios códigos, de uno o de varios
    proveedores, pueden apuntar al mismo ítem.
    """
    codigo = models.CharField(max_length=100)
    # La última descripción con que llegó, para reconocerla en el listado.
    descripcion = models.CharField(max_length=300, null=True)
    contacto = models.ForeignKey(
        'general.GenContacto',
        on_delete=models.PROTECT,
        related_name='items_equivalencias_contacto_rel',
    )
    item = models.ForeignKey(
        'general.GenItem',
        on_delete=models.PROTECT,
        related_name='items_equivalencias_item_rel',
    )

    class Meta:
        db_table = 'gen_item_equivalencia'
        ordering = ['-id']
        verbose_name = 'Equivalencia de ítem'
        verbose_name_plural = 'Equivalencias de ítems'
        constraints = [
            models.UniqueConstraint(
                fields=['contacto', 'codigo'],
                name='gen_item_equivalencia_contacto_codigo_unico',
            ),
        ]

    def __str__(self):
        return f'{self.contacto_id} - {self.codigo}'
