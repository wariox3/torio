"""
Procesos de compra, bajo `/compra/proceso/<proceso>/`. Exige el permiso del proceso
(`GenSeguridadPermiso`), sin permiso de modelo.
"""
from drf_spectacular.utils import extend_schema
from rest_framework import viewsets

from general.models import GenDocumentoClase
from general.views.modulo import RegenerarAfectadoMixin
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad


@extend_schema(tags=['Compra proceso'])
class ComProcesoViewSet(RegenerarAfectadoMixin, viewsets.ViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {
        'regenerar_afectado': ('compra', 'P', 'regenerar_afectado'),
    }
    grupo = GenDocumentoClase.GRUPO_COMPRA
