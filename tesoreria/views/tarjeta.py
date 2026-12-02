"""
Tarjetas del inicio de tesorería, bajo `/tesoreria/tarjeta/<tarjeta>/`. Exigen el permiso de la
tarjeta (`GenSeguridadPermiso`), sin permiso de modelo.

Tesorería no tiene modelos propios: las cuentas por pagar salen de los documentos de general
(`general/servicios/cartera.py`). Las mismas cifras van también en
`/general/tarjeta/resumen-negocio/`.
"""
from drf_spectacular.utils import extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from general.servicios import cartera as cartera_servicio
from general.views.tarjeta import RESPUESTA_403, CarteraResumenSerializer
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad


@extend_schema(tags=['Tesorería tarjeta'])
class TesTarjetaViewSet(viewsets.ViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {'resumen': ('tesoreria', 'T', 'resumen')}

    @extend_schema(
        summary='Resumen de cuentas por pagar',
        description=(
            'Cifras de las cuentas por pagar a hoy, sobre los mismos documentos del informe '
            '`pagar_pendiente`. Un documento sin `fecha_vence` vence en su `fecha`.\n\n'
            '- `total_pendiente`, `total_pendiente_vencido` (vence antes de hoy) y '
            '`total_pendiente_vigente` (vence hoy o después); los dos últimos suman '
            'el primero.'
        ),
        responses={200: CarteraResumenSerializer, 403: RESPUESTA_403},
    )
    @action(detail=False, methods=['get'], url_path='resumen')
    def resumen(self, request):
        return Response(cartera_servicio.resumen('pagar'), status=status.HTTP_200_OK)
