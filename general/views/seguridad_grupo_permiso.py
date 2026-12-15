from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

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

    @extend_schema(
        summary='Permisos de un grupo, sin paginar',
        description=(
            'Todas las filas del grupo dado, sin paginar: como mucho una por '
            'permiso del catálogo. `grupo_id` es obligatorio; si falta o no es entero responde 400.'
        ),
        parameters=[
            OpenApiParameter('grupo_id', int, required=True, description='Grupo'),
        ],
        responses=GenSeguridadGrupoPermisoSerializer(many=True),
    )
    @action(detail=False, methods=['get'], pagination_class=None)
    def grupo(self, request):
        grupo_id = request.query_params.get('grupo_id', '').strip()
        if not grupo_id.isdecimal():
            raise ValidationError({'detail': '`grupo_id` es requerido y debe ser un entero.'})
        qs = GenSeguridadGrupoPermiso.objects.select_related(
            *GenSeguridadGrupoPermisoSerializer.select_related_lista
        ).filter(grupo_id=grupo_id).order_by(
            *GenSeguridadGrupoPermisoSerializer.ordenamiento_default_lista
        )
        return Response(GenSeguridadGrupoPermisoSerializer(qs, many=True).data)
