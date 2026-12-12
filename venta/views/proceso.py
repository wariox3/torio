"""
Procesos de venta, bajo `/venta/proceso/<proceso>/`. Exige el permiso del proceso
(`GenSeguridadPermiso`), sin permiso de modelo.
"""
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from general.servicios import documento_detalle as documento_detalle_servicio
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad
from venta.views.utilidad import GRUPO_VENTA


@extend_schema(tags=['Venta proceso'])
class VenProcesoViewSet(viewsets.ViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {
        'regenerar_afectado': ('venta', 'P', 'regenerar_afectado'),
    }

    @extend_schema(
        summary='Regenerar afectado de las líneas de venta',
        description=(
            'Recalcula `afectado` y `pendiente` de todas las líneas de documentos de '
            'venta desde las líneas que las afectan (notas, devoluciones, facturas de '
            'una remisión o un pedido). Solo cuentan las de documentos aprobados y no '
            'anulados, como al aprobar. No recibe nada; responde cuántas líneas '
            'recorrió en `actualizados`.\n\n'
            'No toca las cantidades afectadas ni los saldos del encabezado.'
        ),
        request=None,
        responses=inline_serializer(
            name='VentaRegenerarAfectadoRespuesta',
            fields={'actualizados': serializers.IntegerField()},
        ),
    )
    @action(detail=False, methods=['post'], url_path='regenerar-afectado')
    def regenerar_afectado(self, request):
        actualizados = documento_detalle_servicio.regenerar_afectado(GRUPO_VENTA)
        return Response({'actualizados': actualizados}, status=status.HTTP_200_OK)
