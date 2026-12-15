from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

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

    @extend_schema(
        summary='Permisos de un usuario, sin paginar',
        description=(
            'Todas las filas del usuario dado, sin paginar: como mucho una por permiso '
            'del catálogo. `usuario_id` es obligatorio; si falta o no es entero responde '
            '400.'
        ),
        parameters=[
            OpenApiParameter('usuario_id', int, required=True, description='Usuario'),
        ],
        responses=GenSeguridadUsuarioPermisoSerializer(many=True),
    )
    @action(detail=False, methods=['get'], pagination_class=None)
    def usuario(self, request):
        usuario_id = request.query_params.get('usuario_id', '').strip()
        if not usuario_id.isdecimal():
            raise ValidationError({'detail': '`usuario_id` es requerido y debe ser un entero.'})
        qs = GenSeguridadUsuarioPermiso.objects.select_related(
            *GenSeguridadUsuarioPermisoSerializer.select_related_lista
        ).filter(usuario_id=usuario_id).order_by(
            *GenSeguridadUsuarioPermisoSerializer.ordenamiento_default_lista
        )
        return Response(GenSeguridadUsuarioPermisoSerializer(qs, many=True).data)
