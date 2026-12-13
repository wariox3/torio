"""
Procesos de turno, bajo `/turno/proceso/<proceso>/`. Exige el permiso del proceso
(`GenSeguridadPermiso`), sin permiso de modelo.
"""
from drf_spectacular.utils import extend_schema
from rest_framework import viewsets

from general.views.proceso import PERMISO_REGENERAR_HORAS, RegenerarHorasMixin
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad


@extend_schema(tags=['Turno proceso'])
class TurProcesoViewSet(RegenerarHorasMixin, viewsets.ViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {'regenerar_horas': PERMISO_REGENERAR_HORAS}
