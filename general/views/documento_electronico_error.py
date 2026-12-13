from drf_spectacular.utils import extend_schema
from rest_framework import mixins, viewsets

from general.models import GenDocumentoElectronicoError
from general.serializers import GenDocumentoElectronicoErrorSerializer
from general.servicios.seguridad import filtrar_documentos
from utilidades.mixins import FiltrosDinamicosMixin


@extend_schema(tags=['DocumentoElectronicoError'])
class GenDocumentoElectronicoErrorViewSet(
    FiltrosDinamicosMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """
    Los errores del último intento de emisión de cada documento. Solo lectura: los
    escribe `documento/emitir/`. No lleva `TienePermisoModelo`: es un detalle (tipo
    `D`) y el permiso lo lleva su documento.
    """

    serializer_class = GenDocumentoElectronicoErrorSerializer

    def get_queryset(self):
        return filtrar_documentos(
            GenDocumentoElectronicoError.objects.all(),
            self.request.user, 'documento__documento_tipo_id',
        )
