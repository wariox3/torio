"""
Datos de las tarjetas del inicio de contabilidad: un endpoint por tarjeta, bajo
`/contabilidad/tarjeta/<tarjeta>/`, con la lógica en `contabilidad/servicios/tarjeta.py`.

Son las tarjetas de inicio: miembro con suscripción y el permiso de cada tarjeta
(`GenSeguridadPermiso`), sin permiso de modelo.
"""
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from contabilidad.servicios import tarjeta as tarjeta_servicio
from general.views.tarjeta import RESPUESTA_403, TarjetaErrorRespuestaSerializer
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad

# Serializers de solo documentación: la vista responde el dict del servicio tal cual.
# Los montos salen como número en el JSON, de ahí `coerce_to_string=False`.


def _monto(**kwargs):
    return serializers.DecimalField(max_digits=20, decimal_places=6, coerce_to_string=False, **kwargs)


class EstadoResultadosTarjetasSerializer(serializers.Serializer):
    vendimos = _monto(help_text='Ventas (grupo 41) más otros ingresos (grupo 42).')
    gastamos = _monto(help_text='Costo de ventas, gastos de operación, otros gastos (53) e impuestos.')
    nos_quedo = _monto(help_text='Utilidad neta: `vendimos − gastamos`.')
    margen_neto = serializers.DecimalField(
        max_digits=20, decimal_places=2, coerce_to_string=False, allow_null=True,
        help_text='`nos_quedo / ventas × 100`. Nulo si no hubo ventas.',
    )


class EstadoResultadosCascadaSerializer(serializers.Serializer):
    clave = serializers.ChoiceField(choices=[
        'ventas', 'costo_ventas', 'utilidad_bruta', 'gastos_operacion',
        'utilidad_operacional', 'otros_netos', 'impuestos', 'utilidad_neta',
    ])
    etiqueta = serializers.CharField()
    valor = _monto(help_text='Las salidas van negativas.')
    tipo = serializers.ChoiceField(
        choices=['entrada', 'salida', 'subtotal', 'total'],
        help_text='Las filas `entrada` y `salida` suman el `total`.',
    )


class EstadoResultadosComparativoSerializer(serializers.Serializer):
    fecha_desde = serializers.DateField()
    fecha_hasta = serializers.DateField()
    vendimos = _monto()
    gastamos = _monto()
    nos_quedo = _monto()


class EstadoResultadosRespuestaSerializer(serializers.Serializer):
    fecha_desde = serializers.DateField()
    fecha_hasta = serializers.DateField()
    tarjetas = EstadoResultadosTarjetasSerializer()
    cascada = EstadoResultadosCascadaSerializer(many=True)
    comparativo = EstadoResultadosComparativoSerializer(
        help_text='Las cifras de las tarjetas para el mismo rango del año anterior.',
    )


class EstadoResultadosRequestSerializer(serializers.Serializer):
    fecha_desde = serializers.DateField(required=False)
    fecha_hasta = serializers.DateField(required=False)


class PendienteContabilizarRespuestaSerializer(serializers.Serializer):
    periodo_id = serializers.IntegerField(
        allow_null=True, help_text='Periodo consultado, `AAAAMM`; `null` si se contaron los de toda la vida.',
    )
    cantidad = serializers.IntegerField(help_text='Documentos pendientes por contabilizar.')


class PendienteContabilizarRequestSerializer(serializers.Serializer):
    periodo_id = serializers.IntegerField(required=False)


RESPUESTA_400 = OpenApiResponse(
    TarjetaErrorRespuestaSerializer, description='Fecha inválida o rango invertido',
)


@extend_schema(tags=['Tarjeta'])
class ConTarjetaViewSet(viewsets.ViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {
        'estado_resultados': ('contabilidad', 'T', 'estado_resultados'),
        'pendiente_contabilizar': ('contabilidad', 'T', 'pendiente_contabilizar'),
    }

    @extend_schema(
        summary='Estado de resultados para la gráfica de cascada',
        description=(
            'Ventas, costos, gastos e impuestos del rango sobre `con_movimiento`, sin '
            'asientos de cierre. Sin fechas, va del 1 de enero del año en curso a hoy.\n\n'
            '- `ventas`: grupo 41. `costo_ventas`: clases 6 y 7. `gastos_operacion`: '
            'grupos 51 y 52. `otros_netos`: grupo 42 menos grupo 53. `impuestos`: grupo 54.\n'
            '- `comparativo`: el mismo rango un año antes.'
        ),
        parameters=[
            OpenApiParameter('fecha_desde', OpenApiTypes.DATE, description='Por defecto, 1 de enero del año en curso.'),
            OpenApiParameter('fecha_hasta', OpenApiTypes.DATE, description='Por defecto, hoy.'),
        ],
        responses={200: EstadoResultadosRespuestaSerializer, 400: RESPUESTA_400, 403: RESPUESTA_403},
    )
    @action(detail=False, methods=['get'], url_path='estado-resultados')
    def estado_resultados(self, request):
        serializer = EstadoResultadosRequestSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        fecha_desde, fecha_hasta = tarjeta_servicio.rango(
            serializer.validated_data.get('fecha_desde'),
            serializer.validated_data.get('fecha_hasta'),
        )
        if fecha_desde > fecha_hasta:
            raise ValidationError({'detail': 'La fecha desde no puede ser posterior a la fecha hasta.'})
        return Response(
            tarjeta_servicio.estado_resultados(fecha_desde, fecha_hasta), status=status.HTTP_200_OK,
        )

    @extend_schema(
        summary='Documentos pendientes por contabilizar',
        description=(
            'Cuenta los documentos cuyo tipo lleva contabilidad, aprobados, no anulados '
            'y sin contabilizar. Con `periodo_id`, los de ese mes por `fecha_contable`. '
            'Sin él, los de toda la vida, también los que no tienen `fecha_contable` '
            '(no se pueden contabilizar hasta tenerla), y `periodo_id` sale en `null`.'
        ),
        parameters=[
            OpenApiParameter(
                'periodo_id', OpenApiTypes.INT,
                description='`AAAAMM` con mes de 01 a 12 (202610). Sin él, toda la vida.',
            ),
        ],
        responses={
            200: PendienteContabilizarRespuestaSerializer,
            400: OpenApiResponse(TarjetaErrorRespuestaSerializer, description='Periodo inválido'),
            403: RESPUESTA_403,
        },
    )
    @action(detail=False, methods=['get'], url_path='pendiente-contabilizar')
    def pendiente_contabilizar(self, request):
        serializer = PendienteContabilizarRequestSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        periodo_id = serializer.validated_data.get('periodo_id')
        if periodo_id is not None:
            anio, mes = divmod(periodo_id, 100)
            if not 1 <= anio <= 9999 or not 1 <= mes <= 12:
                raise ValidationError({'detail': 'El periodo debe tener la forma AAAAMM con mes de 01 a 12.'})
        return Response(
            tarjeta_servicio.pendiente_contabilizar(periodo_id), status=status.HTTP_200_OK,
        )
