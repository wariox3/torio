from django.db import models


class GenDocumentoTipo(models.Model):
    FORMATO_GENERICO = 'generico'
    FORMATO_CHOICES = [
        (FORMATO_GENERICO, 'Genérico'),
    ]

    nombre = models.CharField(max_length=100)
    # Tipo de documento en rededoc. Es lo que viaja en `documento_tipo` al emitir;
    # sin él, el documento no se emite electrónicamente.
    codigo = models.IntegerField(null=True)
    consecutivo = models.IntegerField(default=1, db_default=1)
    formato = models.CharField(
        max_length=20,
        choices=FORMATO_CHOICES,
        default=FORMATO_GENERICO,
        db_default=FORMATO_GENERICO,
    )
    venta = models.BooleanField(default=False, db_default=False)
    compra = models.BooleanField(default=False, db_default=False)
    cobrar = models.BooleanField(default=False, db_default=False)
    pagar = models.BooleanField(default=False, db_default=False)
    electronico = models.BooleanField(default=False, db_default=False)
    contabilidad = models.BooleanField(default=False, db_default=False)
    inventario = models.BooleanField(default=False, db_default=False)
    pos = models.BooleanField(default=False, db_default=False)
    operacion = models.BigIntegerField(default=0, db_default=0)
    operacion_inventario = models.BigIntegerField(default=0, db_default=0)
    operacion_remision = models.BigIntegerField(default=0, db_default=0)
    afecta_cantidad = models.BooleanField(default=False, db_default=False)
    # Null solo mientras el contenedor no vuelva a cargar el catálogo.
    aplicacion = models.ForeignKey(
        'general.GenAplicacion',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_tipos_aplicacion',
    )
    documento_clase = models.ForeignKey(
        'general.GenDocumentoClase',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_tipos_documento_clase',
    )
    resolucion = models.ForeignKey(
        'general.GenResolucion',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_tipos_resolucion',
    )
    cuenta_cobrar = models.ForeignKey(
        'contabilidad.ConCuenta',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_tipos_cuenta_cobrar',
    )
    cuenta_pagar = models.ForeignKey(
        'contabilidad.ConCuenta',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_tipos_cuenta_pagar',
    )
    comprobante = models.ForeignKey(
        'contabilidad.ConComprobante',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_tipos_comprobante_rel',
    )

    class Meta:
        db_table = 'gen_documento_tipo'
        ordering = ['nombre']
        verbose_name = 'Tipo de documento'
        verbose_name_plural = 'Tipos de documento'

    def __str__(self):
        return self.nombre
