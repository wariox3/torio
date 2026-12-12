"""
Informes de cartera, bajo `/cartera/informe/<informe>/`. Exige el permiso del
informe (`GenSeguridadPermiso`), sin permiso de modelo.

Una sola ruta por informe: el body trae `filtros` y `ordenamientos` como en
cualquier `lista/`, y con `"excel": true` responde el .xlsx de esos mismos
registros en vez de la página JSON (`general.views.modulo.responder_informe`).

Son las cuentas por cobrar: documentos de general cuyo tipo es `cobrar`.
Tesorería tiene los mismos dos del lado `pagar`.
"""
from datetime import date

from django.db.models import Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from general.models import GenDocumento
from general.serializers import (
    GenDocumentoCarteraCorteInformeExportarSerializer,
    GenDocumentoCarteraCorteInformeSerializer,
    GenDocumentoInformeExportarSerializer,
    GenDocumentoInformeSerializer,
)
from general.servicios import cartera as cartera_servicio
from general.views.modulo import XLSX, responder_informe
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad
from utilidades.mixins.filtros import _FiltroItemSerializer

_CAMPOS_BUSQUEDA = {
    'filtros': _FiltroItemSerializer(many=True, required=False),
    'ordenamientos': serializers.ListField(
        child=serializers.CharField(), required=False,
        help_text='Lista de campos. Prefijo "-" para descendente.',
    ),
    'excel': serializers.BooleanField(
        required=False, default=False,
        help_text='true: responde el .xlsx de los mismos registros, sin paginar.',
    ),
}

_DESCRIPCION_COMUN = (
    '\n\nFiltros dinámicos en el body (`filtros`, `ordenamientos`), como en `lista/`. '
    'Sin `excel` responde la página JSON; con `"excel": true`, el .xlsx de todos los '
    'registros filtrados, con el título del informe. Un `excel` que no sea booleano '
    'responde 400.'
)


@extend_schema(tags=['Cartera informe'])
class CarInformeViewSet(viewsets.GenericViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {
        'cobrar_pendiente': ('cartera', 'I', 'cobrar_pendiente'),
        'cobrar_corte': ('cartera', 'I', 'cobrar_corte'),
    }
    serializer_class = GenDocumentoInformeSerializer

    @extend_schema(
        summary='Cuentas por cobrar',
        description=(
            'Documentos por cobrar aprobados, no anulados y con saldo pendiente hoy.'
            + _DESCRIPCION_COMUN
        ),
        request=inline_serializer(name='CarteraInformeRequest', fields=_CAMPOS_BUSQUEDA),
        responses={
            (200, 'application/json'): GenDocumentoInformeSerializer(many=True),
            (200, XLSX): OpenApiTypes.BINARY,
        },
    )
    @action(detail=False, methods=['post'], url_path='cobrar-pendiente')
    def cobrar_pendiente(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        filtro = Q(
            pendiente__gt=0,
            documento_tipo__cobrar=True,
            estado_aprobado=True,
            estado_anulado=False,
        )
        return responder_informe(
            self, request, GenDocumento.objects.filter(filtro), GenDocumentoInformeSerializer,
            GenDocumentoInformeExportarSerializer, 'Cuentas por cobrar', excel,
        )

    @extend_schema(
        summary='Cartera por cobrar al corte',
        description=(
            'Los documentos por cobrar con saldo a la `fecha` de corte (obligatoria, '
            'AAAA-MM-DD): lo afectado y pagado hasta esa fecha, días vencidos y edad '
            '(`cartera.corte`). El Excel lleva la fecha en el título.' + _DESCRIPCION_COMUN
        ),
        request=inline_serializer(
            name='CarteraInformeCorteRequest',
            fields={**_CAMPOS_BUSQUEDA, 'fecha': serializers.DateField(help_text='Fecha de corte.')},
        ),
        responses={
            (200, 'application/json'): GenDocumentoCarteraCorteInformeSerializer(many=True),
            (200, XLSX): OpenApiTypes.BINARY,
        },
    )
    @action(detail=False, methods=['post'], url_path='cobrar-corte')
    def cobrar_corte(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        valor = request.data.get('fecha')
        if not valor:
            return Response({'detail': 'El campo fecha es requerido.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            fecha = date.fromisoformat(str(valor))
        except ValueError:
            return Response(
                {'detail': 'El campo fecha debe ser una fecha AAAA-MM-DD.'}, status=status.HTTP_400_BAD_REQUEST,
            )
        return responder_informe(
            self, request, cartera_servicio.corte('cobrar', fecha), GenDocumentoCarteraCorteInformeSerializer,
            GenDocumentoCarteraCorteInformeExportarSerializer, f'Cartera por cobrar al corte {fecha:%Y/%m/%d}',
            excel,
        )
