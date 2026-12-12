"""
Procesos de tesorería, bajo `/tesoreria/proceso/<proceso>/`. Exige el permiso del proceso
(`GenSeguridadPermiso`), sin permiso de modelo.

`validar-cartera` es el de general (`general/views/modulo.py`) sobre la cartera por pagar.
"""
from drf_spectacular.utils import extend_schema
from rest_framework import viewsets

from general.views.modulo import ValidarCarteraMixin
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad


@extend_schema(tags=['Tesorería proceso'])
class TesProcesoViewSet(ValidarCarteraMixin, viewsets.ViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {
        'validar_cartera': ('tesoreria', 'P', 'validar_cartera'),
    }
    lado = 'pagar'
