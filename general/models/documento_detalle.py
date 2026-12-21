from decimal import Decimal

from django.db import models

from utilidades.moneda import redondear_moneda


class GenDocumentoDetalle(models.Model):
    # Marcas cuya línea es un apunte contable: el valor va en `precio` y no hay
    # nada que derivar de cantidad x precio.
    TIPOS_REGISTRO_CONTABLES = ('C', 'D')

    # I=Item, C=Cuenta, D=Depreciación, N=Nómina, E=Nómina electrónica,
    # S=Seguridad social. Lo fija quien crea el detalle según el tipo del
    # documento, y decide si la línea deriva totales (ver `calcular`).
    tipo_registro = models.CharField(max_length=1, default='I', db_default='I')
    cantidad = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    cantidad_operada = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    cantidad_afectada = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    cantidad_pendiente = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    costo = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    precio = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    precio_minimo = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    pago = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    pago_operado = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    subtotal = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    descuento = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    total_bruto = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    base = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    base_impuesto = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    impuesto = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    impuesto_retencion = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    impuesto_operado = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    total = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    afectado = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    pendiente = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    hora = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    horas = models.DecimalField(max_digits=10, decimal_places=2, default=0, db_default=0)
    horas_diurnas = models.DecimalField(max_digits=10, decimal_places=2, default=0, db_default=0)
    horas_nocturnas = models.DecimalField(max_digits=10, decimal_places=2, default=0, db_default=0)
    horas_programadas = models.DecimalField(max_digits=10, decimal_places=2, default=0, db_default=0)
    horas_diurnas_programadas = models.DecimalField(max_digits=10, decimal_places=2, default=0, db_default=0)
    horas_nocturnas_programadas = models.DecimalField(max_digits=10, decimal_places=2, default=0, db_default=0)
    hora_desde = models.TimeField(null=True)
    hora_hasta = models.TimeField(null=True)
    fecha_desde = models.DateField(null=True)
    fecha_hasta = models.DateField(null=True)
    lunes = models.BooleanField(default=False, db_default=False)
    martes = models.BooleanField(default=False, db_default=False)
    miercoles = models.BooleanField(default=False, db_default=False)
    jueves = models.BooleanField(default=False, db_default=False)
    viernes = models.BooleanField(default=False, db_default=False)
    sabado = models.BooleanField(default=False, db_default=False)
    domingo = models.BooleanField(default=False, db_default=False)
    festivo = models.BooleanField(default=False, db_default=False)
    programar = models.BooleanField(default=False, db_default=False)
    cortesia = models.BooleanField(default=False, db_default=False)
    compuesto = models.BooleanField(default=False, db_default=False)
    generado = models.BooleanField(default=False, db_default=False)
    dias = models.BigIntegerField(default=0, db_default=0)
    base_cotizacion = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    base_prestacion = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    base_prestacion_vacacion = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    porcentaje = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    porcentaje_descuento = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    devengado = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    deduccion = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    naturaleza = models.CharField(max_length=1, null=True)
    operacion = models.BigIntegerField(default=0, db_default=0)
    operacion_inventario = models.BigIntegerField(default=0, db_default=0)
    operacion_remision = models.BigIntegerField(default=0, db_default=0)
    detalle = models.CharField(max_length=150, null=True)
    numero = models.IntegerField(null=True)
    documento = models.ForeignKey(
        'general.GenDocumento',
        on_delete=models.PROTECT,
        related_name='documentos_detalles_documento_rel',
    )
    documento_afectado = models.ForeignKey(
        'general.GenDocumento',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_detalles_documento_afectado_rel',
    )
    documento_detalle_afectado = models.ForeignKey(
        'self',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_detalles_documento_detalle_afectado_rel',
    )
    item = models.ForeignKey(
        'general.GenItem',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_detalles_item_rel',
    )
    cuenta = models.ForeignKey(
        'contabilidad.ConCuenta',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_detalles_cuenta_rel',
    )
    centro_costo = models.ForeignKey(
        'contabilidad.ConCentroCosto',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_detalles_centro_costo_rel',
    )
    contacto = models.ForeignKey(
        'general.GenContacto',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_detalles_contacto_rel',
    )
    modalidad = models.ForeignKey(
        'general.GenModalidad',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_detalles_modalidad_rel',
    )
    almacen = models.ForeignKey(
        'inventario.InvAlmacen',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_detalles_almacen_rel',
    )
    puesto = models.ForeignKey(
        'turno.TurPuesto',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_detalles_puesto_rel',
    )
    contrato = models.ForeignKey(
        'humano.HumContrato',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_detalles_contrato_rel',
    )
    credito = models.ForeignKey(
        'humano.HumCredito',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_detalles_credito_rel',
    )
    concepto = models.ForeignKey(
        'humano.HumConcepto',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_detalles_concepto_rel',
    )
    activo = models.ForeignKey(
        'contabilidad.ConActivo',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_detalles_activo_rel',
    )
    # La novedad (incapacidad, licencia, vacaciones) de la que sale la línea de nómina.
    novedad = models.ForeignKey(
        'humano.HumNovedad',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_detalles_novedad_rel',
    )

    class Meta:
        db_table = 'gen_documento_detalle'
        ordering = ['id']
        verbose_name = 'Documento detalle'
        verbose_name_plural = 'Documentos detalles'

    def __str__(self):
        return f'{self.documento_id} - {self.id}'

    def save(self, *args, **kwargs):
        self.pendiente = self.calcular_pendiente()
        update_fields = kwargs.get('update_fields')
        if update_fields is not None and 'pendiente' not in update_fields:
            kwargs['update_fields'] = list(update_fields) + ['pendiente']
        super().save(*args, **kwargs)

    def calcular_pendiente(self):
        """
        Lo que queda por afectar de la línea: total menos lo afectado.

        La línea contable nunca queda pendiente: no es algo que una nota o una
        devolución pueda afectar, y con `pendiente > 0` saldría en
        `/documento-detalle/pendiente/`. No basta con que `calcular()` deje su
        `total` en cero: las líneas migradas de itrio traen `total = precio`
        (goldenssupermercadosas tenía 8 en el cruce, 2026-12), y
        `regenerar-afectado` las recalcula sin pasar por `calcular()`.
        """
        if self.es_contable():
            return Decimal('0')
        return (self.total or Decimal('0')) - (self.afectado or Decimal('0'))

    def es_contable(self):
        """La línea es un apunte contra una cuenta, no una venta ni una compra."""
        return self.tipo_registro in self.TIPOS_REGISTRO_CONTABLES

    def calcular(self):
        """
        Deriva subtotal, descuento, impuestos y total de cantidad x precio.

        En una línea contable no corre. Ahí `precio` guarda el valor del apunte
        (el débito o el crédito) y no hay nada que derivar: si corriera, `total`
        y `pendiente` quedarían con ese valor y la línea saldría en el cruce de
        cartera (`/documento-detalle/pendiente/`, que filtra `pendiente > 0`)
        como si fuera una cuenta por cobrar abierta, y `documento.total` sumaría
        débitos más créditos.

        El corte va acá y no en `crear_detalle` porque `calcular()` se llama
        desde varios lados (el POST, el PATCH, el masivo, el importador) y la
        invariante tiene que valer para todos.

        Todo valor en dinero queda en centavos (`redondear_moneda`): el de cada
        impuesto se redondea por línea, así que el total del documento es la suma
        exacta de lo que se ve impreso. En la línea contable lo único en dinero es
        el `precio` digitado, y se redondea igual.

        Los derivados de la línea contable se ponen en cero, no se dejan como
        estaban: una línea que nació de item y se cambió a cuenta conserva el
        total de su cálculo anterior, que `documento.recalcular_totales` suma.
        Así pasó en la compra 1846 de semantica (2026-11): un 1 heredado escondió
        un anticipo cruzado un peso por encima de la compra, el total dio 0 en
        vez de -1 y el asiento quedó descuadrado.
        """
        if self.es_contable():
            self.precio = redondear_moneda(self.precio)
            cero = Decimal('0')
            self.subtotal = cero
            self.descuento = cero
            self.total_bruto = cero
            self.base_impuesto = cero
            self.impuesto = cero
            self.impuesto_retencion = cero
            self.total = cero
            return

        cantidad = self.cantidad or Decimal('0')
        precio = self.precio or Decimal('0')
        porcentaje = self.porcentaje_descuento or Decimal('0')
        cien = Decimal('100')

        self.subtotal = redondear_moneda(cantidad * precio)
        self.descuento = redondear_moneda(self.subtotal * porcentaje / cien)
        self.total_bruto = self.subtotal - self.descuento

        # La base es la de los impuestos que se cobran: sin ninguno es cero, y las
        # retenciones no cuentan. Con varios (IVA e INC) es la mayor y no la suma,
        # porque gravan el mismo valor.
        base_impuesto = Decimal('0')
        impuesto = Decimal('0')
        impuesto_retencion = Decimal('0')
        if self.pk:
            for documento_impuesto in self.documentos_impuestos_documento_detalle_rel.select_related('impuesto'):
                base = redondear_moneda(self.total_bruto * (documento_impuesto.porcentaje_base or Decimal('0')) / cien)
                total = redondear_moneda(base * (documento_impuesto.porcentaje or Decimal('0')) / cien)
                documento_impuesto.base = base
                documento_impuesto.total = total
                documento_impuesto.save(update_fields=['base', 'total'])
                if documento_impuesto.impuesto.operacion < 0:
                    impuesto_retencion += total
                else:
                    impuesto += total
                    base_impuesto = max(base_impuesto, base)

        self.base_impuesto = base_impuesto
        self.impuesto = impuesto
        self.impuesto_retencion = impuesto_retencion
        self.total = self.total_bruto + self.impuesto - self.impuesto_retencion
