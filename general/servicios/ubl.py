"""
Lectura de una factura electrónica (UBL 2.1 DIAN) recibida de un proveedor.
Solo transforma bytes en datos: no toca la base.

El XML lo escribe un tercero, así que se lee con `defusedxml`: sin DTD, sin
entidades externas (XXE) y sin expansiones de entidades. Si llega el
AttachedDocument que exige la DIAN, se lee la factura que trae incrustada.

Por ahora solo facturas (`Invoice`): las notas crédito y débito traen otras
etiquetas para las líneas y los totales, y piden resolver la factura que
corrigen. Lo que no viene o no se entiende queda en None o en cero: decidir qué
hacer con eso es de quien arma la compra (`recepcion_compra`), no de aquí.
"""
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

CBC = 'urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2'
CAC = 'urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2'
NS = {'cbc': CBC, 'cac': CAC}

FACTURA = 'Invoice'
ATTACHED = 'AttachedDocument'

CERO = Decimal('0')


class XmlInvalido(Exception):
    """El XML no se puede leer como una factura. El mensaje dice por qué."""


@dataclass
class Impuesto:
    esquema: str  # TaxScheme/ID: 01 IVA, 04 INC, 03 ICA...
    porcentaje: Decimal | None  # None si es por unidad (la bolsa, por ejemplo)
    base: Decimal
    valor: Decimal


@dataclass
class Linea:
    numero: str
    codigo: str | None  # SellersItemIdentification, o StandardItemIdentification
    descripcion: str
    cantidad: Decimal
    unidad: str | None
    precio: Decimal  # por unidad, antes de descuentos y cargos (ver `_precio`)
    descuento: Decimal
    cargo: Decimal
    subtotal: Decimal  # LineExtensionAmount: ya neto de descuentos y cargos
    impuestos: list[Impuesto] = field(default_factory=list)


@dataclass
class Proveedor:
    numero_identificacion: str | None
    digito_verificacion: str | None
    tipo_identificacion: str | None  # código DIAN: 31 NIT, 13 cédula...
    tipo_organizacion: str | None  # 1 jurídica, 2 natural
    razon_social: str | None
    municipio: str | None  # código DANE
    direccion: str | None
    correo: str | None
    telefono: str | None


@dataclass
class Totales:
    subtotal: Decimal  # LineExtensionAmount
    base: Decimal  # TaxExclusiveAmount
    con_impuestos: Decimal  # TaxInclusiveAmount
    descuentos: Decimal  # AllowanceTotalAmount: los globales, no los de línea
    cargos: Decimal  # ChargeTotalAmount
    anticipos: Decimal  # PrepaidAmount
    total: Decimal  # PayableAmount


@dataclass
class Factura:
    numero: str | None
    cufe: str | None
    fecha: date | None
    fecha_vence: date | None
    forma_pago: str | None  # PaymentMeans/ID: 1 contado, 2 crédito
    medio_pago: str | None  # PaymentMeansCode
    moneda: str | None
    proveedor: Proveedor
    totales: Totales
    lineas: list[Linea]


def leer(contenido: bytes) -> Factura:
    """La factura de `contenido`. `XmlInvalido` si no es una que se pueda leer."""
    raiz = _parsear(contenido)
    if _nombre(raiz) == ATTACHED:
        incrustado = _texto(raiz, 'cac:Attachment/cac:ExternalReference/cbc:Description')
        if not incrustado:
            raise XmlInvalido('El AttachedDocument no trae el documento incrustado.')
        raiz = _parsear(incrustado.encode('utf-8'))
    if _nombre(raiz) != FACTURA:
        raise XmlInvalido(f'El XML no es una factura ({_nombre(raiz)}).')

    return Factura(
        numero=_texto(raiz, 'cbc:ID'),
        cufe=_texto(raiz, 'cbc:UUID'),
        fecha=_fecha(_texto(raiz, 'cbc:IssueDate')),
        fecha_vence=_fecha(
            _texto(raiz, 'cbc:DueDate') or _texto(raiz, 'cac:PaymentMeans/cbc:PaymentDueDate')
        ),
        forma_pago=_texto(raiz, 'cac:PaymentMeans/cbc:ID'),
        medio_pago=_texto(raiz, 'cac:PaymentMeans/cbc:PaymentMeansCode'),
        moneda=_texto(raiz, 'cbc:DocumentCurrencyCode'),
        proveedor=_proveedor(raiz),
        totales=_totales(raiz.find('cac:LegalMonetaryTotal', NS)),
        lineas=[_linea(nodo) for nodo in raiz.findall('cac:InvoiceLine', NS)],
    )


def _parsear(contenido: bytes):
    try:
        return ElementTree.fromstring(contenido, forbid_dtd=True)
    except DefusedXmlException:
        raise XmlInvalido('El XML trae DTD o entidades, que no se aceptan.')
    except ParseError as error:
        raise XmlInvalido(f'El XML está dañado: {error}')


def _proveedor(raiz) -> Proveedor:
    parte = raiz.find('cac:AccountingSupplierParty', NS)
    if parte is None:
        return Proveedor(*([None] * 9))
    fiscal = parte.find('cac:Party/cac:PartyTaxScheme', NS)
    nit = fiscal.find('cbc:CompanyID', NS) if fiscal is not None else None
    # Con `is None` y no con `or`: un elemento sin hijos es falso en ElementTree.
    direccion = parte.find('cac:Party/cac:PhysicalLocation/cac:Address', NS)
    if direccion is None and fiscal is not None:
        direccion = fiscal.find('cac:RegistrationAddress', NS)
    return Proveedor(
        numero_identificacion=_limpio(nit.text) if nit is not None else None,
        digito_verificacion=_limpio(nit.get('schemeID')) if nit is not None else None,
        tipo_identificacion=_limpio(nit.get('schemeName')) if nit is not None else None,
        tipo_organizacion=_texto(parte, 'cbc:AdditionalAccountID'),
        razon_social=(
            _texto(fiscal, 'cbc:RegistrationName')
            or _texto(parte, 'cac:Party/cac:PartyName/cbc:Name')
        ),
        municipio=_texto(direccion, 'cbc:ID'),
        direccion=_texto(direccion, 'cac:AddressLine/cbc:Line'),
        correo=_texto(parte, 'cac:Party/cac:Contact/cbc:ElectronicMail'),
        telefono=_texto(parte, 'cac:Party/cac:Contact/cbc:Telephone'),
    )


def _totales(nodo) -> Totales:
    def valor(etiqueta):
        return _decimal(_texto(nodo, f'cbc:{etiqueta}'))

    return Totales(
        subtotal=valor('LineExtensionAmount'),
        base=valor('TaxExclusiveAmount'),
        con_impuestos=valor('TaxInclusiveAmount'),
        descuentos=valor('AllowanceTotalAmount'),
        cargos=valor('ChargeTotalAmount'),
        anticipos=valor('PrepaidAmount'),
        total=valor('PayableAmount'),
    )


def _impuestos(nodo) -> list[Impuesto]:
    impuestos = []
    for subtotal in nodo.findall('cac:TaxTotal/cac:TaxSubtotal', NS):
        porcentaje = _texto(subtotal, 'cac:TaxCategory/cbc:Percent')
        impuestos.append(Impuesto(
            esquema=_texto(subtotal, 'cac:TaxCategory/cac:TaxScheme/cbc:ID') or '',
            porcentaje=_decimal(porcentaje) if porcentaje is not None else None,
            base=_decimal(_texto(subtotal, 'cbc:TaxableAmount')),
            valor=_decimal(_texto(subtotal, 'cbc:TaxAmount')),
        ))
    return impuestos


def _linea(nodo) -> Linea:
    nodo_cantidad = nodo.find('cbc:InvoicedQuantity', NS)
    cantidad = _decimal(nodo_cantidad.text if nodo_cantidad is not None else None)
    descuento = cargo = CERO
    for ajuste in nodo.findall('cac:AllowanceCharge', NS):
        monto = _decimal(_texto(ajuste, 'cbc:Amount'))
        if (_texto(ajuste, 'cbc:ChargeIndicator') or '').lower() == 'true':
            cargo += monto
        else:
            descuento += monto
    return Linea(
        numero=_texto(nodo, 'cbc:ID') or '',
        codigo=(
            _texto(nodo, 'cac:Item/cac:SellersItemIdentification/cbc:ID')
            or _texto(nodo, 'cac:Item/cac:StandardItemIdentification/cbc:ID')
        ),
        descripcion=_texto(nodo, 'cac:Item/cbc:Description') or '',
        cantidad=cantidad,
        unidad=_limpio(nodo_cantidad.get('unitCode')) if nodo_cantidad is not None else None,
        precio=_precio(nodo, cantidad, descuento, cargo),
        descuento=descuento,
        cargo=cargo,
        subtotal=_decimal(_texto(nodo, 'cbc:LineExtensionAmount')),
        impuestos=_impuestos(nodo),
    )


def _precio(nodo, cantidad, descuento, cargo) -> Decimal:
    """
    El precio por unidad, despejado del subtotal de la línea, que ya es neto de
    descuentos y cargos. No sale de `PriceAmount / BaseQuantity`: hay
    proveedores que ponen en `BaseQuantity` la cantidad de la línea con un
    `PriceAmount` que ya es unitario, y dividir lo deja por debajo del real.
    Sin cantidad o sin subtotal no hay de dónde despejarlo: queda `PriceAmount`.
    """
    subtotal = _texto(nodo, 'cbc:LineExtensionAmount')
    if not cantidad or subtotal is None:
        return _decimal(_texto(nodo, 'cac:Price/cbc:PriceAmount'))
    return (_decimal(subtotal) + descuento - cargo) / cantidad


def _nombre(nodo) -> str:
    return nodo.tag.rsplit('}', 1)[-1]


def _texto(nodo, ruta) -> str | None:
    if nodo is None:
        return None
    hallado = nodo.find(ruta, NS)
    return _limpio(hallado.text) if hallado is not None else None


def _limpio(texto) -> str | None:
    texto = (texto or '').strip()
    return texto or None


def _decimal(texto) -> Decimal:
    try:
        return Decimal((texto or '0').strip())
    except InvalidOperation:
        return CERO


def _fecha(texto) -> date | None:
    try:
        return date.fromisoformat(texto) if texto else None
    except ValueError:
        return None
