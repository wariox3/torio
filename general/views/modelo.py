import importlib

from django.apps import apps
from django.core.exceptions import FieldDoesNotExist
from django.db.models import Q
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from general.models import GenModelo
from general.serializers import GenModeloSeleccionarSerializer, GenModeloSerializer
from general.servicios.seguridad import FUNCIONES, tiene_permiso
from utilidades.mixins import FiltrosDinamicosMixin
from utilidades.paginacion import SeleccionarPaginacion

_SELECCIONAR_PARAMS = [
    OpenApiParameter('search', str, description='Buscar por nombre o clase'),
    OpenApiParameter('app', str, description='Filtrar por código de aplicación (general, humano…)'),
    OpenApiParameter('aplicacion_id', int, description='Filtrar por aplicación'),
    OpenApiParameter(
        'tipo', str, description='Filtrar por tipo; acepta varios separados por coma (A,M)',
    ),
]

# ---- Resolución de tipo de dato (amigable para el front) ----

# Tipos de campo del modelo Django -> tipo expuesto al front.
_TIPOS_MODELO = {
    'AutoField': 'entero',
    'BigAutoField': 'entero',
    'SmallAutoField': 'entero',
    'IntegerField': 'entero',
    'BigIntegerField': 'entero',
    'SmallIntegerField': 'entero',
    'PositiveIntegerField': 'entero',
    'PositiveBigIntegerField': 'entero',
    'PositiveSmallIntegerField': 'entero',
    'FloatField': 'decimal',
    'DecimalField': 'decimal',
    'BooleanField': 'booleano',
    'DateField': 'fecha',
    'DateTimeField': 'fecha_hora',
}


def _tipo_serializer_field(field):
    """Deduce el tipo de dato a partir de un field instanciado de DRF."""
    if isinstance(field, serializers.BooleanField):
        return 'booleano'
    if isinstance(field, serializers.IntegerField):
        return 'entero'
    if isinstance(field, (serializers.FloatField, serializers.DecimalField)):
        return 'decimal'
    if isinstance(field, serializers.DateTimeField):
        return 'fecha_hora'
    if isinstance(field, serializers.DateField):
        return 'fecha'
    if isinstance(field, serializers.RelatedField):
        return 'relacion'
    if isinstance(field, serializers.ChoiceField):
        return 'opcion'
    return 'texto'


def _tipo_modelo_field(model, nombre):
    """Deduce el tipo de dato de un campo/lookup del modelo (acepta sufijo `_id`)."""
    try:
        field = model._meta.get_field(nombre)
    except FieldDoesNotExist:
        if nombre.endswith('_id'):
            try:
                field = model._meta.get_field(nombre[:-3])
            except FieldDoesNotExist:
                return 'texto'
        else:
            return 'texto'
    if field.is_relation:
        return 'relacion'
    return _TIPOS_MODELO.get(field.get_internal_type(), 'texto')


def _etiqueta(nombre):
    return nombre.replace('_', ' ').capitalize()


class _CampoEstructuraSerializer(serializers.Serializer):
    """Solo para documentación del schema."""
    nombre = serializers.CharField()
    etiqueta = serializers.CharField()
    tipo = serializers.CharField()


class _EstructuraSerializer(serializers.Serializer):
    """Solo para documentación del schema."""
    id = serializers.IntegerField()
    modelo = serializers.CharField()
    nombre = serializers.CharField()
    campos_lista = _CampoEstructuraSerializer(many=True)
    campos_filtrables = _CampoEstructuraSerializer(many=True)


class _PermisoSerializer(serializers.Serializer):
    """Solo para documentación del schema."""
    ver = serializers.BooleanField()
    crear = serializers.BooleanField()
    editar = serializers.BooleanField()
    eliminar = serializers.BooleanField()


@extend_schema(tags=['Modelo'])
class GenModeloViewSet(
    FiltrosDinamicosMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = GenModeloSerializer
    queryset = GenModelo.objects.select_related('aplicacion').order_by('aplicacion_id', 'nombre')

    @extend_schema(
        parameters=_SELECCIONAR_PARAMS, responses=GenModeloSeleccionarSerializer(many=True),
    )
    @action(detail=False, methods=['get'], pagination_class=SeleccionarPaginacion)
    def seleccionar(self, request):
        # El id desempata: hay nombres repetidos y sin él las páginas no son estables.
        qs = GenModelo.objects.select_related('aplicacion').order_by('aplicacion_id', 'nombre', 'id')
        search = request.query_params.get('search', '').strip()
        if search:
            qs = qs.filter(Q(nombre__icontains=search) | Q(clase__icontains=search))
        app = request.query_params.get('app', '').strip()
        if app:
            qs = qs.filter(aplicacion__codigo=app)
        aplicacion_id = request.query_params.get('aplicacion_id', '').strip()
        if aplicacion_id:
            if not aplicacion_id.isdecimal():
                raise ValidationError({'detail': '`aplicacion_id` debe ser un entero.'})
            qs = qs.filter(aplicacion_id=aplicacion_id)
        tipos = [t.strip() for t in request.query_params.get('tipo', '').split(',') if t.strip()]
        if tipos:
            qs = qs.filter(tipo__in=tipos)
        pagina = self.paginate_queryset(qs)
        serializer = GenModeloSeleccionarSerializer(pagina, many=True)
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        summary='Estructura de lista y filtros de un modelo',
        description=(
            'Devuelve los campos de lista y los campos filtrables del modelo, '
            'cada uno con su nombre, etiqueta y tipo de dato. El front lo usa '
            'para renderizar tablas y filtros dinámicos.'
        ),
        responses=_EstructuraSerializer,
    )
    @action(detail=True, methods=['get'])
    def estructura(self, request, pk=None):
        modelo = self.get_object()

        serializer_cls = self._resolver_serializer(modelo)
        if serializer_cls is None:
            return Response(
                {'detail': f'El modelo {modelo.clase} no tiene estructura de lista configurada'},
                status=status.HTTP_404_NOT_FOUND,
            )

        model = apps.get_model(modelo.app, modelo.clase)
        fields = serializer_cls().fields

        # Campos de lista: lo que devuelve el endpoint de lista (orden del serializer).
        campos_lista = [
            {'nombre': nombre, 'etiqueta': str(field.label or _etiqueta(nombre)), 'tipo': _tipo_serializer_field(field)}
            for nombre, field in fields.items()
            if not field.write_only
        ]

        # Campos filtrables: whitelist declarada en el serializer.
        nombres_filtrables = sorted(getattr(serializer_cls, 'campos_filtrables', set()))
        campos_filtrables = []
        for nombre in nombres_filtrables:
            # Los FKs se filtran por `xxx_id`, pero se etiquetan como el campo
            # `xxx` del serializer: «Contrato», no «Contrato id».
            if nombre not in fields and nombre.endswith('_id') and nombre[:-3] in fields:
                field = fields[nombre[:-3]]
                campos_filtrables.append({
                    'nombre': nombre,
                    'etiqueta': str(field.label or _etiqueta(nombre[:-3])),
                    'tipo': _tipo_serializer_field(field),
                })
            elif nombre in fields:
                field = fields[nombre]
                campos_filtrables.append({
                    'nombre': nombre,
                    'etiqueta': str(field.label or _etiqueta(nombre)),
                    'tipo': _tipo_serializer_field(field),
                })
            else:
                campos_filtrables.append({
                    'nombre': nombre,
                    'etiqueta': _etiqueta(nombre),
                    'tipo': _tipo_modelo_field(model, nombre),
                })

        return Response({
            'id': modelo.id,
            'modelo': modelo.clase,
            'nombre': modelo.nombre,
            'campos_lista': campos_lista,
            'campos_filtrables': campos_filtrables,
        })

    @extend_schema(
        summary='Permisos del usuario sobre este modelo',
        description=(
            'Ver/crear/editar/eliminar del usuario autenticado sobre este modelo en el '
            'tenant actual. Solo los tipos Administrador y Movimiento se deciden por '
            'permisos; los demás (Catálogo, Detalle y Soporte) devuelven todo en true. Una '
            'función devuelve las cuatro según su permiso. Salen en true también '
            '`GenDocumento`, que se permite por tipo de documento: ver `documentos` en '
            '`seguridad-permiso/usuario/`.'
        ),
        responses=_PermisoSerializer,
    )
    @action(detail=True, methods=['get'])
    def permiso(self, request, pk=None):
        modelo = self.get_object()

        # Una función se tiene entera o no se tiene.
        if modelo.clase in FUNCIONES:
            todo = request.user.is_superuser or tiene_permiso(request.user.pk, *FUNCIONES[modelo.clase])
            return Response(dict.fromkeys(('ver', 'crear', 'editar', 'eliminar'), todo))

        if (
            modelo.tipo not in GenModelo.TIPOS_CON_PERMISO
            or modelo.clase in GenModelo.CLASES_SIN_VALIDACION
        ):
            return Response({'ver': True, 'crear': True, 'editar': True, 'eliminar': True})

        app_label = modelo.app
        codename = modelo.clase.lower()
        return Response({
            'ver': request.user.has_perm(f'{app_label}.view_{codename}'),
            'crear': request.user.has_perm(f'{app_label}.add_{codename}'),
            'editar': request.user.has_perm(f'{app_label}.change_{codename}'),
            'eliminar': request.user.has_perm(f'{app_label}.delete_{codename}'),
        })

    @staticmethod
    def _resolver_serializer(modelo):
        """Resuelve `{app}.serializers.{Clase}Serializer` por convención."""
        try:
            module = importlib.import_module(f'{modelo.app}.serializers')
        except ModuleNotFoundError:
            return None
        return getattr(module, f'{modelo.clase}Serializer', None)
