from django.db.models import Q
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from general.models import GenSeguridadPermiso
from general.serializers import (
    GenSeguridadPermisoSeleccionarSerializer,
    GenSeguridadPermisoSerializer,
)
from general.servicios.seguridad import permisos_del_usuario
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


class _ModeloUsuarioSerializer(serializers.Serializer):
    modelo_id = serializers.IntegerField()
    modelo_clase = serializers.CharField()
    leer = serializers.BooleanField()
    crear = serializers.BooleanField()
    editar = serializers.BooleanField()
    eliminar = serializers.BooleanField()


class _DocumentoUsuarioSerializer(serializers.Serializer):
    documento_tipo_id = serializers.IntegerField()
    documento_tipo_aplicacion_id = serializers.IntegerField(allow_null=True)
    documento_tipo_aplicacion_nombre = serializers.CharField(allow_null=True)
    documento_tipo_nombre = serializers.CharField()
    leer = serializers.BooleanField()
    crear = serializers.BooleanField()
    editar = serializers.BooleanField()
    eliminar = serializers.BooleanField()
    aprobar = serializers.BooleanField()
    anular = serializers.BooleanField()


class _PermisoUsuarioSerializer(serializers.Serializer):
    permiso_id = serializers.IntegerField()
    app = serializers.CharField()
    tipo = serializers.CharField()
    codigo = serializers.CharField()


class _PermisosUsuarioRespuestaSerializer(serializers.Serializer):
    todo = serializers.BooleanField()
    modelos = _ModeloUsuarioSerializer(many=True)
    documentos = _DocumentoUsuarioSerializer(many=True)
    permisos = _PermisoUsuarioSerializer(many=True)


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
        summary='Permisos del usuario autenticado',
        description=(
            'Todo lo que puede hacer quien consulta en este contenedor, sumados sus '
            'permisos y los de sus grupos:\n\n'
            '- `todo`: propietario, administrador o soporte. Entonces `modelos` trae '
            'todos los modelos A y M con todo, `documentos` todos los tipos con todo y '
            '`permisos` todo el catálogo.\n'
            '- `modelos`: los modelos con al menos una acción, con `leer`, `crear`, '
            '`editar` y `eliminar`. Los que todavía no validan permisos (documentos) '
            'salen con todo.\n'
            '- `documentos`: los tipos de documento con al menos una acción, con `leer`, '
            '`crear`, `editar`, `eliminar`, `aprobar` y `anular`. **Todavía no se exigen**: '
            'el front no debe ocultar nada con ellos.\n'
            '- `permisos`: los informes, tarjetas, utilidades y procesos permitidos.'
        ),
        responses=_PermisosUsuarioRespuestaSerializer,
    )
    @action(detail=False, methods=['get'], pagination_class=None)
    def usuario(self, request):
        return Response(permisos_del_usuario(request.user.pk, todo=request.user.is_superuser))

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
