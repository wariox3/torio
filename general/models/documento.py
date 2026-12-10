from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Count, Q, Sum

# El pago y el egreso no tienen líneas comerciales de las que derivar un total:
# sus detalles son apuntes contables. Mismos ids que `contabilizar.DOCUMENTO_TIPO_PAGO`
# y `contabilizar.DOCUMENTO_TIPO_EGRESO`, que es quien los lleva al banco.
DOCUMENTO_TIPO_PAGO = 4
DOCUMENTO_TIPO_EGRESO = 8

# La factura de venta se numera contra la resolución que tiene configurada su
# tipo, no contra una que elija quien la digita (ver `GenDocumentoSerializer.validate`).
DOCUMENTO_TIPO_FACTURA_VENTA = 1


class GenDocumento(models.Model):
    log_auditoria = True

    numero = models.IntegerField(null=True)
    fecha = models.DateField(null=True)
    fecha_contable = models.DateField(null=True)
    fecha_vence = models.DateField(null=True)
    fecha_validacion = models.DateTimeField(null=True)
    fecha_desde = models.DateField(null=True)
    fecha_hasta = models.DateField(null=True)
    subtotal = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    total = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    total_bruto = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    base_impuesto = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    descuento = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    impuesto = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    impuesto_retencion = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    impuesto_operado = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    # Suma de `precio` de las líneas de cuenta (`tipo_registro='C'`) por
    # naturaleza. No es el asiento completo: ítems, impuestos y la contrapartida
    # solo existen en `ConMovimiento`, después de contabilizar.
    debito = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    credito = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    # Lo cuenta `recalcular_totales`, así que solo es confiable en los documentos
    # que pasan por ahí (los de `general`). La nómina, la liquidación, el aporte y
    # la nómina electrónica crean sus detalles en bloque sin recalcular, y en esos
    # queda en cero.
    cantidad_detalles = models.IntegerField(default=0, db_default=0)
    # Suma de `cantidad` de las líneas de ítem (`tipo_registro='I'`): las unidades del
    # documento. Las de nómina usan `cantidad` para otra cosa y no entran. Lo llena
    # `recalcular_totales`, con la misma salvedad que `cantidad_detalles`.
    cantidad_total = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    afectado =models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    pendiente = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    pago = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    guias = models.IntegerField(default=0, db_default=0)
    dias = models.BigIntegerField(default=0, db_default=0)
    horas = models.DecimalField(max_digits=10, decimal_places=2, default=0, db_default=0)
    horas_diurnas = models.DecimalField(max_digits=10, decimal_places=2, default=0, db_default=0)
    horas_nocturnas = models.DecimalField(max_digits=10, decimal_places=2, default=0, db_default=0)
    horas_programadas = models.DecimalField(max_digits=10, decimal_places=2, default=0, db_default=0)
    horas_diurnas_programadas = models.DecimalField(max_digits=10, decimal_places=2, default=0, db_default=0)
    horas_nocturnas_programadas = models.DecimalField(max_digits=10, decimal_places=2, default=0, db_default=0)
    salario = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    devengado = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    deduccion = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    provision_cesantia = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    provision_interes = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    provision_prima = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    provision_vacacion = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    base_cotizacion = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    base_prestacion = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    base_prestacion_vacacion = models.DecimalField(max_digits=20, decimal_places=6, default=0, db_default=0)
    evento_documento = models.CharField(max_length=2, default='PE', db_default='PE')
    evento_recepcion = models.CharField(max_length=2, default='PE', db_default='PE')
    evento_aceptacion = models.CharField(max_length=2, default='PE', db_default='PE')
    estado_aprobado = models.BooleanField(default=False, db_default=False)
    estado_anulado = models.BooleanField(default=False, db_default=False)
    estado_contabilizado = models.BooleanField(default=False, db_default=False)
    estado_electronico = models.BooleanField(default=False, db_default=False)
    estado_electronico_enviado = models.BooleanField(default=False, db_default=False)
    estado_electronico_notificado = models.BooleanField(default=False, db_default=False)
    estado_electronico_evento = models.BooleanField(default=False, db_default=False)
    estado_electronico_descartado = models.BooleanField(default=False, db_default=False)
    # El último intento de emisión falló; los motivos, en `GenDocumentoElectronicoError`.
    estado_electronico_error = models.BooleanField(default=False, db_default=False)
    soporte = models.CharField(max_length=100, null=True)
    orden_compra = models.CharField(max_length=50, null=True)
    remision = models.CharField(max_length=50, null=True)
    cue = models.CharField(max_length=150, null=True)
    comentario = models.CharField(max_length=500, null=True)
    qr = models.CharField(max_length=500, null=True)
    electronico_id = models.UUIDField(null=True)
    # El uuid de la factura recibida en rededoc de la que salió esta compra
    # (`recepcion_compra.crear`). No es `electronico_id`, que es lo que torio emitió.
    electronico_recepcion_id = models.UUIDField(null=True)
    referencia_cue = models.CharField(max_length=150, null=True)
    referencia_numero = models.IntegerField(null=True)
    referencia_prefijo = models.CharField(max_length=50, null=True)
    # Correo de quien lo hizo, como texto: un contenedor no apunta con FK a una
    # cuenta de la plataforma, que se puede eliminar sin tocar sus documentos.
    usuario = models.CharField(max_length=254, null=True)
    documento_tipo = models.ForeignKey(
        'general.GenDocumentoTipo',
        on_delete=models.PROTECT,
        related_name='documentos_documento_tipo_rel',
    )
    contacto = models.ForeignKey(
        'general.GenContacto',
        null=True,
        on_delete=models.PROTECT,
        related_name='contactos_rel',
    )
    resolucion = models.ForeignKey(
        'general.GenResolucion',
        null=True,
        on_delete=models.PROTECT,
        related_name='gen_documentos',
    )
    almacen = models.ForeignKey(
        'inventario.InvAlmacen',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_almacen_rel',
    )
    documento_referencia = models.ForeignKey(
        'self',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_documento_referencia_rel',
    )
    plazo_pago = models.ForeignKey(
        'general.GenPlazoPago',
        null=True,
        on_delete=models.PROTECT,
        related_name='gen_documentos_plazo_pago_rel',
    )
    metodo_pago = models.ForeignKey(
        'general.GenMetodoPago',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_metodo_pago_rel',
    )
    # Solo en las notas: por qué corrigen el documento que referencian.
    documento_concepto_correccion = models.ForeignKey(
        'general.GenDocumentoConceptoCorreccion',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_documento_concepto_correccion_rel',
    )
    forma_pago = models.ForeignKey(
        'general.GenFormaPago',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_forma_pago_rel',
    )
    asesor = models.ForeignKey(
        'general.GenAsesor',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_asesor_rel',
    )
    cuenta_banco = models.ForeignKey(
        'general.GenCuentaBanco',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_cuenta_banco_rel',
    )
    comprobante = models.ForeignKey(
        'contabilidad.ConComprobante',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_comprobante_rel',
    )
    cuenta = models.ForeignKey(
        'contabilidad.ConCuenta',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_cuenta_rel',
    )
    centro_costo = models.ForeignKey(
        'contabilidad.ConCentroCosto',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_centro_costo_rel',
    )
    sector = models.ForeignKey(
        'general.GenSector',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_sector_rel',
    )
    sede = models.ForeignKey(
        'general.GenSede',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_sede_rel',
    )
    # La caja del punto de venta donde se hizo la factura POS o su nota.
    caja = models.ForeignKey(
        'venta.VenCaja',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_caja_rel',
    )
    # El turno de la caja en que se hizo la factura POS o su nota. Solo ellas lo llevan.
    turno = models.ForeignKey(
        'venta.VenTurno',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_turno_rel',
    )
    contrato = models.ForeignKey(
        'humano.HumContrato',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_contrato_rel',
    )
    # El detalle de la programación de nómina que generó el documento.
    programacion_detalle = models.ForeignKey(
        'humano.HumProgramacionDetalle',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_programacion_detalle_rel',
    )
    # El aporte a seguridad social que generó el documento (uno por entidad).
    aporte = models.ForeignKey(
        'humano.HumAporte',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_aporte_rel',
    )
    # La liquidación de contrato que generó el documento.
    liquidacion = models.ForeignKey(
        'humano.HumLiquidacion',
        null=True,
        on_delete=models.PROTECT,
        related_name='documentos_liquidacion_rel',
    )
    estrato = models.PositiveSmallIntegerField(
        null=True,
        validators=[MinValueValidator(1), MaxValueValidator(9)],
    )

    class Meta:
        db_table = 'gen_documento'
        ordering = ['-fecha', '-numero']
        verbose_name = 'Documento'
        verbose_name_plural = 'Documentos'
        constraints = [
            # Una factura recibida es a lo sumo una compra vigente. En la base y no
            # solo en `crear`: dos procesos con la misma factura (un reintento, una
            # cola) chocan aquí en vez de dejar dos compras.
            models.UniqueConstraint(
                fields=['electronico_recepcion_id'],
                condition=models.Q(estado_anulado=False),
                name='gen_documento_electronico_recepcion_unico',
            ),
        ]

    def __str__(self):
        return f'{self.documento_tipo_id} - {self.numero}'

    def es_mutable(self):
        return not (
            self.estado_aprobado
            or self.estado_anulado
            or self.estado_contabilizado
            or self.estado_electronico_enviado
        )

    def recalcular_totales(self):
        agregados = self.documentos_detalles_documento_rel.aggregate(
            subtotal=Sum('subtotal'),
            descuento=Sum('descuento'),
            total_bruto=Sum('total_bruto'),
            base_impuesto=Sum('base_impuesto'),
            impuesto=Sum('impuesto'),
            impuesto_retencion=Sum('impuesto_retencion'),
            total=Sum('total'),
            horas=Sum('horas'),
            horas_diurnas=Sum('horas_diurnas'),
            horas_nocturnas=Sum('horas_nocturnas'),
            horas_programadas=Sum('horas_programadas'),
            horas_diurnas_programadas=Sum('horas_diurnas_programadas'),
            horas_nocturnas_programadas=Sum('horas_nocturnas_programadas'),
            cantidad_detalles=Count('id'),
            cantidad_total=Sum('cantidad', filter=Q(tipo_registro='I')),
        )
        cero = Decimal('0')
        self.subtotal = agregados['subtotal'] or cero
        self.descuento = agregados['descuento'] or cero
        self.total_bruto = agregados['total_bruto'] or cero
        self.base_impuesto = agregados['base_impuesto'] or cero
        self.impuesto = agregados['impuesto'] or cero
        self.impuesto_retencion = agregados['impuesto_retencion'] or cero
        self.total = agregados['total'] or cero
        self.horas = agregados['horas'] or cero
        self.horas_diurnas = agregados['horas_diurnas'] or cero
        self.horas_nocturnas = agregados['horas_nocturnas'] or cero
        self.horas_programadas = agregados['horas_programadas'] or cero
        self.horas_diurnas_programadas = agregados['horas_diurnas_programadas'] or cero
        self.horas_nocturnas_programadas = agregados['horas_nocturnas_programadas'] or cero
        self.cantidad_detalles = agregados['cantidad_detalles']
        self.cantidad_total = agregados['cantidad_total'] or cero

        # Débitos y créditos de las líneas de cuenta, en cualquier tipo de
        # documento. Su propia consulta por lo mismo que la del pago: los alias
        # `debito`/`credito` no pueden chocar con los del `aggregate` de arriba.
        lineas_cuenta = self.documentos_detalles_documento_rel.filter(tipo_registro='C').aggregate(
            debito=Sum('precio', filter=Q(naturaleza='D')),
            credito=Sum('precio', filter=Q(naturaleza='C')),
        )
        self.debito = lineas_cuenta['debito'] or cero
        self.credito = lineas_cuenta['credito'] or cero

        if self.documento_tipo_id in (DOCUMENTO_TIPO_PAGO, DOCUMENTO_TIPO_EGRESO):
            # Los detalles del pago y del egreso son apuntes contables, y
            # `calcular()` no corre sobre ellos: su `total` queda en cero y la suma
            # de arriba dejaría el documento en cero también. Lo que vale es el
            # neto del asiento, así que sale de `precio` agrupado por `naturaleza`
            # —lo mismo que suma `documento._validar_partida_doble`—, y no de los
            # derivados del detalle.
            #
            # Va en su propia consulta y no en el `aggregate` de arriba: ahí
            # `total` ya es el alias de `Sum('total')`, y un `Sum(..., filter=)`
            # en la misma llamada se resolvería contra el alias y no contra el
            # campo.
            por_lado = self.documentos_detalles_documento_rel.aggregate(
                debito=Sum('precio', filter=Q(naturaleza='D')),
                credito=Sum('precio', filter=Q(naturaleza='C')),
            )
            debito = por_lado['debito'] or cero
            credito = por_lado['credito'] or cero
            # Los dos son espejo, y el signo es el lado contrario al banco, que es
            # la pata que agrega `contabilizar._movimientos_banco` por el total:
            # el egreso acredita el banco y debita lo que paga (la cuenta por
            # pagar que cancela), así que su total es débitos menos créditos; el
            # pago debita el banco y acredita lo que cobra (la cuenta por cobrar
            # que descarga), así que el suyo es créditos menos débitos.
            if self.documento_tipo_id == DOCUMENTO_TIPO_EGRESO:
                self.total = debito - credito
            else:
                self.total = credito - debito
        elif self.documento_tipo.pagar or self.documento_tipo.cobrar:
            # Una compra o una venta puede mezclar ítems con líneas de cuenta (un
            # gasto, una retención digitada a mano). La línea de cuenta deja su
            # `total` en cero (ver `GenDocumentoDetalle.calcular`), así que la suma
            # de arriba no la ve, y la contrapartida de `contabilizar` —el
            # proveedor o el cliente por `documento.total`— quedaría corta y el
            # asiento descuadrado. Su valor se suma aparte a subtotal y total.
            #
            # El signo sale de la misma partida doble de `contabilizar`: la línea
            # mueve su cuenta por `precio` en su naturaleza, y la contrapartida va
            # por `-operacion` en la compra y `+operacion` en la venta. Para que
            # cuadre, en la compra el débito suma y el crédito resta; en la venta,
            # al revés. Las líneas que cruzan un detalle afectado no cuentan: esas
            # mueven la cartera del otro documento, no una cuenta propia.
            por_lado = self.documentos_detalles_documento_rel.filter(
                tipo_registro='C', documento_detalle_afectado__isnull=True,
            ).aggregate(
                debito=Sum('precio', filter=Q(naturaleza='D')),
                credito=Sum('precio', filter=Q(naturaleza='C')),
            )
            neto = (por_lado['debito'] or cero) - (por_lado['credito'] or cero)
            if not self.documento_tipo.pagar:
                neto = -neto
            neto *= self.documento_tipo.operacion
            self.subtotal += neto
            self.total += neto
