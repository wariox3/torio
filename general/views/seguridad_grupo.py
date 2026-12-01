from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, viewsets
from rest_framework.decorators import action

from general.models import GenSeguridadGrupo
from general.serializers import (
    GenSeguridadGrupoSeleccionarSerializer,
    GenSeguridadGrupoSerializer,
)
from seguridad.permissions import EscribeAdministrador
from utilidades.mixins import FiltrosDinamicosMixin
from utilidades.paginacion import SeleccionarPaginacion

_LIST_PARAMS = [
    OpenApiParameter('search', str, description='Buscar por nombre'),
]

_SELECCIONAR_PARAMS = [
    OpenApiParameter('search', str, description='Buscar por nombre'),
]


@extend_schema(tags=['SeguridadGrupo'])
class GenSeguridadGrupoViewSet(
    FiltrosDinamicosMixin,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """
    Grupos de permisos de la empresa. Los lee cualquier miembro; solo el propietario
    o un administrador los modifica. Al eliminar uno se van sus permisos; si lo tiene
    algún usuario no se puede eliminar.
    """

    serializer_class = GenSeguridadGrupoSerializer
    permission_classes = [EscribeAdministrador]

    def get_queryset(self):
        qs = GenSeguridadGrupo.objects.order_by('nombre')
        search = self.request.query_params.get('search', '').strip()
        if search:
            qs = qs.filter(nombre__icontains=search)
        return qs

    @extend_schema(parameters=_LIST_PARAMS)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(
        parameters=_SELECCIONAR_PARAMS,
        responses=GenSeguridadGrupoSeleccionarSerializer(many=True),
    )
    @action(detail=False, methods=['get'], pagination_class=SeleccionarPaginacion)
    def seleccionar(self, request):
        pagina = self.paginate_queryset(self.get_queryset())
        serializer = GenSeguridadGrupoSeleccionarSerializer(pagina, many=True)
        return self.get_paginated_response(serializer.data)
