from django.db.models import Q
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, viewsets
from rest_framework.decorators import action

from general.models import GenSeguridadPermiso
from general.serializers import (
    GenSeguridadPermisoSeleccionarSerializer,
    GenSeguridadPermisoSerializer,
)
from utilidades.mixins import FiltrosDinamicosMixin
from utilidades.paginacion import SeleccionarPaginacion

_SELECCIONAR_PARAMS = [
    OpenApiParameter('search', str, description='Buscar por nombre o código'),
    OpenApiParameter('app', str, description='Filtrar por app (general, humano…)'),
    OpenApiParameter(
        'tipo', str,
        description='Filtrar por tipo: I informe, T tarjeta, U utilidad, P proceso; '
        'acepta varios separados por coma (I,T)',
    ),
]


@extend_schema(tags=['SeguridadPermiso'])
class GenSeguridadPermisoViewSet(
    FiltrosDinamicosMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Catálogo de informes, tarjetas, utilidades y procesos. Solo lectura."""

    serializer_class = GenSeguridadPermisoSerializer
    queryset = GenSeguridadPermiso.objects.order_by('app', 'tipo', 'orden', 'id')

    @extend_schema(
        parameters=_SELECCIONAR_PARAMS,
        responses=GenSeguridadPermisoSeleccionarSerializer(many=True),
    )
    @action(detail=False, methods=['get'], pagination_class=SeleccionarPaginacion)
    def seleccionar(self, request):
        qs = GenSeguridadPermiso.objects.order_by('app', 'tipo', 'orden', 'id')
        search = request.query_params.get('search', '').strip()
        if search:
            qs = qs.filter(Q(nombre__icontains=search) | Q(codigo__icontains=search))
        app = request.query_params.get('app', '').strip()
        if app:
            qs = qs.filter(app=app)
        tipos = [t.strip() for t in request.query_params.get('tipo', '').split(',') if t.strip()]
        if tipos:
            qs = qs.filter(tipo__in=tipos)
        pagina = self.paginate_queryset(qs)
        serializer = GenSeguridadPermisoSeleccionarSerializer(pagina, many=True)
        return self.get_paginated_response(serializer.data)
