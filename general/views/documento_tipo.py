from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from general.models import GenDocumentoTipo
from general.serializers import (
    GenDocumentoTipoActualizarSerializer,
    GenDocumentoTipoSeleccionarSerializer,
    GenDocumentoTipoSerializer,
)
from seguridad.permissions import EscribeSuperusuario
from utilidades.mixins import FiltrosDinamicosMixin
from utilidades.paginacion import SeleccionarPaginacion

_LIST_PARAMS = [
    OpenApiParameter('search', str, description='Buscar por nombre'),
]

_SELECCIONAR_PARAMS = [
    OpenApiParameter('search', str, description='Buscar por nombre'),
    OpenApiParameter('aplicacion_id', int, description='Filtrar por aplicación'),
]


@extend_schema(tags=['Documento tipo'])
class GenDocumentoTipoViewSet(
    FiltrosDinamicosMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """
    Catálogo normativo: los tipos los siembra `general/catalogos/11_documento_tipo.json`
    y no se crean ni se borran por la API. Lo único que cada tenant configura es su
    numeración y las cuentas de cartera, y eso es lo que acepta el PATCH.
    """

    serializer_class = GenDocumentoTipoSerializer
    permission_classes = [EscribeSuperusuario]

    def get_serializer_class(self):
        if self.action in ('update', 'partial_update'):
            return GenDocumentoTipoActualizarSerializer
        return GenDocumentoTipoSerializer

    def get_queryset(self):
        qs = GenDocumentoTipo.objects.select_related(
            *GenDocumentoTipoSerializer.select_related_lista
        )
        search = self.request.query_params.get('search', '').strip()
        if search:
            qs = qs.filter(nombre__icontains=search)
        return qs

    @extend_schema(responses=GenDocumentoTipoSerializer(many=True))
    @action(detail=False, methods=['get'], pagination_class=None)
    def configuracion(self, request):
        """Todos los tipos de documento, sin paginar ni filtrar: la pantalla de configuración los muestra completos."""
        qs = GenDocumentoTipo.objects.select_related(*GenDocumentoTipoSerializer.select_related_lista).order_by('id')
        return Response(GenDocumentoTipoSerializer(qs, many=True).data)

    @extend_schema(parameters=_LIST_PARAMS)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(parameters=_SELECCIONAR_PARAMS, responses=GenDocumentoTipoSeleccionarSerializer(many=True))
    @action(detail=False, methods=['get'], pagination_class=SeleccionarPaginacion)
    def seleccionar(self, request):
        qs = GenDocumentoTipo.objects.select_related('aplicacion')
        search = request.query_params.get('search', '').strip()
        if search:
            qs = qs.filter(nombre__icontains=search)
        aplicacion_id = request.query_params.get('aplicacion_id', '').strip()
        if aplicacion_id:
            if not aplicacion_id.isdecimal():
                raise ValidationError({'detail': '`aplicacion_id` debe ser un entero.'})
            qs = qs.filter(aplicacion_id=aplicacion_id)
        pagina = self.paginate_queryset(qs)
        serializer = GenDocumentoTipoSeleccionarSerializer(pagina, many=True)
        return self.get_paginated_response(serializer.data)
