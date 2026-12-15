"""
Contabilización de documentos: deriva de un documento aprobado los movimientos
contables que lo representan, y los borra al descontabilizar.

El asiento no está guardado en ninguna parte: se deriva del documento cada vez, a
partir de su tipo, sus detalles y sus impuestos. Por eso todo lo que decide una
cuenta o una naturaleza vive en este archivo y no repartido entre serializers.
"""
from contextlib import contextmanager
from decimal import Decimal

from django.db import transaction
from rest_framework.exceptions import NotFound, ValidationError

from contabilidad.models import ConMovimiento, ConPeriodo
from contabilidad.servicios.conciliacion import liberar_movimientos
from contabilidad.servicios.movimiento import TOLERANCIA_DESCUADRE, diferencia_descuadre
from general.models import GenDocumento, GenDocumentoImpuesto
from humano.models import (
    HumConceptoCuenta,
    HumConfiguracionAporte,
    HumConfiguracionProvision,
)
from seguridad.contexto import obtener_usuario_actual
from utilidades.excepciones import con_detail
from utilidades.moneda import redondear_moneda

CERO = Decimal('0')
DEBITO = 'D'
CREDITO = 'C'

# ------------------------------------------------------------- naturaleza ----
#
# El sistema anterior decidía débito o crédito con listas de ids quemadas
# (`documento_tipo_id in [1, 3, 17, 24, 27]`). Esas listas son exactamente el
# signo de `GenDocumentoTipo.operacion`: +1 en el documento que suma (factura,
# compra) y -1 en el que devuelve (nota crédito). Acá se usa el signo, así que un
# tipo de documento nuevo no obliga a volver a tocar este archivo.
#
# Con ese signo, cada movimiento sale de una regla de partida doble:
#
#     cartera por cobrar   +operacion   (la factura debita al cliente)
#     ingreso por venta    -operacion   (la factura acredita el ingreso)
#     cartera por pagar    -operacion   (la compra acredita al proveedor)
#     costo o inventario   +operacion   (la compra debita el gasto)
#
# El impuesto sigue al documento multiplicado por su propia `operacion`, que es
# -1 en las retenciones.

# Tipos con una regla propia que ningún campo del modelo alcanza a expresar.
DOCUMENTO_TIPO_PAGO = 4
DOCUMENTO_TIPO_EGRESO = 8
DOCUMENTO_TIPO_ASIENTO = 13
DOCUMENTO_TIPO_NOMINA = 14
DOCUMENTO_TIPO_SEGURIDAD_SOCIAL = 22
# El fondo de solidaridad no tiene configuración de provisión propia: lo poco que
# pone la empresa —la diferencia de redondeo de la PILA— va al gasto de pensión.
CLASE_GASTO_SEGURIDAD_SOCIAL = {'Fondo solidaridad': 'PENSION'}
DOCUMENTO_TIPO_CIERRE = 25

# Conceptos de nómina cuyo movimiento se detalla con el empleado en vez del
# nombre del concepto.
CONCEPTO_TIPOS_CON_EMPLEADO = (5, 6)

# Provisiones de nómina: campo del documento -> `tipo` en HumConfiguracionProvision.
PROVISIONES = (
    ('provision_cesantia', 'CESANTIA'),
    ('provision_interes', 'INTERES'),
    ('provision_prima', 'PRIMA'),
    ('provision_vacacion', 'VACACION'),
)


# ------------------------------------------------------------------ API ----

def contabilizar(documento_ids):
    """
    Contabiliza los documentos dados y devuelve cuántos quedaron contabilizados.

    El lote entero va en una transacción: si un documento falla, no queda ninguno
    contabilizado. El sistema anterior cortaba en el primer error dejando
    contabilizados los anteriores, que es un estado a medias imposible de deshacer
    desde la respuesta.

    El error dice qué documento falló (ver `_identificar_error`).
    """
    if not documento_ids:
        raise ValidationError({'ids': 'Este campo es requerido.'})
    with transaction.atomic():
        for documento_id in documento_ids:
            with _identificar_error(documento_id, 'contabilizar'):
                _contabilizar_documento(documento_id)
    return len(documento_ids)


def descontabilizar(documento_ids):
    """
    Borra los movimientos de los documentos dados y les quita el contabilizado.

    Mismo criterio de atomicidad y de mensaje de error que `contabilizar`.
    """
    if not documento_ids:
        raise ValidationError({'ids': 'Este campo es requerido.'})
    with transaction.atomic():
        for documento_id in documento_ids:
            with _identificar_error(documento_id, 'descontabilizar'):
                _descontabilizar_documento(documento_id)
    return len(documento_ids)


@contextmanager
def _identificar_error(documento_id, accion):
    """
    Convierte el error de un documento en uno que dice cuál documento falló.

    En un lote, un mensaje como «El periodo contable 202602 no existe.» no dice
    a cuál de los documentos se refiere. Acá se envuelve una vez para todos los
    errores, así que los mensajes de abajo no repiten el documento. `detail` solo
    dice qué documento no se pudo `accion` (contabilizar o descontabilizar), y la
    causa va en `errores`:

        {"detail": "Documento 15 (FACTURA VENTA 1024) no se pudo contabilizar.",
         "errores": [{"documento_id": 15, "mensaje": "El periodo ..."}]}

    Conserva la clase del error, para que un 404 siga siendo 404.
    """
    try:
        yield
    except (ValidationError, NotFound) as error:
        mensaje = con_detail(error.detail)['detail']
        documento = (
            GenDocumento.objects.select_related('documento_tipo')
            .filter(pk=documento_id).first()
        )
        etiqueta = f'Documento {documento_id}'
        if documento is not None:
            nombre = ' '.join(
                str(parte) for parte in (documento.documento_tipo.nombre, documento.numero)
                if parte is not None
            )
            etiqueta += f' ({nombre})'
        # El `detail` se asigna después de construir: pasado al constructor, DRF
        # vuelve texto todo lo que encuentra y `documento_id` saldría "15".
        nuevo = type(error)()
        nuevo.detail = {
            'detail': f'{etiqueta} no se pudo {accion}.',
            'errores': [{'documento_id': documento_id, 'mensaje': mensaje}],
        }
        raise nuevo from error


# ------------------------------------------------------ un solo documento ----

def _contabilizar_documento(documento_id):
    documento = _documento_bloqueado(documento_id)

    if not documento.estado_aprobado:
        raise ValidationError('Debe estar aprobado.')
    if documento.estado_contabilizado:
        raise ValidationError('Ya está contabilizado.')

    periodo = _periodo(documento)

    campos_actualizar = ['estado_contabilizado']
    # Un documento anulado se marca contabilizado sin generar movimientos: no
    # tiene nada que llevar al mayor, pero si quedara sin contabilizar seguiría
    # saliendo como pendiente en `movimiento.analizar_inconsistencias` y el
    # periodo no se podría cerrar nunca.
    if not documento.estado_anulado:
        movimientos, campos_actualizar = _movimientos(documento, periodo, campos_actualizar)
        _verificar_cuadre(documento, movimientos)
        ConMovimiento.objects.bulk_create(movimientos)

    documento.estado_contabilizado = True
    documento.save(update_fields=campos_actualizar)


def _descontabilizar_documento(documento_id):
    documento = _documento_bloqueado(documento_id)

    if not documento.estado_contabilizado:
        raise ValidationError('No está contabilizado.')

    # El periodo sale de los propios movimientos y no de recalcularlo desde la
    # fecha: `fecha_contable` pudo cambiar después de contabilizar, y entonces
    # recalcular revisaría un periodo distinto del que realmente se afectó.
    periodo_ids = set(
        ConMovimiento.objects.filter(documento_id=documento_id)
        .values_list('periodo_id', flat=True)
    )
    for periodo_id in periodo_ids:
        periodo = ConPeriodo.objects.filter(pk=periodo_id).first()
        if periodo is not None and periodo.estado_bloqueado:
            raise ValidationError(
                f'El periodo {periodo_id} está bloqueado y no es posible '
                f'descontabilizarlo.'
            )

    movimientos = ConMovimiento.objects.filter(documento_id=documento_id)
    liberar_movimientos(movimientos.values_list('id', flat=True))
    movimientos.delete()
    documento.estado_contabilizado = False
    documento.save(update_fields=['estado_contabilizado'])


def _documento_bloqueado(documento_id):
    """Trae el documento bloqueando la fila, para que dos lotes no lo tomen a la vez."""
    documento = (
        # `of=('self',)` acota el bloqueo a la fila del documento: con el
        # select_related, PostgreSQL no permite un FOR UPDATE sobre los LEFT JOIN
        # que generan las FK nulables.
        GenDocumento.objects.select_for_update(of=('self',))
        # Se precarga todo lo que lee el asiento, para no hacer una query por FK.
        .select_related(
            'documento_tipo', 'documento_tipo__cuenta_cobrar', 'documento_tipo__cuenta_pagar',
            'contacto', 'sede', 'forma_pago__cuenta', 'cuenta_banco__cuenta', 'contrato',
        )
        .filter(pk=documento_id)
        .first()
    )
    if documento is None:
        raise NotFound('No existe.')
    return documento


# ---------------------------------------------------------------- periodo ----

def _periodo(documento):
    """El periodo es siempre el de `fecha_contable`, sin excepciones por tipo."""
    fecha = documento.fecha_contable
    # `fecha_contable` es nullable y de ella sale el periodo: sin fecha no hay
    # periodo que afectar, y conviene decirlo en vez de fallar al derivarlo.
    if fecha is None:
        raise ValidationError('No tiene `fecha_contable` y no se puede determinar el periodo contable.')

    periodo_id = ConPeriodo.calcular_id(fecha.year, fecha.month)
    periodo = ConPeriodo.objects.filter(pk=periodo_id).first()
    if periodo is None:
        raise ValidationError(f'El periodo contable {periodo_id} no existe.')
    if periodo.estado_bloqueado:
        raise ValidationError(f'El periodo {periodo_id} está bloqueado y no es posible contabilizarlo.')
    return periodo


# ------------------------------------------------------------ movimientos ----

def _verificar_cuadre(documento, movimientos):
    """
    Un asiento descuadrado no se contabiliza.

    Sin esta comprobación el documento quedaría contabilizado y el descuadre solo
    aparecería después en `movimiento.analizar_inconsistencias`, impidiendo cerrar
    el periodo con el asiento ya guardado. Se compara igual que en ese análisis
    (`diferencia_descuadre` contra `TOLERANCIA_DESCUADRE`) para que no se pueda
    contabilizar algo que él vaya a marcar. Vale para todos los tipos, el asiento
    incluido: la tolerancia es 0 y solo se perdona lo que no llega a un centavo.
    """
    debito = sum((movimiento.debito for movimiento in movimientos), CERO)
    credito = sum((movimiento.credito for movimiento in movimientos), CERO)
    diferencia = diferencia_descuadre(debito, credito)
    if abs(diferencia) > TOLERANCIA_DESCUADRE:
        raise ValidationError(
            f'Queda descuadrado: débito {debito} '
            f'contra crédito {credito} (diferencia {diferencia}).'
        )


def _movimiento(comun, cuenta, signo, valor, detalle, etiqueta,
                contacto_id=None, centro_costo_id=None, base=CERO, cierre=False):
    """
    Arma un movimiento. `signo` positivo debita y negativo acredita.

    `etiqueta` solo se usa para decir qué cuenta falta cuando `cuenta` es None,
    que es el error más frecuente al contabilizar.
    """
    if cuenta is None:
        raise ValidationError(f'{etiqueta}: no tiene cuenta contable establecida.')
    if signo == 0:
        raise ValidationError(f'{etiqueta}: no se puede determinar débito o crédito.')
    # Las cuentas de agrupación (clase, grupo, mayor) no reciben movimiento: es la
    # misma regla de los importadores (`_PerfilContable._cuenta`) y la que reporta
    # `movimiento.analizar_inconsistencias`.
    if not cuenta.permite_movimiento:
        raise ValidationError(f'{etiqueta}: la cuenta {cuenta.codigo} no permite movimientos.')

    # Las tres exigencias de la cuenta se respetan en los dos sentidos, que es lo
    # mismo que revisa `movimiento.analizar_inconsistencias`: lo que la cuenta
    # exige tiene que venir —y si no viene, el documento no se contabiliza a
    # medias, falla acá con el dato que falta—, y lo que no exige no se guarda,
    # para que el mayor no se llene de contexto que nadie pidió. Sin esta segunda
    # mitad el asiento nacería marcado como inconsistente y el periodo no cerraría.
    if cuenta.exige_centro_costo and centro_costo_id is None:
        raise ValidationError(f'{etiqueta}: la cuenta {cuenta.codigo} exige centro de costo.')
    if cuenta.exige_contacto and contacto_id is None:
        raise ValidationError(f'{etiqueta}: la cuenta {cuenta.codigo} exige contacto.')
    if cuenta.exige_base and not base:
        raise ValidationError(f'{etiqueta}: la cuenta {cuenta.codigo} exige base.')

    debita = signo > 0
    return ConMovimiento(
        documento_id=comun['documento_id'],
        periodo_id=comun['periodo_id'],
        numero=comun['numero'],
        fecha=comun['fecha'],
        comprobante_id=comun['comprobante_id'],
        cuenta_id=cuenta.pk,
        naturaleza=DEBITO if debita else CREDITO,
        debito=valor if debita else CERO,
        credito=CERO if debita else valor,
        base=(base or CERO) if cuenta.exige_base else CERO,
        detalle=detalle,
        cierre=cierre,
        contacto_id=contacto_id if cuenta.exige_contacto else None,
        usuario=comun['usuario'],
        centro_costo_id=centro_costo_id if cuenta.exige_centro_costo else None,
    )


def _usuario_actual_email():
    usuario = obtener_usuario_actual()
    return usuario.email if usuario is not None else None


def _comprobante_id(documento):
    """
    Con qué comprobante se contabiliza el documento.

    Casi todos lo heredan de su tipo, que trae uno fijo. El asiento no: su tipo
    es el único contable que no tiene comprobante, porque lo escoge el usuario
    documento por documento entre los que están marcados con `permite_asiento`
    (`GenDocumento.comprobante`, que sirve el selector de comprobantes). Ahí
    manda el del documento, y un asiento sin comprobante no se contabiliza.
    """
    if documento.documento_tipo_id == DOCUMENTO_TIPO_ASIENTO:
        if documento.comprobante_id is None:
            raise ValidationError(
                'No tiene comprobante: escoja uno antes de contabilizar.'
            )
        return documento.comprobante_id

    comprobante_id = documento.documento_tipo.comprobante_id
    if comprobante_id is None:
        raise ValidationError('No tiene comprobante.')
    return comprobante_id


def _movimientos(documento, periodo, campos_actualizar):
    """Devuelve (movimientos, campos del documento a guardar)."""

    comprobante_id = _comprobante_id(documento)

    comun = {
        'documento_id': documento.pk,
        'periodo_id': periodo.pk,
        'numero': documento.numero,
        'fecha': documento.fecha_contable,
        'comprobante_id': comprobante_id,
        # Quién contabiliza. Fuera de un request (un comando, el shell) queda en
        # null, igual que en `gen_log`.
        'usuario': _usuario_actual_email(),
    }

    movimientos = []
    movimientos += _movimientos_cartera(documento, comun, campos_actualizar)
    movimientos += _movimientos_detalles(documento, comun)
    movimientos += _movimientos_impuestos(documento, comun)
    movimientos += _movimientos_banco(documento, comun)
    movimientos += _movimientos_provisiones(documento, comun)
    return movimientos, campos_actualizar


def cuenta_por_pagar(documento):
    """
    La cuenta por pagar de un documento con `pagar`: la que queda en `documento.cuenta`
    y contra la que después se cruza el egreso. `None` si no hay ninguna configurada.

    La usan contabilizar y aprobar (`documento._asignar_cuenta_por_pagar`), para que el
    egreso tenga la cuenta aunque el documento todavía no esté contabilizado.
    """
    cuenta = documento.documento_tipo.cuenta_pagar
    if documento.forma_pago_id is not None:
        # En una compra la contrapartida la define cómo se pagó, no el tipo.
        cuenta = documento.forma_pago.cuenta
    if documento.documento_tipo_id == DOCUMENTO_TIPO_SEGURIDAD_SOCIAL:
        # La cuenta del aporte se busca por `orden_compra`, que es donde la
        # seguridad social guarda su clase. Es texto libre, así que si no
        # coincide con ninguna configuración se cae a la cuenta por pagar.
        configuracion = (
            HumConfiguracionAporte.objects.select_related('cuenta')
            .filter(tipo=documento.orden_compra).first()
        )
        if configuracion is not None:
            cuenta = configuracion.cuenta
    return cuenta


def _movimientos_cartera(documento, comun, campos_actualizar):
    """La contrapartida de cartera: el cliente que debe o el proveedor a quien se debe."""
    tipo = documento.documento_tipo
    movimientos = []
    centro_costo_id = documento.sede.centro_costo_id if documento.sede_id else None

    if tipo.cobrar:
        pagos = CERO
        for pago in (documento.documentos_pagos_documento
                     .filter(estado_anulado=False)
                     .select_related('cuenta_banco__cuenta')):
            movimientos.append(_movimiento(
                comun, pago.cuenta_banco.cuenta, tipo.operacion, pago.pago, 'PAGO',
                f'Pago {pago.pk}: la cuenta banco «{pago.cuenta_banco.nombre}»',
                contacto_id=documento.contacto_id, centro_costo_id=centro_costo_id,
            ))
            pagos += pago.pago

        pendiente = documento.total - pagos
        if pendiente > 0:
            movimientos.append(_movimiento(
                comun, tipo.cuenta_cobrar, tipo.operacion, pendiente, 'CLIENTE',
                f'La cuenta por cobrar del tipo de documento «{tipo.nombre}»',
                contacto_id=documento.contacto_id, centro_costo_id=centro_costo_id,
            ))
            # Se deja la cuenta en el documento para que el recibo posterior se
            # aplique contra la misma.
            documento.cuenta_id = tipo.cuenta_cobrar_id
            if 'cuenta' not in campos_actualizar:
                campos_actualizar.append('cuenta')

    if tipo.pagar:
        cuenta = cuenta_por_pagar(documento)
        valor = documento.total
        if documento.documento_tipo_id == DOCUMENTO_TIPO_SEGURIDAD_SOCIAL:
            valor = documento.subtotal

        # La seguridad social solo causa la parte de la empresa; sin ella (salud
        # exonerada, fondo de solidaridad) no hay movimiento, pero el documento
        # igual queda con su cuenta, que es la que debita el egreso.
        if valor or documento.documento_tipo_id != DOCUMENTO_TIPO_SEGURIDAD_SOCIAL:
            movimientos.append(_movimiento(
                comun, cuenta, -tipo.operacion, valor, 'PROVEEDOR',
                f'La cuenta por pagar del tipo de documento «{tipo.nombre}»',
                contacto_id=documento.contacto_id,
            ))
        elif cuenta is None:
            raise ValidationError(
                f'La cuenta por pagar del tipo de documento «{tipo.nombre}»: '
                f'no tiene cuenta contable establecida.'
            )
        documento.cuenta_id = cuenta.pk
        if 'cuenta' not in campos_actualizar:
            campos_actualizar.append('cuenta')

    return movimientos


def _movimientos_detalles(documento, comun):
    movimientos = []
    # Se precarga todo lo que leen las ramas de abajo, para no hacer una query por línea.
    detalles = documento.documentos_detalles_documento_rel.select_related(
        'cuenta', 'concepto', 'contrato',
        'item__cuenta_venta', 'item__cuenta_compra',
        'item__cuenta_costo_venta', 'item__cuenta_inventario',
        'activo__cuenta_gasto', 'activo__cuenta_depreciacion', 'activo__centro_costo',
        'documento_detalle_afectado__documento__documento_tipo',
        'documento_detalle_afectado__documento__cuenta',
    )
    for detalle in detalles:
        if detalle.documento_detalle_afectado_id is not None:
            movimientos += _movimientos_afectado(documento, detalle, comun)
        elif detalle.tipo_registro == 'I':
            movimientos += _movimientos_item(documento, detalle, comun)
        elif detalle.tipo_registro == 'C':
            movimientos += _movimientos_cuenta(documento, detalle, comun)
        elif detalle.tipo_registro == 'N':
            movimientos += _movimientos_nomina(documento, detalle, comun)
        elif detalle.tipo_registro == 'S':
            movimientos += _movimientos_seguridad_social(documento, detalle, comun)
        elif detalle.tipo_registro == 'D':
            movimientos += _movimientos_depreciacion(documento, detalle, comun)
    return movimientos


def _movimientos_afectado(documento, detalle, comun):
    """
    Un recibo o un egreso descargan la cartera del documento que afectan, contra la
    cuenta con la que ese documento quedó contabilizado.
    """
    afectado = detalle.documento_detalle_afectado.documento
    tipo_afectado = afectado.documento_tipo
    movimientos = []

    if tipo_afectado.cobrar:
        movimientos.append(_movimiento(
            comun, afectado.cuenta, -tipo_afectado.operacion, detalle.precio, 'CLIENTE',
            f'Detalle {detalle.pk}: la cuenta por cobrar del documento referencia',
            contacto_id=detalle.contacto_id,
        ))

    if tipo_afectado.pagar:
        movimiento = _movimiento(
            comun, afectado.cuenta, tipo_afectado.operacion, detalle.precio, 'PROVEEDOR',
            f'Detalle {detalle.pk}: la cuenta por pagar del documento referencia',
            contacto_id=detalle.contacto_id,
        )
        movimientos.append(movimiento)
        # El detalle guarda con qué cuenta y naturaleza se cruzó, que es lo que
        # después lee el cruce de cartera.
        detalle.cuenta_id = movimiento.cuenta_id
        detalle.naturaleza = movimiento.naturaleza
        detalle.save(update_fields=['cuenta', 'naturaleza'])

    return movimientos


def _movimientos_item(documento, detalle, comun):
    tipo = documento.documento_tipo
    item = detalle.item
    movimientos = []
    if item is None:
        raise ValidationError(f'Detalle {detalle.pk}: no tiene item.')

    centro_costo_sede_id = documento.sede.centro_costo_id if documento.sede_id else None

    # Lo que se lleva al ingreso o al costo es el neto de la línea, ya sin el
    # descuento: la cartera va por `total`, que lo trae descontado, y con
    # `subtotal` el asiento queda descuadrado justo por el descuento.
    if tipo.venta:
        movimientos.append(_movimiento(
            comun, item.cuenta_venta, -tipo.operacion, detalle.total_bruto, 'VENTA',
            f'El item «{item.nombre}»: la cuenta de venta',
            contacto_id=documento.contacto_id, centro_costo_id=centro_costo_sede_id,
        ))

        # El costo de venta solo lo mueven los tipos de venta que mueven
        # inventario; una nota débito no saca mercancía y no tiene costo que llevar.
        if tipo.operacion_inventario and detalle.costo > 0:
            # `costo` es unitario y guarda 6 decimales; lo que va al mayor es dinero.
            costo_total = redondear_moneda(detalle.costo * detalle.cantidad)
            movimientos.append(_movimiento(
                comun, item.cuenta_costo_venta, 1, costo_total, 'COSTO VENTA',
                f'El item «{item.nombre}»: la cuenta de costo de venta',
                contacto_id=documento.contacto_id, centro_costo_id=centro_costo_sede_id,
            ))
            movimientos.append(_movimiento(
                comun, item.cuenta_inventario, -1, costo_total, 'INVENTARIO',
                f'El item «{item.nombre}»: la cuenta de inventario',
                contacto_id=documento.contacto_id, centro_costo_id=centro_costo_sede_id,
            ))

    if tipo.compra:
        # Un item de inventario entra al almacén; uno que no lo es va directo al gasto.
        if item.inventario:
            cuenta, etiqueta, texto = item.cuenta_inventario, 'la cuenta de inventario', 'INVENTARIO COMPRA'
        else:
            cuenta, etiqueta, texto = item.cuenta_compra, 'la cuenta de compra', 'ITEM COMPRA'
        movimientos.append(_movimiento(
            comun, cuenta, tipo.operacion, detalle.total_bruto, texto,
            f'El item «{item.nombre}»: {etiqueta}',
            contacto_id=documento.contacto_id, centro_costo_id=detalle.centro_costo_id,
        ))

    return movimientos


def _movimientos_cuenta(documento, detalle, comun):
    """
    Línea contable pura: la cuenta y la naturaleza las puso quien creó el detalle,
    no se derivan del tipo de documento.
    """
    cuenta = detalle.cuenta
    if cuenta is None:
        raise ValidationError(f'Detalle {detalle.pk}: no tiene cuenta.')
    if detalle.naturaleza not in (DEBITO, CREDITO):
        raise ValidationError(
            f'Detalle {detalle.pk}: la naturaleza debe ser «{DEBITO}» o «{CREDITO}».'
        )

    return [_movimiento(
        comun, cuenta, 1 if detalle.naturaleza == DEBITO else -1,
        detalle.precio, detalle.detalle, f'Detalle {detalle.pk}',
        contacto_id=detalle.contacto_id,
        centro_costo_id=detalle.centro_costo_id,
        base=detalle.base,
        cierre=documento.documento_tipo_id == DOCUMENTO_TIPO_CIERRE,
    )]


def _movimientos_nomina(documento, detalle, comun):
    if detalle.operacion == 0:
        return []

    contrato = _contrato_exigido(documento.contrato, 'Encabezado')
    concepto_cuenta = (
        HumConceptoCuenta.objects.select_related('cuenta')
        .filter(concepto_id=detalle.concepto_id, tipo_costo_id=contrato.tipo_costo_id)
        .first()
    )
    cuenta = concepto_cuenta.cuenta if concepto_cuenta is not None else None

    # La etiqueta encabeza cualquier error del movimiento —falta de cuenta, de
    # contacto, de centro de costo o de base—, así que solo nombra el concepto;
    # la falta de cuenta se dice aparte porque depende del tipo de costo.
    etiqueta = f'Detalle {detalle.pk}: el concepto «{detalle.concepto.nombre}»' if detalle.concepto_id \
        else f'Detalle {detalle.pk}'
    if cuenta is None:
        raise ValidationError(
            f'{etiqueta}: no tiene cuenta para el tipo de costo «{contrato.tipo_costo}».'
        )

    texto = detalle.concepto.nombre if detalle.concepto_id else detalle.detalle
    if detalle.concepto_id and detalle.concepto.concepto_tipo_id in CONCEPTO_TIPOS_CON_EMPLEADO:
        contacto = documento.contacto
        texto = f'{contacto.numero_identificacion}-{contacto.nombre_corto}'

    return [_movimiento(
        comun, cuenta, detalle.operacion, detalle.pago, texto, etiqueta,
        contacto_id=detalle.contacto_id,
        centro_costo_id=contrato.centro_costo_id,
        base=detalle.base,
    )]


def _movimientos_seguridad_social(documento, detalle, comun):
    # Lo que pone la empresa: en salud exonerada o en el fondo de solidaridad, que
    # es todo del empleado, suele ser 0, y un movimiento en cero no aporta nada.
    if not detalle.precio:
        return []
    contrato = _contrato_exigido(detalle.contrato, f'Detalle {detalle.pk}')
    clase = detalle.detalle
    configuracion = (
        HumConfiguracionProvision.objects.select_related('cuenta_debito')
        .filter(tipo=CLASE_GASTO_SEGURIDAD_SOCIAL.get(clase, clase), tipo_costo_id=contrato.tipo_costo_id)
        .first()
    )
    cuenta = configuracion.cuenta_debito if configuracion is not None else None

    return [_movimiento(
        comun, cuenta, 1, detalle.precio, f'SS {clase} COSTO',
        f'Detalle {detalle.pk}: la seguridad social «{clase}»',
        contacto_id=documento.contacto_id,
        centro_costo_id=contrato.centro_costo_id,
    )]


def _movimientos_depreciacion(documento, detalle, comun):
    activo = detalle.activo
    if activo is None:
        raise ValidationError(f'Detalle {detalle.pk}: no tiene activo.')

    # El centro de costo sale del activo y no del documento: cada activo se
    # deprecia contra el suyo.
    centro_costo_id = activo.centro_costo_id
    return [
        _movimiento(
            comun, activo.cuenta_depreciacion, -1, detalle.precio,
            'Depreciacion acumulada', f'Detalle {detalle.pk}: la depreciación del activo',
            contacto_id=detalle.contacto_id, centro_costo_id=centro_costo_id,
            base=detalle.base,
        ),
        _movimiento(
            comun, activo.cuenta_gasto, 1, detalle.precio,
            'Gasto depreciacion', f'Detalle {detalle.pk}: el gasto del activo',
            contacto_id=detalle.contacto_id, centro_costo_id=centro_costo_id,
            base=detalle.base,
        ),
    ]


def _movimientos_impuestos(documento, comun):
    """
    Un movimiento por impuesto y por detalle, con la misma agrupación del sistema
    anterior.

    La naturaleza sale del signo del documento por el del impuesto: la retención
    tiene `operacion = -1` y por eso cae al lado contrario del IVA.
    """
    tipo = documento.documento_tipo
    agrupados = {}
    documentos_impuestos = (
        GenDocumentoImpuesto.objects
        .filter(documento_detalle__documento_id=documento.pk)
        .select_related('impuesto__cuenta')
    )
    for documento_impuesto in documentos_impuestos:
        clave = (documento_impuesto.documento_detalle_id, documento_impuesto.impuesto_id)
        acumulado = agrupados.setdefault(
            clave, {'impuesto': documento_impuesto.impuesto, 'total': CERO, 'base': CERO},
        )
        acumulado['total'] += documento_impuesto.total
        acumulado['base'] += documento_impuesto.base

    movimientos = []
    for (documento_detalle_id, _), acumulado in agrupados.items():
        impuesto = acumulado['impuesto']
        if impuesto.venta:
            signo = -(impuesto.operacion * tipo.operacion)
        elif impuesto.compra:
            signo = impuesto.operacion * tipo.operacion
        else:
            raise ValidationError(
                f'Detalle {documento_detalle_id}: el impuesto «{impuesto.nombre}» no '
                f'está marcado como de venta ni de compra.'
            )
        movimientos.append(_movimiento(
            comun, impuesto.cuenta, signo, acumulado['total'], 'IMPUESTO',
            f'Detalle {documento_detalle_id}: el impuesto «{impuesto.nombre}»',
            contacto_id=documento.contacto_id, base=acumulado['base'],
        ))
    return movimientos


def _movimientos_banco(documento, comun):
    """El pago entra al banco y el egreso sale de él."""
    if documento.documento_tipo_id == DOCUMENTO_TIPO_PAGO:
        signo = 1
    elif documento.documento_tipo_id == DOCUMENTO_TIPO_EGRESO:
        signo = -1
    else:
        return []

    if documento.cuenta_banco_id is None:
        raise ValidationError('No tiene cuenta banco.')
    return [_movimiento(
        comun, documento.cuenta_banco.cuenta, signo, documento.total, 'CUENTA BANCO',
        f'La cuenta banco «{documento.cuenta_banco.nombre}»',
    )]


def _movimientos_provisiones(documento, comun):
    """Las provisiones de nómina: cada una debita el costo y acredita el pasivo."""
    if documento.documento_tipo_id != DOCUMENTO_TIPO_NOMINA:
        return []

    movimientos = []
    contrato = None
    for campo, clase in PROVISIONES:
        valor = getattr(documento, campo)
        if valor <= 0:
            continue
        if contrato is None:
            contrato = _contrato_exigido(documento.contrato, 'Encabezado')
        configuracion = (
            HumConfiguracionProvision.objects
            .select_related('cuenta_debito', 'cuenta_credito')
            .filter(tipo=clase, tipo_costo_id=contrato.tipo_costo_id).first()
        )
        debito = configuracion.cuenta_debito if configuracion is not None else None
        credito = configuracion.cuenta_credito if configuracion is not None else None
        etiqueta = f'La provisión de {clase.lower()}'
        movimientos.append(_movimiento(
            comun, debito, 1, valor, f'PROVISION {clase} DEB', etiqueta,
            contacto_id=documento.contacto_id, centro_costo_id=contrato.centro_costo_id,
        ))
        movimientos.append(_movimiento(
            comun, credito, -1, valor, f'PROVISION {clase} CRE', etiqueta,
            contacto_id=documento.contacto_id, centro_costo_id=contrato.centro_costo_id,
        ))
    return movimientos


def _contrato_exigido(contrato, etiqueta):
    # De `contrato.tipo_costo` sale la cuenta de todo lo de nómina, así que sin
    # contrato no hay asiento posible.
    if contrato is None:
        raise ValidationError(f'{etiqueta}: no tiene contrato y es un documento de nómina.')
    return contrato
