from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from contenedor.models import CtnAplicacion
from contenedor.serializers import CtnAplicacionSeleccionarSerializer, CtnAplicacionSerializer
from utilidades.paginacion import SeleccionarPaginacion

_LIST_PARAMS = [
    OpenApiParameter('search', str, description='Buscar por nombre'),
]

_SELECCIONAR_PARAMS = [
    OpenApiParameter('search', str, description='Buscar por nombre'),
]


@extend_schema(tags=['Aplicación'])
class CtnAplicacionViewSet(viewsets.ReadOnlyModelViewSet):
    """Catálogo de aplicaciones (módulos) de torio. Solo lectura."""

    serializer_class = CtnAplicacionSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = CtnAplicacion.objects.order_by('id')
        search = self.request.query_params.get('search', '').strip()
        if search:
            qs = qs.filter(nombre__icontains=search)
        return qs

    @extend_schema(parameters=_LIST_PARAMS)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(
        summary='Todas las aplicaciones, sin paginar',
        description='Todas las aplicaciones ordenadas por id, sin paginar ni filtrar.',
        responses=CtnAplicacionSerializer(many=True),
    )
    @action(detail=False, methods=['get'], pagination_class=None)
    def configuracion(self, request):
        qs = CtnAplicacion.objects.order_by('id')
        return Response(CtnAplicacionSerializer(qs, many=True).data)

    @extend_schema(
        parameters=_SELECCIONAR_PARAMS, responses=CtnAplicacionSeleccionarSerializer(many=True),
    )
    @action(detail=False, methods=['get'], pagination_class=SeleccionarPaginacion)
    def seleccionar(self, request):
        pagina = self.paginate_queryset(self.get_queryset())
        serializer = CtnAplicacionSeleccionarSerializer(pagina, many=True)
        return self.get_paginated_response(serializer.data)
