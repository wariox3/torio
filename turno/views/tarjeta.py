"""
Tarjetas del inicio de turno, bajo `/turno/tarjeta/<tarjeta>/`. Exige el permiso de la
tarjeta (`GenSeguridadPermiso`), sin permiso de modelo.
"""
from drf_spectacular.utils import extend_schema
from rest_framework import viewsets

from general.views.proceso import PERMISO_ANALITICA_HORAS, AnaliticaHorasMixin
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad


@extend_schema(tags=['Turno tarjeta'])
class TurTarjetaViewSet(AnaliticaHorasMixin, viewsets.ViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {'analitica_horas': PERMISO_ANALITICA_HORAS}
