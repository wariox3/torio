from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from general.models import GenSeguridadUsuarioDocumento
from general.serializers import GenSeguridadUsuarioDocumentoSerializer
from seguridad.permissions import EscribeAdministrador
from utilidades.mixins import FiltrosDinamicosMixin

_LIST_PARAMS = [
    OpenApiParameter('usuario_id', int, description='Filtrar por usuario'),
    OpenApiParameter('documento_tipo_id', int, description='Filtrar por tipo de documento'),
]


@extend_schema(tags=['SeguridadUsuarioDocumento'])
class GenSeguridadUsuarioDocumentoViewSet(
    FiltrosDinamicosMixin,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """
    Lo que cada usuario puede hacer sobre los documentos de un tipo: leer, crear,
    editar, eliminar, aprobar y anular.
    Los lee cualquier miembro; solo el propietario o un administrador los modifica.
    """

    serializer_class = GenSeguridadUsuarioDocumentoSerializer
    permission_classes = [EscribeAdministrador]

    def get_queryset(self):
        qs = GenSeguridadUsuarioDocumento.objects.select_related(
            *GenSeguridadUsuarioDocumentoSerializer.select_related_lista
        ).order_by(*GenSeguridadUsuarioDocumentoSerializer.ordenamiento_default_lista)

        for filtro in ('usuario_id', 'documento_tipo_id'):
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
            'tipo de documento. `usuario_id` es obligatorio; si falta o no es entero responde 400.'
        ),
        parameters=[
            OpenApiParameter('usuario_id', int, required=True, description='Usuario'),
        ],
        responses=GenSeguridadUsuarioDocumentoSerializer(many=True),
    )
    @action(detail=False, methods=['get'], pagination_class=None)
    def usuario(self, request):
        usuario_id = request.query_params.get('usuario_id', '').strip()
        if not usuario_id.isdecimal():
            raise ValidationError({'detail': '`usuario_id` es requerido y debe ser un entero.'})
        qs = GenSeguridadUsuarioDocumento.objects.select_related(
            *GenSeguridadUsuarioDocumentoSerializer.select_related_lista
        ).filter(usuario_id=usuario_id).order_by(
            *GenSeguridadUsuarioDocumentoSerializer.ordenamiento_default_lista
        )
        return Response(GenSeguridadUsuarioDocumentoSerializer(qs, many=True).data)
