"""
La compra de torio a partir de una factura recibida en rededoc.

`preparar` lee el XML de la factura y propone el documento —encabezado y
detalles con la forma de `POST /general/documento/`— para que el front lo
cargue en su formulario. No graba nada, ni en torio ni en rededoc.

`crear` graba la propuesta ya corregida —o, sin ella, la arma y la graba
sola si no trae `errores`—: la compra en borrador con su CUFE
y el uuid de la factura (`electronico_recepcion_id`), el proveedor si no
existe (con los datos del XML) y la marca en rededoc con `registrar-compra`.
No aprende equivalencias: solo se crean en `item-equivalencia/`. Si la compra
se elimina o se anula, `desvincular_al_confirmar` le quita esa marca.

Lo que no se puede resolver contra torio no detiene la propuesta: sale en
None y se explica en un aviso con un `codigo` estable, para que un proceso
automático pueda decidir sin leer frases. Los avisos van en `errores` (los que
impiden grabar sin revisión, `CODIGOS_ERROR`) o `advertencias`: los del
encabezado en la raíz de la propuesta y los de cada línea en su detalle. Solo se niega (400) lo
que haría una compra indebida: una factura que la DIAN no confirmó,
descartada, ya registrada o ya existente en torio.

Ninguna función depende del request: una cola las puede llamar igual que la
vista, dentro del schema del tenant.

Por ahora solo facturas; las notas piden resolver la factura que corrigen.
"""
import logging
import re
from datetime import date
from decimal import Decimal

from django.db import IntegrityError, transaction

from general.models import (
    GenCiudad,
    GenContacto,
    GenDocumento,
    GenIdentificacion,
    GenImpuesto,
    GenItemEquivalencia,
    GenMetodoPago,
    GenPlazoPago,
)
from general.servicios import ubl
from general.servicios.factura_electronica import (
    ErrorFacturaElectronica,
    _emisor_id,
    _error_rededoc,
)
from general.serializers import GenContactoSerializer, GenDocumentoCrearSerializer
from general.servicios.rededoc import Rededoc
from utilidades.moneda import redondear_moneda

logger = logging.getLogger(__name__)

DOCUMENTO_TIPO_COMPRA = 5
# Las compras con las que un CUFE ya no puede volver a entrar.
DOCUMENTO_TIPOS_COMPRA = (5, 6, 7)

# TaxScheme/ID del XML → `GenImpuestoTipo.codigo` de torio. Los demás (ICA,
# bolsa...) no se llevan a la compra.
IMPUESTO_TIPO_POR_ESQUEMA = {'01': 'IVA', '04': 'COM'}
NOMBRE_ESQUEMA = {'01': 'IVA', '03': 'ICA', '04': 'INC', '22': 'Bolsa'}

FORMA_PAGO_CONTADO = '1'
FORMA_PAGO_CREDITO = '2'
# AdditionalAccountID de la DIAN → `GenTipoPersona` (1 jurídica, 2 natural).
TIPO_PERSONA_POR_ORGANIZACION = {'1': 1, '2': 2}

CIEN = Decimal('100')
CERO = Decimal('0')
SEIS_DECIMALES = Decimal('0.000001')
LARGO_DETALLE = 150

# Lo que `preparar` responde en `errores` y no en `advertencias`: impide grabar
# la compra sin que una persona la revise (`crear` sin `documento`), porque
# quedaría con ítems, impuestos, proveedor o valores que nadie eligió. En el
# formulario es "revise esto": algunos se corrigen, otros se aceptan.
CODIGOS_ERROR = frozenset({
    'linea_sin_item',
    'linea_sin_codigo',
    'impuesto_sin_equivalente',
    'impuesto_por_unidad',
    'proveedor_sin_identificacion',
    'proveedor_incompleto',
    'soporte_repetido',
    'moneda_extranjera',
})

# Lo que `GenContacto` exige y el XML puede no traer (o torio no resolver).
CAMPOS_PROVEEDOR_REQUERIDOS = {
    'identificacion': 'el tipo de identificación',
    'tipo_persona': 'el tipo de persona',
    'nombre_corto': 'la razón social',
    'ciudad': 'el municipio',
    'direccion': 'la dirección',
    'telefono': 'el teléfono',
    'correo': 'el correo',
}


def preparar(documento_id, almacen=None, cliente: Rededoc = None) -> dict:
    """
    La propuesta de compra de la factura recibida `documento_id` del emisor de
    `gen_rededoc_emisor`. `almacen`, si llega, va en el documento y en cada
    línea. `ErrorFacturaElectronica` (400, 404 o 502) si no se puede preparar.
    """
    emisor_id = _emisor_id()
    cliente = cliente or Rededoc()
    recibido = _recibido(cliente, documento_id, emisor_id)
    _validar_recibido(recibido)
    huerfana = _referencia_huerfana(recibido)
    return _propuesta(cliente, documento_id, emisor_id, recibido, huerfana, almacen)


def _propuesta(cliente, documento_id, emisor_id, recibido, huerfana, almacen, item=None) -> dict:
    """
    `preparar` después de revalidar en rededoc; `crear` la usa sin `documento`,
    y solo ella con `item`: el ítem de las líneas sin equivalencia.
    """
    factura, cufe = _factura(cliente, documento_id, emisor_id, recibido)
    _validar_no_registrada(cufe, documento_id)

    advertencias = []
    if huerfana:
        _advertir(
            advertencias, 'referencia_huerfana',
            f'La factura figura en rededoc como la compra {huerfana}, que ya no existe o está '
            'anulada: al grabar se reemplaza esa marca.',
        )
    proveedor = factura.proveedor
    contacto = _contacto(proveedor, advertencias)
    datos_proveedor = _proveedor(proveedor)
    if contacto is None and proveedor.numero_identificacion:
        faltantes = _proveedor_faltantes(datos_proveedor)
        if faltantes:
            _advertir(
                advertencias, 'proveedor_incompleto',
                f"El XML no trae lo necesario para crear el proveedor: falta {', '.join(faltantes)}.",
            )
    if contacto is not None and factura.numero:
        _advertir_soporte_repetido(contacto, factura.numero, advertencias)

    detalles = _detalles(factura, contacto, almacen, item)
    totales = _totales(detalles)
    _advertir_totales(factura, totales, advertencias)

    fecha = factura.fecha
    documento = {
        'documento_tipo': DOCUMENTO_TIPO_COMPRA,
        'contacto': contacto.id if contacto else None,
        'soporte': factura.numero,
        'fecha': _iso(fecha),
        'fecha_contable': _iso(fecha),
        'fecha_vence': _iso(factura.fecha_vence or fecha),
        'plazo_pago': _plazo_pago(factura, contacto, advertencias),
        'metodo_pago': _metodo_pago(factura.medio_pago),
        'almacen': almacen.id if almacen else None,
        'detalles': [_sin_impuestos_internos(detalle) for detalle in detalles],
    }

    return {
        'recepcion': {
            'id': str(documento_id),
            'cufe': cufe,
            'numero': recibido.get('numero') or factura.numero,
            'fecha_emision': recibido.get('fecha_emision') or _iso(fecha),
            'total_a_pagar': recibido.get('total_a_pagar'),
        },
        'documento': documento,
        'proveedor': datos_proveedor,
        'totales': {clave: _texto_decimal(valor) for clave, valor in totales.items()},
        'totales_xml': {
            'subtotal': _texto_decimal(factura.totales.subtotal),
            'descuentos': _texto_decimal(factura.totales.descuentos),
            'cargos': _texto_decimal(factura.totales.cargos),
            'anticipos': _texto_decimal(factura.totales.anticipos),
            'con_impuestos': _texto_decimal(factura.totales.con_impuestos),
            'total': _texto_decimal(factura.totales.total),
        },
        'errores': _errores(advertencias),
        'advertencias': _advertencias(advertencias),
    }


def crear(
    documento_id, datos: dict | None = None, usuario: str | None = None,
    almacen=None, item=None, cliente: Rededoc = None,
) -> GenDocumento:
    """
    Graba como compra (borrador) la factura recibida `documento_id`. `usuario`
    queda en `documento.usuario`: el correo de quien graba, o una marca como
    `sistema` si lo hace un proceso.

    Con `datos` (el `documento` de `preparar`, corregido por el usuario) graba
    su encabezado y sus detalles, y `almacen` no se usa. Sin `datos` arma la
    propuesta de `preparar` (con `almacen`, si llega) y la graba tal cual,
    salvo que traiga `errores`: entonces 400 con ellos, para que una persona la
    revise.

    `item` llena los huecos en los dos casos (una factura de restaurante: todo
    lo que no se conoce es "restaurante"). Sin `datos`, va en las líneas sin
    equivalencia o sin código; las que la tienen conservan su ítem. Con
    `datos`, va en las líneas de ítem que llegan sin `item`; las demás se
    graban como llegan.

    Si el documento no trae `contacto`, usa el contacto con el NIT del XML o, si
    no hay, crea el proveedor con los datos del XML; 400 si no alcanzan.

    En una transacción: crea el proveedor si hace falta, crea la compra con su
    CUFE y `electronico_recepcion_id`, marca al contacto como proveedor y, de
    último, marca la factura con `registrar-compra` (quitando antes una marca
    huérfana). Si rededoc falla, no queda nada. No aprende equivalencias
    (`item-equivalencia/`). Correrlo dos veces con la misma factura no deja dos
    compras: la segunda choca con `gen_documento_electronico_recepcion_unico`.

    `ErrorFacturaElectronica` si la factura no se puede registrar; el
    `ValidationError` del serializer si el documento no es válido. Una línea
    de ítem sin ítem es 400 (`linea_sin_item` con su `linea`): el serializer
    del documento la dejaría pasar.
    """
    emisor_id = _emisor_id()
    cliente = cliente or Rededoc()
    recibido = _recibido(cliente, documento_id, emisor_id)
    _validar_recibido(recibido)
    huerfana = _referencia_huerfana(recibido)
    datos_proveedor = None
    if datos is None:
        propuesta = _propuesta(cliente, documento_id, emisor_id, recibido, huerfana, almacen, item)
        errores = _todos_los_errores(propuesta)
        if errores:
            raise ErrorFacturaElectronica({
                'detail': 'La factura necesita revisión antes de grabarse como compra.',
                'errores': errores,
            })
        datos = propuesta['documento']
        cufe = propuesta['recepcion']['cufe']
        datos_proveedor = propuesta['proveedor']
    else:
        cufe = recibido.get('cufe_cude')
        _validar_no_registrada(cufe, documento_id)
        if datos.get('contacto') is None:
            # Solo aquí hace falta el XML: de él sale el proveedor.
            factura, _ = _factura(cliente, documento_id, emisor_id, recibido)
            existente = _contacto(factura.proveedor, [])
            if existente is not None:
                datos = {**datos, 'contacto': existente.id}
            else:
                datos_proveedor = _proveedor(factura.proveedor)

    if datos is not None and item is not None:
        datos = {**datos, 'detalles': [_con_item(detalle, item) for detalle in datos.get('detalles') or []]}

    serializer = GenDocumentoCrearSerializer(data=datos)
    serializer.is_valid(raise_exception=True)
    validado = serializer.validated_data
    if getattr(validado.get('documento_tipo'), 'id', None) != DOCUMENTO_TIPO_COMPRA:
        raise ErrorFacturaElectronica('Desde una factura recibida solo se crea una compra (tipo 5).')
    sin_item = [
        {
            'codigo': 'linea_sin_item',
            'mensaje': f'Línea {posicion}: elija el ítem.',
            'linea': posicion,
        }
        for posicion, detalle in enumerate(validado.get('documentos_detalles_documento_rel') or [], start=1)
        if detalle.get('tipo_registro', 'I') == 'I' and detalle.get('item') is None
    ]
    if sin_item:
        raise ErrorFacturaElectronica({
            'detail': 'Hay líneas de ítem sin ítem.',
            'errores': sin_item,
        })
    proveedor_serializer = None
    if validado.get('contacto') is None:
        proveedor_serializer = _proveedor_serializer(datos_proveedor)

    with transaction.atomic():
        try:
            with transaction.atomic():
                if proveedor_serializer is not None:
                    documento = serializer.save(contacto=proveedor_serializer.save())
                else:
                    documento = serializer.save()
                documento.cue = cufe
                documento.electronico_recepcion_id = documento_id
                documento.usuario = usuario
                documento.save(update_fields=['cue', 'electronico_recepcion_id', 'usuario'])
        except IntegrityError:
            raise ErrorFacturaElectronica('La factura ya existe en torio como compra.')

        contacto = documento.contacto
        if not contacto.proveedor:
            contacto.proveedor = True
            contacto.save(update_fields=['proveedor'])

        if huerfana:
            respuesta = cliente.desvincular_compra_recibido(documento_id, emisor_id)
            if respuesta['error']:
                raise _error_rededoc(respuesta)
        respuesta = cliente.registrar_compra_recibido(documento_id, emisor_id, str(documento.id))
        if respuesta['error']:
            raise _error_rededoc(respuesta)
    return documento


def _con_item(detalle, item):
    """
    El detalle que manda el front con `item` si es una línea de ítem que llega
    sin él; si no, tal cual. Lo que no es un objeto lo rechaza el serializer.
    """
    if not isinstance(detalle, dict):
        return detalle
    if detalle.get('tipo_registro', 'I') != 'I' or detalle.get('item') not in (None, ''):
        return detalle
    return {**detalle, 'item': item.id}


def desvincular_al_confirmar(documento):
    """
    Al eliminar o anular una compra que salió de una factura recibida, le quita
    a la factura la marca de compra en rededoc, después del COMMIT: la operación
    no espera a rededoc ni se cae por él. Si falla, queda en el log, y la marca
    huérfana se reemplaza la próxima vez que se grabe esa factura (`crear`).
    """
    recepcion_id = documento.electronico_recepcion_id
    if not recepcion_id:
        return
    documento_id = documento.id
    transaction.on_commit(lambda: _desvincular(recepcion_id, documento_id))


def _desvincular(recepcion_id, documento_id):
    try:
        respuesta = Rededoc().desvincular_compra_recibido(recepcion_id, _emisor_id())
    except Exception:  # noqa: BLE001 — después del COMMIT no hay a quién responderle
        logger.exception('recepcion_compra.desvincular_fallo documento=%s recepcion=%s', documento_id, recepcion_id)
        return
    if respuesta['error']:
        logger.warning(
            'recepcion_compra.desvincular_fallo documento=%s recepcion=%s status=%s datos=%s',
            documento_id, recepcion_id, respuesta['status'], respuesta['datos'],
        )


# ---- rededoc --------------------------------------------------------------

def _factura(cliente, documento_id, emisor_id, recibido) -> tuple[ubl.Factura, str | None]:
    """La factura leída del XML de rededoc y su CUFE (el de rededoc, o el del XML)."""
    respuesta = cliente.descargar_xml_factura_recibido(documento_id, emisor_id)
    if respuesta['error']:
        raise _error_rededoc(respuesta)
    try:
        factura = ubl.leer(respuesta['datos'])
    except ubl.XmlInvalido as error:
        raise ErrorFacturaElectronica(f'No se pudo leer el XML de la factura: {error}')

    cufe = recibido.get('cufe_cude') or factura.cufe
    if factura.cufe and cufe and factura.cufe.lower() != cufe.lower():
        raise ErrorFacturaElectronica('El CUFE del XML no coincide con el del documento recibido.')
    return factura, cufe


def _recibido(cliente, documento_id, emisor_id) -> dict:
    respuesta = cliente.consultar_detalle_documento_recibido(documento_id, emisor_id)
    if respuesta['error']:
        if respuesta['status'] == 404:
            raise ErrorFacturaElectronica('El documento no existe.', status=404)
        raise _error_rededoc(respuesta)
    return respuesta['datos'] or {}


def _validar_recibido(recibido: dict):
    if recibido.get('documento_tipo') != 'factura_venta':
        raise ErrorFacturaElectronica('Por ahora solo se preparan compras desde facturas.')
    if recibido.get('verificacion_estado') != 'valido':
        raise ErrorFacturaElectronica(
            'La DIAN no ha confirmado la factura como válida '
            f"(verificación: {recibido.get('verificacion_estado') or 'sin dato'})."
        )
    if recibido.get('estado_descartado'):
        raise ErrorFacturaElectronica('La factura está descartada.')


def _referencia_huerfana(recibido: dict):
    """
    Si rededoc tiene la factura marcada como compra, la referencia de esa marca
    cuando apunta a una compra de torio que ya no existe o está anulada (el
    desvincular de `desvincular_al_confirmar` falló), o None si no tiene marca.
    Una marca de una compra vigente, o de algo que no es un documento de torio,
    es 400: la factura ya está registrada.
    """
    if not recibido.get('registro_compra'):
        return None
    referencia = str(recibido.get('referencia_externa') or '').strip()
    vigente = (
        not referencia.isdigit()
        or GenDocumento.objects.filter(pk=int(referencia), estado_anulado=False).exists()
    )
    if vigente:
        raise ErrorFacturaElectronica(
            f"La factura ya está registrada como compra (referencia {referencia or 'sin dato'})."
        )
    return referencia


def _validar_no_registrada(cufe, documento_id):
    vigentes = GenDocumento.objects.filter(estado_anulado=False)
    existente = vigentes.filter(electronico_recepcion_id=documento_id).order_by('id').first()
    if existente is None and cufe:
        existente = (
            vigentes
            .filter(documento_tipo_id__in=DOCUMENTO_TIPOS_COMPRA, cue__iexact=cufe)
            .order_by('id')
            .first()
        )
    if existente is not None:
        raise ErrorFacturaElectronica(
            f'La factura ya existe en torio como el documento {existente.id}.'
        )


# ---- encabezado -----------------------------------------------------------

def _contacto(proveedor: ubl.Proveedor, advertencias: list):
    """
    El contacto con el NIT del proveedor, primero los marcados como proveedor.
    Uno sin marcar se usa igual, con advertencia: las equivalencias y la fase
    de grabar sí lo exigen.
    """
    nit = proveedor.numero_identificacion
    if not nit:
        _advertir(advertencias, 'proveedor_sin_identificacion', 'El XML no trae la identificación del proveedor.')
        return None
    candidatos = list(
        GenContacto.objects.filter(numero_identificacion=nit).order_by('-proveedor', 'id')[:2]
    )
    if not candidatos:
        _advertir(
            advertencias, 'proveedor_inexistente',
            f'El proveedor {nit} no existe en torio: al grabar se crea con los datos del XML.',
        )
        return None
    contacto = candidatos[0]
    if len(candidatos) > 1:
        _advertir(
            advertencias, 'proveedor_repetido',
            f'Hay varios contactos con la identificación {nit}: se tomó {contacto.nombre_corto} '
            f'(id {contacto.id}).',
        )
    if not contacto.proveedor:
        _advertir(
            advertencias, 'proveedor_sin_marcar',
            f'El contacto {contacto.nombre_corto} no está marcado como proveedor: al grabar se marca.',
        )
    return contacto


def _advertir_soporte_repetido(contacto, numero, advertencias):
    """Una compra hecha a mano antes de existir el CUFE: no bloquea, avisa."""
    repetida = (
        GenDocumento.objects
        .filter(
            documento_tipo_id=DOCUMENTO_TIPO_COMPRA, contacto=contacto,
            soporte=numero, estado_anulado=False,
        )
        .order_by('id')
        .first()
    )
    if repetida is not None:
        _advertir(
            advertencias, 'soporte_repetido',
            f'Ya hay una compra de este proveedor con el soporte {numero} (documento {repetida.id}).',
        )


def _plazo_pago(factura: ubl.Factura, contacto, advertencias):
    if factura.forma_pago == FORMA_PAGO_CONTADO:
        plazo = GenPlazoPago.objects.filter(dias=0).order_by('id').first()
        return plazo.id if plazo else None
    if factura.forma_pago != FORMA_PAGO_CREDITO:
        return None
    if factura.fecha and factura.fecha_vence:
        dias = (factura.fecha_vence - factura.fecha).days
        plazo = GenPlazoPago.objects.filter(dias=dias).order_by('id').first()
        if plazo is not None:
            return plazo.id
    if contacto is not None and contacto.plazo_pago_proveedor_id:
        return contacto.plazo_pago_proveedor_id
    _advertir(
        advertencias, 'plazo_pago_sin_equivalente',
        'La factura es a crédito y no hay un plazo de pago que corresponda.',
    )
    return None


def _metodo_pago(codigo):
    if not codigo:
        return None
    metodo = GenMetodoPago.objects.filter(codigo=codigo).order_by('id').first()
    return metodo.id if metodo else None


def _proveedor(proveedor: ubl.Proveedor) -> dict:
    """Los datos del XML con los ids de torio ya resueltos, para crear el contacto."""
    identificacion = (
        GenIdentificacion.objects.filter(codigo=proveedor.tipo_identificacion).order_by('id').first()
        if proveedor.tipo_identificacion else None
    )
    ciudad = (
        GenCiudad.objects.filter(codigo=proveedor.municipio).order_by('id').first()
        if proveedor.municipio else None
    )
    return {
        'numero_identificacion': proveedor.numero_identificacion,
        'digito_verificacion': proveedor.digito_verificacion,
        'identificacion': identificacion.id if identificacion else None,
        'tipo_persona': TIPO_PERSONA_POR_ORGANIZACION.get(proveedor.tipo_organizacion),
        'nombre_corto': _recortado(proveedor.razon_social, 200),
        'ciudad': ciudad.id if ciudad else None,
        'direccion': _recortado(proveedor.direccion, 100),
        'correo': _recortado(proveedor.correo, 500),
        'telefono': _recortado(_telefono_limpio(proveedor.telefono), 50),
    }


def _recortado(texto, largo):
    """Sin espacios a los lados y al largo de la columna; None si queda vacío."""
    texto = (texto or '').strip()[:largo]
    return texto or None


def _proveedor_faltantes(datos: dict | None) -> list[str]:
    """Lo que falta en `datos` (de `_proveedor`) para crear el contacto."""
    datos = datos or {}
    return [nombre for campo, nombre in CAMPOS_PROVEEDOR_REQUERIDOS.items() if not datos.get(campo)]


def _proveedor_serializer(datos: dict | None) -> GenContactoSerializer:
    """
    El serializer, ya validado, del proveedor nuevo con los datos del XML: se
    graba dentro de la transacción de `crear`. 400 si los datos no alcanzan.
    """
    if not datos or not datos.get('numero_identificacion'):
        raise ErrorFacturaElectronica(
            'La compra lleva el proveedor y el XML no trae su identificación para crearlo.'
        )
    faltantes = _proveedor_faltantes(datos)
    if faltantes:
        raise ErrorFacturaElectronica(
            f"No se puede crear el proveedor {datos['numero_identificacion']} con los datos del "
            f"XML: falta {', '.join(faltantes)}. Créelo y elíjalo en la compra."
        )
    serializer = GenContactoSerializer(data={**datos, 'proveedor': True})
    if not serializer.is_valid():
        raise ErrorFacturaElectronica({
            'detail': (
                f"No se puede crear el proveedor {datos['numero_identificacion']} con los datos "
                'del XML. Créelo y elíjalo en la compra.'
            ),
            'errores': [
                f'{campo}: {mensaje}'
                for campo, mensajes in serializer.errors.items()
                for mensaje in mensajes
            ],
        })
    return serializer


def _telefono_limpio(telefono):
    """
    Solo los dígitos: el XML lo trae como lo escribió el proveedor
    ("(604) 444-12-34", "+57 300 123 4567"). Va al `telefono` del contacto, que
    es libre; el `celular` sí exige E.164 y por eso no se llena desde aquí.
    """
    digitos = re.sub(r'\D', '', telefono or '')
    return digitos or None


# ---- detalles -------------------------------------------------------------

def _detalles(factura: ubl.Factura, contacto, almacen, item_defecto=None) -> list[dict]:
    """
    Las líneas de la propuesta, cada una con sus avisos en `_avisos`. El ítem
    de cada línea es el de su equivalencia; si no tiene, `item_defecto`.
    """
    equivalencias = {}
    if contacto is not None:
        codigos = {linea.codigo for linea in factura.lineas if linea.codigo}
        equivalencias = dict(
            GenItemEquivalencia.objects
            .filter(contacto=contacto, codigo__in=codigos, item__inactivo=False)
            .values_list('codigo', 'item_id')
        )
    impuestos = _ImpuestosCompra()

    detalles = []
    for linea in factura.lineas:
        etiqueta = f'Línea {linea.numero}'
        avisos = []
        item = equivalencias.get(linea.codigo) if linea.codigo else None
        if item is None and item_defecto is not None:
            item = item_defecto.id
        if item is None:
            if not linea.codigo:
                _advertir(avisos, 'linea_sin_codigo', f'{etiqueta}: no trae código del proveedor; elija el ítem.')
            else:
                _advertir(
                    avisos, 'linea_sin_item',
                    f'{etiqueta}: el código {linea.codigo} no tiene equivalencia; elija el ítem.',
                )
        if linea.cargo:
            _advertir(
                avisos, 'linea_con_cargo',
                f'{etiqueta}: trae un cargo de {linea.cargo} que la compra no lleva.',
            )

        bruto = linea.cantidad * linea.precio
        porcentaje_descuento = (
            (linea.descuento / bruto * CIEN).quantize(SEIS_DECIMALES) if bruto and linea.descuento else CERO
        )
        detalles.append({
            'tipo_registro': 'I',
            'item': item,
            'cantidad': linea.cantidad.quantize(SEIS_DECIMALES),
            'precio': linea.precio.quantize(SEIS_DECIMALES),
            'porcentaje_descuento': porcentaje_descuento,
            'detalle': linea.descripcion[:LARGO_DETALLE] or None,
            'almacen': almacen.id if almacen else None,
            '_impuestos': impuestos.de_la_linea(linea, etiqueta, avisos),
            '_avisos': avisos,
            'xml': {
                'numero': linea.numero,
                'codigo': linea.codigo,
                'descripcion': linea.descripcion,
                'unidad': linea.unidad,
                'subtotal': _texto_decimal(linea.subtotal),
            },
        })
    return detalles


class _ImpuestosCompra:
    """El `GenImpuesto` de compra de cada (tipo, porcentaje), buscado una sola vez."""

    def __init__(self):
        self._cache = {}

    def buscar(self, tipo, porcentaje):
        clave = (tipo, porcentaje)
        if clave not in self._cache:
            self._cache[clave] = (
                GenImpuesto.objects
                .filter(
                    impuesto_tipo__codigo=tipo, porcentaje=porcentaje, porcentaje_base=100,
                    compra=True, operacion__gt=0,
                )
                .order_by('id')
                .first()
            )
        return self._cache[clave]

    def de_la_linea(self, linea: ubl.Linea, etiqueta, advertencias) -> list:
        encontrados = []
        for impuesto in linea.impuestos:
            nombre = NOMBRE_ESQUEMA.get(impuesto.esquema, impuesto.esquema or 'sin esquema')
            tipo = IMPUESTO_TIPO_POR_ESQUEMA.get(impuesto.esquema)
            if tipo is None:
                _advertir(
                    advertencias, 'impuesto_no_llevado',
                    f'{etiqueta}: el impuesto {nombre} ({impuesto.valor}) no se lleva a la compra.',
                )
                continue
            if impuesto.porcentaje is None:
                _advertir(
                    advertencias, 'impuesto_por_unidad',
                    f'{etiqueta}: el {nombre} es por unidad y no tiene equivalente.',
                )
                continue
            if impuesto.porcentaje == 0:
                continue
            encontrado = self.buscar(tipo, impuesto.porcentaje)
            if encontrado is None:
                _advertir(
                    advertencias, 'impuesto_sin_equivalente',
                    f'{etiqueta}: no hay un impuesto de compra {nombre} {impuesto.porcentaje.normalize()}%.',
                )
                continue
            encontrados.append(encontrado)
        return encontrados


def _sin_impuestos_internos(detalle: dict) -> dict:
    """
    El detalle como lo recibe el front: ids de impuesto, decimales como texto y
    los avisos de la línea en `errores` y `advertencias`. El serializer del
    documento ignora esas dos claves cuando el front lo devuelve.
    """
    salida = {clave: valor for clave, valor in detalle.items() if not clave.startswith('_')}
    salida['impuestos_ids'] = [impuesto.id for impuesto in detalle['_impuestos']]
    salida['errores'] = _errores(detalle['_avisos'])
    salida['advertencias'] = _advertencias(detalle['_avisos'])
    for clave in ('cantidad', 'precio', 'porcentaje_descuento'):
        salida[clave] = _texto_decimal(salida[clave])
    return salida


# ---- totales --------------------------------------------------------------

def _totales(detalles: list[dict]) -> dict:
    """
    Lo que torio calcularía al guardar, con la fórmula y el redondeo de
    `GenDocumentoDetalle.calcular`. Sin retenciones: esas las pone torio.
    """
    subtotal = descuento = impuesto = CERO
    for detalle in detalles:
        sub = redondear_moneda(detalle['cantidad'] * detalle['precio'])
        desc = redondear_moneda(sub * detalle['porcentaje_descuento'] / CIEN)
        bruto = sub - desc
        for gen_impuesto in detalle['_impuestos']:
            base = redondear_moneda(bruto * gen_impuesto.porcentaje_base / CIEN)
            impuesto += redondear_moneda(base * gen_impuesto.porcentaje / CIEN)
        subtotal += sub
        descuento += desc
    return {
        'subtotal': subtotal,
        'descuento': descuento,
        'impuesto': impuesto,
        'total': subtotal - descuento + impuesto,
    }


def _advertir_totales(factura: ubl.Factura, totales: dict, advertencias: list):
    xml = factura.totales
    if factura.moneda and factura.moneda != 'COP':
        _advertir(
            advertencias, 'moneda_extranjera',
            f'La factura está en {factura.moneda}: los valores no se convierten.',
        )
    if xml.descuentos:
        _advertir(
            advertencias, 'descuento_global',
            f'La factura trae descuentos globales por {xml.descuentos} que la compra no lleva.',
        )
    if xml.cargos:
        _advertir(
            advertencias, 'cargo_global',
            f'La factura trae cargos globales por {xml.cargos} que la compra no lleva.',
        )
    if xml.anticipos:
        _advertir(advertencias, 'anticipo', f'La factura trae anticipos por {xml.anticipos}.')
    diferencia = totales['total'] - xml.con_impuestos
    if diferencia:
        _advertir(
            advertencias, 'diferencia_total',
            f'El total calculado ({totales["total"]}) difiere del de la factura '
            f'({xml.con_impuestos}) en {diferencia}.',
        )


# ---- formato --------------------------------------------------------------

def _advertir(advertencias: list, codigo: str, mensaje: str):
    """
    `codigo` es estable (lo lee un proceso); `mensaje` es para la persona. Al
    responder se separan en `errores` (los de `CODIGOS_ERROR`) y `advertencias`.
    """
    advertencias.append({'codigo': codigo, 'mensaje': mensaje})


def _errores(avisos: list) -> list:
    return [aviso for aviso in avisos if aviso['codigo'] in CODIGOS_ERROR]


def _advertencias(avisos: list) -> list:
    return [aviso for aviso in avisos if aviso['codigo'] not in CODIGOS_ERROR]


def _todos_los_errores(propuesta: dict) -> list:
    """
    Los `errores` del documento y los de cada línea, en una lista: los de línea
    con `linea`, su posición (desde 1) en `documento.detalles`.
    """
    errores = list(propuesta['errores'])
    for posicion, detalle in enumerate(propuesta['documento']['detalles'], start=1):
        errores.extend({**error, 'linea': posicion} for error in detalle['errores'])
    return errores


def _iso(fecha: date | None):
    return fecha.isoformat() if fecha else None


def _texto_decimal(valor: Decimal) -> str:
    """Como texto, sin ceros de más: el JSON de DRF pasaría un Decimal a float."""
    if valor == valor.to_integral():
        return str(valor.quantize(Decimal('1')))
    return format(valor.normalize(), 'f')
