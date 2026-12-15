from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from general.models import GenSeguridadUsuarioModelo
from general.serializers import GenSeguridadUsuarioModeloSerializer
from seguridad.permissions import EscribeAdministrador
from utilidades.mixins import FiltrosDinamicosMixin

_LIST_PARAMS = [
    OpenApiParameter('usuario_id', int, description='Filtrar por usuario'),
    OpenApiParameter('modelo_id', int, description='Filtrar por modelo'),
]


@extend_schema(tags=['SeguridadUsuarioModelo'])
class GenSeguridadUsuarioModeloViewSet(
    FiltrosDinamicosMixin,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """
    Lo que cada usuario puede hacer sobre un modelo: leer, crear, editar y eliminar.
    Los lee cualquier miembro; solo el propietario o un administrador los modifica.
    """

    serializer_class = GenSeguridadUsuarioModeloSerializer
    permission_classes = [EscribeAdministrador]

    def get_queryset(self):
        qs = GenSeguridadUsuarioModelo.objects.select_related(
            *GenSeguridadUsuarioModeloSerializer.select_related_lista
        ).order_by(*GenSeguridadUsuarioModeloSerializer.ordenamiento_default_lista)

        for filtro in ('usuario_id', 'modelo_id'):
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
            'Todas las filas del usuario dado, sin paginar: como mucho una por '
            'modelo. `usuario_id` es obligatorio; si falta o no es entero responde 400.'
        ),
        parameters=[
            OpenApiParameter('usuario_id', int, required=True, description='Usuario'),
        ],
        responses=GenSeguridadUsuarioModeloSerializer(many=True),
    )
    @action(detail=False, methods=['get'], pagination_class=None)
    def usuario(self, request):
        usuario_id = request.query_params.get('usuario_id', '').strip()
        if not usuario_id.isdecimal():
            raise ValidationError({'detail': '`usuario_id` es requerido y debe ser un entero.'})
        qs = GenSeguridadUsuarioModelo.objects.select_related(
            *GenSeguridadUsuarioModeloSerializer.select_related_lista
        ).filter(usuario_id=usuario_id).order_by(
            *GenSeguridadUsuarioModeloSerializer.ordenamiento_default_lista
        )
        return Response(GenSeguridadUsuarioModeloSerializer(qs, many=True).data)
