from django.db.models import Q
from drf_spectacular.utils import extend_schema
from rest_framework import viewsets
from rest_framework.exceptions import ParseError, UnsupportedMediaType, ValidationError

from general.models import GenDocumento
from general.serializers import (
    GenDocumentoInformeExportarSerializer,
    GenDocumentoInformeSerializer,
    GenDocumentoNominaElectronicaInformeExportarSerializer,
    GenDocumentoNominaElectronicaInformeSerializer,
    GenDocumentoNominaInformeExportarSerializer,
    GenDocumentoNominaInformeSerializer,
)
from utilidades.mixins import ExportarExcelMixin, FiltrosDinamicosMixin

# Registro de informes sobre GenDocumento.
# Cada informe declara su invariante (`filtro`, garantizada por el servidor). Las
# columnas las aporta el serializer estándar; un informe puede sobreescribirlas
# con `serializer` / `exportar` si lo necesita. `titulo` va encima de la tabla
# en el Excel (`ExportarExcelMixin`). Los de cartera y tesorería pasaron a su
# módulo (`/cartera/informe/`, `/tesoreria/informe/`).
INFORMES = {
    # Todas las nóminas, aprobadas o no: así se revisa una programación generada
    # antes de aprobarla. El estado queda como filtro (`estado_aprobado`).
    'nomina': {
        'titulo': 'Nóminas',
        'filtro': Q(documento_tipo__documento_clase_id=701),  # Nómina
        'serializer': GenDocumentoNominaInformeSerializer,
        'exportar': GenDocumentoNominaInformeExportarSerializer,
    },
    # Las electrónicas (empleado y mes) con el estado de su envío a la DIAN. Se
    # generan aprobadas; el estado del envío queda como filtro.
    'nomina_electronica': {
        'titulo': 'Nómina electrónica',
        'filtro': Q(documento_tipo__documento_clase_id=702),  # Nómina electrónica
        'serializer': GenDocumentoNominaElectronicaInformeSerializer,
        'exportar': GenDocumentoNominaElectronicaInformeExportarSerializer,
    },
}


@extend_schema(tags=['Informe: Documento'])
class GenDocumentoInformeViewSet(
    FiltrosDinamicosMixin,
    ExportarExcelMixin,
    viewsets.GenericViewSet,
):
    """
    Punto único de informes sobre GenDocumento.

    El informe se elige con el parámetro `informe` (body o query string). Cada
    informe define en `INFORMES` su invariante (filtro garantizado por el
    servidor) y, opcionalmente, su serializer de columnas.

        POST /lista/    { "informe": "...", "filtros": [...] }
        POST /excel/    { "informe": "...", "filtros": [...] }
    """

    def _informe(self):
        # Generación de esquema (drf-spectacular): no hay request real, no filtrar.
        if getattr(self, 'swagger_fake_view', False):
            return {'filtro': Q()}

        request = getattr(self, 'request', None)
        clave = None
        if request is not None:
            try:
                clave = request.data.get('informe')
            except (ParseError, UnsupportedMediaType, AttributeError):  # body mal formado o que no es un objeto
                clave = None
            if not clave:
                clave = request.query_params.get('informe')
        if not clave:
            raise ValidationError({'detail': 'El campo informe es requerido.'})
        if clave not in INFORMES:
            raise ValidationError(
                {'detail': f'Informe "{clave}" no existe. Opciones: {", ".join(sorted(INFORMES))}.'}
            )
        return INFORMES[clave]

    def get_serializer_class(self):
        return self._informe().get('serializer', GenDocumentoInformeSerializer)

    def get_titulo_excel(self, serializer):
        return self._informe().get('titulo')

    def get_serializer_exportar(self):
        return self._informe().get('exportar', GenDocumentoInformeExportarSerializer)()

    def get_queryset(self):
        return GenDocumento.objects.filter(self._informe()['filtro'])
