"""
Tarjetas del inicio de venta, bajo `/venta/tarjeta/<tarjeta>/`. Exige el permiso de
la tarjeta (`GenSeguridadPermiso`), sin permiso de modelo.

Las ventas son documentos de general: el cálculo está en `general/servicios/resumen.py`
y la forma de la respuesta es la misma de las demás tarjetas por periodo.
"""
from drf_spectacular.utils import extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from general.servicios import resumen as resumen_servicio
from general.views.tarjeta import (
    PARAMETRO_PERIODO,
    RESPUESTA_400,
    RESPUESTA_403,
    ResumenRespuestaSerializer,
)
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad


@extend_schema(tags=['Venta tarjeta'])
class VenTarjetaViewSet(viewsets.ViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {'resumen': ('venta', 'T', 'resumen')}

    @extend_schema(
        summary='Resumen de ventas',
        description=(
            'Venta neta del periodo en curso: documentos de venta aprobados y no '
            'anulados, por su `fecha`; la nota crédito resta.\n\n'
            '- `?periodo=mes`: el mes actual, un punto por día en `serie`.\n'
            '- `?periodo=anio`: el año actual, un punto por mes en `serie`.\n\n'
            'Los días o meses sin ventas salen en cero. `totales` suma la serie.'
        ),
        parameters=[PARAMETRO_PERIODO],
        responses={200: ResumenRespuestaSerializer, 400: RESPUESTA_400, 403: RESPUESTA_403},
    )
    @action(detail=False, methods=['get'], url_path='resumen')
    def resumen(self, request):
        periodo = request.query_params.get('periodo')
        if periodo not in resumen_servicio.PERIODOS:
            raise ValidationError({'detail': 'El periodo debe ser "mes" o "anio".'})
        return Response(resumen_servicio.resumen('venta', periodo), status=status.HTTP_200_OK)
