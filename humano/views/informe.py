"""
Informes de humano, bajo `/humano/informe/<informe>/`. Exige el permiso del
informe (`GenSeguridadPermiso`), sin permiso de modelo.

Una sola ruta por informe: el body trae `filtros` y `ordenamientos` como en
cualquier `lista/`, y con `"excel": true` responde el .xlsx de esos mismos
registros en vez de la página JSON.

Las nóminas son documentos de general: los serializers son los de nómina de
`general/serializers/`.
"""
from django.db.models import Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from general.models import GenDocumento, GenDocumentoDetalle
from general.serializers import (
    GenDocumentoDetalleNominaInformeExportarSerializer,
    GenDocumentoDetalleNominaInformeSerializer,
    GenDocumentoNominaElectronicaInformeExportarSerializer,
    GenDocumentoNominaElectronicaInformeSerializer,
    GenDocumentoNominaInformeExportarSerializer,
    GenDocumentoNominaInformeSerializer,
)
from general.views.modulo import XLSX, responder_informe
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad
from utilidades.mixins.filtros import _FiltroItemSerializer

DOCUMENTO_CLASE_NOMINA = 701
DOCUMENTO_CLASE_NOMINA_ELECTRONICA = 702

_InformeRequest = inline_serializer(
    name='HumanoInformeRequest',
    fields={
        'filtros': _FiltroItemSerializer(many=True, required=False),
        'ordenamientos': serializers.ListField(
            child=serializers.CharField(), required=False,
            help_text='Lista de campos. Prefijo "-" para descendente.',
        ),
        'excel': serializers.BooleanField(
            required=False, default=False,
            help_text='true: responde el .xlsx de los mismos registros, sin paginar.',
        ),
    },
)

_DESCRIPCION_COMUN = (
    '\n\nFiltros dinámicos en el body (`filtros`, `ordenamientos`), como en `lista/`. '
    'Sin `excel` responde la página JSON; con `"excel": true`, el .xlsx de todos los '
    'registros filtrados, con el título del informe. Un `excel` que no sea booleano '
    'responde 400.'
)


def _respuestas(serializer):
    return {(200, 'application/json'): serializer(many=True), (200, XLSX): OpenApiTypes.BINARY}


@extend_schema(tags=['Humano informe'])
class HumInformeViewSet(viewsets.GenericViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {
        'nomina': ('humano', 'I', 'nomina'),
        'nomina_detalle': ('humano', 'I', 'nomina_detalle'),
        'nomina_electronica': ('humano', 'I', 'nomina_electronica'),
    }
    serializer_class = GenDocumentoNominaInformeSerializer

    @extend_schema(
        summary='Nóminas',
        description=(
            'Todos los documentos de nómina, aprobados o no: así se revisa una '
            'programación generada antes de aprobarla. El estado queda como filtro '
            '(`estado_aprobado`).' + _DESCRIPCION_COMUN
        ),
        request=_InformeRequest,
        responses=_respuestas(GenDocumentoNominaInformeSerializer),
    )
    @action(detail=False, methods=['post'], url_path='nomina')
    def nomina(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        filtro = Q(documento_tipo__documento_clase_id=DOCUMENTO_CLASE_NOMINA)
        return responder_informe(
            self, request, GenDocumento.objects.filter(filtro), GenDocumentoNominaInformeSerializer,
            GenDocumentoNominaInformeExportarSerializer, 'Nóminas', excel,
        )

    @extend_schema(
        summary='Detalle de nómina',
        description=(
            'Las líneas de todas las nóminas, aprobadas o no. El estado queda como '
            'filtro (`documento__estado_aprobado`).' + _DESCRIPCION_COMUN
        ),
        request=_InformeRequest,
        responses=_respuestas(GenDocumentoDetalleNominaInformeSerializer),
    )
    @action(detail=False, methods=['post'], url_path='nomina-detalle')
    def nomina_detalle(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        filtro = Q(documento__documento_tipo__documento_clase_id=DOCUMENTO_CLASE_NOMINA)
        return responder_informe(
            self, request, GenDocumentoDetalle.objects.filter(filtro),
            GenDocumentoDetalleNominaInformeSerializer, GenDocumentoDetalleNominaInformeExportarSerializer,
            'Detalle de nómina', excel,
        )

    @extend_schema(
        summary='Nómina electrónica',
        description=(
            'Las nóminas electrónicas (empleado y mes) con el estado de su envío a la '
            'DIAN. Se generan aprobadas; el estado del envío queda como filtro.'
            + _DESCRIPCION_COMUN
        ),
        request=_InformeRequest,
        responses=_respuestas(GenDocumentoNominaElectronicaInformeSerializer),
    )
    @action(detail=False, methods=['post'], url_path='nomina-electronica')
    def nomina_electronica(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        filtro = Q(documento_tipo__documento_clase_id=DOCUMENTO_CLASE_NOMINA_ELECTRONICA)
        return responder_informe(
            self, request, GenDocumento.objects.filter(filtro), GenDocumentoNominaElectronicaInformeSerializer,
            GenDocumentoNominaElectronicaInformeExportarSerializer, 'Nómina electrónica', excel,
        )
