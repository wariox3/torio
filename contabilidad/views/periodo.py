from itertools import groupby

from django.db import transaction
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from contabilidad.models import ConInconsistencia, ConPeriodo
from contabilidad.serializers import (
    ConInconsistenciaSerializer,
    ConPeriodoExportarSerializer,
    ConPeriodoImportarSerializer,
    ConPeriodoSeleccionarSerializer,
    ConPeriodoSerializer,
)
from contabilidad.servicios.movimiento import (
    analizar_inconsistencias,
    guardar_inconsistencias,
)
from seguridad.permissions import TienePermisoModelo
from utilidades.mixins import (
    ExportarExcelMixin,
    FiltrosDinamicosMixin,
    ImportarExcelMixin,
)
from utilidades.paginacion import SeleccionarPaginacion


class CrearPeriodosAnioRequestSerializer(serializers.Serializer):
    anio = serializers.IntegerField(min_value=2000, max_value=2100)


class ConPeriodoAccionRequestSerializer(serializers.Serializer):
    id = serializers.PrimaryKeyRelatedField(queryset=ConPeriodo.objects.all())


InconsistenciasResponse = inline_serializer(
    name='PeriodoInconsistenciasResponse',
    fields={
        'inconsistencias': inline_serializer(
            name='PeriodoInconsistencia',
            many=True,
            fields={
                'comprobante_id': serializers.IntegerField(allow_null=True),
                'comprobante_nombre': serializers.CharField(allow_null=True),
                'numero': serializers.IntegerField(allow_null=True),
                'cuenta_id': serializers.IntegerField(allow_null=True),
                'movimiento_id': serializers.IntegerField(allow_null=True),
                'documento_id': serializers.IntegerField(allow_null=True),
                'documento_tipo_id': serializers.IntegerField(allow_null=True),
                'documento_tipo_nombre': serializers.CharField(allow_null=True),
                'inconsistencia_tipo_id': serializers.IntegerField(),
                'inconsistencia_tipo_nombre': serializers.CharField(allow_null=True),
                'inconsistencia_tipo_resolver_automatico': serializers.BooleanField(),
                'inconsistencia': serializers.CharField(),
            },
        ),
    },
)


_LIST_PARAMS = [
    OpenApiParameter('anio', int, description='Filtrar por año'),
    OpenApiParameter('estado_cerrado', bool, description='Filtrar por cerrado'),
    OpenApiParameter('estado_bloqueado', bool, description='Filtrar por bloqueado'),
]

_SELECCIONAR_PARAMS = [
    OpenApiParameter('search', str, description='Buscar por año'),
    OpenApiParameter('estado_cerrado', bool, description='Filtrar por cerrado'),
    OpenApiParameter('estado_bloqueado', bool, description='Filtrar por bloqueado'),
]


@extend_schema(tags=['Periodo contable'])
class ConPeriodoViewSet(
    FiltrosDinamicosMixin,
    ExportarExcelMixin,
    ImportarExcelMixin,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = ConPeriodoSerializer
    serializer_class_exportar = ConPeriodoExportarSerializer
    serializer_class_importar = ConPeriodoImportarSerializer
    permission_classes = [TienePermisoModelo]

    def get_queryset(self):
        qs = ConPeriodo.objects.order_by('-anio', '-mes')

        anio = self.request.query_params.get('anio')
        if anio:
            qs = qs.filter(anio=anio)

        valor = self.request.query_params.get('estado_cerrado')
        if valor is not None:
            qs = qs.filter(estado_cerrado=valor.lower() == 'true')

        valor = self.request.query_params.get('estado_bloqueado')
        if valor is not None:
            qs = qs.filter(estado_bloqueado=valor.lower() == 'true')

        return qs

    @extend_schema(parameters=_LIST_PARAMS)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def perform_destroy(self, instance):
        # Con movimientos lo protege la FK; sin ellos se podría borrar y volver a crear
        # abierto, que es reabrirlo.
        if instance.estado_bloqueado or instance.estado_cerrado:
            raise ValidationError({'detail': 'El periodo está bloqueado o cerrado: no se puede eliminar.'})
        instance.delete()

    @extend_schema(parameters=_SELECCIONAR_PARAMS, responses=ConPeriodoSeleccionarSerializer(many=True))
    @action(detail=False, methods=['get'], pagination_class=SeleccionarPaginacion)
    def seleccionar(self, request):
        qs = ConPeriodo.objects.order_by('-anio', '-mes')
        search = request.query_params.get('search', '').strip()
        if search:
            qs = qs.filter(anio__icontains=search)
        estado_cerrado = request.query_params.get('estado_cerrado')
        if estado_cerrado is not None:
            qs = qs.filter(estado_cerrado=estado_cerrado.lower() == 'true')
        estado_bloqueado = request.query_params.get('estado_bloqueado')
        if estado_bloqueado is not None:
            qs = qs.filter(estado_bloqueado=estado_bloqueado.lower() == 'true')
        pagina = self.paginate_queryset(qs)
        serializer = ConPeriodoSeleccionarSerializer(pagina, many=True)
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        summary='Periodos agrupados por año',
        description='Devuelve los periodos agrupados por año, con los años en orden descendente.',
    )
    @action(detail=False, methods=['get'])
    def anio(self, request):
        qs = ConPeriodo.objects.order_by('-anio', '-mes')
        datos = [
            {
                'anio': anio,
                'periodos': ConPeriodoSerializer(list(periodos), many=True).data,
            }
            for anio, periodos in groupby(qs, key=lambda p: p.anio)
        ]
        return Response(datos)

    @extend_schema(
        summary='Crear los periodos de un año',
        description=(
            'Genera los 13 periodos contables (meses 1–12 + cierre) para el año indicado. '
            'Falla si el año ya tiene periodos.'
        ),
        request=CrearPeriodosAnioRequestSerializer,
        responses=ConPeriodoSerializer(many=True),
    )
    @action(detail=False, methods=['post'], url_path='anio-nuevo')
    def anio_nuevo(self, request):
        serializer = CrearPeriodosAnioRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        anio = serializer.validated_data['anio']

        if ConPeriodo.objects.filter(anio=anio).exists():
            raise ValidationError({'anio': 'Ya existen periodos para este año'})

        with transaction.atomic():
            # 13 periodos: meses 1–12 + periodo 13 (ajustes/cierre). El id se
            # asigna explícito porque `bulk_create` no pasa por `save()`.
            periodos = ConPeriodo.objects.bulk_create([
                ConPeriodo(id=ConPeriodo.calcular_id(anio, mes), anio=anio, mes=mes)
                for mes in range(1, 14)
            ])

        datos = ConPeriodoSerializer(periodos, many=True).data
        return Response(datos, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary='Consultar las inconsistencias de un periodo',
        description=(
            'Devuelve las inconsistencias que impedirían bloquear el periodo, sin '
            'bloquearlo ni modificar su estado. Una lista vacía significa que el '
            'periodo se puede bloquear.'
        ),
        responses=InconsistenciasResponse,
    )
    @action(detail=True, methods=['get'])
    def inconsistencias(self, request, pk=None):
        periodo = self.get_object()
        return Response({'inconsistencias': analizar_inconsistencias(periodo)})

    @extend_schema(
        summary='Analizar y guardar las inconsistencias de un periodo',
        description=(
            'Corre el mismo análisis que `bloquear`, reemplaza las inconsistencias '
            'guardadas del periodo (`con_inconsistencia`) y actualiza '
            '`estado_inconsistencia`, sin bloquear. Responde lo guardado igual que '
            '`inconsistencia/lista`, paginado (`?page=`).'
        ),
        request=None,
        responses=ConInconsistenciaSerializer(many=True),
    )
    @action(detail=True, methods=['post'])
    def analizar(self, request, pk=None):
        periodo = self.get_object()
        guardar_inconsistencias(periodo)
        return self._inconsistencias_guardadas(periodo)

    def _inconsistencias_guardadas(self, periodo):
        """Las inconsistencias guardadas del periodo, con la forma y paginación de su lista."""
        qs = (
            ConInconsistencia.objects
            .filter(periodo=periodo)
            .select_related(*ConInconsistenciaSerializer.select_related_lista)
            .order_by(*ConInconsistenciaSerializer.ordenamiento_default_lista)
        )
        pagina = self.paginate_queryset(qs)
        return self.get_paginated_response(ConInconsistenciaSerializer(pagina, many=True).data)

    @extend_schema(
        summary='Bloquear un periodo',
        description=(
            'Bloquea el periodo si no tiene inconsistencias. En los dos casos guarda '
            'el análisis (`con_inconsistencia`) y actualiza `estado_inconsistencia`; '
            'si las tiene, no bloquea y responde 400 con `detail` y lo guardado igual '
            'que `inconsistencia/lista`, paginado (`?page=`).'
        ),
        request=ConPeriodoAccionRequestSerializer,
        responses={
            200: ConPeriodoSerializer,
            400: inline_serializer(
                name='PeriodoBloquearInconsistenciasResponse',
                fields={
                    'detail': serializers.CharField(),
                    'count': serializers.IntegerField(),
                    'next': serializers.URLField(allow_null=True),
                    'previous': serializers.URLField(allow_null=True),
                    'results': ConInconsistenciaSerializer(many=True),
                },
            ),
        },
    )
    @action(detail=False, methods=['post'])
    def bloquear(self, request):
        serializer = ConPeriodoAccionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        periodo = serializer.validated_data['id']

        if periodo.estado_bloqueado:
            raise ValidationError({'detail': 'El periodo ya estaba bloqueado previamente'})

        if guardar_inconsistencias(periodo):
            respuesta = self._inconsistencias_guardadas(periodo)
            return Response(
                {
                    'detail': 'No se puede bloquear el periodo porque tiene inconsistencias',
                    **respuesta.data,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        periodo.estado_bloqueado = True
        periodo.save(update_fields=['estado_bloqueado'])
        return Response(ConPeriodoSerializer(periodo).data)

    @extend_schema(
        summary='Desbloquear un periodo',
        description='Desbloquea el periodo. Falla si no está bloqueado o si ya está cerrado.',
        request=ConPeriodoAccionRequestSerializer,
        responses=ConPeriodoSerializer,
    )
    @action(detail=False, methods=['post'])
    def desbloquear(self, request):
        serializer = ConPeriodoAccionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        periodo = serializer.validated_data['id']

        if not periodo.estado_bloqueado:
            raise ValidationError({'detail': 'El periodo no está bloqueado'})
        if periodo.estado_cerrado:
            raise ValidationError({'detail': 'El periodo está cerrado y no se puede desbloquear'})

        periodo.estado_bloqueado = False
        periodo.save(update_fields=['estado_bloqueado'])
        return Response(ConPeriodoSerializer(periodo).data)

    @extend_schema(
        summary='Cerrar un periodo',
        description='Cierra el periodo. Requiere que esté bloqueado y que no esté ya cerrado.',
        request=ConPeriodoAccionRequestSerializer,
        responses=ConPeriodoSerializer,
    )
    @action(detail=False, methods=['post'])
    def cerrar(self, request):
        serializer = ConPeriodoAccionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        periodo = serializer.validated_data['id']

        if not periodo.estado_bloqueado:
            raise ValidationError({'detail': 'El periodo debe estar bloqueado para cerrar'})
        if periodo.estado_cerrado:
            raise ValidationError({'detail': 'El periodo ya estaba cerrado previamente'})

        periodo.estado_cerrado = True
        periodo.save(update_fields=['estado_cerrado'])
        return Response(ConPeriodoSerializer(periodo).data)