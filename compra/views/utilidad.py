"""
Utilidades de compra, bajo `/compra/utilidad/<utilidad>/`. Exige el permiso de la
utilidad (`GenSeguridadPermiso`), sin permiso de modelo.

`emitir-electronico` es la de general (`general/views/modulo.py`) sobre las clases
de compra: el documento soporte y su nota de ajuste.
"""
from drf_spectacular.utils import extend_schema
from rest_framework import viewsets

from general.models import GenDocumentoClase
from general.views.modulo import EmitirElectronicoMixin
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad

PERMISO_EMITIR_ELECTRONICO = ('compra', 'U', 'emitir_electronico')


@extend_schema(tags=['Compra utilidad'])
class ComUtilidadViewSet(EmitirElectronicoMixin, viewsets.GenericViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {
        'emitir_electronico': PERMISO_EMITIR_ELECTRONICO,
        'emitir_electronico_emitir': PERMISO_EMITIR_ELECTRONICO,
    }
    grupo = GenDocumentoClase.GRUPO_COMPRA
    nombre_modulo = 'compra'
