from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, viewsets

from general.models import GenSeguridadGrupoPermiso
from general.serializers import GenSeguridadGrupoPermisoSerializer
from seguridad.permissions import EscribeAdministrador
from utilidades.mixins import FiltrosDinamicosMixin

_LIST_PARAMS = [
    OpenApiParameter('grupo_id', int, description='Filtrar por grupo'),
    OpenApiParameter('permiso_id', int, description='Filtrar por permiso'),
]


@extend_schema(tags=['SeguridadGrupoPermiso'])
class GenSeguridadGrupoPermisoViewSet(
    FiltrosDinamicosMixin,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """
    Los informes, tarjetas, utilidades y procesos que permite cada grupo.
    Los lee cualquier miembro; solo el propietario o un administrador los modifica.
    """

    serializer_class = GenSeguridadGrupoPermisoSerializer
    permission_classes = [EscribeAdministrador]

    def get_queryset(self):
        qs = GenSeguridadGrupoPermiso.objects.select_related(
            *GenSeguridadGrupoPermisoSerializer.select_related_lista
        ).order_by(*GenSeguridadGrupoPermisoSerializer.ordenamiento_default_lista)

        for filtro in ('grupo_id', 'permiso_id'):
            valor = self.request.query_params.get(filtro)
            if valor:
                qs = qs.filter(**{filtro: valor})

        return qs

    @extend_schema(parameters=_LIST_PARAMS)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)
