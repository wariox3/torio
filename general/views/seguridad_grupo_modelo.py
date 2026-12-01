from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, viewsets

from general.models import GenSeguridadGrupoModelo
from general.serializers import GenSeguridadGrupoModeloSerializer
from seguridad.permissions import EscribeAdministrador
from utilidades.mixins import FiltrosDinamicosMixin

_LIST_PARAMS = [
    OpenApiParameter('grupo_id', int, description='Filtrar por grupo'),
    OpenApiParameter('modelo_id', int, description='Filtrar por modelo'),
]


@extend_schema(tags=['SeguridadGrupoModelo'])
class GenSeguridadGrupoModeloViewSet(
    FiltrosDinamicosMixin,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """
    Lo que cada grupo permite sobre un modelo: leer, crear, editar y eliminar.
    Los lee cualquier miembro; solo el propietario o un administrador los modifica.
    """

    serializer_class = GenSeguridadGrupoModeloSerializer
    permission_classes = [EscribeAdministrador]

    def get_queryset(self):
        qs = GenSeguridadGrupoModelo.objects.select_related(
            *GenSeguridadGrupoModeloSerializer.select_related_lista
        ).order_by(*GenSeguridadGrupoModeloSerializer.ordenamiento_default_lista)

        for filtro in ('grupo_id', 'modelo_id'):
            valor = self.request.query_params.get(filtro)
            if valor:
                qs = qs.filter(**{filtro: valor})

        return qs

    @extend_schema(parameters=_LIST_PARAMS)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)
