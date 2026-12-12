from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from rest_framework.exceptions import ValidationError

from general.models import GenDocumentoDetalle
from general.servicios.documento import (
    DOCUMENTO_TIPO_TRASLADO_ALMACEN,
    DOCUMENTO_TIPOS_REMISION,
    sincronizar_impuestos,
)
from general.servicios.documento_lote import sincronizar_lotes


def asignar_operacion(detalle):
    """
    Fija en qué sentido mueve saldos una línea de item. Sale del tipo del
    documento, no de lo que mande el cliente.

    - `operacion_inventario` es la de `GenDocumentoTipo`, y solo si el item lleva
      inventario: un servicio no tiene existencias que mover. El traslado es la
      excepción: cada línea saca de un almacén o mete en otro, así que el sentido
      lo trae la línea y acá solo se valida.
    - En remisión y su devolución el movimiento va sobre `disponible` con la
      `operacion_remision` del tipo, también solo si el item lleva inventario:
      un servicio remisionado no compromete mercancía.
    - `cantidad_operada` es la cantidad con ese signo, que es lo que `aprobar`
      suma al saldo.

    Una línea que no es de item (`tipo_registro` distinto de 'I') no opera nada.

    Corre al crear y al editar: si solo corriera al crear, cambiar la cantidad
    dejaría `cantidad_operada` con la anterior y aprobar movería otra.
    """
    operacion_solicitada = detalle.operacion_inventario
    detalle.operacion_inventario = 0
    detalle.operacion_remision = 0
    detalle.cantidad_operada = Decimal('0')
    if detalle.tipo_registro != 'I':
        return

    documento_tipo = detalle.documento.documento_tipo
    cantidad = detalle.cantidad or Decimal('0')
    detalle.cantidad_pendiente = cantidad

    if detalle.item_id is not None and detalle.item.inventario:
        if documento_tipo.pk == DOCUMENTO_TIPO_TRASLADO_ALMACEN:
            if operacion_solicitada not in (1, -1):
                raise ValidationError({
                    'operacion_inventario': (
                        'En un traslado de almacén debe ser 1 (entra) o -1 (sale).'
                    ),
                })
            detalle.operacion_inventario = operacion_solicitada
        else:
            detalle.operacion_inventario = documento_tipo.operacion_inventario
        detalle.cantidad_operada = cantidad * detalle.operacion_inventario

        if documento_tipo.pk in DOCUMENTO_TIPOS_REMISION:
            detalle.operacion_remision = documento_tipo.operacion_remision
            detalle.cantidad_operada = cantidad * documento_tipo.operacion_remision


def crear_detalle(documento, datos):
    """Crea un detalle ya validado sobre un documento existente (sin recalcular el documento)."""
    datos = dict(datos)
    impuestos = datos.pop('impuestos_ids', [])
    lotes = datos.pop('documentos_detalles_lotes_documento_detalle_rel', [])
    datos.pop('documento', None)  # el documento lo fija el padre
    detalle = GenDocumentoDetalle(documento=documento, **datos)
    asignar_operacion(detalle)
    detalle.save()
    sincronizar_impuestos(detalle, impuestos)
    sincronizar_lotes(detalle, lotes)
    detalle.calcular()
    detalle.save()
    return detalle


def regenerar_afectado(grupo):
    """
    Recalcula `afectado` y `pendiente` de los detalles de los documentos cuya
    clase es del `grupo` dado, desde las líneas que los afectan. Devuelve cuántos
    detalles recorrió.

    Solo cuentan las líneas de documentos aprobados y no anulados, que es lo que
    aplica `aprobar` (`_agrupar_afectados`): una nota en borrador no descuenta
    nada. La línea que afecta puede ser de cualquier módulo; lo que se acota al
    grupo es el detalle afectado.

    No toca `cantidad_afectada` ni `cantidad_pendiente`, ni los saldos del
    encabezado.
    """
    with transaction.atomic():
        afectaciones = dict(
            GenDocumentoDetalle.objects
            .filter(
                documento_detalle_afectado__documento__documento_tipo__documento_clase__grupo=grupo,
                documento__estado_aprobado=True,
                documento__estado_anulado=False,
            )
            .values_list('documento_detalle_afectado_id')
            .annotate(total=Sum('total'))
        )

        detalles = list(
            GenDocumentoDetalle.objects
            .filter(documento__documento_tipo__documento_clase__grupo=grupo)
            .select_for_update()
        )
        for detalle in detalles:
            detalle.afectado = afectaciones.get(detalle.pk, Decimal('0'))
            detalle.pendiente = detalle.calcular_pendiente()

        GenDocumentoDetalle.objects.bulk_update(detalles, ['afectado', 'pendiente'], batch_size=2000)
    return len(detalles)
