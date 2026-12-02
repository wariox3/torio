"""
Datos de las tarjetas del inicio de general: un endpoint por tarjeta, bajo
`/general/tarjeta/<tarjeta>/`, con la lógica en `general/servicios/`.

Acá también viven `PARAMETRO_PERIODO`, `RESPUESTA_400`, `RESPUESTA_403` y
`ResumenRespuestaSerializer`, que usan las tarjetas de las demás apps.

Son las tarjetas de inicio: miembro con suscripción, sin permiso de modelo, y cada una
con su permiso de tarjeta (`GenSeguridadPermiso`, tipo `T`) si lo declara en
`permisos_seguridad`.
"""
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from general.servicios import cartera as cartera_servicio
from general.servicios import resumen as resumen_servicio
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad

# Serializers de solo documentación: la vista responde el dict del servicio tal cual.
# Los montos salen como número en el JSON, de ahí `coerce_to_string=False`.


def _monto():
    return serializers.DecimalField(max_digits=20, decimal_places=6, coerce_to_string=False)


class TarjetaErrorRespuestaSerializer(serializers.Serializer):
    detail = serializers.CharField()


class ResumenPuntoSerializer(serializers.Serializer):
    fecha = serializers.CharField(help_text='`AAAA-MM-DD` con `periodo=mes`, `AAAA-MM` con `periodo=anio`.')
    documentos = serializers.IntegerField()
    subtotal = _monto()
    impuesto = _monto()
    total = _monto()


class ResumenTotalesSerializer(serializers.Serializer):
    documentos = serializers.IntegerField()
    subtotal = _monto()
    impuesto = _monto()
    total = _monto()


class ResumenRespuestaSerializer(serializers.Serializer):
    periodo = serializers.ChoiceField(choices=resumen_servicio.PERIODOS)
    fecha_desde = serializers.DateField()
    fecha_hasta = serializers.DateField()
    serie = ResumenPuntoSerializer(many=True)
    totales = ResumenTotalesSerializer()


class ResultadoPuntoSerializer(serializers.Serializer):
    fecha = serializers.CharField(help_text='`AAAA-MM-DD` con `periodo=mes`, `AAAA-MM` con `periodo=anio`.')
    ingreso = _monto()
    egreso = _monto()


class ResultadoTotalesSerializer(serializers.Serializer):
    ingreso = _monto()
    egreso = _monto()
    diferencia = _monto()


class CarteraResumenSerializer(serializers.Serializer):
    fecha = serializers.DateField(help_text='Hoy: el corte entre vencido y vigente.')
    total_pendiente = _monto()
    total_pendiente_vencido = _monto()
    total_pendiente_vigente = _monto()


class ResumenNegocioRespuestaSerializer(serializers.Serializer):
    periodo = serializers.ChoiceField(choices=resumen_servicio.PERIODOS)
    fecha_desde = serializers.DateField()
    fecha_hasta = serializers.DateField()
    serie = ResultadoPuntoSerializer(many=True)
    totales = ResultadoTotalesSerializer()
    cartera = CarteraResumenSerializer(help_text='Cuentas por cobrar a hoy.')
    tesoreria = CarteraResumenSerializer(help_text='Cuentas por pagar a hoy.')


RESPUESTA_400 = OpenApiResponse(
    TarjetaErrorRespuestaSerializer, description='Parámetro ausente o fuera de los valores aceptados',
)

RESPUESTA_403 = OpenApiResponse(
    TarjetaErrorRespuestaSerializer, description='Sin el permiso de la tarjeta (`detail: "Sin permisos."`)',
)

PARAMETRO_PERIODO = OpenApiParameter(
    'periodo', OpenApiTypes.STR, required=True, enum=list(resumen_servicio.PERIODOS),
    description='Rango de `fecha` a resumir.',
)


@extend_schema(tags=['Tarjeta'])
class GenTarjetaViewSet(viewsets.ViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {'resumen_negocio': ('general', 'T', 'resumen_negocio')}

    @extend_schema(
        summary='Resumen del negocio: resultado, cuentas por cobrar y por pagar',
        description=(
            'Las dos barras de la tarjeta en cada punto del periodo en curso: `ingreso` '
            'es el subtotal neto de las ventas (los documentos de `/venta/tarjeta/resumen/`) y '
            '`egreso` el de las compras (los de `/compra/tarjeta/resumen/`) más el gasto de '
            'personal: el devengado de nómina, primas, cesantías, intereses y '
            'liquidaciones, y la parte de la empresa en la seguridad social. Va antes '
            'de impuestos: el IVA no es ingreso ni gasto.\n\n'
            '- `?periodo=mes`: el mes actual, un punto por día en `serie`.\n'
            '- `?periodo=anio`: el año actual, un punto por mes en `serie`.\n\n'
            '`totales` trae `ingreso`, `egreso` y `diferencia` (ingreso - egreso).\n\n'
            '`cartera` (cuentas por cobrar) y `tesoreria` (cuentas por pagar) son el '
            'saldo pendiente **a hoy**, no dependen de `periodo`: los documentos de los '
            'informes `cobrar_pendiente` y `pagar_pendiente`, con `total_pendiente` '
            'partido en vencido (vence antes de hoy) y vigente (vence hoy o después). '
            'Un documento sin `fecha_vence` vence en su `fecha`.\n\n'
            'Exige la tarjeta `resumen_negocio` (`GenSeguridadPermiso`); sin ella responde '
            '403 con `detail: "Sin permisos."`.'
        ),
        parameters=[PARAMETRO_PERIODO],
        responses={
            200: ResumenNegocioRespuestaSerializer,
            400: RESPUESTA_400,
            403: RESPUESTA_403,
        },
    )
    @action(detail=False, methods=['get'], url_path='resumen-negocio')
    def resumen_negocio(self, request):
        periodo = request.query_params.get('periodo')
        if periodo not in resumen_servicio.PERIODOS:
            raise ValidationError({'detail': 'El periodo debe ser "mes" o "anio".'})
        return Response(
            {
                **resumen_servicio.resultado(periodo),
                'cartera': cartera_servicio.resumen('cobrar'),
                'tesoreria': cartera_servicio.resumen('pagar'),
            },
            status=status.HTTP_200_OK,
        )
