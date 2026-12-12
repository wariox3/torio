"""
Utilidades de venta, bajo `/venta/utilidad/<utilidad>/`. Exige el permiso de la
utilidad (`GenSeguridadPermiso`), sin permiso de modelo.

`emitir-electronico` es la lista de lo que falta mandar a la DIAN y su acción de
emitir. La emisión es la de general (`factura_electronica.emitir`); acá se acota a
documentos de venta para que el permiso de la utilidad sea el que manda.
"""
from django.db.models import Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from general.models import GenDocumento
from general.serializers import GenDocumentoSerializer
from general.servicios import factura_electronica as factura_electronica_servicio
from general.views.documento import DocumentoIdsRequestSerializer
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad
from utilidades.mixins.filtros import BusquedaRequest, filtrar_ordenar

# `GenDocumentoClase.grupo` de las clases de venta (100-112).
GRUPO_VENTA = 1

PERMISO_EMITIR_ELECTRONICO = ('venta', 'U', 'emitir_electronico')


@extend_schema(tags=['Venta utilidad'])
class VenUtilidadViewSet(viewsets.GenericViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {
        'emitir_electronico': PERMISO_EMITIR_ELECTRONICO,
        'emitir_electronico_emitir': PERMISO_EMITIR_ELECTRONICO,
    }
    serializer_class = GenDocumentoSerializer

    @extend_schema(
        summary='Documentos de venta por emitir',
        description=(
            'Documentos de venta electrónicos aprobados, no anulados, sin enviar y sin '
            'descartar: lo que falta mandar a la DIAN. Ese filtro lo pone el servidor; '
            'el body trae los demás (`filtros`, `ordenamientos`), como en `lista/`. '
            'Responde la página de documentos.'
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
            documento_tipo__documento_clase__grupo=GRUPO_VENTA,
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
        summary='Emitir documentos de venta electrónicos',
        description=(
            'La misma emisión de `general/documento/emitir/` (ver allí la respuesta: '
            '`emitidos` y `con_error`), solo para documentos de venta. Un id de otro '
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
            .exclude(documento_tipo__documento_clase__grupo=GRUPO_VENTA)
            .values_list('id', flat=True)
        )
        if ajenos:
            return Response(
                {'detail': f'No son documentos de venta: {", ".join(map(str, ajenos))}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            datos = factura_electronica_servicio.emitir(ids)
        except factura_electronica_servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)
        return Response(datos, status=status.HTTP_200_OK)
