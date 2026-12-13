"""
Cargue de las líneas del cierre contable.

El cierre cancela las cuentas de resultado (clases 4 a 7) contra la cuenta donde
queda el resultado del ejercicio. El documento se crea vacío y este servicio le
mete una línea por cada saldo, con la naturaleza contraria, y una sola línea por
el neto contra la cuenta de cierre. Son apuntes contables (`tipo_registro='C'`);
los movimientos salen al contabilizar, marcados `cierre`.

El saldo es todo lo acumulado hasta la fecha del documento, no solo lo del año:
los cierres anteriores también están en el mayor, así que de un año ya cerrado no
queda nada que volver a cancelar.
"""
from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from rest_framework.exceptions import NotFound, ValidationError

from contabilidad.models import ConCuenta, ConMovimiento
from general.models import GenDocumento, GenDocumentoDetalle
from utilidades.moneda import redondear_moneda

# Mismo id del catálogo `general/catalogos/11_documento_tipo.json`.
DOCUMENTO_TIPO_CIERRE = 25

# Primer dígito del código de las cuentas de resultado.
CLASES_RESULTADO = ('4', '5', '6', '7')

DETALLE = 'CIERRE AÑO'


def cargar_cierre(documento_id, cuenta_desde_codigo, cuenta_hasta_codigo, cuenta_cierre_id):
    """Carga en el documento las líneas que dejan en cero las cuentas del rango."""
    if cuenta_desde_codigo[0] not in CLASES_RESULTADO or cuenta_hasta_codigo[0] not in CLASES_RESULTADO:
        raise ValidationError('Solo se cierran cuentas de resultado: las de las clases 4 a 7.')
    if cuenta_desde_codigo > cuenta_hasta_codigo:
        raise ValidationError('La cuenta desde no puede ser mayor que la cuenta hasta.')

    with transaction.atomic():
        # Bloqueado, como en la depreciación: dos cargues simultáneos meterían
        # las líneas dos veces.
        try:
            documento = GenDocumento.objects.select_for_update().get(pk=documento_id)
        except GenDocumento.DoesNotExist:
            raise NotFound('Documento no encontrado.')
        if documento.documento_tipo_id != DOCUMENTO_TIPO_CIERRE:
            raise ValidationError('El documento no es un cierre contable.')
        if not documento.es_mutable():
            raise ValidationError('El documento no es modificable.')
        if documento.fecha is None:
            raise ValidationError('El documento no tiene fecha: hasta ella se toman los saldos.')
        if documento.documentos_detalles_documento_rel.exists():
            raise ValidationError('El documento ya tiene detalles. Bórrelos antes de volver a cargar.')

        cuenta_cierre = ConCuenta.objects.filter(pk=cuenta_cierre_id).first()
        if cuenta_cierre is None:
            raise ValidationError('La cuenta de cierre no existe.')
        _validar_cuenta_cierre(cuenta_cierre, documento)

        lineas = []
        neto = Decimal('0')
        for fila in _saldos(documento.fecha, cuenta_desde_codigo, cuenta_hasta_codigo):
            saldo = redondear_moneda(fila['total_debito'] - fila['total_credito'])
            if not saldo:
                continue
            neto += saldo
            # Un movimiento viejo puede no traer el tercero o el centro que la
            # cuenta exige hoy: sin los del documento la línea no se contabilizaría.
            contacto_id = fila['contacto_id']
            if contacto_id is None and fila['cuenta__exige_contacto']:
                contacto_id = documento.contacto_id
            centro_costo_id = fila['centro_costo_id']
            if centro_costo_id is None and fila['cuenta__exige_centro_costo']:
                centro_costo_id = documento.centro_costo_id
            lineas.append(_linea(
                documento, fila['cuenta_id'], -saldo, contacto_id, centro_costo_id,
                base=redondear_moneda(fila['total_base']) if fila['cuenta__exige_base'] else Decimal('0'),
            ))
        if not lineas:
            raise ValidationError(
                f'Las cuentas del rango no tienen saldo por cerrar al {documento.fecha}.'
            )
        # La suma de los saldos ya redondeados: así el asiento cuadra exacto.
        if neto:
            lineas.append(_linea(
                documento, cuenta_cierre.pk, neto, documento.contacto_id, documento.centro_costo_id,
            ))

        # En bloque y no con `crear_detalle`: es una línea por cuenta, tercero y
        # centro de costo, que pueden ser miles, y una línea contable no tiene
        # impuestos, lotes ni derivados que calcular.
        GenDocumentoDetalle.objects.bulk_create(lineas, batch_size=1000)
        documento.recalcular_totales()
        documento.save()
    return documento


def _validar_cuenta_cierre(cuenta, documento):
    """Lo que haría fallar la contrapartida al contabilizar se dice antes de cargar."""
    if cuenta.codigo[:1] in CLASES_RESULTADO:
        raise ValidationError('La cuenta de cierre no puede ser una cuenta de resultado.')
    if not cuenta.permite_movimiento:
        raise ValidationError(f'La cuenta de cierre {cuenta.codigo} no permite movimientos.')
    if cuenta.exige_base:
        raise ValidationError(f'La cuenta de cierre {cuenta.codigo} exige base: escoja otra.')
    if cuenta.exige_contacto and documento.contacto_id is None:
        raise ValidationError(f'La cuenta de cierre {cuenta.codigo} exige contacto y el documento no tiene.')
    if cuenta.exige_centro_costo and documento.centro_costo_id is None:
        raise ValidationError(
            f'La cuenta de cierre {cuenta.codigo} exige centro de costo y el documento no tiene.'
        )


def _saldos(fecha, desde, hasta):
    """Débitos, créditos y base acumulados a la fecha por cuenta, contacto y centro de costo."""
    return (
        ConMovimiento.objects
        # El prefijo incluye las auxiliares cuando el «hasta» es una cuenta mayor:
        # como texto, «519595» va después de «5195».
        .filter(
            Q(cuenta__codigo__lte=hasta) | Q(cuenta__codigo__startswith=hasta),
            cuenta__codigo__gte=desde,
            fecha__lte=fecha,
        )
        .values(
            'cuenta_id', 'cuenta__codigo', 'cuenta__exige_base', 'cuenta__exige_contacto',
            'cuenta__exige_centro_costo', 'contacto_id', 'centro_costo_id',
        )
        .annotate(total_debito=Sum('debito'), total_credito=Sum('credito'), total_base=Sum('base'))
        .order_by('cuenta__codigo', 'contacto_id', 'centro_costo_id')
    )


def _linea(documento, cuenta_id, valor, contacto_id, centro_costo_id, base=Decimal('0')):
    """Un apunte sin guardar: `valor` positivo debita y negativo acredita."""
    return GenDocumentoDetalle(
        documento=documento,
        tipo_registro='C',
        cuenta_id=cuenta_id,
        naturaleza='D' if valor > 0 else 'C',
        precio=abs(valor),
        base=base,
        detalle=DETALLE,
        contacto_id=contacto_id,
        centro_costo_id=centro_costo_id,
    )
