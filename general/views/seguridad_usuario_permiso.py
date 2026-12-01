from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, viewsets

from general.models import GenSeguridadUsuarioPermiso
from general.serializers import GenSeguridadUsuarioPermisoSerializer
from seguridad.permissions import EscribeAdministrador
from utilidades.mixins import FiltrosDinamicosMixin

_LIST_PARAMS = [
    OpenApiParameter('usuario_id', int, description='Filtrar por usuario'),
    OpenApiParameter('permiso_id', int, description='Filtrar por permiso'),
]


@extend_schema(tags=['SeguridadUsuarioPermiso'])
class GenSeguridadUsuarioPermisoViewSet(
    FiltrosDinamicosMixin,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """
    Los informes, tarjetas, utilidades y procesos permitidos a cada usuario.
    Los lee cualquier miembro; solo el propietario o un administrador los modifica.
    """

    serializer_class = GenSeguridadUsuarioPermisoSerializer
    permission_classes = [EscribeAdministrador]

    def get_queryset(self):
        qs = GenSeguridadUsuarioPermiso.objects.select_related(
            *GenSeguridadUsuarioPermisoSerializer.select_related_lista
        ).order_by(*GenSeguridadUsuarioPermisoSerializer.ordenamiento_default_lista)

        for filtro in ('usuario_id', 'permiso_id'):
            valor = self.request.query_params.get(filtro)
            if valor:
                qs = qs.filter(**{filtro: valor})

        return qs

    @extend_schema(parameters=_LIST_PARAMS)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)
