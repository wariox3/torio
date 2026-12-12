"""
Informes de venta, bajo `/venta/informe/<informe>/`. Exige el permiso del informe
(`GenSeguridadPermiso`), sin permiso de modelo.

Una sola ruta por informe: el body trae `filtros` y `ordenamientos` como en
cualquier `lista/`, y con `"excel": true` responde el .xlsx de esos mismos
registros en vez de la página JSON.

Las ventas son detalles de documentos de general: los serializers son los del
informe de detalle (`general/serializers/documento_detalle_informe.py`).
"""
from django.db.models import Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from general.models import GenDocumentoDetalle
from general.serializers import (
    GenDocumentoDetalleInformeExportarSerializer,
    GenDocumentoDetalleInformeSerializer,
)
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad
from utilidades.mixins.exportar_excel import respuesta_excel
from utilidades.mixins.filtros import _FiltroItemSerializer, filtrar_ordenar

# Tipo de documento del pedido de servicio: lo que queda pendiente de facturar.
DOCUMENTO_TIPO_PEDIDO_SERVICIO = 35

XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'

_InformeRequest = inline_serializer(
    name='VentaInformeRequest',
    fields={
        'filtros': _FiltroItemSerializer(many=True, required=False),
        'ordenamientos': serializers.ListField(
            child=serializers.CharField(), required=False,
            help_text='Lista de campos. Prefijo "-" para descendente.',
        ),
        'excel': serializers.BooleanField(
            required=False, default=False,
            help_text='true: responde el .xlsx de los mismos registros, sin paginar.',
        ),
    },
)

_RESPUESTAS = {
    (200, 'application/json'): GenDocumentoDetalleInformeSerializer(many=True),
    (200, XLSX): OpenApiTypes.BINARY,
}

_DESCRIPCION_COMUN = (
    '\n\nFiltros dinámicos en el body (`filtros`, `ordenamientos`), como en `lista/`. '
    'Sin `excel` responde la página JSON; con `"excel": true`, el .xlsx de todos los '
    'registros filtrados, con el título del informe. Un `excel` que no sea booleano '
    'responde 400.'
)


@extend_schema(tags=['Venta informe'])
class VenInformeViewSet(viewsets.GenericViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {
        'venta_item': ('venta', 'I', 'venta_item'),
        'pendiente_facturar': ('venta', 'I', 'pendiente_facturar'),
    }
    serializer_class = GenDocumentoDetalleInformeSerializer

    def _responder(self, request, filtro, titulo, excel):
        serializer_cls = GenDocumentoDetalleInformeSerializer
        qs = filtrar_ordenar(
            GenDocumentoDetalle.objects.filter(filtro).select_related(*serializer_cls.select_related_lista),
            request.data,
            serializer_cls.campos_filtrables,
            serializer_cls.ordenamiento_default_lista,
        )
        if excel:
            return respuesta_excel(qs, GenDocumentoDetalleInformeExportarSerializer(), titulo)
        pagina = self.paginate_queryset(qs)
        return self.get_paginated_response(serializer_cls(pagina, many=True).data)

    @extend_schema(
        summary='Ventas por ítem',
        description=(
            'Líneas de los documentos de venta aprobados y no anulados. Sin los tipos '
            'de operación cero (pedidos, remisiones): son de venta pero no son la '
            'venta, que llega con la factura.' + _DESCRIPCION_COMUN
        ),
        request=_InformeRequest,
        responses=_RESPUESTAS,
    )
    @action(detail=False, methods=['post'], url_path='venta-item')
    def venta_item(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        filtro = Q(
            documento__documento_tipo__venta=True,
            documento__estado_aprobado=True,
            documento__estado_anulado=False,
        ) & ~Q(documento__documento_tipo__operacion=0)
        return self._responder(request, filtro, 'Ventas por ítem', excel)

    @extend_schema(
        summary='Pendiente por facturar',
        description=(
            'Líneas de los pedidos de servicio aprobados con saldo pendiente por '
            'facturar.' + _DESCRIPCION_COMUN
        ),
        request=_InformeRequest,
        responses=_RESPUESTAS,
    )
    @action(detail=False, methods=['post'], url_path='pendiente-facturar')
    def pendiente_facturar(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        filtro = Q(
            pendiente__gt=0,
            documento__documento_tipo_id=DOCUMENTO_TIPO_PEDIDO_SERVICIO,
            documento__estado_aprobado=True,
        )
        return self._responder(request, filtro, 'Pendiente por facturar', excel)
