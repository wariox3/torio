"""
Procesos de humano, bajo `/humano/proceso/<proceso>/`. Exige el permiso del proceso
(`GenSeguridadPermiso`), sin permiso de modelo.
"""
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from humano.servicios import credito as credito_servicio
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad

PERMISO_VALIDAR_CREDITOS = ('humano', 'P', 'validar_creditos')


@extend_schema(tags=['Humano proceso'])
class HumProcesoViewSet(viewsets.ViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {'validar_creditos': PERMISO_VALIDAR_CREDITOS}

    @extend_schema(
        summary='Validar los saldos de los créditos',
        description=(
            'Recalcula desde su origen `abono`, `cuota_actual` y `saldo` de todos los '
            'créditos y corrige los que no coinciden con lo guardado; los que cuadran '
            'no se tocan. El abono es la suma de lo descontado por el crédito en '
            'documentos de nómina aprobados y sin anular, `cuota_actual` cuántas veces '
            'se descontó, y el saldo es `total - abono`.\n\n'
            'Responde `{"ejecutado": true, "corregidos": <n>}` cuando el proceso termina.'
        ),
        request=None,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='validar-creditos')
    def validar_creditos(self, request):
        corregidos = credito_servicio.validar()
        return Response({'ejecutado': True, 'corregidos': corregidos}, status=status.HTTP_200_OK)
