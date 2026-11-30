"""
Los lotes de un documento: su digitación en la línea, sus reglas al aprobar y el
movimiento de `InvExistenciaLote`.

El lote es un nivel más abajo de `InvExistencia` y no cambia nada de lo que hay
arriba: el costo sigue siendo el promedio del item y la contabilidad no se entera.
"""

from datetime import date
from decimal import Decimal

from django.db.models import Q, Sum
from rest_framework.exceptions import ValidationError

from general.models import GenDocumentoDetalleLote, GenItem
from inventario.models import InvExistenciaLote

_SALDOS = ('existencia', 'remision', 'disponible')
_FECHAS = {'fecha_vence': 'vencimiento', 'fecha_fabricacion': 'fabricación'}


# ------------------------------------------------------------- digitación ----

def sincronizar_lotes(detalle, lotes):
    """
    Reemplaza los lotes de la línea por los recibidos. Corre después de
    `asignar_operacion`, que es quien dice si la línea mueve saldos.

    La suma no se valida acá sino al aprobar: en borrador la cantidad y los lotes
    se digitan por separado y pueden no cuadrar todavía.
    """
    detalle.documentos_detalles_lotes_documento_detalle_rel.all().delete()
    if not lotes:
        return

    if detalle.item_id is None or not detalle.item.maneja_lote:
        raise ValidationError({'lotes': 'El item de la línea no maneja lotes.'})
    if not (detalle.operacion_inventario or detalle.operacion_remision):
        raise ValidationError({'lotes': 'Este tipo de documento no mueve inventario: no lleva lotes.'})

    # Con un solo lote la cantidad es la de la línea y no hace falta repetirla.
    if len(lotes) > 1 and any(lote.get('cantidad') is None for lote in lotes):
        raise ValidationError({'lotes': 'Con varios lotes cada uno debe traer su cantidad.'})

    GenDocumentoDetalleLote.objects.bulk_create([
        GenDocumentoDetalleLote(
            documento_detalle=detalle,
            lote=lote['lote'],
            cantidad=detalle.cantidad if lote.get('cantidad') is None else lote['cantidad'],
            fecha_vence=lote.get('fecha_vence'),
            fecha_fabricacion=lote.get('fecha_fabricacion'),
        )
        for lote in lotes
    ])


def ajustar_lotes(detalle, item_id_anterior, cantidad_anterior):
    """
    Acomoda los lotes cuando la línea cambia sin que lleguen lotes nuevos: con
    otro item ya no sirven, y el único lote que cubría toda la línea la sigue.
    """
    lotes = detalle.documentos_detalles_lotes_documento_detalle_rel
    if detalle.item_id != item_id_anterior:
        lotes.all().delete()
        return
    if detalle.cantidad == cantidad_anterior:
        return
    existentes = list(lotes.all())
    if len(existentes) == 1 and existentes[0].cantidad == cantidad_anterior:
        existentes[0].cantidad = detalle.cantidad
        existentes[0].save(update_fields=['cantidad'])


# ----------------------------------------------------------------- reglas ----

def validar_lotes(documento):
    """
    La línea de un item con lotes los trae todos: suman su cantidad. La de un
    item sin lotes no trae ninguno.
    """
    detalles = (
        documento.documentos_detalles_documento_rel
        .filter(item__isnull=False)
        .exclude(operacion_inventario=0, operacion_remision=0)
        .filter(
            Q(item__maneja_lote=True)
            | Q(documentos_detalles_lotes_documento_detalle_rel__isnull=False)
        )
        .distinct()
        .select_related('item')
        .prefetch_related('documentos_detalles_lotes_documento_detalle_rel')
    )
    for detalle in detalles:
        lotes = detalle.documentos_detalles_lotes_documento_detalle_rel.all()
        if not detalle.item.maneja_lote:
            raise ValidationError(f'El item {detalle.item_id} del detalle {detalle.pk} no maneja lotes.')
        if not lotes:
            raise ValidationError(f'El item {detalle.item_id} del detalle {detalle.pk} exige lotes.')
        if any(lote.cantidad <= 0 for lote in lotes):
            raise ValidationError(f'Los lotes del detalle {detalle.pk} deben tener cantidad mayor a cero.')
        suma = sum(lote.cantidad for lote in lotes)
        if suma != detalle.cantidad:
            raise ValidationError(
                f'Los lotes del detalle {detalle.pk} suman {suma} y la cantidad es {detalle.cantidad}.'
            )


def validar_lotes_afectados(documento):
    """
    Una línea que devuelve o descarga otra solo usa los lotes de esa otra, hasta
    lo que le quede a cada uno.

    Si la afectada no tiene lotes —se aprobó antes de que el item los manejara, o
    es de un documento que no mueve saldos— no hay contra qué comparar y el lote
    es libre.

    Corre con los detalles afectados ya bloqueados por `_agrupar_afectados`.
    """
    nuevas = _sumar_por_afectado(GenDocumentoDetalleLote.objects.filter(
        documento_detalle__documento=documento,
        documento_detalle__documento_detalle_afectado__isnull=False,
    ))
    if not nuevas:
        return

    afectados_ids = {afectado_id for afectado_id, _ in nuevas}
    origen = {
        (lote.documento_detalle_id, lote.lote): lote.cantidad
        for lote in GenDocumentoDetalleLote.objects.filter(documento_detalle_id__in=afectados_ids)
    }
    con_lotes = {afectado_id for afectado_id, _ in origen}
    previas = _lotes_aplicados(afectados_ids)
    for clave, cantidad in nuevas.items():
        afectado_id, lote = clave
        if afectado_id not in con_lotes:
            continue
        if clave not in origen:
            raise ValidationError(f'El lote {lote} no está en el detalle afectado {afectado_id}.')
        quedan = origen[clave] - previas.get(clave, Decimal('0'))
        if cantidad > quedan:
            raise ValidationError(
                f'No se pueden afectar {cantidad} unidades del lote {lote} del detalle '
                f'{afectado_id}, quedan {quedan}.'
            )


def lotes_pendientes(detalle):
    """
    Lo que queda por devolver o descargar de cada lote de una línea, primero el
    que vence antes. Es la misma cuenta que valida `validar_lotes_afectados`.

    Una línea sin aprobar o anulada no movió ningún lote: no hay qué afectarle.
    """
    documento = detalle.documento
    if not documento.estado_aprobado or documento.estado_anulado:
        return []

    aplicados = _lotes_aplicados({detalle.pk})
    fechas = {
        fila['lote']: fila
        for fila in InvExistenciaLote.objects
        .filter(item_id=detalle.item_id)
        .values('lote', *_FECHAS)
    }
    pendientes = []
    for lote in detalle.documentos_detalles_lotes_documento_detalle_rel.all():
        aplicado = aplicados.get((detalle.pk, lote.lote), Decimal('0'))
        if lote.cantidad <= aplicado:
            continue
        pendientes.append({
            'lote': lote.lote,
            'cantidad': lote.cantidad,
            'afectado': aplicado,
            'pendiente': lote.cantidad - aplicado,
            **{campo: fechas.get(lote.lote, {}).get(campo) for campo in _FECHAS},
        })
    return sorted(
        pendientes, key=lambda p: (p['fecha_vence'] is None, p['fecha_vence'] or date.min, p['lote']),
    )


def _lotes_aplicados(afectados_ids):
    """Lo que los documentos vigentes ya le aplicaron a cada (detalle afectado, lote)."""
    return _sumar_por_afectado(GenDocumentoDetalleLote.objects.filter(
        documento_detalle__documento_detalle_afectado_id__in=afectados_ids,
        documento_detalle__documento__estado_aprobado=True,
        documento_detalle__documento__estado_anulado=False,
    ))


def _sumar_por_afectado(lotes):
    """Cantidad por (detalle afectado, lote), solo de las líneas que mueven saldos."""
    return {
        (fila['documento_detalle__documento_detalle_afectado_id'], fila['lote']): fila['total']
        for fila in lotes
        .exclude(
            documento_detalle__operacion_inventario=0,
            documento_detalle__operacion_remision=0,
        )
        .order_by()
        .values('documento_detalle__documento_detalle_afectado_id', 'lote')
        .annotate(total=Sum('cantidad'))
    }


def validar_maneja_lote(item, maneja_lote, inventario):
    """
    Si el item puede quedar con ese `maneja_lote`. `item` llega bloqueado, o
    `None` si se está creando.

    Cambiarlo exige los saldos en cero: activarlo con existencia dejaría un saldo
    sin lote, y desactivarlo dejaría lotes que nadie vuelve a mover. Se mira cada
    almacén y no solo el total, donde +5 y -5 se compensan.
    """
    if maneja_lote and not inventario:
        raise ValidationError({'maneja_lote': 'Solo un item de inventario puede manejar lotes.'})
    if item is None or item.maneja_lote == maneja_lote:
        return

    con_saldo = ~Q(existencia=0) | ~Q(remision=0) | ~Q(disponible=0)
    if (
        any(getattr(item, saldo) != 0 for saldo in _SALDOS)
        or item.existencias_item_rel.filter(con_saldo).exists()
        or item.existencias_lotes_item_rel.filter(con_saldo).exists()
    ):
        raise ValidationError({
            'maneja_lote': 'Solo se puede cambiar con los saldos del item en cero en todos los almacenes.',
        })


# ------------------------------------------------------------- movimiento ----

def mover_lotes(detalles, signo, es_remision, descarga_remision):
    """
    Mueve `InvExistenciaLote` por las líneas de un documento. `signo` invierte el
    movimiento al desaprobar o anular; `descarga_remision(detalle)` dice si la
    línea descarga una remisión.

    Corre después de mover los saldos del item, cuyo bloqueo sobre `GenItem`
    serializa todo lo del mismo item: por eso `maneja_lote` se relee acá.

    Se acumula por (item, almacén, lote) y se valida el neto, para que el orden de
    las líneas no importe. El lote nunca queda negativo, ni cuando el item sí
    admite negativos: menos tres unidades de un lote no existen.
    """
    detalles = [
        detalle for detalle in detalles
        if (detalle.operacion_remision if es_remision else detalle.operacion_inventario) != 0
    ]
    if not detalles:
        return
    maneja_lote = dict(
        GenItem.objects
        .filter(pk__in={detalle.item_id for detalle in detalles})
        .values_list('pk', 'maneja_lote')
    )

    netos = {}
    fechas = {}
    for detalle in detalles:
        lotes = detalle.documentos_detalles_lotes_documento_detalle_rel.all()
        _validar_coherencia(detalle, lotes, maneja_lote[detalle.item_id])

        operacion = detalle.operacion_remision if es_remision else detalle.operacion_inventario
        for lote in lotes:
            cantidad = lote.cantidad * operacion * signo
            neto = netos.setdefault(
                (detalle.item_id, detalle.almacen_id, lote.lote),
                dict.fromkeys(_SALDOS, Decimal('0')),
            )
            if es_remision:
                neto['remision'] -= cantidad
                neto['disponible'] += cantidad
            else:
                neto['existencia'] += cantidad
                neto['remision' if descarga_remision(detalle) else 'disponible'] += cantidad
                if signo == 1 and operacion > 0:
                    _agregar_fechas(fechas, detalle.item_id, lote)
    if not netos:
        return

    filas = _filas_por_lote(netos)
    for (item_id, lote), por_almacen in filas.items():
        _asentar_fechas(item_id, lote, por_almacen, fechas.get((item_id, lote), {}))

    for (item_id, almacen_id, lote), neto in sorted(netos.items()):
        por_almacen = filas[(item_id, lote)]
        fila = por_almacen.get(almacen_id)
        if fila is None:
            heredadas = _fechas_del_lote(por_almacen, fechas.get((item_id, lote), {}))
            fila = InvExistenciaLote(
                item_id=item_id, almacen_id=almacen_id, lote=lote, **heredadas,
            )
        for saldo in _SALDOS:
            valor = getattr(fila, saldo) + neto[saldo]
            if valor < 0 and neto[saldo] < 0:
                raise ValidationError(
                    f'El lote {lote} del item {item_id} en el almacén {almacen_id} no '
                    f'alcanza: {saldo} {getattr(fila, saldo)}, se requieren {-neto[saldo]}.'
                )
            setattr(fila, saldo, valor)
        fila.save()


def anular_lotes(documento):
    """Deja en cero los lotes de un documento anulado, como sus líneas."""
    GenDocumentoDetalleLote.objects.filter(
        documento_detalle__documento=documento
    ).update(cantidad=0)


def _validar_coherencia(detalle, lotes, maneja_lote):
    """
    Lo que mueven los lotes tiene que ser lo que mueve la línea. Falla al revertir
    un documento aprobado antes de que el item cambiara de `maneja_lote`.
    """
    esperado = detalle.cantidad if maneja_lote else Decimal('0')
    if sum((lote.cantidad for lote in lotes), Decimal('0')) != esperado:
        raise ValidationError(
            f'Los lotes del detalle {detalle.pk} no corresponden con el manejo de lotes '
            f'actual del item {detalle.item_id}.'
        )


def _agregar_fechas(fechas, item_id, lote):
    """Las fechas que el documento digita para un lote, que no se pueden contradecir."""
    digitadas = fechas.setdefault((item_id, lote.lote), {})
    for campo, nombre in _FECHAS.items():
        valor = getattr(lote, campo)
        if valor is None:
            continue
        if digitadas.setdefault(campo, valor) != valor:
            raise ValidationError(
                f'El lote {lote.lote} del item {item_id} trae dos fechas de {nombre} '
                f'distintas en el documento.'
            )


def _filas_por_lote(netos):
    """
    Las filas de cada (item, lote) en todos sus almacenes, bloqueadas: se leen
    todas porque las fechas son del lote y no del almacén.
    """
    filas = {(item_id, lote): {} for item_id, _, lote in netos}
    existentes = (
        InvExistenciaLote.objects
        .select_for_update()
        .filter(
            item_id__in={item_id for item_id, _ in filas},
            lote__in={lote for _, lote in filas},
        )
        .order_by('id')
    )
    for fila in existentes:
        if (fila.item_id, fila.lote) in filas:
            filas[(fila.item_id, fila.lote)][fila.almacen_id] = fila
    return filas


def _fechas_del_lote(por_almacen, digitadas):
    """Las fechas de una fila nueva: las digitadas y, a falta de ellas, las del lote."""
    resultado = {campo: digitadas.get(campo) for campo in _FECHAS}
    for fila in por_almacen.values():
        for campo in _FECHAS:
            if resultado[campo] is None:
                resultado[campo] = getattr(fila, campo)
    return resultado


def _asentar_fechas(item_id, lote, por_almacen, digitadas):
    """
    Lleva a todos los almacenes las fechas que digitó una entrada. Contradecir las
    de un lote que tiene saldo es un error; si está agotado se reemplazan, para
    que una compra desaprobada se pueda volver a aprobar con la fecha corregida.
    """
    con_saldo = any(
        getattr(fila, saldo) != 0 for fila in por_almacen.values() for saldo in _SALDOS
    )
    for campo, valor in digitadas.items():
        for fila in por_almacen.values():
            actual = getattr(fila, campo)
            if actual == valor:
                continue
            if con_saldo and actual is not None:
                raise ValidationError(
                    f'El lote {lote} del item {item_id} ya tiene saldo con fecha de '
                    f'{_FECHAS[campo]} {actual}: no se puede recibir con {valor}.'
                )
            setattr(fila, campo, valor)
            fila.save(update_fields=[campo])
