"""
Procesos de contabilidad, bajo `/contabilidad/proceso/<proceso>/`. Exige el permiso
del proceso (`GenSeguridadPermiso`), sin permiso de modelo.
"""
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from contabilidad.servicios import depreciacion as depreciacion_servicio
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad


@extend_schema(tags=['Contabilidad proceso'])
class ConProcesoViewSet(viewsets.ViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {
        'depreciacion_validar': ('contabilidad', 'P', 'depreciacion_validar'),
    }

    @extend_schema(
        summary='Validar la depreciación de los activos',
        description=(
            'Recalcula desde su origen `depreciacion_acumulada` y '
            '`depreciacion_saldo` de todos los activos —lo acumulado es la suma de '
            'sus líneas de depreciación en documentos aprobados y sin anular— y '
            'corrige los que no coinciden con lo guardado; los que cuadran no se '
            'tocan.\n\n'
            'Responde `{"ejecutado": true}` cuando el proceso termina.'
        ),
        request=None,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='depreciacion-validar')
    def depreciacion_validar(self, request):
        depreciacion_servicio.recalcular_activos()
        return Response({'ejecutado': True}, status=status.HTTP_200_OK)
