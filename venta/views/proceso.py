"""
Procesos de venta, bajo `/venta/proceso/<proceso>/`. Exige el permiso del proceso
(`GenSeguridadPermiso`), sin permiso de modelo.
"""
from drf_spectacular.utils import extend_schema
from rest_framework import viewsets

from general.models import GenDocumentoClase
from general.views.modulo import RegenerarAfectadoMixin
from general.views.proceso import GenerarRecurrenteMixin
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad


@extend_schema(tags=['Venta proceso'])
class VenProcesoViewSet(RegenerarAfectadoMixin, GenerarRecurrenteMixin, viewsets.ViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    # `generar_recurrente` exige el suyo en el mixin.
    permisos_seguridad = {
        'regenerar_afectado': ('venta', 'P', 'regenerar_afectado'),
    }
    grupo = GenDocumentoClase.GRUPO_VENTA
