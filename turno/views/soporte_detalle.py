from drf_spectacular.utils import extend_schema
from rest_framework import mixins, viewsets

from turno.models import TurSoporteDetalle
from turno.serializers import TurSoporteDetalleSerializer
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad
from utilidades.mixins import FiltrosDinamicosMixin


@extend_schema(tags=['Soporte detalle'])
class TurSoporteDetalleViewSet(
    FiltrosDinamicosMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = TurSoporteDetalleSerializer
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permiso_seguridad = ('turno', 'F', 'soporte')

    def get_queryset(self):
        return TurSoporteDetalle.objects.select_related(
            *TurSoporteDetalleSerializer.select_related_lista
        )
