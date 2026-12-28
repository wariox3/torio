"""
Recepción electrónica de compra, bajo `/compra/utilidad/recepcion/<acción>/`: la
bandeja de rededoc del emisor de la empresa (documentos, correos, eventos RADIAN y
adjuntos) y lo que se hace con ella, hasta crear la compra. Toda la vista es una
utilidad y exige un solo permiso, `compra.U.recepcion` (`GenSeguridadPermiso`).

Estuvo en `/general/electronico/recepcion/` hasta 2026-12-12. Los servicios siguen
en general (`general/servicios/factura_electronica.py`, `recepcion_compra.py`).
"""
from django.http import HttpResponse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from general.serializers import GenDocumentoSerializer
from general.serializers.recepcion_persona import RecepcionPersonaSerializer
from general.servicios import factura_electronica as servicio
from general.servicios import recepcion_compra
from general.models import GenItem
from inventario.models import InvAlmacen
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad

PERMISO_RECEPCION = ('compra', 'U', 'recepcion')


class RecepcionDocumentoQuerySerializer(serializers.Serializer):
    desde = serializers.DateField(required=False, help_text='Fecha de emisión desde (AAAA-MM-DD), inclusive.')
    hasta = serializers.DateField(required=False, help_text='Fecha de emisión hasta (AAAA-MM-DD), inclusive.')
    page = serializers.IntegerField(min_value=1, default=1)
    page_size = serializers.IntegerField(
        min_value=1, max_value=servicio.RECEPCION_PAGINA_MAXIMA, default=servicio.RECEPCION_PAGINA,
    )
    search = serializers.CharField(
        max_length=150, required=False,
        help_text='CUFE completo, NIT del proveedor por el comienzo, o número y razón social en cualquier parte.',
    )
    documento_tipo = serializers.ChoiceField(choices=servicio.RECEPCION_DOCUMENTO_TIPOS, required=False)
    proveedor = serializers.RegexField(
        r'^\d{1,20}$', required=False, error_messages={'invalid': 'El NIT va solo con dígitos, sin DV.'},
        help_text='NIT exacto del proveedor, sin DV.',
    )
    correo = serializers.IntegerField(min_value=1, required=False, help_text='Id del correo de recepción.')
    verificacion_estado = serializers.ChoiceField(
        choices=servicio.RECEPCION_VERIFICACION_ESTADOS, required=False,
        help_text='Lo que dijo la DIAN al consultar el CUFE.',
    )
    radian_estado = serializers.ChoiceField(
        choices=servicio.RECEPCION_RADIAN_ESTADOS, required=False,
        help_text='El último evento RADIAN registrado sobre la factura.',
    )
    # `true`/`false` como texto y no BooleanField: con query params, DRF vuelve
    # `False` un booleano que no vino, y filtraría siempre.
    estado_recepcion = serializers.ChoiceField(
        choices=('true', 'false'), required=False, help_text='true si la recepción del documento ya terminó.',
    )
    estado_descartado = serializers.ChoiceField(
        choices=('true', 'false'), required=False, help_text='true si el documento está descartado.',
    )
    registro_compra = serializers.ChoiceField(
        choices=('true', 'false'), required=False,
        help_text='true si el documento ya se registró como compra.',
    )
    referencia_externa = serializers.CharField(
        max_length=100, required=False,
        help_text='Código exacto con el que se registró la compra.',
    )
    ordering = serializers.ChoiceField(
        choices=[orden for campo in servicio.RECEPCION_ORDENES for orden in (campo, f'-{campo}')],
        required=False, help_text='Con - delante es descendente. Por defecto, los más recientes primero.',
    )

    def validate(self, attrs):
        if attrs.get('desde') and attrs.get('hasta') and attrs['desde'] > attrs['hasta']:
            raise serializers.ValidationError('La fecha desde no puede ser mayor que la fecha hasta.')
        return attrs


class RecepcionCorreoQuerySerializer(serializers.Serializer):
    desde = serializers.DateField(required=False, help_text='Recibido desde (AAAA-MM-DD), inclusive.')
    hasta = serializers.DateField(required=False, help_text='Recibido hasta (AAAA-MM-DD), inclusive.')
    page = serializers.IntegerField(min_value=1, default=1)
    page_size = serializers.IntegerField(
        min_value=1, max_value=servicio.RECEPCION_PAGINA_MAXIMA, default=servicio.RECEPCION_PAGINA,
    )
    search = serializers.CharField(max_length=150, required=False, help_text='Remitente, asunto o Message-ID.')
    estado = serializers.ChoiceField(choices=servicio.RECEPCION_CORREO_ESTADOS, required=False)
    origen = serializers.ChoiceField(choices=servicio.RECEPCION_CORREO_ORIGENES, required=False)
    ordering = serializers.ChoiceField(
        choices=[orden for campo in servicio.RECEPCION_CORREO_ORDENES for orden in (campo, f'-{campo}')],
        required=False, help_text='Con - delante es descendente. Por defecto, los más recientes primero.',
    )

    def validate(self, attrs):
        if attrs.get('desde') and attrs.get('hasta') and attrs['desde'] > attrs['hasta']:
            raise serializers.ValidationError('La fecha desde no puede ser mayor que la fecha hasta.')
        return attrs


class RecepcionAdjuntoQuerySerializer(serializers.Serializer):
    page = serializers.IntegerField(min_value=1, default=1)
    correo = serializers.IntegerField(min_value=1, required=False, help_text='Id del correo de recepción.')
    documento = serializers.UUIDField(required=False, help_text='Id (uuid) del documento recibido en rededoc.')
    rol = serializers.ChoiceField(
        choices=servicio.RECEPCION_ADJUNTO_ROLES, required=False,
        help_text='xml el recibido, xml_documento el extraído del AttachedDocument, pdf, otro.',
    )
    search = serializers.CharField(max_length=150, required=False, help_text='Busca en el nombre original.')


class RecepcionAdjuntoDescargarQuerySerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text='Id (uuid) del adjunto en rededoc.')


class CufeField(serializers.RegexField):
    def __init__(self, **kwargs):
        super().__init__(
            r'^[0-9a-fA-F]{96}$',
            error_messages={'invalid': 'El CUFE debe tener 96 caracteres hexadecimales.'},
            **kwargs,
        )


class RecepcionDocumentoCargarCufeRequestSerializer(serializers.Serializer):
    cufe = CufeField(help_text='El CUFE o CUDE del documento.')


class RecepcionDocumentoCargarCufesRequestSerializer(serializers.Serializer):
    cufes = serializers.ListField(
        child=CufeField(), min_length=1, max_length=servicio.RECEPCION_CUFES_MAXIMO,
        help_text=f'Los CUFE o CUDE por registrar, hasta {servicio.RECEPCION_CUFES_MAXIMO}.',
    )


class RecepcionDocumentoAccionRequestSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text='Id (uuid) del documento recibido en rededoc.')


class RecepcionDocumentoEventoRequestSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text='Id (uuid) del documento recibido en rededoc.')
    codigo = serializers.ChoiceField(
        choices=servicio.RECEPCION_EVENTO_CODIGOS,
        help_text='030 acuse, 031 reclamo, 032 recibo del bien o servicio, 033 aceptación.',
    )
    persona = RecepcionPersonaSerializer(
        required=False,
        help_text='Obligatoria en 030 y 032: quien recibe. `identificacion` es el id de GenIdentificacion.',
    )
    concepto_reclamo = serializers.CharField(
        max_length=10, required=False, help_text='Solo 031, y obligatorio ahí: código del concepto de reclamo.',
    )

    def validate(self, attrs):
        if attrs['codigo'] in servicio.RECEPCION_EVENTO_CON_PERSONA and not attrs.get('persona'):
            raise serializers.ValidationError(f"El evento {attrs['codigo']} lleva la persona que recibe.")
        if attrs['codigo'] == '031' and not attrs.get('concepto_reclamo'):
            raise serializers.ValidationError('El reclamo (031) lleva su concepto.')
        return attrs


class RecepcionDocumentoAceptarRequestSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text='Id (uuid) del documento recibido en rededoc.')
    persona = RecepcionPersonaSerializer(
        help_text='Quien recibe: va en el 030 y en el 032. `identificacion` es el id de GenIdentificacion.',
    )


class RecepcionDocumentoPrepararQuerySerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text='Id (uuid) de la factura recibida en rededoc.')
    almacen = serializers.PrimaryKeyRelatedField(
        queryset=InvAlmacen.objects.all(), required=False,
        help_text='Opcional: el almacén que va en el documento y en cada línea.',
    )


class RecepcionDocumentoCompraCrearRequestSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text='Id (uuid) de la factura recibida en rededoc.')
    documento = serializers.DictField(
        required=False,
        help_text=(
            'Opcional. El `documento` de `documento-preparar/`, ya corregido: lo que acepta '
            '`POST /general/documento/`. Sin él, la compra '
            'se arma sola desde el XML.'
        ),
    )
    almacen = serializers.PrimaryKeyRelatedField(
        queryset=InvAlmacen.objects.all(), required=False,
        help_text=(
            'Opcional, solo sin `documento`: el almacén que va en el documento y en cada '
            'línea. Con `documento`, el almacén va dentro de él.'
        ),
    )
    item = serializers.PrimaryKeyRelatedField(
        queryset=GenItem.objects.filter(inactivo=False), required=False,
        help_text=(
            'Opcional: el ítem que llena los huecos, por ejemplo en una factura de '
            'restaurante. Sin `documento`, va en las líneas del XML sin equivalencia o sin '
            'código; las que la tienen conservan su ítem. Con `documento`, va en las líneas '
            'de ítem que llegan sin `item`; las demás se graban como llegan.'
        ),
    )


class RecepcionEventoAccionRequestSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text='Id (uuid) del evento en rededoc.')


class RecepcionEventoQuerySerializer(serializers.Serializer):
    page = serializers.IntegerField(min_value=1, default=1)
    page_size = serializers.IntegerField(
        min_value=1, max_value=servicio.RECEPCION_PAGINA_MAXIMA, default=servicio.RECEPCION_PAGINA,
    )
    documento = serializers.UUIDField(required=False, help_text='Id (uuid) del documento recibido en rededoc.')
    estado = serializers.ChoiceField(choices=servicio.RECEPCION_EVENTO_ESTADOS, required=False)
    codigo = serializers.ChoiceField(
        choices=servicio.RECEPCION_EVENTO_CODIGOS, required=False,
        help_text='030 acuse, 031 reclamo, 032 recibo del bien o servicio, 033 aceptación.',
    )
    ordering = serializers.ChoiceField(
        choices=[orden for campo in servicio.RECEPCION_EVENTO_ORDENES for orden in (campo, f'-{campo}')],
        required=False, help_text='Con - delante es descendente. Por defecto, los más recientes primero.',
    )


@extend_schema(tags=['ElectronicoRecepcion'])
@extend_schema(tags=['Compra utilidad recepción'])
class ComRecepcionViewSet(viewsets.GenericViewSet):
    """
    La recepción de documentos electrónicos del emisor de la empresa en rededoc:
    documentos, correos, eventos RADIAN y adjuntos. En todas, el emisor lo pone el
    back desde `gen_rededoc_emisor`, nunca el front.

    `permisos_seguridad` se arma al final del módulo con todas las acciones: una
    acción nueva queda protegida sin declararla.
    """
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]

    @extend_schema(
        summary='Documentos recibidos de proveedores',
        description=(
            'La bandeja de recepción del emisor de la empresa en rededoc. El emisor no se '
            'manda: sale de `gen_rededoc_emisor`. Sin `desde` ni `hasta` no filtra por '
            'fecha. Responde `count`, `page`, `page_size`, el rango aplicado (`desde`, '
            '`hasta`) y `results`; se pagina con `page`.'
        ),
        parameters=[RecepcionDocumentoQuerySerializer],
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['get'], url_path='documento')
    def documento(self, request):
        serializer = RecepcionDocumentoQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        try:
            datos = servicio.recepcion_documento(serializer.validated_data)
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(datos, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Correos recibidos',
        description=(
            'Los correos y cargas manuales que llegaron a la recepción del emisor de la '
            'empresa en rededoc. El emisor no se manda: sale de `gen_rededoc_emisor`. Sin '
            '`desde` ni `hasta` no filtra por fecha; el rango va sobre la fecha de recepción. '
            'Responde `count`, `page`, `page_size`, el rango aplicado y `results`; en cada '
            'correo, `documentos` trae solo los del emisor de la empresa.'
        ),
        parameters=[RecepcionCorreoQuerySerializer],
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['get'], url_path='correo')
    def correo(self, request):
        serializer = RecepcionCorreoQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        try:
            datos = servicio.recepcion_correo(serializer.validated_data)
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(datos, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Eventos RADIAN de los documentos recibidos',
        description=(
            'Los eventos (030 acuse, 031 reclamo, 032 recibo del bien o servicio, 033 '
            'aceptación) que el emisor de la empresa registró sobre sus documentos recibidos. '
            'El emisor no se manda: sale de `gen_rededoc_emisor`. No hay rango de fechas. '
            'Responde `count`, `page`, `page_size`, `desde` y `hasta` en nulo, y `results`; '
            'en cada evento, `estado` dice si la DIAN lo registró, lo rechazó (motivo en '
            '`respuesta_descripcion`) o no se pudo enviar.'
        ),
        parameters=[RecepcionEventoQuerySerializer],
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['get'], url_path='evento')
    def evento(self, request):
        serializer = RecepcionEventoQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        try:
            datos = servicio.recepcion_evento(serializer.validated_data)
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(datos, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Adjuntos recibidos',
        description=(
            'Los archivos que llegaron a la recepción del emisor de la empresa: los de cada '
            'documento (`xml`, `xml_documento`, `pdf`) y los demás del correo (`otro`). Se '
            'filtran con `correo`, `documento`, `rol` y `search`. El emisor no se manda: sale '
            'de `gen_rededoc_emisor`, y lo de otra empresa responde vacío. Responde `count`, '
            '`page`, `page_size` (fijo en 10) y `results`; se pagina con `page`.'
        ),
        parameters=[RecepcionAdjuntoQuerySerializer],
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['get'], url_path='adjunto')
    def adjunto(self, request):
        serializer = RecepcionAdjuntoQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        try:
            datos = servicio.recepcion_adjunto(serializer.validated_data)
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(datos, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Descargar un adjunto recibido',
        description=(
            'El contenido de un adjunto de la recepción del emisor de la empresa, con su '
            'nombre original y siempre como descarga. El emisor no se manda: sale de '
            '`gen_rededoc_emisor`; un adjunto de otra empresa responde 404.'
        ),
        parameters=[RecepcionAdjuntoDescargarQuerySerializer],
        responses={(200, 'application/octet-stream'): OpenApiTypes.BINARY},
    )
    @action(detail=False, methods=['get'], url_path='adjunto-descargar')
    def adjunto_descargar(self, request):
        serializer = RecepcionAdjuntoDescargarQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        try:
            contenido, tipo_contenido, disposicion = servicio.recepcion_adjunto_descargar(
                serializer.validated_data['id'],
            )
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        respuesta = HttpResponse(contenido, content_type=tipo_contenido)
        respuesta['Content-Disposition'] = disposicion
        return respuesta

    @extend_schema(
        summary='Cargar documentos recibidos',
        description=(
            'Registra en la recepción del emisor de la empresa los documentos de un ZIP '
            'del proveedor o de un XML suelto (hasta 10 MB). El emisor no se manda: sale '
            'de `gen_rededoc_emisor`. Responde `{creados, repetidos, rechazados}` con 201 '
            'si creó alguno, o 200 si todos ya estaban registrados.'
        ),
        request={'multipart/form-data': {
            'type': 'object',
            'properties': {'archivo': {'type': 'string', 'format': 'binary'}},
            'required': ['archivo'],
        }},
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='documento-cargar')
    def documento_cargar(self, request):
        try:
            datos, codigo = servicio.recepcion_documento_cargar(request.FILES.get('archivo'))
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(datos, status=codigo)

    @extend_schema(
        summary='Cargar un documento recibido por su CUFE',
        description=(
            'Registra el documento de `cufe` en la recepción del emisor de la empresa, en el '
            'momento: rededoc le pide el XML a la DIAN. Queda sin PDF, porque la DIAN solo '
            'entrega el XML. El emisor no se manda: sale de `gen_rededoc_emisor`. Responde el '
            'documento, con 201 si lo creó o 200 si ya estaba registrado. 400 con el motivo si '
            'no se puede registrar (la DIAN no lo tiene, es de otro receptor, no es factura ni '
            'nota, o el emisor no tiene un certificado vigente); 429 si se pasa del límite de '
            'rededoc; 502 si la DIAN o rededoc no responden (reintentar no duplica). Para '
            'varios, `documento-cargar-cufes/`.'
        ),
        request=RecepcionDocumentoCargarCufeRequestSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='documento-cargar-cufe')
    def documento_cargar_cufe(self, request):
        serializer = RecepcionDocumentoCargarCufeRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            datos, codigo = servicio.recepcion_documento_cargar_cufe(serializer.validated_data['cufe'])
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(datos, status=codigo)

    @extend_schema(
        summary='Cargar varios documentos recibidos por su CUFE',
        description=(
            f'Encola en rededoc el registro de hasta {servicio.RECEPCION_CUFES_MAXIMO} documentos en la '
            'recepción del emisor de la empresa, con las reglas de `documento-cargar-cufe/`. '
            'El emisor no se manda: sale de `gen_rededoc_emisor`. Responde 202 con `encolados` '
            'y `repetidos` (los que ya estaban), dos cantidades: los nuevos van apareciendo en '
            '`documento/`. Los que no se pueden registrar se descartan sin avisar; el motivo de '
            'uno se sabe mandándolo a `documento-cargar-cufe/`. 400 si un CUFE no es válido o el '
            'emisor no tiene un certificado vigente (no se encola ninguno); 429 si se pasa del '
            'límite de rededoc; 502 si la cola o rededoc no responden (se puede reenviar la '
            'misma lista: no duplica).'
        ),
        request=RecepcionDocumentoCargarCufesRequestSerializer,
        responses={202: OpenApiTypes.OBJECT},
    )
    @action(detail=False, methods=['post'], url_path='documento-cargar-cufes')
    def documento_cargar_cufes(self, request):
        serializer = RecepcionDocumentoCargarCufesRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            datos, codigo = servicio.recepcion_documento_cargar_cufes(serializer.validated_data['cufes'])
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(datos, status=codigo)

    @extend_schema(
        summary='Descartar un documento recibido',
        description=(
            'Marca el documento como descartado: queda intacto, pero ya no admite eventos '
            'RADIAN (tampoco el acuse automático). Responde el documento actualizado. El '
            'emisor no se manda: sale de `gen_rededoc_emisor`; un documento de otra empresa '
            'responde 404. 400 si ya está descartado, si su recepción terminó o si tiene '
            'algún evento.'
        ),
        request=RecepcionDocumentoAccionRequestSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='documento-descartar')
    def documento_descartar(self, request):
        serializer = RecepcionDocumentoAccionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            datos = servicio.recepcion_documento_descartar(serializer.validated_data['id'])
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(datos, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Restaurar un documento recibido',
        description=(
            'Quita el descarte: el documento vuelve a admitir eventos RADIAN, salvo una '
            'factura de contado verificada como válida, que no los admite y queda terminada. '
            'El acuse automático omitido no se pide solo. Responde el documento actualizado. '
            'El emisor no se manda: sale de `gen_rededoc_emisor`; un documento de otra '
            'empresa responde 404. 400 si no está descartado.'
        ),
        request=RecepcionDocumentoAccionRequestSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='documento-restaurar')
    def documento_restaurar(self, request):
        serializer = RecepcionDocumentoAccionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            datos = servicio.recepcion_documento_restaurar(serializer.validated_data['id'])
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(datos, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Eliminar un documento recibido',
        description=(
            'Elimina el documento y sus archivos, si no tiene eventos RADIAN (en cualquier '
            'estado: con uno responde 400). El correo se queda con sus demás adjuntos; si '
            'era una carga manual y este era su único documento, se elimina también. El '
            'emisor no se manda: sale de `gen_rededoc_emisor`; un documento de otra empresa '
            'responde 404.'
        ),
        request=RecepcionDocumentoAccionRequestSerializer,
        responses=None,
    )
    @action(detail=False, methods=['post'], url_path='documento-eliminar')
    def documento_eliminar(self, request):
        serializer = RecepcionDocumentoAccionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            servicio.recepcion_documento_eliminar(serializer.validated_data['id'])
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(status=status.HTTP_200_OK)

    @extend_schema(
        summary='Registrar un evento RADIAN sobre un documento recibido',
        description=(
            '`codigo` 030 acuse, 031 reclamo, 032 recibo del bien o servicio, 033 aceptación. '
            '`persona` obligatoria en 030 y 032, con `identificacion` como id de '
            'GenIdentificacion (el front puede sugerirla desde `com_recepcion_recibe` de '
            'la configuración); '
            '`concepto_reclamo` solo en 031, y obligatorio ahí. Rededoc lo envía a la DIAN en '
            'la misma petición (puede tardar hasta unos 20 s) y responde 201 con el evento como '
            'quedó: `registrado`, `rechazado` (motivo en `respuesta_descripcion`) o `error` si '
            'la DIAN no respondió, que se reenvía con `evento-enviar/`. El emisor no se manda: '
            'sale de `gen_rededoc_emisor`; un documento de otra empresa responde 404. 400 si '
            'el evento no cabe (orden, plazos, factura descartada…), con el mensaje de rededoc.'
        ),
        request=RecepcionDocumentoEventoRequestSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='documento-evento')
    def documento_evento(self, request):
        serializer = RecepcionDocumentoEventoRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        datos = dict(serializer.validated_data)
        documento_id = datos.pop('id')
        try:
            evento = servicio.recepcion_documento_evento(documento_id, datos)
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(evento, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary='Aceptar una factura recibida',
        description=(
            'Envía lo que falte de 030 acuse → 032 recibo del bien o servicio → 033 '
            'aceptación, uno tras otro en la misma petición, con la misma `persona` en el 030 '
            'y el 032 (el front puede sugerirla desde `com_recepcion_recibe`). Se salta los ya '
            'registrados y se detiene en el primero que no quede registrado. Responde 200 con '
            '`completa` (los tres registrados), `eventos` (los enviados en esta llamada) y '
            '`detalle` (dónde se detuvo, si no se completó); también 200 si uno quedó '
            'rechazado o en error. 400 si se detuvo sin enviar ninguno (la factura no admite '
            'eventos, tiene reclamo, uno previo está pendiente o en error, venció el plazo…). '
            'El reclamo (031) va aparte, por `documento-evento/`. Puede tardar lo que tarde la '
            'DIAN en responder los tres. El emisor no se manda: sale de `gen_rededoc_emisor`; '
            'un documento de otra empresa responde 404.'
        ),
        request=RecepcionDocumentoAceptarRequestSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='documento-aceptar')
    def documento_aceptar(self, request):
        serializer = RecepcionDocumentoAceptarRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            datos = servicio.recepcion_documento_aceptar(
                serializer.validated_data['id'], serializer.validated_data['persona'],
            )
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(datos, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Reenviar un evento RADIAN en error',
        description=(
            'Reenvía a la DIAN, en la misma petición, un evento que quedó en `error` (la DIAN '
            'no respondió o falló), con el mismo XML y CUDE. Responde 200 con el evento como '
            'quedó; si vuelve a fallar, sigue en `error`. 400 si el evento no está en `error`. '
            'El emisor no se manda: sale de `gen_rededoc_emisor`; un evento de otra empresa '
            'responde 404.'
        ),
        request=RecepcionEventoAccionRequestSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='evento-enviar')
    def evento_enviar(self, request):
        serializer = RecepcionEventoAccionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            evento = servicio.recepcion_evento_enviar(serializer.validated_data['id'])
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(evento, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Eliminar un evento RADIAN rechazado',
        description=(
            'Elimina un evento que la DIAN rechazó (no quedó en RADIAN), con su XML y la '
            'respuesta de la DIAN; su número no se vuelve a usar. Mientras exista, el '
            'documento no se puede descartar ni eliminar. 400 si el evento no está '
            '`rechazado`. El emisor no se manda: sale de `gen_rededoc_emisor`; un evento de '
            'otra empresa responde 404.'
        ),
        request=RecepcionEventoAccionRequestSerializer,
        responses=None,
    )
    @action(detail=False, methods=['post'], url_path='evento-eliminar')
    def evento_eliminar(self, request):
        serializer = RecepcionEventoAccionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            servicio.recepcion_evento_eliminar(serializer.validated_data['id'])
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(status=status.HTTP_200_OK)

    @extend_schema(
        summary='Aceptar una factura de contado recibida',
        description=(
            'Una factura de contado no admite eventos RADIAN (la DIAN la rechaza, LGC62), así '
            'que no se acepta con el 033: se cierra con esta acción, que pone '
            '`estado_recepcion` en `true` sin enviar nada a la DIAN. Responde el documento '
            'actualizado. 400 si no es una factura de venta de contado, si la DIAN no la '
            'confirmó como válida, si está descartada o si su recepción ya terminó. El emisor '
            'no se manda: sale de `gen_rededoc_emisor`; un documento de otra empresa responde 404.'
        ),
        request=RecepcionDocumentoAccionRequestSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='documento-aceptar-contado')
    def documento_aceptar_contado(self, request):
        serializer = RecepcionDocumentoAccionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            datos = servicio.recepcion_documento_aceptar_contado(serializer.validated_data['id'])
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(datos, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Detalle de un documento recibido',
        description=(
            'El documento con todo lo suyo en una sola respuesta: los mismos campos de la '
            'bandeja `documento/`, más `eventos` (los RADIAN pedidos sobre él, en el orden '
            'en que se pidieron y en cualquier estado) y `adjuntos`, una sola lista con sus '
            'archivos (`xml`, `xml_documento` y `pdf`, uno por rol como máximo) y los demás '
            'del correo del que vino (rol `otro`); `rol` dice cuál es cuál. Solo metadatos: los '
            'archivos se bajan con `adjunto-descargar/`. El emisor no se manda: sale de '
            '`gen_rededoc_emisor`; un documento de otra empresa responde 404.'
        ),
        parameters=[RecepcionDocumentoAccionRequestSerializer],
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['get'], url_path='documento-detalle')
    def documento_detalle(self, request):
        serializer = RecepcionDocumentoAccionRequestSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        try:
            datos = servicio.recepcion_documento_detalle(serializer.validated_data['id'])
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(datos, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Preparar la compra de una factura recibida',
        description=(
            'Lee el XML de la factura y propone la compra, sin grabar nada. `documento` '
            'trae el encabezado y los `detalles` con la forma de `POST /general/documento/` '
            '(compra, tipo 5): proveedor por su identificación, `soporte` con el número de la '
            'factura, fechas, plazo y método de pago, y por línea cantidad, precio, '
            'descuento, impuestos de compra (IVA e INC por tipo y porcentaje) y el ítem de '
            'su equivalencia (`item-equivalencia/`); cada detalle trae en `xml` los datos de '
            'la línea original y sus propios `errores` y `advertencias` (`linea_sin_item`, '
            '`linea_sin_codigo`, `impuesto_sin_equivalente`, `impuesto_por_unidad` son '
            'errores; `linea_con_cargo`, `impuesto_no_llevado`, advertencias). Con `almacen`, va en el documento y en cada línea. '
            'También responde `recepcion` (con el `cufe`, que no va en `documento`), '
            '`proveedor` (los datos del XML con los ids de torio: con ellos '
            '`documento-compra-crear/` crea el proveedor si `contacto` es nulo), `totales` (lo que torio calcularía, sin retenciones), `totales_xml`, '
            'y los avisos del encabezado: `errores` con lo que hay que revisar antes de grabar '
            '(`proveedor_sin_identificacion`, `proveedor_incompleto`, `soporte_repetido`, '
            '`moneda_extranjera`) y `advertencias` con lo que solo se informa. Todos los '
            'avisos son `[{codigo, mensaje}]`. 400 si no es una factura, si la '
            'DIAN no la confirmó como válida, si está descartada, ya registrada como compra o '
            'ya existe en torio con ese CUFE, o si el XML no se puede leer. El emisor no se '
            'manda: sale de `gen_rededoc_emisor`; un documento de otra empresa responde 404.'
        ),
        parameters=[RecepcionDocumentoPrepararQuerySerializer],
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['get'], url_path='documento-preparar')
    def documento_preparar(self, request):
        serializer = RecepcionDocumentoPrepararQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        try:
            datos = recepcion_compra.preparar(
                serializer.validated_data['id'], almacen=serializer.validated_data.get('almacen'),
            )
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(datos, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Crear la compra de una factura recibida',
        description=(
            'Graba como compra (tipo 5, en borrador) una factura recibida, amarrada a ella: '
            'con su CUFE en `cue` y el uuid de rededoc en `electronico_recepcion_id`. '
            'Con `documento` graba la propuesta de `documento-preparar/` ya corregida. Sin '
            '`documento` arma esa misma propuesta desde el XML (con `almacen` e `item`, si '
            'llegan) y la '
            'graba tal cual, salvo que traiga `errores` en el encabezado o en alguna línea '
            '(los mismos de `documento-preparar/`): entonces 400 con todos en `errores` '
            '(`{codigo, mensaje}`, y `linea` —posición desde 1 en `detalles`— en los de '
            'línea), para revisarla en el formulario. En los dos casos `item` llena los huecos: '
            'sin `documento`, las líneas sin equivalencia o sin código; con `documento`, las '
            'líneas de ítem que llegan sin `item`. Si la compra no trae `contacto`, toma el contacto '
            'con el NIT del XML o crea el proveedor con los datos del XML. En la misma '
            'transacción marca al contacto como proveedor y marca la factura en rededoc con '
            '`registrar-compra`; si rededoc falla, no queda nada (tampoco el proveedor nuevo). '
            'No aprende equivalencias: se administran en `item-equivalencia/`. No compara el '
            'total con el de la factura. Responde 201 con la compra. 400 si el '
            'documento no es válido o no es una compra, si una línea de ítem llega sin ítem '
            '(`errores` con `linea_sin_item` y su `linea`), si el proveedor no se puede crear con '
            'los datos del XML, o si la factura no se puede registrar (no confirmada por la '
            'DIAN, descartada, ya registrada o ya existente en torio). Eliminar o anular la '
            'compra no toca rededoc: la marca se quita con `documento-desvincular-compra/`. El emisor no se manda: sale de '
            '`gen_rededoc_emisor`; una factura de otra empresa responde 404.'
        ),
        request=RecepcionDocumentoCompraCrearRequestSerializer,
        responses={201: GenDocumentoSerializer},
    )
    @action(detail=False, methods=['post'], url_path='documento-compra-crear')
    def documento_compra_crear(self, request):
        serializer = RecepcionDocumentoCompraCrearRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            documento = recepcion_compra.crear(
                serializer.validated_data['id'], serializer.validated_data.get('documento'),
                usuario=getattr(request.user, 'email', None),
                almacen=serializer.validated_data.get('almacen'),
                item=serializer.validated_data.get('item'),
            )
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(GenDocumentoSerializer(documento).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary='Desvincular la compra de una factura recibida',
        description=(
            'Quita en rededoc la marca de compra de la factura (`registro_compra` en false y '
            'sin `referencia_externa`), para que vuelva a quedar pendiente. Es manual: anular '
            'o eliminar una compra no la quita. Responde el documento como queda en '
            'rededoc; si no estaba marcada, 200 sin cambiar nada. 400 si la factura sigue '
            'amarrada a una compra vigente de torio (`electronico_recepcion_id`): primero se '
            'anula o elimina. El emisor no se manda: sale de `gen_rededoc_emisor`; una '
            'factura de otra empresa responde 404.'
        ),
        request=RecepcionDocumentoAccionRequestSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='documento-desvincular-compra')
    def documento_desvincular_compra(self, request):
        serializer = RecepcionDocumentoAccionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            datos = recepcion_compra.desvincular(serializer.validated_data['id'])
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(datos, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Eventos RADIAN de un documento recibido según la DIAN',
        description=(
            'Consulta en la DIAN, en el momento y por el CUFE, los eventos RADIAN registrados '
            'sobre el documento (incluidos los de otros, como la aceptación tácita 034). No '
            'guarda nada: sirve para conciliar con `evento/?documento=<id>`. Responde '
            '`{es_valido, codigo_estado, descripcion, errores, eventos: [{codigo, '
            'descripcion}]}`. 400 si el documento no tiene CUFE o el emisor no tiene un '
            'certificado utilizable; 502 si la DIAN no responde. El emisor no se manda: sale de '
            '`gen_rededoc_emisor`; un documento de otra empresa responde 404.'
        ),
        parameters=[RecepcionDocumentoAccionRequestSerializer],
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['get'], url_path='documento-eventos-radian')
    def documento_eventos_radian(self, request):
        serializer = RecepcionDocumentoAccionRequestSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        try:
            datos = servicio.recepcion_documento_eventos_radian(serializer.validated_data['id'])
        except servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)

        return Response(datos, status=status.HTTP_200_OK)


# Todas las acciones de la vista exigen el mismo permiso: es una sola utilidad.
ComRecepcionViewSet.permisos_seguridad = {
    accion.__name__: PERMISO_RECEPCION for accion in ComRecepcionViewSet.get_extra_actions()
}
