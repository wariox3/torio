from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, viewsets

from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad
from utilidades.mixins import FiltrosDinamicosMixin
from venta.models import VenTurnoDetalle
from venta.serializers import VenTurnoDetalleListaSerializer


@extend_schema(tags=['Turno detalle'])
class VenTurnoDetalleViewSet(
    FiltrosDinamicosMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """
    El arqueo de los turnos cerrados, de solo lectura: lo escribe el cierre
    (`venta.servicios.turno.cerrar`) y no se corrige. Lleva el permiso de la función
    Turno de caja, como el turno.
    """

    serializer_class = VenTurnoDetalleListaSerializer
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permiso_seguridad = ('venta', 'F', 'turno')

    def get_queryset(self):
        qs = VenTurnoDetalle.objects.select_related(
            *VenTurnoDetalleListaSerializer.select_related_lista
        ).order_by(*VenTurnoDetalleListaSerializer.ordenamiento_default_lista)
        turno_id = self.request.query_params.get('turno_id')
        if turno_id:
            qs = qs.filter(turno_id=turno_id)
        return qs

    @extend_schema(parameters=[
        OpenApiParameter('turno_id', OpenApiTypes.INT, description='Arqueo de este turno.'),
    ])
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)
