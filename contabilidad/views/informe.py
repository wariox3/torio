"""
Informes de contabilidad, bajo `/contabilidad/informe/<informe>/`. Exige el
permiso del informe (`GenSeguridadPermiso`), sin permiso de modelo; sus subrutas
(`totales/`, `pdf/`) exigen el mismo.

Una sola ruta por informe: el body trae los parámetros del informe y, con
`"excel": true`, responde el .xlsx en vez del JSON. Los estados financieros
eligen su presentación con `"formal"` (por defecto `true`).

La lógica de cada familia vive en su mixin: `movimiento_informe_base.py` (balances,
auxiliares, bases y certificado), `movimiento_informe_resultado.py` y
`movimiento_informe_situacion.py`. Hasta 2026-12-12 eran cuatro vistas
`movimiento-informe*` que elegían el informe con el parámetro `informe`.
"""
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import PolymorphicProxySerializer, extend_schema, inline_serializer
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from contabilidad.models import ConMovimiento
from contabilidad.serializers import (
    ConMovimientoInformeBaseEstadoSerializer,
    ConMovimientoInformeExportarSerializer,
    ConMovimientoInformeResultadoFormalSerializer,
    ConMovimientoInformeSerializer,
    ConMovimientoInformeSituacionFormalSerializer,
)
from contabilidad.servicios import situacion_financiera as sf
from contabilidad.views.movimiento_informe_base import INFORMES, InformeBaseMixin, InformeParametrosMixin
from contabilidad.views.movimiento_informe_resultado import EstadoResultadosMixin
from contabilidad.views.movimiento_informe_situacion import SituacionFinancieraMixin
from general.views.modulo import XLSX, responder_informe
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad
from utilidades.mixins.filtros import _FiltroItemSerializer

_PDF = 'application/pdf'

_EXCEL = serializers.BooleanField(
    required=False, default=False,
    help_text='true: responde el .xlsx del informe completo, sin paginar.',
)
_FORMAL = serializers.BooleanField(
    required=False, default=True,
    help_text='true (por defecto): el estado presentado. false: la base, una fila por cuenta.',
)
_FILTROS = serializers.ListField(
    child=serializers.DictField(), required=False,
    help_text='Filtros dinámicos: propiedad, operador, valor.',
)
_SOLO_CON_SALDO = serializers.BooleanField(
    required=False,
    help_text=(
        'Por defecto `false`: sale el plan de cuentas completo, incluidas las cuentas '
        'que nunca movieron. Con `true` se omiten las cuentas que quedan en ceros en '
        'las cuatro columnas, y sus terceros. No aplica en `bases` ni en '
        '`certificado-retencion`.'
    ),
)

_MovimientoRequest = inline_serializer(
    name='ContabilidadInformeMovimientoRequest',
    fields={
        'filtros': _FiltroItemSerializer(many=True, required=False),
        'ordenamientos': serializers.ListField(
            child=serializers.CharField(), required=False,
            help_text='Lista de campos. Prefijo "-" para descendente.',
        ),
        'excel': _EXCEL,
    },
)
_BaseRequest = inline_serializer(
    name='ContabilidadInformeBaseRequest',
    fields={
        'fecha_desde': serializers.DateField(),
        'fecha_hasta': serializers.DateField(),
        'solo_con_saldo': _SOLO_CON_SALDO,
        'filtros': _FILTROS,
        'excel': _EXCEL,
    },
)
_BaseTotalesRequest = inline_serializer(
    name='ContabilidadInformeBaseTotalesRequest',
    fields={
        'fecha_desde': serializers.DateField(),
        'fecha_hasta': serializers.DateField(),
        'solo_con_saldo': _SOLO_CON_SALDO,
        'filtros': _FILTROS,
    },
)
_ResultadoRequest = inline_serializer(
    name='ContabilidadInformeEstadoResultadosRequest',
    fields={
        'formal': _FORMAL,
        'fecha_desde': serializers.DateField(),
        'fecha_hasta': serializers.DateField(),
        'filtros': _FILTROS,
        'excel': _EXCEL,
    },
)
_SITUACION_CAMPOS = {
    'fecha_desde': serializers.DateField(
        required=False, help_text='Solo la base (`formal: false`): el formal es un corte y no la usa.',
    ),
    'fecha_hasta': serializers.DateField(help_text='En el formal, la fecha de corte.'),
    'comparar': serializers.ChoiceField(
        choices=sf.COMPARACIONES, required=False,
        help_text=(
            'Solo el formal. `cierre_anterior` (por defecto): 31 de diciembre del año '
            'anterior. `anio_anterior`: la misma fecha un año antes. `ninguno`: sin comparativo.'
        ),
    ),
    'nivel': serializers.ChoiceField(
        choices=sf.NIVELES, required=False,
        help_text='Solo el formal. `cuenta` (por defecto, 4 dígitos) o `grupo` (2 dígitos).',
    ),
    'filtros': _FILTROS,
}
_SituacionRequest = inline_serializer(
    name='ContabilidadInformeSituacionRequest',
    fields={'formal': _FORMAL, **_SITUACION_CAMPOS, 'excel': _EXCEL},
)
_SituacionPdfRequest = inline_serializer(
    name='ContabilidadInformeSituacionPdfRequest',
    fields={k: v for k, v in _SITUACION_CAMPOS.items() if k != 'fecha_desde'},
)

_DESCRIPCION_BASE = (
    '\n\nPide `fecha_desde` y `fecha_hasta`. Sale ordenado por código de cuenta y no '
    'acepta `ordenamientos`. Sin `excel` responde la página JSON; con `"excel": true`, '
    'el .xlsx del informe completo. Un `excel` que no sea booleano responde 400.'
)
_DESCRIPCION_TOTALES = (
    'Los totales del informe completo (sin paginar), con los mismos parámetros que '
    'el informe. En los jerárquicos suma solo las filas de tipo `AUXILIAR`: en un '
    'balance cuadrado el total de débitos iguala al de créditos.'
)


def _respuesta_base(clave):
    return {(200, 'application/json'): INFORMES[clave]['serializer'](many=True), (200, XLSX): OpenApiTypes.BINARY}


_RespuestaResultado = PolymorphicProxySerializer(
    component_name='ContabilidadInformeEstadoResultados',
    serializers=[ConMovimientoInformeBaseEstadoSerializer(many=True), ConMovimientoInformeResultadoFormalSerializer],
    resource_type_field_name=None,
    many=False,
)
_RespuestaSituacion = PolymorphicProxySerializer(
    component_name='ContabilidadInformeSituacionFinanciera',
    serializers=[ConMovimientoInformeBaseEstadoSerializer(many=True), ConMovimientoInformeSituacionFormalSerializer],
    resource_type_field_name=None,
    many=False,
)


def _permisos():
    """Cada informe con su permiso; sus subrutas (`totales`, `pdf`) con el mismo."""
    permisos = {}
    for clave in ('movimiento', *INFORMES, 'estado_resultados', 'estado_situacion_financiera'):
        permiso = ('contabilidad', 'I', clave)
        permisos[clave] = permiso
        if clave in INFORMES:
            permisos[f'{clave}_totales'] = permiso
    permisos['certificado_retencion_pdf'] = permisos['certificado_retencion']
    permisos['estado_situacion_financiera_pdf'] = permisos['estado_situacion_financiera']
    return permisos


@extend_schema(tags=['Contabilidad informe'])
class ConInformeViewSet(
    InformeBaseMixin, EstadoResultadosMixin, SituacionFinancieraMixin, InformeParametrosMixin,
    viewsets.GenericViewSet,
):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = _permisos()
    serializer_class = ConMovimientoInformeSerializer

    @extend_schema(
        summary='Movimientos',
        description=(
            'Un renglón por movimiento contable. El rango y lo demás van como filtros '
            'dinámicos (`filtros`, `ordenamientos`), como en `lista/`. Sin `excel` '
            'responde la página JSON; con `"excel": true`, el .xlsx de todos los '
            'registros filtrados. Un `excel` que no sea booleano responde 400.'
        ),
        request=_MovimientoRequest,
        responses={(200, 'application/json'): ConMovimientoInformeSerializer(many=True), (200, XLSX): OpenApiTypes.BINARY},
    )
    @action(detail=False, methods=['post'], url_path='movimiento')
    def movimiento(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        return responder_informe(
            self, request, ConMovimiento.objects.all(), ConMovimientoInformeSerializer,
            ConMovimientoInformeExportarSerializer, 'Movimientos', excel,
        )

    @extend_schema(
        summary='Balance de prueba',
        description=(
            'El plan de cuentas con el saldo anterior, el movimiento del rango y el saldo final de cada auxiliar.'
            + _DESCRIPCION_BASE
        ),
        request=_BaseRequest,
        responses=_respuesta_base('balance_prueba'),
    )
    @action(detail=False, methods=['post'], url_path='balance-prueba')
    def balance_prueba(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        return self._base_responder(request, 'balance_prueba', excel)

    @extend_schema(
        summary='Balance de prueba: totales',
        description=_DESCRIPCION_TOTALES,
        request=_BaseTotalesRequest,
        responses=INFORMES['balance_prueba']['totales'],
    )
    @action(detail=False, methods=['post'], url_path='balance-prueba/totales')
    def balance_prueba_totales(self, request):
        return self._base_totales(request, 'balance_prueba')

    @extend_schema(
        summary='Balance de prueba por tercero',
        description=(
            'El balance de prueba con una fila TERCERO por contacto debajo de cada auxiliar.'
            + _DESCRIPCION_BASE
        ),
        request=_BaseRequest,
        responses=_respuesta_base('balance_prueba_contacto'),
    )
    @action(detail=False, methods=['post'], url_path='balance-prueba-contacto')
    def balance_prueba_contacto(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        return self._base_responder(request, 'balance_prueba_contacto', excel)

    @extend_schema(
        summary='Balance de prueba por tercero: totales',
        description=_DESCRIPCION_TOTALES,
        request=_BaseTotalesRequest,
        responses=INFORMES['balance_prueba_contacto']['totales'],
    )
    @action(detail=False, methods=['post'], url_path='balance-prueba-contacto/totales')
    def balance_prueba_contacto_totales(self, request):
        return self._base_totales(request, 'balance_prueba_contacto')

    @extend_schema(
        summary='Auxiliar por cuenta',
        description=(
            'El balance con una fila MOVIMIENTO por asiento del rango debajo de cada auxiliar.'
            + _DESCRIPCION_BASE
        ),
        request=_BaseRequest,
        responses=_respuesta_base('auxiliar_cuenta'),
    )
    @action(detail=False, methods=['post'], url_path='auxiliar-cuenta')
    def auxiliar_cuenta(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        return self._base_responder(request, 'auxiliar_cuenta', excel)

    @extend_schema(
        summary='Auxiliar por cuenta: totales',
        description=_DESCRIPCION_TOTALES,
        request=_BaseTotalesRequest,
        responses=INFORMES['auxiliar_cuenta']['totales'],
    )
    @action(detail=False, methods=['post'], url_path='auxiliar-cuenta/totales')
    def auxiliar_cuenta_totales(self, request):
        return self._base_totales(request, 'auxiliar_cuenta')

    @extend_schema(
        summary='Auxiliar por tercero',
        description=(
            'El balance con cada TERCERO seguido de sus MOVIMIENTO debajo de cada auxiliar.'
            + _DESCRIPCION_BASE
        ),
        request=_BaseRequest,
        responses=_respuesta_base('auxiliar_contacto'),
    )
    @action(detail=False, methods=['post'], url_path='auxiliar-contacto')
    def auxiliar_contacto(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        return self._base_responder(request, 'auxiliar_contacto', excel)

    @extend_schema(
        summary='Auxiliar por tercero: totales',
        description=_DESCRIPCION_TOTALES,
        request=_BaseTotalesRequest,
        responses=INFORMES['auxiliar_contacto']['totales'],
    )
    @action(detail=False, methods=['post'], url_path='auxiliar-contacto/totales')
    def auxiliar_contacto_totales(self, request):
        return self._base_totales(request, 'auxiliar_contacto')

    @extend_schema(
        summary='Auxiliar general',
        description=(
            'El balance con los TERCERO y después todos los MOVIMIENTO de cada auxiliar, con comprobante, número y fecha.'
            + _DESCRIPCION_BASE
        ),
        request=_BaseRequest,
        responses=_respuesta_base('auxiliar_general'),
    )
    @action(detail=False, methods=['post'], url_path='auxiliar-general')
    def auxiliar_general(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        return self._base_responder(request, 'auxiliar_general', excel)

    @extend_schema(
        summary='Auxiliar general: totales',
        description=_DESCRIPCION_TOTALES,
        request=_BaseTotalesRequest,
        responses=INFORMES['auxiliar_general']['totales'],
    )
    @action(detail=False, methods=['post'], url_path='auxiliar-general/totales')
    def auxiliar_general_totales(self, request):
        return self._base_totales(request, 'auxiliar_general')

    @extend_schema(
        summary='Bases',
        description=(
            'Los asientos del rango sobre cuentas que exigen base. Plano: sin jerarquía ni `solo_con_saldo`.'
            + _DESCRIPCION_BASE
        ),
        request=_BaseRequest,
        responses=_respuesta_base('bases'),
    )
    @action(detail=False, methods=['post'], url_path='bases')
    def bases(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        return self._base_responder(request, 'bases', excel)

    @extend_schema(
        summary='Bases: totales',
        description=_DESCRIPCION_TOTALES,
        request=_BaseTotalesRequest,
        responses=INFORMES['bases']['totales'],
    )
    @action(detail=False, methods=['post'], url_path='bases/totales')
    def bases_totales(self, request):
        return self._base_totales(request, 'bases')

    @extend_schema(
        summary='Certificado de retención',
        description=(
            'Lo retenido a cada tercero en el rango, por cuenta. Plano: sin jerarquía ni `solo_con_saldo`.'
            + _DESCRIPCION_BASE
        ),
        request=_BaseRequest,
        responses=_respuesta_base('certificado_retencion'),
    )
    @action(detail=False, methods=['post'], url_path='certificado-retencion')
    def certificado_retencion(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        return self._base_responder(request, 'certificado_retencion', excel)

    @extend_schema(
        summary='Certificado de retención: totales',
        description=_DESCRIPCION_TOTALES,
        request=_BaseTotalesRequest,
        responses=INFORMES['certificado_retencion']['totales'],
    )
    @action(detail=False, methods=['post'], url_path='certificado-retencion/totales')
    def certificado_retencion_totales(self, request):
        return self._base_totales(request, 'certificado_retencion')

    @extend_schema(
        summary='Certificado de retención: PDF',
        description=(
            'El certificado en PDF, una hoja por tercero, con los mismos parámetros que '
            'el informe: es un documento que se entrega al tercero.'
        ),
        request=_BaseTotalesRequest,
        responses={(200, _PDF): OpenApiTypes.BINARY},
    )
    @action(detail=False, methods=['post'], url_path='certificado-retencion/pdf')
    def certificado_retencion_pdf(self, request):
        return self._base_pdf(request, 'certificado_retencion')

    @extend_schema(
        summary='Estado de resultados',
        description=(
            'Con `formal` (por defecto `true`) el estado presentado: secciones, '
            'subtotales, utilidades y el mismo rango un año antes, sin asientos de '
            'cierre; responde un objeto con `encabezado` y `filas`. Con `formal: false` '
            'la base: una fila por cuenta de resultado que movió, con los asientos de '
            'cierre; responde un arreglo. No pagina ni acepta `ordenamientos`. Con '
            '`"excel": true` responde el .xlsx de la presentación pedida. Un `formal` o '
            'un `excel` que no sean booleanos responden 400.'
        ),
        request=_ResultadoRequest,
        responses={(200, 'application/json'): _RespuestaResultado, (200, XLSX): OpenApiTypes.BINARY},
    )
    @action(detail=False, methods=['post'], url_path='estado-resultados')
    def estado_resultados(self, request):
        formal = request.data.get('formal', True)
        if not isinstance(formal, bool):
            return Response({'detail': '`formal` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        return self._resultado_responder(request, formal, excel)

    @extend_schema(
        summary='Estado de situación financiera',
        description=(
            'Con `formal` (por defecto `true`) el estado presentado: saldos acumulados '
            'a `fecha_hasta`, en secciones de activo, pasivo y patrimonio, con un corte '
            'anterior para comparar (`comparar`) y el detalle que pida `nivel`; '
            'responde un objeto con `encabezado` y `filas`. Con `formal: false` la base: '
            'una fila por cuenta que movió entre `fecha_desde` y `fecha_hasta`; responde '
            'un arreglo. No pagina ni acepta `ordenamientos`. Con `"excel": true` '
            'responde el .xlsx de la presentación pedida. Un `formal` o un `excel` que '
            'no sean booleanos responden 400.'
        ),
        request=_SituacionRequest,
        responses={(200, 'application/json'): _RespuestaSituacion, (200, XLSX): OpenApiTypes.BINARY},
    )
    @action(detail=False, methods=['post'], url_path='estado-situacion-financiera')
    def estado_situacion_financiera(self, request):
        formal = request.data.get('formal', True)
        if not isinstance(formal, bool):
            return Response({'detail': '`formal` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        return self._situacion_responder(request, formal, excel)

    @extend_schema(
        summary='Estado de situación financiera: PDF',
        description='El estado formal listo para firmar, con los mismos parámetros que el formal.',
        request=_SituacionPdfRequest,
        responses={(200, _PDF): OpenApiTypes.BINARY},
    )
    @action(detail=False, methods=['post'], url_path='estado-situacion-financiera/pdf')
    def estado_situacion_financiera_pdf(self, request):
        return self._situacion_pdf(request)
