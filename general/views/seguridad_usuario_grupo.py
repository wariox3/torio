from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, viewsets

from general.models import GenSeguridadUsuarioGrupo
from general.serializers import GenSeguridadUsuarioGrupoSerializer
from seguridad.permissions import EscribeAdministrador
from utilidades.mixins import FiltrosDinamicosMixin

_LIST_PARAMS = [
    OpenApiParameter('usuario_id', int, description='Filtrar por usuario'),
    OpenApiParameter('grupo_id', int, description='Filtrar por grupo'),
]


@extend_schema(tags=['SeguridadUsuarioGrupo'])
class GenSeguridadUsuarioGrupoViewSet(
    FiltrosDinamicosMixin,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """
    Los grupos de permisos de cada usuario. Los lee cualquier miembro; solo el
    propietario o un administrador los modifica. No hay PUT: la fila es solo el par
    (usuario, grupo).
    """

    serializer_class = GenSeguridadUsuarioGrupoSerializer
    permission_classes = [EscribeAdministrador]

    def get_queryset(self):
        qs = GenSeguridadUsuarioGrupo.objects.select_related(
            *GenSeguridadUsuarioGrupoSerializer.select_related_lista
        ).order_by(*GenSeguridadUsuarioGrupoSerializer.ordenamiento_default_lista)

        for filtro in ('usuario_id', 'grupo_id'):
            valor = self.request.query_params.get(filtro)
            if valor:
                qs = qs.filter(**{filtro: valor})

        return qs

    @extend_schema(parameters=_LIST_PARAMS)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)
