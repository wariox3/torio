import calendar
import logging
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Prefetch, Q, Sum
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from general.models import (
    GenConfiguracion,
    GenDocumento,
    GenDocumentoDetalle,
    GenDocumentoImpuesto,
    GenDocumentoTipo,
    GenFestivo,
    GenItem,
)
from general.models.documento import DOCUMENTO_TIPO_FACTURA_VENTA
from general.servicios import contabilizar as contabilizar_servicio
from general.servicios.documento_lote import (
    anular_lotes,
    mover_lotes,
    validar_lotes,
    validar_lotes_afectados,
)
from general.servicios.supervigilancia import LiquidadorSupervigilancia
from humano.models import HumConceptoCuenta
from inventario.models import InvExistencia
from utilidades.moneda import redondear_moneda
from venta.models import VenTurno

logger = logging.getLogger(__name__)


def sincronizar_impuestos(detalle, impuestos):
    """Reemplaza los impuestos de un detalle por la lista de GenImpuesto dada."""
    detalle.documentos_impuestos_documento_detalle_rel.all().delete()
    for impuesto in impuestos:
        GenDocumentoImpuesto.objects.create(
            documento_detalle=detalle,
            impuesto=impuesto,
            porcentaje=impuesto.porcentaje,
            porcentaje_base=impuesto.porcentaje_base,
        )


# ---------------------------------------------------- validación de aprobación ----
#
# Aprobar es el punto sin retorno: asigna consecutivo, afecta cartera y deja el
# documento inmutable (`GenDocumento.es_mutable`). Todo lo que no puede pasar de
# ahí se valida antes, en un solo lugar, y siempre levantando `ValidationError`.
#
# Las reglas dependen de la clase o el tipo del documento, así que los ids van en
# constantes con nombre: `documento_clase_id == 100` no le dice nada a nadie.

DOCUMENTO_CLASE_FACTURA_VENTA = 100
DOCUMENTO_CLASE_NOTA_CREDITO_VENTA = 101
DOCUMENTO_CLASE_NOTA_DEBITO_VENTA = 102
DOCUMENTO_CLASE_FACTURA_POS = 105
DOCUMENTO_CLASE_NOTA_AJUSTE_POS = 111  # Nota de ajuste crédito al documento equivalente POS
DOCUMENTO_CLASE_DEVOLUCION_POS = 112  # Devolución interna de una POS: no se emite a la DIAN
DOCUMENTO_CLASE_DOCUMENTO_SOPORTE = 303
DOCUMENTO_CLASE_NOTA_AJUSTE = 304  # Nota de ajuste al documento soporte

# Las notas que no se pueden emitir sin concepto de corrección, con el mensaje
# que se da si falta. Se exige al guardar porque, aprobada la nota, solo
# `actualizar_electronico` puede ponérselo, y nadie se entera hasta emitir.
CONCEPTO_CORRECCION_OBLIGATORIO = {
    DOCUMENTO_CLASE_NOTA_CREDITO_VENTA: 'La nota crédito debe indicar el concepto de corrección.',
    DOCUMENTO_CLASE_NOTA_AJUSTE: 'La nota de ajuste debe indicar el concepto de corrección.',
    DOCUMENTO_CLASE_NOTA_AJUSTE_POS: 'La nota de ajuste POS debe indicar el concepto de corrección.',
}

# La factura POS que sí se emite a la DIAN. La otra (27, FACTURA POS) no se envía,
# así que no hay nada que ajustarle con una nota electrónica.
DOCUMENTO_TIPO_FACTURA_POS_ELECTRONICO = 24
DOCUMENTO_TIPO_FACTURA_POS = 27
DOCUMENTO_TIPO_NOTA_AJUSTE_POS = 36
DOCUMENTO_TIPO_DEVOLUCION_POS = 37

# Las clases del punto de venta, las únicas que llevan turno: uno abierto de quien
# las hace. Su plata entra en el arqueo, la factura sumando y las notas restando. En
# las notas es opcional; sin turno no entran en ningún arqueo.
DOCUMENTO_CLASES_CON_TURNO = (
    DOCUMENTO_CLASE_FACTURA_POS,
    DOCUMENTO_CLASE_NOTA_AJUSTE_POS,
    DOCUMENTO_CLASE_DEVOLUCION_POS,
)
DOCUMENTO_CLASES_TURNO_OPCIONAL = (
    DOCUMENTO_CLASE_NOTA_AJUSTE_POS,
    DOCUMENTO_CLASE_DEVOLUCION_POS,
)


def validar_referencia_nota_ajuste(tipo, referencia):
    """
    Las notas de ajuste llevan siempre el documento que ajustan, y solo uno de los
    suyos. Devuelve el mensaje de error, o None si está bien (o si `tipo` no es una
    nota de ajuste).

    rededoc no tiene «nota de ajuste sin referencia» (las notas de venta sí), y una
    vez aprobada la referencia ya no se puede cambiar: sin esta regla la nota se
    aprobaría y nunca se podría emitir. Que el referenciado ya esté validado por
    la DIAN se revisa al emitir, porque puede llegar después de guardar la nota.

    - La nota de ajuste (304) ajusta un documento soporte.
    - La nota de ajuste POS (111) ajusta una factura POS electrónica: la POS que
      no se envía (27) no tiene nada que ajustar ante la DIAN.
    - La devolución POS (112) devuelve una factura POS que la DIAN no tiene: la 27,
      o una electrónica (24) que no se ha enviado. La enviada va con nota de ajuste.

    La comparten `GenDocumentoSerializer` y el importar de documentos.
    """
    if tipo is None:
        return None
    clase_id = tipo.documento_clase_id
    if clase_id == DOCUMENTO_CLASE_NOTA_AJUSTE:
        if referencia is None:
            return 'La nota de ajuste debe indicar el documento soporte que ajusta.'
        if referencia.documento_tipo.documento_clase_id != DOCUMENTO_CLASE_DOCUMENTO_SOPORTE:
            return 'La nota de ajuste solo puede ajustar un documento soporte.'
    elif clase_id == DOCUMENTO_CLASE_NOTA_AJUSTE_POS:
        if referencia is None:
            return 'La nota de ajuste POS debe indicar la factura POS electrónica que ajusta.'
        if referencia.documento_tipo_id != DOCUMENTO_TIPO_FACTURA_POS_ELECTRONICO:
            return 'La nota de ajuste POS solo puede ajustar una factura POS electrónica.'
    elif clase_id == DOCUMENTO_CLASE_DEVOLUCION_POS:
        if referencia is None:
            return 'La devolución POS debe indicar la factura POS que devuelve.'
        if referencia.documento_tipo_id not in (
            DOCUMENTO_TIPO_FACTURA_POS, DOCUMENTO_TIPO_FACTURA_POS_ELECTRONICO,
        ):
            return 'La devolución POS solo puede devolver una factura POS.'
        # `cue` y `estado_electronico` cubren la emitida por fuera de torio.
        if referencia.estado_electronico_enviado or referencia.estado_electronico or referencia.cue:
            return (
                'La factura POS ya fue enviada electrónicamente: se corrige con una nota '
                'de ajuste POS.'
            )
    return None
DOCUMENTO_CLASE_NOMINA = 701
DOCUMENTO_CLASE_NOMINA_ELECTRONICA = 702

# Clases que se numeran contra una resolución de la DIAN: el consecutivo tiene que
# caer dentro del rango autorizado y la resolución no puede estar vencida.
DOCUMENTO_CLASES_CON_RESOLUCION = (
    DOCUMENTO_CLASE_FACTURA_VENTA,
    DOCUMENTO_CLASE_FACTURA_POS,
    DOCUMENTO_CLASE_DOCUMENTO_SOPORTE,
)

# Tipos cuyo documento tiene que cuadrar antes de aprobarse. Por ahora solo el
# asiento; depreciación y cierre también son partida doble y entran acá el día que
# se confirme que sus documentos actuales cuadran.
DOCUMENTO_TIPOS_PARTIDA_DOBLE = (13,)  # ASIENTO

# Notas crédito: devuelven contra el documento que referencian, y no pueden
# devolver más de lo que ese documento tiene pendiente. La nota de ajuste hace lo
# mismo contra el documento soporte, así que se trata igual en cartera.
DOCUMENTO_TIPOS_NOTA_CREDITO = (
    2,   # NOTA CRÉDITO DE VENTA
    6,   # NOTA CREDITO COMPRA
    12,  # NOTA AJUSTE (al documento soporte)
    36,  # NOTA AJUSTE POS (a la factura POS electrónica)
    37,  # DEVOLUCIÓN POS (a la factura POS que no está en la DIAN)
)

# A qué clases de documento puede devolver cada nota: los de su mismo lado que
# dejan saldo en cartera, nunca otra nota. El documento soporte solo lo corrige
# su nota de ajuste, no la nota crédito de compra, y la factura POS solo las suyas,
# que son las que pasan por el turno de caja.
DOCUMENTO_CLASES_REFERENCIA_NOTA_CREDITO = {
    2: (100, 102, 104),       # factura, nota débito, cuenta de cobro
    6: (300, 302),            # compra, nota débito compra
    12: (303,),               # documento soporte
    36: (105,),               # factura POS (solo la electrónica: `validar_referencia_nota_ajuste`)
    37: (105,),               # factura POS no enviada (`validar_referencia_nota_ajuste`)
}

# Clases que llevan cartera: al aprobarse el documento queda con saldo pendiente
# de cobro o de pago. Son las de venta (100-105, 111 y 112), los saldos iniciales por cobrar
# (201) y por pagar (401), las de compra (300-304), la nómina (701), que queda por
# pagarle al empleado, y la seguridad social (703), que queda por pagarle a cada
# entidad.
DOCUMENTO_CLASES_CON_CARTERA = (
    100, 101, 102, 104, 105, 111, 112,
    201,
    300, 301, 302, 303, 304,
    401,
    701, 703,
)

# El contrato de servicio no se copia tal cual: sus detalles se acotan al periodo
# y se le recalculan las horas contra el calendario real. Es el caso de `generar`.
DOCUMENTO_TIPO_CONTRATO_SERVICIO = 34

# Tipos que son plantilla de un documento que se repite cada periodo: de ellos
# sale un documento nuevo con `generar_recurrente`. No se facturan ellos mismos.
DOCUMENTO_TIPOS_RECURRENTES = (
    16,  # FACTURA VENTA RECURRENTE
    32,  # FACTURA COMPRA RECURRENTE
    DOCUMENTO_TIPO_CONTRATO_SERVICIO,
)

# Tipos cuya contrapartida contable la define la forma de pago y no el tipo.
DOCUMENTO_TIPOS_CUENTA_DE_FORMA_PAGO = (
    5,   # COMPRA
    11,  # DOCUMENTO SOPORTE
)

# Clases que admiten desaprobación. Las que no están acá se deshacen por otro
# camino (una nota, un ajuste), no quitándoles el aprobado.
DOCUMENTO_CLASES_QUE_PERMITEN_DESAPROBAR = (
    100, 101, 102, 104, 105,  # venta
    111, 112,                 # nota de ajuste POS (sin enviar) y devolución POS
    106,                      # pedido cliente
    107,                      # remisión
    200,                      # pago
    300, 301, 302, 303, 304,  # compra, notas y documento soporte
    400,                      # egreso
    500, 501,                 # entrada y salida de almacén
    601, 602, 603,            # asiento, depreciación y cierre contable
    701,                      # nómina: se desaprueba con su programación
    702,                      # nómina electrónica, mientras no se haya enviado
)

DOCUMENTO_TIPO_PEDIDO_CLIENTE = 26
DOCUMENTO_TIPO_REMISION = 29
DOCUMENTO_TIPO_DEVOLUCION_REMISION = 30

# Tipos que mueven remisión en vez de inventario: sacan de disponible sin sacar
# de existencia, porque la mercancía todavía no salió.
DOCUMENTO_TIPOS_REMISION = (
    DOCUMENTO_TIPO_REMISION,
    DOCUMENTO_TIPO_DEVOLUCION_REMISION,
)

# El traslado mueve dos almacenes: cada línea saca de uno o mete en otro, así que
# el sentido lo trae la línea y no el tipo.
DOCUMENTO_TIPO_TRASLADO_ALMACEN = 31

# Tipos que recalculan el costo promedio del item: los que meten mercancía y
# traen un precio de entrada contra el cual promediar.
DOCUMENTO_TIPOS_QUE_PROMEDIAN_COSTO = (
    5,  # COMPRA
    9,  # ENTRADA ALMACEN
)

# Tipos cuyos detalles guardan el costo del item al momento de aprobar. Se
# congela acá porque el costo promedio se mueve con cada entrada posterior y el
# margen de esta venta tiene que quedar con el costo que tenía ese día.
DOCUMENTO_TIPOS_QUE_CONGELAN_COSTO = (
    1, 2, 17, 24, 27,  # FACTURA ELECTRÓNICA, NOTA CRÉDITO, CUENTA COBRO, POS ELECTRÓNICO, POS
    36, 37,            # NOTA AJUSTE POS, DEVOLUCIÓN POS
    5, 6,              # COMPRA, NOTA CREDITO COMPRA
    9, 10,             # ENTRADA ALMACEN, SALIDA ALMACEN
)


def validar_aprobacion(documento, consecutivo):
    """
    Corre todas las reglas de aprobación. Levanta `ValidationError` en la primera
    que falle; si no levanta, el documento se puede aprobar.

    `consecutivo` es el número que va a quedar en el documento —el que ya tiene, o
    el próximo de su tipo—, porque la resolución se valida contra ese número y no
    contra el que tenga la secuencia después.
    """
    _validar_detalles(documento)
    _validar_total_no_negativo(documento)
    _validar_partida_doble(documento)
    _validar_resolucion(documento, consecutivo)
    _validar_nomina_electronica(documento)
    _validar_cantidad_afectada(documento)
    _validar_almacen(documento)
    validar_lotes(documento)
    _validar_existencias(documento)
    _validar_nota_credito(documento)
    _validar_pagos(documento)


def _validar_detalles(documento):
    """
    Un documento sin detalles no dice nada: aprobarlo gasta el consecutivo en
    un documento vacío.
    """
    if not documento.documentos_detalles_documento_rel.exists():
        raise ValidationError('El documento no tiene detalles.')


def _validar_total_no_negativo(documento):
    if documento.total < 0:
        raise ValidationError('El total del documento no puede ser menor a cero.')


def _validar_pagos(documento):
    """
    Los pagos no pueden superar el total: el saldo en cartera quedaría negativo.

    Se valida acá y no al registrar el pago porque mientras el documento es
    modificable el total todavía se mueve con cada detalle.
    """
    if documento.pago > documento.total:
        raise ValidationError(
            f'Los pagos ({documento.pago:,.2f}) superan el total del documento '
            f'({documento.total:,.2f}).'
        )


def _validar_resolucion(documento, consecutivo):
    """
    Una factura de venta, una factura POS o un documento soporte se numeran contra
    una resolución.

    Se valida al aprobar y no al crear porque es acá donde el documento toma su
    consecutivo: antes no hay número que comparar contra el rango.
    """
    if documento.documento_tipo.documento_clase_id not in DOCUMENTO_CLASES_CON_RESOLUCION:
        return

    if not documento.documentos_detalles_documento_rel.exists():
        raise ValidationError('El documento no tiene detalles.')

    _validar_numeracion(documento, consecutivo)


def _validar_numeracion(documento, consecutivo):
    """
    El número y la fecha contra la resolución del documento.

    Aparte de `_validar_resolucion` porque `actualizar_electronico` corrige el
    número, la fecha o la resolución de un documento ya aprobado y tiene que
    volver a pasar por la misma regla.
    """
    if documento.documento_tipo.documento_clase_id not in DOCUMENTO_CLASES_CON_RESOLUCION:
        return

    resolucion = documento.resolucion
    if resolucion is None:
        return

    if resolucion.fecha_hasta <= date.today():
        raise ValidationError('La fecha de la resolución está vencida.')

    if not (resolucion.consecutivo_desde <= consecutivo <= resolucion.consecutivo_hasta):
        raise ValidationError(
            f'El consecutivo {consecutivo} no corresponde con la resolución, que va '
            f'desde {resolucion.consecutivo_desde} hasta {resolucion.consecutivo_hasta}.'
        )

    # La factura de venta y la POS además tienen que estar fechadas dentro de la
    # vigencia: una factura fechada antes de que la resolución empezara a regir, o
    # después de vencida, la rechaza la DIAN aunque el número quepa en el rango. Es
    # la misma regla que exige `factura_electronica.emitir`, adelantada a donde
    # todavía se puede corregir la fecha.
    if (
        documento.documento_tipo_id == DOCUMENTO_TIPO_FACTURA_VENTA
        or documento.documento_tipo.documento_clase_id == DOCUMENTO_CLASE_FACTURA_POS
    ):
        if documento.fecha is None:
            raise ValidationError('La factura no tiene fecha.')
        if not (resolucion.fecha_desde <= documento.fecha <= resolucion.fecha_hasta):
            raise ValidationError(
                f'La fecha {documento.fecha} está fuera de la vigencia de la resolución, '
                f'que va desde {resolucion.fecha_desde} hasta {resolucion.fecha_hasta}.'
            )


def _validar_nomina_electronica(documento):
    """La DIAN exige el nombre y el apellido del empleado por separado."""
    if documento.documento_tipo.documento_clase_id != DOCUMENTO_CLASE_NOMINA_ELECTRONICA:
        return

    contacto = documento.contacto
    if contacto is None or not contacto.nombre1 or not contacto.apellido1:
        raise ValidationError('El contacto no tiene nombre1 o apellido1.')


def _validar_cantidad_afectada(documento):
    """
    Una línea que afecta a otra no puede traer más cantidad de la que esa otra
    tiene.

    Se agrupa por detalle afectado en una sola consulta: varias líneas del mismo
    documento pueden apuntar al mismo detalle y lo que se compara es la suma.
    """
    excedidos = (
        documento.documentos_detalles_documento_rel
        .filter(documento_detalle_afectado__isnull=False)
        .values('documento_detalle_afectado_id', 'documento_detalle_afectado__cantidad')
        .annotate(cantidad_total=Sum('cantidad'))
    )
    for fila in excedidos:
        if fila['cantidad_total'] > fila['documento_detalle_afectado__cantidad']:
            raise ValidationError(
                f"No se pueden afectar {fila['cantidad_total']} unidades del detalle "
                f"{fila['documento_detalle_afectado_id']}, que tiene "
                f"{fila['documento_detalle_afectado__cantidad']}."
            )


def _validar_unidades_afectadas(documento, afectados):
    """
    Lo que mueve mercancía no puede devolver ni descargar más unidades de las que
    le quedan al detalle afectado, contando lo que ya le aplicaron otros
    documentos. Una línea que no mueve saldos se controla solo por plata: un
    servicio se factura por partes, con la misma cantidad cada vez.

    Se suma lo aplicado y no se lee `cantidad_afectada`, que también acumula
    líneas que no mueven mercancía (una nota débito).

    Corre con los afectados ya bloqueados por `_agrupar_afectados`, para que dos
    aprobaciones simultáneas no cuenten las mismas unidades.
    """
    def por_afectado(detalles):
        return dict(
            detalles
            .exclude(operacion_inventario=0, operacion_remision=0)
            .values_list('documento_detalle_afectado_id')
            .annotate(total=Sum('cantidad'))
        )

    nuevas = por_afectado(
        documento.documentos_detalles_documento_rel
        .filter(documento_detalle_afectado__isnull=False)
    )
    if not nuevas:
        return
    previas = por_afectado(
        GenDocumentoDetalle.objects.filter(
            documento_detalle_afectado_id__in=list(nuevas),
            documento__estado_aprobado=True,
            documento__estado_anulado=False,
        )
    )
    for afectado_id, cantidad in nuevas.items():
        quedan = afectados[afectado_id].cantidad - previas.get(afectado_id, Decimal('0'))
        if cantidad > quedan:
            raise ValidationError(
                f'No se pueden afectar {cantidad} unidades del detalle '
                f'{afectado_id}, quedan {quedan}.'
            )


def _validar_nota_credito(documento):
    """
    Una nota crédito con documento referencia tiene que apuntar a uno del mismo
    contacto y del mismo lado (venta o compra), y no puede devolver más de lo que
    ese documento debe todavía. Sin referencia se aprueba sin afectar a nadie.

    Además, todas las notas vigentes de un documento juntas no pueden superar su
    total: la que devuelve plata (`pago`) no toca el pendiente, así que sin este
    tope se podría devolver lo mismo varias veces. El referenciado se bloquea para
    que dos notas a la vez no pasen ambas.

    El monto se compara contra `GenDocumento.pendiente` del referenciado, que es
    el mismo campo que `_asignar_cartera` llena al aprobarlo: validar por un lado
    y aplicar por otro es como se desincronizan estas dos mitades.
    """
    if documento.documento_referencia_id is None:
        return
    if documento.documento_tipo_id not in DOCUMENTO_TIPOS_NOTA_CREDITO:
        return

    referencia = GenDocumento.objects.select_for_update().get(pk=documento.documento_referencia_id)

    if not referencia.estado_aprobado or referencia.estado_anulado:
        raise ValidationError(
            f'El documento referencia {referencia.pk} no está aprobado o está anulado.'
        )
    if referencia.contacto_id != documento.contacto_id:
        raise ValidationError(
            f'El documento referencia {referencia.pk} es de otro contacto que la nota.'
        )

    clases_permitidas = DOCUMENTO_CLASES_REFERENCIA_NOTA_CREDITO[documento.documento_tipo_id]
    if referencia.documento_tipo.documento_clase_id not in clases_permitidas:
        raise ValidationError(
            f'La nota no puede afectar el documento referencia {referencia.pk} '
            f'({referencia.documento_tipo.nombre}).'
        )

    # De nuevo, porque entre guardar la nota y aprobarla la factura se pudo enviar.
    mensaje = validar_referencia_nota_ajuste(documento.documento_tipo, referencia)
    if mensaje:
        raise ValidationError(mensaje)

    devuelto = (
        GenDocumento.objects
        .filter(
            documento_referencia=referencia,
            documento_tipo_id__in=DOCUMENTO_TIPOS_NOTA_CREDITO,
            estado_aprobado=True,
            estado_anulado=False,
        )
        .exclude(pk=documento.pk)
        .aggregate(total=Sum('total'))['total']
        or Decimal('0')
    )
    if devuelto + documento.total > referencia.total:
        raise ValidationError(
            f'El documento referencia es por {referencia.total:,.2f}, ya tiene notas por '
            f'{devuelto:,.2f} y esta es por {documento.total:,.2f}.'
        )

    # El pago ya cobrado de la factura vuelve por la nota, así que no cuenta
    # contra el pendiente.
    afectar = documento.total - documento.pago
    pendiente = referencia.pendiente
    if pendiente < afectar:
        raise ValidationError(
            f'El documento referencia tiene {pendiente} pendiente y la nota '
            f'intenta afectar {afectar}.'
        )


def _validar_almacen(documento):
    """
    Una línea que mueve inventario tiene que decir en qué almacén.

    `_afectar_inventario` se salta las líneas sin almacén, así que sin esta
    regla el documento queda aprobado y la cantidad no entra ni sale de ningún
    saldo. En remisión solo se exige al item que lleva inventario: una línea
    de servicio no compromete mercancía.
    """
    sin_almacen = list(
        documento.documentos_detalles_documento_rel
        .filter(almacen__isnull=True)
        .filter(
            ~Q(operacion_inventario=0)
            | (~Q(operacion_remision=0) & Q(item__inventario=True))
        )
        .order_by('id')
        .values_list('id', flat=True)
    )
    if sin_almacen:
        detalles = ', '.join(str(pk) for pk in sin_almacen)
        raise ValidationError(
            f'Hay detalles que mueven inventario y no tienen almacén: {detalles}.'
        )


def _validar_existencias(documento, signo=1):
    """
    Un item que no admite negativos no puede quedar en rojo.

    `signo` dice en qué sentido se va a mover el documento: 1 al aprobar y -1 al
    desaprobar. Cambia por completo qué líneas hay que mirar. Al aprobar
    preocupan las salidas; al desaprobar preocupan las entradas, porque deshacer
    una entrada saca mercancía que quizá ya se vendió.

    Se revisan dos saldos distintos: `existencia` para lo que mueve inventario y
    `disponible` para lo que mueve remisión. Una salida puede caber en uno y no
    en el otro.
    """
    _validar_saldo_inventario(documento, 'operacion_inventario', 'existencia', 'existente', signo)
    _validar_saldo_inventario(documento, 'operacion_remision', 'disponible', 'disponible', signo)


def _validar_saldo_inventario(documento, campo_operacion, campo_saldo, etiqueta, signo):
    """
    `campo_operacion` acota qué líneas mueven ese saldo y `campo_saldo` cuál de
    los tres de `InvExistencia` tiene que alcanzar.

    Se agrupa por (item, almacén) en una consulta: varias líneas del mismo
    documento pueden mover el mismo item y lo que importa es la suma.
    """
    movimientos = (
        documento.documentos_detalles_documento_rel
        .filter(item__negativo=False, almacen__isnull=False)
        .exclude(**{campo_operacion: 0})
        .values('item_id', 'almacen_id')
        .annotate(cantidad_total=Sum('cantidad_operada'))
    )
    # `cantidad_operada` ya viene con signo, así que el efecto es la suma por el
    # sentido del movimiento. Lo que suma no puede dejar nada en rojo.
    restas = [m for m in movimientos if m['cantidad_total'] * signo < 0]
    if not restas:
        return

    saldos = {
        (e.item_id, e.almacen_id): e
        for e in InvExistencia.objects.filter(
            item_id__in={m['item_id'] for m in restas},
            almacen_id__in={m['almacen_id'] for m in restas},
        )
    }
    for movimiento in restas:
        existencia = saldos.get((movimiento['item_id'], movimiento['almacen_id']))
        if existencia is None:
            raise ValidationError(
                f"El item {movimiento['item_id']} no tiene existencias en el almacén "
                f"{movimiento['almacen_id']}."
            )
        saldo = getattr(existencia, campo_saldo)
        if saldo + movimiento['cantidad_total'] * signo < 0:
            raise ValidationError(
                f"El item {movimiento['item_id']} en el almacén "
                f"{movimiento['almacen_id']} supera la cantidad {etiqueta} {saldo}."
            )


def _validar_partida_doble(documento):
    """
    Un asiento descuadrado no se aprueba.

    La suma va sobre `precio`, no sobre `total`: en una línea contable el valor
    del apunte vive en `precio` y el lado en `naturaleza`, y los derivados quedan
    en cero a propósito (ver `GenDocumentoDetalle.calcular`).
    """
    if documento.documento_tipo_id not in DOCUMENTO_TIPOS_PARTIDA_DOBLE:
        return

    por_lado = {
        fila['naturaleza']: fila['valor'] or Decimal('0')
        for fila in documento.documentos_detalles_documento_rel
        .values('naturaleza')
        .annotate(valor=Sum('precio'))
    }
    debitos = por_lado.get('D', Decimal('0'))
    creditos = por_lado.get('C', Decimal('0'))
    if debitos != creditos:
        raise ValidationError(
            f'El asiento no cuadra: débitos {debitos:,.2f} contra créditos '
            f'{creditos:,.2f} (diferencia {debitos - creditos:,.2f}).'
        )


# ------------------------------------------------------ efectos de aprobar ----
#
# Cada uno deja el documento en memoria y devuelve los campos que tocó, para que
# `aprobar` haga un solo `save(update_fields=...)` al final.

def _asignar_cartera(documento):
    """
    Una factura o una compra nacen a crédito: al aprobarse quedan con saldo.

    Se resta también `afectado`, que en un documento nuevo es cero: uno migrado puede
    traer lo ya cobrado sin el documento que lo cobró, y al desaprobarlo y volverlo a
    aprobar saldría completo por cobrar.
    """
    if documento.documento_tipo.documento_clase_id not in DOCUMENTO_CLASES_CON_CARTERA:
        return []
    documento.pendiente = documento.total - (documento.afectado + documento.pago)
    return ['pendiente']


def _asignar_cuenta_por_pagar(documento):
    """
    Deja en el documento la cuenta contra la que se cruzará el egreso, sin esperar a
    que se contabilice (`contabilizar.cuenta_por_pagar`, la misma regla):

    - En una compra sale de cómo se pagó (caja, banco, crédito), que es un dato del
      documento, no de su tipo. Sin forma de pago la pone la contabilización.
    - En la seguridad social, de la configuración de aportes de su clase. Si esa
      clase no tiene cuenta no falla: queda vacía y el error sale al contabilizar.
    """
    tipo_id = documento.documento_tipo_id
    if tipo_id == contabilizar_servicio.DOCUMENTO_TIPO_SEGURIDAD_SOCIAL or (
        tipo_id in DOCUMENTO_TIPOS_CUENTA_DE_FORMA_PAGO and documento.forma_pago_id is not None
    ):
        cuenta = contabilizar_servicio.cuenta_por_pagar(documento)
        documento.cuenta_id = cuenta.pk if cuenta is not None else None
        return ['cuenta']
    return []


def _afectar_documento_referencia(documento, signo=1):
    """
    Una nota crédito descarga el saldo del documento que referencia.

    `signo` invierte el efecto para `desaprobar`: aprobar y desaprobar tienen que
    dejar los saldos como estaban, o el documento arrastra cartera fantasma.

    El referenciado se bloquea porque su pendiente lo pueden estar moviendo otra
    nota o un pago al mismo tiempo.
    """
    if documento.documento_referencia_id is None:
        return []
    if documento.documento_tipo_id not in DOCUMENTO_TIPOS_NOTA_CREDITO:
        return []

    afectar = (documento.total - documento.pago) * signo

    referencia = GenDocumento.objects.select_for_update().get(
        pk=documento.documento_referencia_id
    )
    referencia.afectado += afectar
    referencia.pendiente = referencia.total - (referencia.afectado + referencia.pago)
    referencia.save(update_fields=['afectado', 'pendiente'])

    documento.afectado += afectar
    documento.pendiente -= afectar
    return ['afectado', 'pendiente']


def aprobar(documento_id):
    """Aprueba un documento: valida estado, asigna consecutivo si falta y marca aprobado."""
    with transaction.atomic():
        # Trae el documento bloqueando la fila para evitar aprobaciones concurrentes.
        try:
            documento = GenDocumento.objects.select_for_update().get(pk=documento_id)
        except GenDocumento.DoesNotExist:
            raise NotFound('Documento no encontrado.')

        # No se puede aprobar un documento anulado ni uno ya aprobado.
        if documento.estado_anulado:
            raise ValidationError('El documento está anulado.')
        if documento.estado_aprobado:
            raise ValidationError('El documento ya está aprobado.')

        # El número que va a quedar: el que ya tiene, o el próximo de su tipo. Se
        # averigua antes de validar porque la resolución se valida contra él, y se
        # asigna después porque una validación que falla no debe gastar consecutivo.
        campos_actualizar = ['estado_aprobado']
        documento_tipo = None
        if documento.numero is None:
            documento_tipo = GenDocumentoTipo.objects.select_for_update().get(
                pk=documento.documento_tipo_id
            )
            consecutivo = documento_tipo.consecutivo
        else:
            consecutivo = documento.numero

        validar_aprobacion(documento, consecutivo)
        # El import va acá y no arriba: `depreciacion` importa servicios de
        # `general`, y desde el módulo sería circular.
        from contabilidad.servicios import depreciacion

        depreciacion.validar_saldo(documento)

        if documento_tipo is not None:
            documento.numero = consecutivo
            documento_tipo.consecutivo += 1
            documento_tipo.save(update_fields=['consecutivo'])
            campos_actualizar.append('numero')

        # Recorre los detalles y agrupa por detalle afectado cuánto se va a afectar.
        # Bloquea cada detalle afectado para que su pendiente no cambie entre validar y aplicar.
        afectados, totales_a_afectar, cantidades_a_afectar = _agrupar_afectados(documento)
        _validar_unidades_afectadas(documento, afectados)
        validar_lotes_afectados(documento)

        # Valida primero todo: si algún afectado se sobrepasa de su pendiente, corta sin aplicar nada.
        for afectado_id, total_a_afectar in totales_a_afectar.items():
            afectado = afectados[afectado_id]
            if total_a_afectar > afectado.pendiente:
                raise ValidationError(
                    f'El detalle {afectado_id} solo tiene {afectado.pendiente} pendiente '
                    f'por afectar y se intentan afectar {total_a_afectar}.'
                )

        # Validación superada: suma lo afectado a cada detalle afectado. La plata va en
        # `afectado` (el save recalcula `pendiente`) y las unidades en `cantidad_afectada`,
        # que es lo que mira una remisión para saber cuánto le queda por despachar.
        _aplicar_afectacion(afectados, totales_a_afectar, cantidades_a_afectar, signo=1)

        # Lo mismo un nivel más arriba, para las líneas que cruzan un documento
        # entero en vez de un detalle.
        documentos_afectados, totales_documento = _agrupar_documentos_afectados(documento)
        for afectado_id, total_a_afectar in totales_documento.items():
            afectado = documentos_afectados[afectado_id]
            if total_a_afectar > afectado.pendiente:
                raise ValidationError(
                    f'El documento {afectado_id} solo tiene {afectado.pendiente} '
                    f'pendiente por afectar y se intentan afectar {total_a_afectar}.'
                )
        _aplicar_afectacion_documento(documentos_afectados, totales_documento, signo=1)

        _afectar_inventario(documento, signo=1)

        campos_actualizar += _asignar_cartera(documento)
        campos_actualizar += _asignar_cuenta_por_pagar(documento)
        campos_actualizar += _afectar_documento_referencia(documento)

        # Marca el documento como aprobado (y guarda el número si se asignó arriba).
        documento.estado_aprobado = True
        documento.save(update_fields=campos_actualizar)
        # Después de guardar: el activo se recalcula desde los documentos
        # aprobados, y este ya tiene que contar.
        depreciacion.afectar_activos(documento)

        _contabilizar_automaticamente(documento)
        # Después del commit y no dentro: emitir sale a rededoc, y un documento que
        # llegara a la DIAN no se puede deshacer si la aprobación se revierte.
        transaction.on_commit(lambda: _emitir_automaticamente(documento))
    return documento


def _emitir_automaticamente(documento):
    """
    Emite el documento electrónico recién aprobado si la empresa tiene activo
    `gen_emitir_automaticamente`.

    Entran los tipos electrónicos cuya clase se emite con `emitir` (los de
    `factura_electronica.ARMADORES`: factura de venta, notas, POS, documento
    soporte y nota de ajuste). Queda fuera la nómina electrónica, que se aprueba en
    lote al generarla y tiene su propia emisión.

    Corre con la aprobación ya confirmada, así que nada de lo que pase acá la
    deshace: si la emisión falla el documento queda aprobado y se emite después a
    mano. Lo que es del documento (le falta la resolución, la caja, rededoc lo
    rechaza) `emitir` lo deja en sus errores electrónicos, donde lo lee el front;
    lo que no es del documento (la empresa no puede emitir, rededoc no responde)
    solo se registra en el log.
    """
    # El import va acá y no arriba: `factura_electronica` importa este módulo.
    from general.servicios import factura_electronica

    tipo = documento.documento_tipo
    if not tipo.electronico or tipo.documento_clase_id not in factura_electronica.ARMADORES:
        return
    # Descartado, desaprobado y vuelto a aprobar: sigue descartado.
    if documento.estado_electronico_descartado:
        return
    activo = (
        GenConfiguracion.objects.filter(pk=1)
        .values_list('gen_emitir_automaticamente', flat=True)
        .first()
    )
    if not activo:
        return

    try:
        factura_electronica.emitir([documento.pk])
    except factura_electronica.ErrorFacturaElectronica as error:
        # Esperable: la empresa no terminó el asistente o rededoc no respondió.
        logger.warning(
            'Aprobado sin emitir automáticamente el documento %s: %s', documento.pk, error.cuerpo,
        )
    except Exception:  # La aprobación ya quedó; la emisión se reintenta a mano.
        logger.exception('Aprobado sin emitir automáticamente el documento %s.', documento.pk)
    # `emitir` guarda sobre su propia copia de la fila: se refleja acá para que la
    # respuesta de aprobar diga cómo quedó el envío.
    documento.refresh_from_db(fields=[
        'electronico_id', 'estado_electronico_enviado', 'estado_electronico_error',
    ])


def _contabilizar_automaticamente(documento):
    """
    Contabiliza el documento recién aprobado si la empresa tiene activo
    `gen_contabilizar_automaticamente` y su tipo lleva contabilidad.

    Si la contabilización falla (sin periodo, periodo bloqueado, falta una cuenta,
    asiento descuadrado) el documento se queda aprobado y sin contabilizar: se
    contabiliza después a mano. `contabilizar` corre en su propio `atomic`, que
    acá es un savepoint, así que el fallo deshace solo lo suyo y no la aprobación.
    """
    activo = (
        GenConfiguracion.objects.filter(pk=1)
        .values_list('gen_contabilizar_automaticamente', flat=True)
        .first()
    )
    if not activo or not documento.documento_tipo.contabilidad:
        return

    try:
        contabilizar_servicio.contabilizar([documento.pk])
    except ValidationError as error:
        # `detail` dice qué documento es y `errores` por qué falló.
        logger.warning(
            'Aprobado sin contabilizar automáticamente. %s Causa: %s',
            error.detail['detail'],
            '; '.join(e['mensaje'] for e in error.detail['errores']),
        )
        return
    # `contabilizar` guarda sobre su propia copia de la fila: se refleja acá para
    # que la respuesta de aprobar diga que quedó contabilizado.
    documento.estado_contabilizado = True


def _agrupar_afectados(documento):
    """
    Agrupa por detalle afectado la plata y las unidades que este documento le
    aplica, bloqueando cada afectado para que su pendiente no cambie entre
    validar y aplicar.

    Varias líneas del mismo documento pueden apuntar al mismo detalle, así que lo
    que cuenta es la suma y no cada línea por separado.
    """
    afectados = {}
    totales = {}
    cantidades = {}
    for detalle in documento.documentos_detalles_documento_rel.all():
        afectado_id = detalle.documento_detalle_afectado_id
        if afectado_id is None:
            continue
        if afectado_id not in afectados:
            afectados[afectado_id] = GenDocumentoDetalle.objects.select_for_update().get(
                pk=afectado_id
            )
            totales[afectado_id] = Decimal('0')
            cantidades[afectado_id] = Decimal('0')
        totales[afectado_id] += detalle.total
        cantidades[afectado_id] += detalle.cantidad
    return afectados, totales, cantidades


def _agrupar_documentos_afectados(documento):
    """
    Agrupa por documento afectado la plata que este documento le aplica.

    Es el equivalente de `_agrupar_afectados` un nivel más arriba: una línea
    puede cruzar un detalle concreto (`documento_detalle_afectado`) o un
    documento entero (`documento_afectado`), y son casos distintos —no uno
    derivado del otro—. Acá se resuelve el segundo.

    El monto sale de `precio` y no de `total`, igual que en el sistema anterior.
    No es un detalle de estilo: estas líneas son apuntes contables
    (`tipo_registro='C'`), y en un apunte `calcular()` no corre y `total` queda
    en cero —el valor vive en `precio`—. Sumar `total` acá afectaría cada
    documento en cero sin que nada avisara.

    No se agrupan cantidades: `GenDocumento` no lleva unidades afectadas, eso
    vive en el detalle.
    """
    afectados = {}
    totales = {}
    for detalle in documento.documentos_detalles_documento_rel.all():
        afectado_id = detalle.documento_afectado_id
        if afectado_id is None:
            continue
        if afectado_id == documento.pk:
            raise ValidationError(
                f'El detalle {detalle.pk} afecta al documento {documento.pk}, '
                f'que es el documento al que pertenece.'
            )
        if afectado_id not in afectados:
            # Se bloquea por lo mismo que el detalle afectado: su pendiente lo
            # pueden estar moviendo otro documento o un pago al mismo tiempo.
            afectados[afectado_id] = GenDocumento.objects.select_for_update().get(
                pk=afectado_id
            )
            totales[afectado_id] = Decimal('0')
        totales[afectado_id] += detalle.precio
    return afectados, totales


def _aplicar_afectacion_documento(afectados, totales, signo):
    """
    Aplica (signo=1) o revierte (signo=-1) la afectación sobre los documentos.

    `pendiente` se recalcula con la misma fórmula de
    `_afectar_documento_referencia`, que es el otro punto que mueve el saldo de
    un documento afectado: si divergieran, el mismo documento quedaría con un
    pendiente distinto según quién lo tocó último.
    """
    for afectado_id, afectado in afectados.items():
        afectado.afectado += totales[afectado_id] * signo
        afectado.pendiente = afectado.total - (afectado.afectado + afectado.pago)
        afectado.save(update_fields=['afectado', 'pendiente'])


def _aplicar_afectacion(afectados, totales, cantidades, signo):
    """Aplica (signo=1) o revierte (signo=-1) la afectación sobre los detalles."""
    for afectado_id, afectado in afectados.items():
        afectado.afectado += totales[afectado_id] * signo
        afectado.cantidad_afectada += cantidades[afectado_id] * signo
        afectado.cantidad_pendiente -= cantidades[afectado_id] * signo
        afectado.save(update_fields=['afectado', 'cantidad_afectada', 'cantidad_pendiente'])


def validar_turno_abierto(documento_id):
    """
    Un documento de un turno cerrado no se deshace: el cierre ya lo contó en el
    arqueo. Se corrige con otro documento, que no es de ese turno.

    Bloquea el turno, y por eso va **antes** de bloquear el documento (orden de
    bloqueo de `venta/servicios/turno.py`): así no se deshace mientras se cierra.
    El turno de un documento no cambia, así que leerlo sin bloquear es seguro.
    """
    datos = (
        GenDocumento.objects.filter(pk=documento_id, turno__isnull=False)
        .values('turno_id', 'documento_tipo__documento_clase_id')
        .first()
    )
    if datos is None:
        return
    if not VenTurno.objects.select_for_update().get(pk=datos['turno_id']).estado_cerrado:
        return
    if datos['documento_tipo__documento_clase_id'] == DOCUMENTO_CLASE_FACTURA_POS:
        raise ValidationError(
            'La factura es de un turno cerrado: corríjala con una devolución POS, o con una '
            'nota de ajuste POS si ya fue enviada electrónicamente.'
        )
    raise ValidationError('La nota es de un turno cerrado.')


def desaprobar(documento_id):
    """Desaprueba un documento: valida estado y quita el aprobado (conserva el número)."""
    with transaction.atomic():
        validar_turno_abierto(documento_id)
        try:
            documento = GenDocumento.objects.select_for_update().get(pk=documento_id)
        except GenDocumento.DoesNotExist:
            raise NotFound('Documento no encontrado.')
        if not documento.estado_aprobado:
            raise ValidationError('El documento no está aprobado.')
        if documento.estado_anulado:
            raise ValidationError('El documento está anulado.')
        if documento.estado_contabilizado:
            raise ValidationError('El documento está contabilizado.')
        # `estado_electronico` cubre la validada por fuera de torio. `cue` no: una
        # compra creada desde la recepción trae ahí el CUFE del proveedor.
        if documento.estado_electronico_enviado or documento.estado_electronico:
            raise ValidationError('El documento ya fue enviado electrónicamente.')
        if (documento.documento_tipo.documento_clase_id
                not in DOCUMENTO_CLASES_QUE_PERMITEN_DESAPROBAR):
            raise ValidationError('El documento no permite desaprobación.')
        # Una nómina ya reportada en una nómina electrónica: desaprobarla dejaría
        # la electrónica con un pago que ya no existe. Hay que desgenerarla antes.
        if (documento.documento_tipo.documento_clase_id == DOCUMENTO_CLASE_NOMINA
                and documento.documento_referencia_id is not None):
            raise ValidationError(
                'La nómina está en una nómina electrónica: desgenérela antes de desaprobar.'
            )
        # Un documento que otro ya cruzó no se desaprueba. Una factura cobrada volvería
        # a quedar editable, con un total que podría no cubrir lo ya cobrado, y una
        # remisión facturada devolvería dos veces lo que la factura ya sacó de
        # `remision`. Primero se deshace el documento que lo cruzó.
        _validar_sin_afectar(documento)

        # Deshacer una entrada saca mercancía que quizá ya se despachó: se valida
        # antes de mover nada.
        _validar_existencias(documento, signo=-1)

        # Revierte exactamente lo que hizo `aprobar`: si algo queda sin deshacer, el
        # documento arrastra cartera o unidades afectadas que ya no corresponden.
        afectados, totales_a_afectar, cantidades_a_afectar = _agrupar_afectados(documento)
        _aplicar_afectacion(afectados, totales_a_afectar, cantidades_a_afectar, signo=-1)

        documentos_afectados, totales_documento = _agrupar_documentos_afectados(documento)
        _aplicar_afectacion_documento(documentos_afectados, totales_documento, signo=-1)

        _afectar_inventario(documento, signo=-1)

        campos_actualizar = ['estado_aprobado']
        campos_actualizar += _afectar_documento_referencia(documento, signo=-1)
        campos_actualizar += _quitar_cartera(documento)

        # Quita el estado aprobado (conserva el número ya asignado).
        documento.estado_aprobado = False
        documento.save(update_fields=campos_actualizar)
        # Después de guardar: sin aprobar, sus líneas ya no cuentan en el activo.
        from contabilidad.servicios import depreciacion

        depreciacion.afectar_activos(documento)
    return documento


def _afectar_inventario(documento, signo):
    """
    Mueve los saldos de inventario del documento: `InvExistencia` por almacén y
    los acumulados del propio `GenItem`.

    `signo` invierte el movimiento para `desaprobar`. Lo que NO se revierte es el
    costo promedio: es un promedio ponderado y no tiene inversa —al desaprobar no
    se sabe con qué existencia se promedió—, así que desaprobar una compra deja
    el costo donde quedó. Es una limitación conocida, no un olvido.

    `cantidad_operada` ya trae el signo del movimiento (negativo si sale), así que
    acá siempre se suma.
    """
    detalles = list(
        documento.documentos_detalles_documento_rel
        .filter(almacen__isnull=False, item__isnull=False)
        .select_related('documento_detalle_afectado__documento')
        .prefetch_related('documentos_detalles_lotes_documento_detalle_rel')
    )
    if not detalles:
        return

    es_remision = documento.documento_tipo_id in DOCUMENTO_TIPOS_REMISION
    # El costo solo se toca al aprobar. Al revertir no se recalcula el promedio
    # —es ponderado y no tiene inversa si hubo movimientos en el medio— ni se
    # vuelve a congelar el costo del detalle, que ya quedó con el de ese día.
    aprueba = signo == 1
    promedia_costo = aprueba and documento.documento_tipo_id in DOCUMENTO_TIPOS_QUE_PROMEDIAN_COSTO
    congela_costo = aprueba and documento.documento_tipo_id in DOCUMENTO_TIPOS_QUE_CONGELAN_COSTO

    for detalle in detalles:
        if es_remision:
            if detalle.operacion_remision != 0:
                _mover_remision(detalle, signo)
            continue
        if detalle.operacion_inventario == 0:
            continue
        _mover_inventario(detalle, signo, promedia_costo, congela_costo)

    # Al final: se apoya en que los items ya están bloqueados.
    mover_lotes(detalles, signo, es_remision, _descarga_remision)


def _saldo_bloqueado(detalle):
    """
    El saldo de (item, almacén), bloqueado y creado si no existe.

    Se bloquea porque dos aprobaciones del mismo item corren en paralelo y ambas
    leerían el mismo saldo antes de escribirlo.
    """
    existencia, _ = InvExistencia.objects.get_or_create(
        item_id=detalle.item_id, almacen_id=detalle.almacen_id,
    )
    return InvExistencia.objects.select_for_update().get(pk=existencia.pk)


def _descarga_remision(detalle):
    """La línea saca mercancía que ya había comprometido una remisión."""
    afectado = detalle.documento_detalle_afectado
    return (
        afectado is not None
        and afectado.documento.documento_tipo_id == DOCUMENTO_TIPO_REMISION
    )


def _mover_inventario(detalle, signo, promedia_costo, congela_costo):
    """
    Una salida que descarga una remisión ya despachada no vuelve a tocar
    `disponible`: esa cantidad salió de disponible cuando se hizo la remisión.
    """
    cantidad = detalle.cantidad_operada * signo
    descarga_remision = _descarga_remision(detalle)

    existencia = _saldo_bloqueado(detalle)
    existencia.existencia += cantidad
    if descarga_remision:
        existencia.remision += cantidad
    else:
        existencia.disponible += cantidad
    existencia.save(update_fields=['existencia', 'remision', 'disponible'])

    item = GenItem.objects.select_for_update().get(pk=detalle.item_id)
    existencia_anterior = item.existencia
    costo_promedio_anterior = item.costo_promedio

    item.existencia += cantidad
    if descarga_remision:
        item.remision += cantidad
    else:
        item.disponible += cantidad

    campos_item = ['existencia', 'remision', 'disponible']
    if promedia_costo:
        promedio = _costo_promedio(
            existencia_anterior, costo_promedio_anterior, cantidad, detalle.precio,
            item.existencia,
        )
        if promedio is not None:
            item.costo_promedio = promedio
        item.costo_total = redondear_moneda(item.costo_promedio * item.existencia)
        campos_item += ['costo_promedio', 'costo_total']
    item.save(update_fields=campos_item)

    if congela_costo:
        detalle.costo = item.costo_promedio
        detalle.save(update_fields=['costo'])


def _costo_promedio(existencia_anterior, costo_anterior, cantidad, precio, existencia):
    """
    Promedio ponderado entre lo que había y lo que entra.

    Con existencia final en cero o negativa no se promedia: dividir por ahí da un
    costo sin sentido, y el anterior es la mejor aproximación que queda.
    """
    if existencia <= 0:
        return None
    return (
        (existencia_anterior * costo_anterior) + (cantidad * precio)
    ) / existencia


def _mover_remision(detalle, signo):
    """
    Una remisión compromete mercancía sin sacarla: sube `remision` y baja
    `disponible`, y `existencia` no se toca hasta que se facture. Su devolución
    hace lo contrario.

    Los dos saldos salen de `cantidad_operada`, que trae el signo del tipo
    (negativo en la remisión, positivo en la devolución): lo que entra en uno
    sale del otro.
    """
    existencia = _saldo_bloqueado(detalle)
    existencia.remision -= detalle.cantidad_operada * signo
    existencia.disponible += detalle.cantidad_operada * signo
    existencia.save(update_fields=['remision', 'disponible'])

    item = GenItem.objects.select_for_update().get(pk=detalle.item_id)
    item.remision -= detalle.cantidad_operada * signo
    item.disponible += detalle.cantidad_operada * signo
    item.save(update_fields=['remision', 'disponible'])


def _quitar_cartera(documento):
    """Un documento sin aprobar no debe cobrarse: deja de tener saldo pendiente."""
    if documento.documento_tipo.documento_clase_id not in DOCUMENTO_CLASES_CON_CARTERA:
        return []
    documento.pendiente = Decimal('0')
    return ['pendiente']


# ------------------------------------------------------------------ anular ----
#
# Anular deja un documento aprobado sin valor, pero sin borrarlo: conserva su
# número —el consecutivo ya se gastó y el hueco tendría que explicarse— y su
# aprobado. Antes de poner nada en cero revierte lo que hizo `aprobar` con las
# mismas funciones que usa `desaprobar`: si anular tuviera su propia reversión,
# las dos terminarían dejando saldos distintos.

_CAMPOS_EN_CERO_DOCUMENTO = (
    'subtotal', 'total', 'total_bruto', 'base_impuesto', 'descuento', 'impuesto',
    'impuesto_operado', 'impuesto_retencion', 'pendiente', 'salario',
    'base_cotizacion', 'base_prestacion', 'deduccion', 'devengado',
    'debito', 'credito', 'cantidad_total', 'base_prestacion_vacacion',
    'provision_cesantia', 'provision_interes', 'provision_prima', 'provision_vacacion',
)

# `operacion_*` y `cantidad_operada` van en cero para que el detalle deje de
# contar como movimiento; `pendiente` y `cantidad_pendiente` porque se derivan de
# valores que acá quedan en cero y `QuerySet.update()` no pasa por `save()`.
_CAMPOS_EN_CERO_DETALLE = (
    'cantidad', 'cantidad_operada', 'cantidad_pendiente', 'operacion_inventario',
    'operacion_remision', 'precio', 'porcentaje_descuento', 'descuento', 'subtotal',
    'impuesto', 'impuesto_operado', 'impuesto_retencion', 'base_impuesto',
    'base_cotizacion', 'base_prestacion', 'deduccion', 'devengado', 'total',
    'total_bruto', 'pago', 'pendiente',
)

_CAMPOS_EN_CERO_IMPUESTO = ('base', 'total', 'total_operado')


def _validar_sin_afectar(documento):
    """
    Un documento que otro vigente ya cruzó no se anula ni se desaprueba: ese otro
    quedaría descargando un saldo que dejó de existir.

    Se pregunta por los documentos que lo afectan y no por `GenDocumento.afectado`,
    porque una nota crédito se afecta a sí misma al aprobarse
    (`_afectar_documento_referencia`) y ese saldo no es de nadie más. Se miran los
    tres caminos por los que `aprobar` escribe sobre otro documento.
    """
    afectante_id = (
        GenDocumentoDetalle.objects
        .filter(
            Q(documento_afectado=documento)
            | Q(documento_detalle_afectado__documento=documento)
        )
        .filter(documento__estado_aprobado=True, documento__estado_anulado=False)
        .values_list('documento_id', flat=True)
        .first()
    )
    if afectante_id is None:
        afectante_id = (
            GenDocumento.objects
            .filter(
                documento_referencia=documento,
                documento_tipo_id__in=DOCUMENTO_TIPOS_NOTA_CREDITO,
                estado_aprobado=True,
                estado_anulado=False,
            )
            .values_list('id', flat=True)
            .first()
        )
    if afectante_id is not None:
        raise ValidationError(
            f'El documento está afectado por el documento {afectante_id}.'
        )


def descartar_electronico(documento_id):
    """
    Marca un documento como descartado para la emisión electrónica: deja de estar
    por emitir y `factura_electronica.emitir` lo rechaza. No tiene reverso.
    """
    with transaction.atomic():
        try:
            documento = (
                GenDocumento.objects.select_for_update(of=('self',))
                .select_related('documento_tipo').get(pk=documento_id)
            )
        except GenDocumento.DoesNotExist:
            raise NotFound('Documento no encontrado.')
        if not documento.documento_tipo.electronico:
            raise ValidationError('El documento no es electrónico.')
        if documento.estado_anulado:
            raise ValidationError('El documento está anulado.')
        if not documento.estado_aprobado:
            raise ValidationError('El documento no está aprobado.')
        if documento.estado_electronico_enviado or documento.estado_electronico:
            raise ValidationError('El documento ya fue enviado electrónicamente.')
        if documento.estado_electronico_descartado:
            raise ValidationError('El documento ya está descartado.')
        documento.estado_electronico_descartado = True
        documento.save(update_fields=['estado_electronico_descartado'])
    return documento


def anular(documento_id):
    """Anula un documento aprobado: revierte sus efectos y deja sus valores en cero."""
    with transaction.atomic():
        validar_turno_abierto(documento_id)
        try:
            documento = GenDocumento.objects.select_for_update().get(pk=documento_id)
        except GenDocumento.DoesNotExist:
            raise NotFound('Documento no encontrado.')
        if documento.estado_anulado:
            raise ValidationError('El documento ya está anulado.')
        if not documento.estado_aprobado:
            raise ValidationError('El documento no está aprobado.')
        # Sus movimientos seguirían en el mayor con el documento en cero: primero
        # se descontabiliza.
        if documento.estado_contabilizado:
            raise ValidationError('El documento está contabilizado.')
        # `estado_electronico` cubre la validada por fuera de torio. `cue` no: una
        # compra creada desde la recepción trae ahí el CUFE del proveedor.
        if documento.estado_electronico_enviado or documento.estado_electronico:
            raise ValidationError('El documento ya fue enviado electrónicamente.')

        _validar_sin_afectar(documento)
        # Un pago vigente sobre un documento en cero es plata que no se sabe a qué
        # se aplicó: se anula primero, con su propio rastro.
        if documento.documentos_pagos_documento.filter(estado_anulado=False).exists():
            raise ValidationError('El documento tiene pagos sin anular: anúlelos primero.')
        # Anular una entrada saca mercancía que quizá ya se despachó.
        _validar_existencias(documento, signo=-1)

        afectados, totales_a_afectar, cantidades_a_afectar = _agrupar_afectados(documento)
        _aplicar_afectacion(afectados, totales_a_afectar, cantidades_a_afectar, signo=-1)

        documentos_afectados, totales_documento = _agrupar_documentos_afectados(documento)
        _aplicar_afectacion_documento(documentos_afectados, totales_documento, signo=-1)

        _afectar_inventario(documento, signo=-1)

        # Antes de poner el total en cero: la nota devuelve `total - pago`.
        campos_actualizar = ['estado_anulado', *_CAMPOS_EN_CERO_DOCUMENTO]
        campos_actualizar += _afectar_documento_referencia(documento, signo=-1)

        GenDocumentoImpuesto.objects.filter(
            documento_detalle__documento=documento
        ).update(**dict.fromkeys(_CAMPOS_EN_CERO_IMPUESTO, 0))
        documento.documentos_detalles_documento_rel.update(
            **dict.fromkeys(_CAMPOS_EN_CERO_DETALLE, 0)
        )
        anular_lotes(documento)
        # Una nómina electrónica anulada nunca va a la DIAN (sin enviar es
        # requisito): queda como registro del consecutivo gastado y suelta sus
        # nóminas, que se reportan en la siguiente que se genere.
        if documento.documento_tipo.documento_clase_id == DOCUMENTO_CLASE_NOMINA_ELECTRONICA:
            GenDocumento.objects.filter(documento_referencia=documento).update(documento_referencia=None)

        for campo in _CAMPOS_EN_CERO_DOCUMENTO:
            setattr(documento, campo, Decimal('0'))
        documento.estado_anulado = True
        documento.save(update_fields=set(campos_actualizar))
        # Después de guardar: anulado, lo que depreció vuelve al activo.
        from contabilidad.servicios import depreciacion

        depreciacion.afectar_activos(documento)
        # Una compra de una factura recibida no toca rededoc al anularse: la
        # marca de compra se quita a mano (`documento-desvincular-compra/`).
    return documento


# ------------------------------------------------------------------ clonar ----

# Qué NO se copia al clonar un documento. Son los campos que identifican al
# documento (`numero`, `fecha_validacion`), los que describen su ciclo de vida
# (`estado_*`) y los de la factura electrónica (`cue`, `qr`, `evento_*`): el
# clon nace sin numerar, sin aprobar y sin nada de la DIAN. Tampoco los saldos de
# cartera (`pago`, `afectado`, `pendiente`): son de lo que se le cobró al origen. `fecha` y
# `fecha_contable` se excluyen y las fija quien clona, porque el periodo del
# documento nuevo no es el del que salió.
_EXCLUIR_DOCUMENTO = {
    'id', 'numero', 'fecha', 'fecha_contable', 'fecha_validacion',
    'documento_tipo', 'documento_referencia',
    'pago', 'afectado', 'pendiente',
    'cue', 'qr', 'referencia_cue', 'referencia_numero', 'referencia_prefijo',
    'electronico_id', 'electronico_recepcion_id',
    'evento_documento', 'evento_recepcion', 'evento_aceptacion',
    'estado_aprobado', 'estado_anulado', 'estado_contabilizado',
    'estado_electronico', 'estado_electronico_enviado',
    'estado_electronico_notificado', 'estado_electronico_evento',
    'estado_electronico_descartado',
}
_EXCLUIR_DETALLE = {'id', 'documento', 'documento_detalle_afectado'}
_EXCLUIR_IMPUESTO = {'id', 'documento_detalle'}


def _clonar(instancia, excluir, overrides):
    """Construye una copia sin guardar, omitiendo `excluir` y aplicando `overrides`."""
    datos = {
        campo.attname: getattr(instancia, campo.attname)
        for campo in instancia._meta.concrete_fields
        if not campo.primary_key and campo.name not in excluir
    }
    datos.update(overrides)
    return type(instancia)(**datos)


def generar_recurrente(
    documento_tipo_destino_id, anio, mes, *, validar_fechas,
    documento_ids=None, documento_tipo_origen_id=None,
):
    """
    Saca un documento nuevo de cada plantilla recurrente, con el tipo de destino
    que se pida, para el periodo `anio`/`mes`.

    Las plantillas se eligen por `documento_tipo_origen_id`, por `documento_ids`, o
    por los dos: con el tipo se toman todas las de ese tipo, y los ids acotan esa
    selección. Uno de los dos tiene que venir.

    Hay dos caminos según el tipo de la plantilla:

    - **Contrato de servicio (34)**: no se copia tal cual. Sus detalles se recortan
      a la ventana del periodo y se les recalculan horas, diurnas, nocturnas y días
      contando el calendario real con sus festivos. Un contrato sin ningún detalle
      vigente en el periodo se salta.
    - **Factura recurrente (16 y 32)**: se copia entera —mismas cantidades, mismos
      precios, mismos impuestos— y solo se mueven las fechas.

    Con `validar_fechas` la fecha de la plantilla marca hasta dónde ya se generó: se
    toma la que tenga fecha hasta el último día de `anio`/`mes`, y la que genera
    avanza al primer día del mes siguiente, así que volver a pedir el mismo periodo
    ya no la toma. Es lo único que se le toca a la plantilla. Sin `validar_fechas`
    se generan todas las seleccionadas sin mirar su fecha y la plantilla no se
    toca; el contrato igual se recorta a `anio`/`mes`.

    El documento nuevo nace sin numerar y sin aprobar, y no apunta a la plantilla:
    ni `documento_referencia` en el encabezado ni `documento_detalle_afectado` en
    los detalles.

    La fecha difiere según el camino: el contrato genera al cierre del periodo (último día de `anio`/`mes`)
    y la factura recurrente se emite hoy, con su vencimiento a los días del plazo
    de pago del origen. Todo va en una transacción: si un documento falla, no se
    crea ninguno.
    """
    # Ventana del periodo: los detalles generados viven dentro de este mes.
    primer_dia = date(anio, mes, 1)
    fecha = date(anio, mes, calendar.monthrange(anio, mes)[1])
    fecha_origen = date(anio + mes // 12, mes % 12 + 1, 1)

    def acotar_al_periodo(detalle):
        """
        Recorta `[fecha_desde, fecha_hasta]` del detalle origen a la ventana del mes.

        Retorna `None` si el rango no se solapa con el periodo (el detalle no se
        genera). Aborta si al detalle le falta alguna de las dos fechas.
        """
        if detalle.fecha_desde is None or detalle.fecha_hasta is None:
            raise ValidationError({
                'detail': (
                    f'El detalle {detalle.id} del documento {detalle.documento_id} '
                    f'no tiene fecha desde y fecha hasta.'
                )
            })
        if detalle.fecha_desde > fecha or detalle.fecha_hasta < primer_dia:
            return None
        return (
            max(detalle.fecha_desde, primer_dia),
            min(detalle.fecha_hasta, fecha),
        )

    festivos = set(
        GenFestivo.objects
        .filter(fecha__range=(primer_dia, fecha))
        .values_list('fecha', flat=True)
    )

    def calcular_horas(detalle, fecha_desde, fecha_hasta):
        """
        Recalcula horas/diurnas/nocturnas y días del detalle para su rango acotado,
        contando día a día el calendario real del periodo.

        Un día cuenta si es festivo y el detalle marca `festivo`, o si no es festivo
        y su día de la semana está marcado. En un festivo manda el flag `festivo`:
        un lunes festivo con `festivo=False` no cuenta aunque `lunes` esté marcado.
        """
        if detalle.hora_desde is None or detalle.hora_hasta is None:
            raise ValidationError({
                'detail': (
                    f'El detalle {detalle.id} del documento {detalle.documento_id} '
                    f'no tiene hora desde y hora hasta.'
                )
            })

        diurnas_dia, nocturnas_dia = LiquidadorSupervigilancia.particionar_horas(
            detalle.hora_desde, detalle.hora_hasta,
        )
        # Indexado por date.weekday(): 0=lunes ... 6=domingo.
        dias_semana = (
            detalle.lunes, detalle.martes, detalle.miercoles, detalle.jueves,
            detalle.viernes, detalle.sabado, detalle.domingo,
        )

        dias = 0
        dia = fecha_desde
        while dia <= fecha_hasta:
            if dia in festivos:
                aplica = detalle.festivo
            else:
                aplica = dias_semana[dia.weekday()]
            if aplica:
                dias += 1
            dia += timedelta(days=1)

        centavos = Decimal('0.01')
        horas_diurnas = (diurnas_dia * dias).quantize(centavos)
        horas_nocturnas = (nocturnas_dia * dias).quantize(centavos)
        return {
            'dias': dias,
            'horas': horas_diurnas + horas_nocturnas,
            'horas_diurnas': horas_diurnas,
            'horas_nocturnas': horas_nocturnas,
        }

    if not documento_ids and not documento_tipo_origen_id:
        raise ValidationError(
            {'detail': 'Debe enviar documento_tipo_origen o documento_ids.'}
        )

    # Pedir un tipo que no es recurrente no devolvería nada y el error saldría más
    # abajo hablando de documentos, no del tipo: se ataja acá.
    if (
        documento_tipo_origen_id is not None
        and documento_tipo_origen_id not in DOCUMENTO_TIPOS_RECURRENTES
    ):
        raise ValidationError({
            'detail': (
                f'El tipo {documento_tipo_origen_id} no es recurrente. '
                f'Solo se generan desde los tipos {DOCUMENTO_TIPOS_RECURRENTES}.'
            ),
        })

    qs = GenDocumento.objects.all()
    if documento_tipo_origen_id is not None:
        qs = qs.filter(documento_tipo_id=documento_tipo_origen_id)
    if documento_ids:
        qs = qs.filter(id__in=documento_ids)

    tipo_destino = GenDocumentoTipo.objects.get(pk=documento_tipo_destino_id)

    generados = []
    with transaction.atomic():
        # Las plantillas se leen bloqueadas: la fecha de cada una es lo que dice si
        # el periodo ya se generó, y sin bloqueo dos corridas a la vez (un doble
        # clic) la leerían igual y generarían las dos. Con él, la segunda espera y
        # ve la fecha ya avanzada. `of=('self',)` para no bloquear el plazo de pago.
        documentos = list(
            qs
            .select_related('plazo_pago')
            .select_for_update(of=('self',))
            .prefetch_related(
                # El orden de los detalles es el de la factura impresa, así que se
                # clonan ascendente. `GenDocumentoDetalle.Meta.ordering` es `-id`, que
                # dejaría el documento nuevo con las líneas al revés.
                Prefetch(
                    'documentos_detalles_documento_rel',
                    queryset=GenDocumentoDetalle.objects.order_by('id').prefetch_related(
                        Prefetch(
                            'documentos_impuestos_documento_detalle_rel',
                            queryset=GenDocumentoImpuesto.objects.order_by('id'),
                        ),
                    ),
                ),
            )
            .order_by('id')
        )

        if documento_ids:
            encontrados = {documento.id for documento in documentos}
            faltantes = [str(id_) for id_ in documento_ids if id_ not in encontrados]
            if faltantes:
                raise NotFound(f'No existen los documentos: {", ".join(faltantes)}.')

        if not documentos:
            raise ValidationError({'detail': 'No hay documentos para generar.'})

        no_recurrentes = [
            str(documento.id)
            for documento in documentos
            if documento.documento_tipo_id not in DOCUMENTO_TIPOS_RECURRENTES
        ]
        if no_recurrentes:
            raise ValidationError({
                'detail': (
                    f'Los documentos {", ".join(no_recurrentes)} no son recurrentes. '
                    f'Solo se generan desde los tipos {DOCUMENTO_TIPOS_RECURRENTES}.'
                ),
            })

        for origen in documentos:
            # Una plantilla fechada después del periodo es una que otra corrida ya
            # avanzó: no se vuelve a generar. `fecha` es opcional en el documento, y
            # una plantilla sin ella nunca se ha generado. Sin `validar_fechas` se
            # genera igual.
            if validar_fechas and origen.fecha is not None and origen.fecha > fecha:
                continue

            if origen.documento_tipo_id == DOCUMENTO_TIPO_CONTRATO_SERVICIO:
                # Solo los detalles cuyo rango se solapa con el periodo, ya acotados a él.
                detalles = []
                for detalle in origen.documentos_detalles_documento_rel.all():
                    rango = acotar_al_periodo(detalle)
                    if rango is not None:
                        detalles.append((detalle, rango))

                # Sin detalles vigentes en el periodo no se genera el documento.
                if not detalles:
                    continue

                nuevo = _clonar(origen, _EXCLUIR_DOCUMENTO, {
                    'documento_tipo_id': documento_tipo_destino_id,
                    'fecha': fecha,
                    'fecha_contable': fecha,
                })
                nuevo.save()
                for detalle, (fecha_desde, fecha_hasta) in detalles:
                    nuevo_detalle = _clonar(detalle, _EXCLUIR_DETALLE, {
                        'documento_id': nuevo.id,
                        'fecha_desde': fecha_desde,
                        'fecha_hasta': fecha_hasta,
                        **calcular_horas(detalle, fecha_desde, fecha_hasta),
                    })
                    nuevo_detalle.save()
                    for impuesto in detalle.documentos_impuestos_documento_detalle_rel.all():
                        _clonar(impuesto, _EXCLUIR_IMPUESTO, {
                            'documento_detalle_id': nuevo_detalle.id,
                        }).save()
            else:
                # La factura recurrente se emite hoy, no al cierre del periodo: es
                # una factura de verdad y su fecha es la del día en que se saca.
                # `anio`/`mes` solo deciden qué plantillas se toman.
                hoy = timezone.localdate()
                # El plazo es opcional en el documento; sin él el clon vence el mismo día.
                dias_plazo = origen.plazo_pago.dias if origen.plazo_pago_id else 0
                nuevo = _clonar(origen, _EXCLUIR_DOCUMENTO, {
                    'documento_tipo_id': documento_tipo_destino_id,
                    # La resolución la manda el tipo de destino: la del origen es de
                    # otro tipo y numeraría el documento nuevo contra el rango equivocado.
                    'resolucion_id': tipo_destino.resolucion_id,
                    'fecha': hoy,
                    'fecha_contable': hoy,
                    'fecha_vence': hoy + timedelta(days=dias_plazo),
                })
                nuevo.save()
                for detalle in origen.documentos_detalles_documento_rel.all():
                    nuevo_detalle = _clonar(detalle, _EXCLUIR_DETALLE, {
                        'documento_id': nuevo.id,
                    })
                    nuevo_detalle.save()
                    for impuesto in detalle.documentos_impuestos_documento_detalle_rel.all():
                        _clonar(impuesto, _EXCLUIR_IMPUESTO, {
                            'documento_detalle_id': nuevo_detalle.id,
                        }).save()

            nuevo.recalcular_totales()
            nuevo.save()
            generados.append(nuevo)

            # La plantilla avanza al mes siguiente: queda marcada como generada para
            # este periodo y lista para la próxima corrida. Sin `validar_fechas` la
            # fecha no se usó, así que tampoco se mueve.
            if validar_fechas:
                origen.fecha = fecha_origen
                origen.save(update_fields=['fecha'])

    if not generados:
        raise ValidationError(
            {'detail': 'No hay documentos pendientes por generar en el periodo.'}
        )

    return generados


# ------------------------------------------- correcciones sobre un aprobado ----
#
# Aprobar deja el documento inmutable (`GenDocumento.es_mutable`) y el `PATCH` lo
# rechaza completo. Estas dos funciones son las únicas puertas para corregir un
# aprobado, cada una con sus campos y su propio punto de no retorno.

CAMPOS_ACTUALIZAR_ELECTRONICO = (
    'numero', 'resolucion', 'fecha', 'fecha_vence', 'documento_concepto_correccion',
)


def actualizar_electronico(documento_id, datos):
    """
    Corrige el número, la resolución, la fecha, el vencimiento o el concepto de
    corrección de un documento.

    Son los datos con los que el documento viaja a la DIAN, así que se pueden
    corregir aunque esté aprobado, pero no después de enviado. Tampoco
    contabilizado: sus movimientos ya llevan ese número y esa fecha. De un
    anulado solo la fecha, y `fecha_contable` queda igual a ella.

    `datos` trae solo lo que cambia. El consecutivo del tipo no se mueve: acá se
    corrige un documento, no la secuencia.
    """
    with transaction.atomic():
        try:
            documento = GenDocumento.objects.select_for_update().get(pk=documento_id)
        except GenDocumento.DoesNotExist:
            raise NotFound('Documento no encontrado.')
        if documento.estado_contabilizado:
            raise ValidationError('El documento está contabilizado.')
        if documento.estado_electronico_enviado:
            raise ValidationError('El documento ya fue enviado electrónicamente.')

        # De un anulado solo se corrige la fecha (una mal digitada no deja
        # contabilizarlo: su periodo no existe), y la contable va siempre con
        # ella. Nunca va a la DIAN ni tiene saldo: las reglas de resolución y
        # vencimiento no aplican.
        if documento.estado_anulado:
            if set(datos) != {'fecha'}:
                raise ValidationError('El documento está anulado: solo se corrige su fecha.')
            documento.fecha = documento.fecha_contable = datos['fecha']
            documento.save(update_fields=['fecha', 'fecha_contable'])
            return documento

        campos = [campo for campo in CAMPOS_ACTUALIZAR_ELECTRONICO if campo in datos]
        # `fecha_contable` sigue a `fecha` mientras nadie las haya separado, igual
        # que al guardar por la API (`GenDocumentoSerializer._seguir_fecha`).
        if 'fecha' in datos and documento.fecha_contable in (None, documento.fecha):
            documento.fecha_contable = datos['fecha']
            campos.append('fecha_contable')
        for campo in CAMPOS_ACTUALIZAR_ELECTRONICO:
            if campo in datos:
                setattr(documento, campo, datos[campo])

        if (documento.fecha and documento.fecha_vence
                and documento.fecha_vence < documento.fecha):
            raise ValidationError('La fecha de vencimiento no puede ser anterior a la fecha.')

        # Las mismas reglas que al guardar por la API
        # (`GenDocumentoSerializer._validar_concepto_correccion`).
        if 'documento_concepto_correccion' in datos:
            concepto = documento.documento_concepto_correccion
            clase_id = documento.documento_tipo.documento_clase_id
            if concepto is None:
                if clase_id in CONCEPTO_CORRECCION_OBLIGATORIO:
                    raise ValidationError(CONCEPTO_CORRECCION_OBLIGATORIO[clase_id])
            elif concepto.documento_clase_id != clase_id:
                raise ValidationError(
                    'El concepto de corrección no corresponde a este tipo de documento.'
                )

        if documento.numero is not None:
            _validar_numeracion(documento, documento.numero)
            # El mismo número en otra resolución es otro documento: cada una tiene
            # su prefijo.
            repetido = GenDocumento.objects.filter(
                documento_tipo_id=documento.documento_tipo_id,
                resolucion_id=documento.resolucion_id,
                numero=documento.numero,
            ).exclude(pk=documento.pk).exists()
            if repetido:
                raise ValidationError(
                    f'Ya existe otro documento de este tipo con el número {documento.numero}.'
                )

        documento.save(update_fields=campos)
        return documento


class DetallesInvalidos(Exception):
    """
    Detalles pedidos que no se pueden corregir. Lleva `errores`, uno por problema,
    con la posición del detalle en la petición.

    No es un `ValidationError` porque DRF convierte todo su contenido a texto, y
    el `indice` y el `id` tienen que salir como números.
    """

    def __init__(self, mensaje, errores):
        super().__init__(mensaje)
        self.errores = errores


def actualizar_contabilidad(documento_id, datos):
    """
    Corrige la sede del documento y el centro de costo de sus detalles.

    Son los datos que `contabilizar` copia a los movimientos y ninguno viaja a la
    DIAN: se pueden corregir aprobado y enviado, pero no contabilizado, porque el
    documento quedaría distinto de su contabilidad.

    `datos` trae `sede` y `detalles` (`[{'id', 'centro_costo', 'contacto', 'base'}]`),
    todo opcional salvo el `id` de cada detalle. Un detalle que no es del documento
    o que no se puede corregir corta todo sin cambiar nada, con `DetallesInvalidos`.

    `contacto` y `base` siguen a la cuenta del detalle, como al contabilizar: lo
    que la cuenta exige no puede quedar vacío, y lo que no exige no se acepta
    —`contabilizar` lo descartaría y el usuario creería haberlo corregido—. Por
    eso solo van donde se sabe qué cuenta es: en una línea de cuenta (`C`), la
    del detalle; en una de nómina (`N`), la que le da al concepto `HumConceptoCuenta`
    según el tipo de costo del contrato, igual que `_movimientos_nomina`. En las
    demás la cuenta sale de otro lado, y en un recibo o un egreso el contacto es
    el de la cartera.

    Por lo mismo el `centro_costo` no se acepta en nómina ni seguridad social
    (`N`, `S`): al contabilizar se toma el del contrato y no el del detalle.
    """
    with transaction.atomic():
        try:
            documento = GenDocumento.objects.select_for_update().get(pk=documento_id)
        except GenDocumento.DoesNotExist:
            raise NotFound('Documento no encontrado.')
        if documento.estado_anulado:
            raise ValidationError('El documento está anulado.')
        if documento.estado_contabilizado:
            raise ValidationError('El documento está contabilizado.')

        pedidos = datos.get('detalles', [])
        detalles = {
            detalle.pk: detalle
            for detalle in GenDocumentoDetalle.objects.select_for_update(of=('self',)).select_related('cuenta', 'concepto').filter(
                documento_id=documento.pk, pk__in=[pedido['id'] for pedido in pedidos],
            )
        }
        errores = [
            {'indice': indice, 'id': pedido['id'],
             'mensaje': 'El detalle no pertenece al documento.'}
            for indice, pedido in enumerate(pedidos)
            if pedido['id'] not in detalles
        ]
        if errores:
            raise DetallesInvalidos('Hay detalles que no pertenecen al documento.', errores)

        # La cuenta de las líneas de nómina sale del concepto y del tipo de costo
        # del contrato del documento; se busca de una vez para todas.
        cuentas_nomina = {}
        conceptos_nomina = {
            detalle.concepto_id for detalle in detalles.values()
            if detalle.tipo_registro == 'N' and detalle.concepto_id
        }
        if conceptos_nomina and documento.contrato_id:
            tipo_costo_id = documento.contrato.tipo_costo_id
            cuentas_nomina = {
                concepto_cuenta.concepto_id: concepto_cuenta.cuenta
                for concepto_cuenta in HumConceptoCuenta.objects.select_related('cuenta').filter(
                    concepto_id__in=conceptos_nomina, tipo_costo_id=tipo_costo_id,
                )
            }

        for indice, pedido in enumerate(pedidos):
            detalle = detalles[pedido['id']]

            def error(mensaje):
                errores.append({'indice': indice, 'id': detalle.pk, 'mensaje': mensaje})

            if not {'centro_costo', 'contacto', 'base'} & pedido.keys():
                error('El detalle no trae nada que corregir.')
                continue
            if 'centro_costo' in pedido and detalle.tipo_registro in ('N', 'S'):
                error('El centro de costo de la nómina y la seguridad social sale del contrato.')
            if 'contacto' not in pedido and 'base' not in pedido:
                continue
            if detalle.tipo_registro == 'C':
                cuenta = detalle.cuenta
                if cuenta is None:
                    error('El detalle no tiene cuenta.')
                    continue
            elif detalle.tipo_registro == 'N':
                if documento.contrato_id is None:
                    error('El documento no tiene contrato.')
                    continue
                cuenta = cuentas_nomina.get(detalle.concepto_id)
                if cuenta is None:
                    concepto = detalle.concepto.nombre if detalle.concepto_id else 'del detalle'
                    error(
                        f'El concepto «{concepto}» no tiene cuenta para el tipo de costo '
                        f'«{documento.contrato.tipo_costo}».'
                    )
                    continue
            else:
                error('El contacto y la base solo se corrigen en una línea de cuenta o de nómina.')
                continue
            if 'contacto' in pedido:
                if cuenta.exige_contacto and pedido['contacto'] is None:
                    error(f'La cuenta {cuenta.codigo} exige contacto.')
                elif not cuenta.exige_contacto and pedido['contacto'] is not None:
                    error(f'La cuenta {cuenta.codigo} no exige contacto.')
            if 'base' in pedido:
                if cuenta.exige_base and not pedido['base']:
                    error(f'La cuenta {cuenta.codigo} exige base.')
                elif not cuenta.exige_base and pedido['base']:
                    error(f'La cuenta {cuenta.codigo} no exige base.')
        if errores:
            raise DetallesInvalidos('Hay detalles que no se pueden corregir.', errores)

        if 'sede' in datos:
            documento.sede = datos['sede']
            documento.save(update_fields=['sede'])
        for pedido in pedidos:
            detalle = detalles[pedido['id']]
            for campo in ('centro_costo', 'contacto', 'base'):
                if campo in pedido:
                    setattr(detalle, campo, pedido[campo])
        GenDocumentoDetalle.objects.bulk_update(detalles.values(), ['centro_costo', 'contacto', 'base'])
        return documento
