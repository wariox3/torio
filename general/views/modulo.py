"""
Utilidades y procesos que son los mismos en varios módulos y solo cambian en el
grupo de clases de documento (`GenDocumentoClase.grupo`) sobre el que trabajan, y
la respuesta común de los informes por ruta (`responder_informe`).

Cada módulo los hereda en su vista (`<app>/views/utilidad.py`, `proceso.py`),
fija `grupo` y `nombre_modulo`, y declara el permiso de cada acción en
`permisos_seguridad`: la ruta queda bajo el módulo y el permiso es suyo.
"""
from django.db.models import Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.response import Response

from general.models import GenDocumento
from general.serializers import GenDocumentoSerializer
from general.servicios import cartera as cartera_servicio
from general.servicios import documento_detalle as documento_detalle_servicio
from general.servicios import factura_electronica as factura_electronica_servicio
from general.views.documento import DocumentoIdsRequestSerializer
from utilidades.mixins.exportar_excel import respuesta_excel
from utilidades.mixins.filtros import BusquedaRequest, filtrar_ordenar

XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


def responder_informe(vista, request, queryset, serializer_cls, exportar_cls, titulo, excel):
    """
    La respuesta de un informe por ruta (`/<app>/informe/<informe>/`): aplica los
    `filtros` y `ordenamientos` del body contra la configuración del serializer
    (`campos_filtrables`, `select_related_lista`, `ordenamiento_default_lista`) y
    responde la página JSON, o con `excel` el .xlsx de todos esos registros con
    `titulo` encima.

    `queryset` ya trae el filtro del informe. Validar `excel` y los demás
    parámetros le toca a cada acción.
    """
    qs = filtrar_ordenar(
        queryset.select_related(*getattr(serializer_cls, 'select_related_lista', ())),
        request.data,
        serializer_cls.campos_filtrables,
        getattr(serializer_cls, 'ordenamiento_default_lista', ()),
    )
    if excel:
        return respuesta_excel(qs, exportar_cls(), titulo)
    pagina = vista.paginate_queryset(qs)
    return vista.get_paginated_response(serializer_cls(pagina, many=True).data)


class EmitirElectronicoMixin:
    """
    `emitir-electronico/`: lo que falta mandar a la DIAN del grupo, y su
    `emitir-electronico/emitir/`. La emisión es la de general
    (`factura_electronica.emitir`), acotada a los documentos del grupo para que
    el permiso del módulo sea el que manda.

    Va sobre un `GenericViewSet` (usa su paginación).
    """

    grupo = None
    nombre_modulo = None
    serializer_class = GenDocumentoSerializer

    @extend_schema(
        summary='Documentos electrónicos por emitir',
        description=(
            'Documentos electrónicos del módulo aprobados, no anulados, sin enviar y '
            'sin descartar: lo que falta mandar a la DIAN. Ese filtro lo pone el '
            'servidor; el body trae los demás (`filtros`, `ordenamientos`), como en '
            '`lista/`. Responde la página de documentos.'
        ),
        request=BusquedaRequest,
        responses=GenDocumentoSerializer(many=True),
    )
    @action(detail=False, methods=['post'], url_path='emitir-electronico')
    def emitir_electronico(self, request):
        base = Q(
            estado_aprobado=True,
            estado_anulado=False,
            estado_electronico=False,
            estado_electronico_descartado=False,
            documento_tipo__electronico=True,
            documento_tipo__documento_clase__grupo=self.grupo,
        )
        qs = filtrar_ordenar(
            GenDocumento.objects.filter(base).select_related(*GenDocumentoSerializer.select_related_lista),
            request.data,
            GenDocumentoSerializer.campos_filtrables,
            GenDocumentoSerializer.ordenamiento_default_lista,
        )
        pagina = self.paginate_queryset(qs)
        return self.get_paginated_response(GenDocumentoSerializer(pagina, many=True).data)

    @extend_schema(
        summary='Emitir documentos electrónicos',
        description=(
            'La misma emisión de `general/documento/emitir/` (ver allí la respuesta: '
            '`emitidos` y `con_error`), solo para documentos del módulo. Un id de otro '
            'módulo responde 400 sin emitir ninguno; uno que no existe, 404.'
        ),
        request=DocumentoIdsRequestSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='emitir-electronico/emitir')
    def emitir_electronico_emitir(self, request):
        serializer = DocumentoIdsRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        ids = serializer.validated_data['ids']
        ajenos = sorted(
            GenDocumento.objects.filter(pk__in=ids)
            .exclude(documento_tipo__documento_clase__grupo=self.grupo)
            .values_list('id', flat=True)
        )
        if ajenos:
            return Response(
                {'detail': f'No son documentos de {self.nombre_modulo}: {", ".join(map(str, ajenos))}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            datos = factura_electronica_servicio.emitir(ids)
        except factura_electronica_servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)
        return Response(datos, status=status.HTTP_200_OK)


class RegenerarAfectadoMixin:
    """`regenerar-afectado/` sobre las líneas del grupo (`documento_detalle.regenerar_afectado`)."""

    grupo = None

    @extend_schema(
        summary='Regenerar afectado de las líneas del módulo',
        description=(
            'Recalcula `afectado` y `pendiente` de todas las líneas de documentos del '
            'módulo desde las líneas que las afectan (notas, devoluciones, documentos '
            'que cruzan una remisión o un pedido). Solo cuentan las de documentos '
            'aprobados y no anulados, como al aprobar. No recibe nada; responde cuántas '
            'líneas recorrió en `actualizados`.\n\n'
            'No toca las cantidades afectadas ni los saldos del encabezado.'
        ),
        request=None,
        responses=inline_serializer(
            name='RegenerarAfectadoRespuesta',
            fields={'actualizados': serializers.IntegerField()},
        ),
    )
    @action(detail=False, methods=['post'], url_path='regenerar-afectado')
    def regenerar_afectado(self, request):
        actualizados = documento_detalle_servicio.regenerar_afectado(self.grupo)
        return Response({'actualizados': actualizados}, status=status.HTTP_200_OK)


class ValidarCarteraMixin:
    """
    `validar-cartera/` sobre un lado de la cartera (`cartera.validar`): `cobrar`
    en cartera, `pagar` en tesorería.
    """

    lado = None

    @extend_schema(
        summary='Validar la cartera del módulo',
        description=(
            'Recalcula desde su origen `pago`, `afectado` y `pendiente` de los '
            'documentos del lado de la cartera del módulo (por cobrar en cartera, por '
            'pagar en tesorería) y corrige los que no coinciden con lo guardado; los '
            'que cuadran no se tocan. No recibe nada.\n\n'
            'Responde `{"ejecutado": true}` cuando el proceso termina.'
        ),
        request=None,
        responses=inline_serializer(
            name='ValidarCarteraRespuesta',
            fields={'ejecutado': serializers.BooleanField()},
        ),
    )
    @action(detail=False, methods=['post'], url_path='validar-cartera')
    def validar_cartera(self, request):
        cartera_servicio.validar(self.lado)
        return Response({'ejecutado': True}, status=status.HTTP_200_OK)
