from django.db.models import Q
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, viewsets
from rest_framework.decorators import action

from general.models import GenItemEquivalencia
from general.serializers import (
    GenItemEquivalenciaExportarSerializer,
    GenItemEquivalenciaImportarSerializer,
    GenItemEquivalenciaSeleccionarSerializer,
    GenItemEquivalenciaSerializer,
)
from seguridad.permissions import TienePermisoModelo
from utilidades.mixins import (
    ExportarExcelMixin,
    FiltrosDinamicosMixin,
    ImportarExcelMixin,
)
from utilidades.paginacion import SeleccionarPaginacion

_LIST_PARAMS = [
    OpenApiParameter('contacto_id', int, description='Filtrar por proveedor'),
    OpenApiParameter('item_id', int, description='Filtrar por item'),
    OpenApiParameter('search', str, description='Buscar por código del proveedor o nombre del item'),
]

_SELECCIONAR_PARAMS = [
    OpenApiParameter('contacto_id', int, description='Filtrar por proveedor'),
    OpenApiParameter('search', str, description='Buscar por código del proveedor o nombre del item'),
]


def _filtrar(qs, params):
    for filtro in ('contacto_id', 'item_id'):
        valor = params.get(filtro)
        if valor:
            qs = qs.filter(**{filtro: valor})
    search = params.get('search', '').strip()
    if search:
        qs = qs.filter(Q(codigo__icontains=search) | Q(item__nombre__icontains=search))
    return qs


@extend_schema(tags=['ItemEquivalencia'])
class GenItemEquivalenciaViewSet(
    FiltrosDinamicosMixin,
    ExportarExcelMixin,
    ImportarExcelMixin,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """
    El ítem de torio que corresponde a cada código con que un proveedor factura.
    La compra desde el XML recibido lo busca por `(contacto, codigo)`.
    """
    serializer_class = GenItemEquivalenciaSerializer
    serializer_class_exportar = GenItemEquivalenciaExportarSerializer
    serializer_class_importar = GenItemEquivalenciaImportarSerializer
    permission_classes = [TienePermisoModelo]

    def get_queryset(self):
        qs = GenItemEquivalencia.objects.select_related(
            *GenItemEquivalenciaSerializer.select_related_lista
        ).order_by('-id')
        return _filtrar(qs, self.request.query_params)

    @extend_schema(parameters=_LIST_PARAMS)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(
        parameters=_SELECCIONAR_PARAMS,
        responses=GenItemEquivalenciaSeleccionarSerializer(many=True),
    )
    @action(detail=False, methods=['get'], pagination_class=SeleccionarPaginacion)
    def seleccionar(self, request):
        qs = GenItemEquivalencia.objects.select_related('item').order_by('codigo')
        qs = _filtrar(qs, request.query_params)
        pagina = self.paginate_queryset(qs)
        serializer = GenItemEquivalenciaSeleccionarSerializer(pagina, many=True)
        return self.get_paginated_response(serializer.data)
