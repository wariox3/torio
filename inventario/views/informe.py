"""
Informes de inventario, bajo `/inventario/informe/<informe>/`. Exige el permiso
del informe (`GenSeguridadPermiso`), sin permiso de modelo.

Una sola ruta por informe: el body trae `filtros` y `ordenamientos` como en
cualquier `lista/`, y con `"excel": true` responde el .xlsx de esos mismos
registros en vez de la página JSON (`general.views.modulo.responder_informe`).
"""
from django.db.models import Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from general.models import GenDocumentoDetalle, GenItem
from general.views.modulo import XLSX, responder_informe
from inventario.models import InvExistencia, InvExistenciaLote
from inventario.serializers import (
    InvExistenciaAlmacenInformeExportarSerializer,
    InvExistenciaAlmacenInformeSerializer,
    InvExistenciaInformeExportarSerializer,
    InvExistenciaInformeSerializer,
    InvExistenciaLoteInformeExportarSerializer,
    InvExistenciaLoteInformeSerializer,
    InvHistorialMovimientoInformeExportarSerializer,
    InvHistorialMovimientoInformeSerializer,
    InvInventarioValorizadoInformeExportarSerializer,
    InvInventarioValorizadoInformeSerializer,
)
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad
from utilidades.mixins.filtros import _FiltroItemSerializer

# Registro de informes de inventario: cada uno es una acción de la vista, con su
# ruta y su permiso. Declara su invariante (`filtro`, garantizada por el
# servidor) y, opcionalmente, sus columnas con `serializer` / `exportar`.
# `titulo` va encima de la tabla en el Excel.
#
# A diferencia de los otros informes planos, acá cada uno declara además su
# `modelo`: el inventario no vive en una sola tabla —el saldo consolidado está en
# `gen_item`, el desglose por almacén en `inv_existencia`, el de lotes en
# `inv_existencia_lote` y el movimiento que los produjo en
# `gen_documento_detalle`— y son cuatro vistas del mismo hecho. Dos de esos
# modelos están en `general`, pero los informes son de inventario y se sirven de
# acá.
INFORMES = {
    'existencia': {
        'titulo': 'Existencias',
        'modelo': GenItem,
        # `inventario` es lo que decide si el item lleva saldo. Un servicio, o un
        # producto que no maneja inventario, tiene los tres saldos en cero para
        # siempre: meterlo en el informe solo agrega ruido.
        #
        # No se filtra por `existencia != 0` ni por `inactivo`: un item que nunca
        # movió y uno inactivo que quedó con saldo son justamente los dos casos
        # que hay que poder ver. Para acotarlos está `filtros`.
        'filtro': Q(inventario=True),
    },
    'existencia_almacen': {
        'titulo': 'Existencias por almacén',
        'modelo': InvExistencia,
        # La misma invariante que `existencia`, un nivel más abajo: así los dos
        # cubren el mismo universo de items y el desglose por almacén suma
        # exactamente el consolidado. Un item al que le apagaron `inventario` con
        # saldo vivo desaparece de los dos a la vez, no de uno.
        'filtro': Q(item__inventario=True),
        'serializer': InvExistenciaAlmacenInformeSerializer,
        'exportar': InvExistenciaAlmacenInformeExportarSerializer,
    },
    'existencia_lote': {
        'titulo': 'Existencias por lote',
        'modelo': InvExistenciaLote,
        # Un item que dejó de manejar lotes los tiene todos en cero: sus lotes ya
        # no son el desglose de nada.
        'filtro': Q(item__maneja_lote=True),
        'serializer': InvExistenciaLoteInformeSerializer,
        'exportar': InvExistenciaLoteInformeExportarSerializer,
    },
    'inventario_valorizado': {
        'titulo': 'Inventario valorizado',
        'modelo': GenItem,
        # Las mismas filas de `existencia`: lo que cambia son las columnas, no la
        # invariante. Valorizar un universo distinto haría que el total del
        # informe no cuadrara contra el de existencias.
        'filtro': Q(inventario=True),
        'serializer': InvInventarioValorizadoInformeSerializer,
        'exportar': InvInventarioValorizadoInformeExportarSerializer,
    },
    'historial_movimiento': {
        'titulo': 'Historial de movimientos',
        'modelo': GenDocumentoDetalle,
        # Qué es "mover inventario" lo define `_afectar_inventario`, y esta
        # invariante es su espejo: línea con item y almacén, en un documento
        # aprobado, que mueva alguno de los dos saldos.
        #
        # Los tres pedazos importan. Sin `estado_aprobado` entrarían borradores
        # que nunca tocaron un saldo. Sin item o sin almacén la línea no llega al
        # servicio. Y con las dos operaciones en cero no movió nada: la de
        # remisión va aparte porque saca de disponible sin sacar de existencia, y
        # dejarla fuera perdería justamente los despachos.
        'filtro': (
            Q(item__isnull=False, almacen__isnull=False, documento__estado_aprobado=True)
            & (~Q(operacion_inventario=0) | ~Q(operacion_remision=0))
        ),
        'serializer': InvHistorialMovimientoInformeSerializer,
        'exportar': InvHistorialMovimientoInformeExportarSerializer,
    },
}

_InformeRequest = inline_serializer(
    name='InventarioInformeRequest',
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
    '\n\nFiltros dinámicos en el body (`filtros`, `ordenamientos`), como en `lista/`; '
    'cada informe tiene sus propios campos filtrables. Sin `excel` responde la página '
    'JSON; con `"excel": true`, el .xlsx de todos los registros filtrados, con el '
    'título del informe. Un `excel` que no sea booleano responde 400.'
)


def _esquema(clave, summary, descripcion):
    serializer = INFORMES[clave].get('serializer', InvExistenciaInformeSerializer)
    return extend_schema(
        summary=summary,
        description=descripcion + _DESCRIPCION_COMUN,
        request=_InformeRequest,
        responses={(200, 'application/json'): serializer(many=True), (200, XLSX): OpenApiTypes.BINARY},
    )


@extend_schema(tags=['Inventario informe'])
class InvInformeViewSet(viewsets.GenericViewSet):
    """
    Los cuatro primeros informes son el saldo de hoy y el último es cómo se llegó
    a él: la suma de `cantidad_operada` del historial de un item reconstruye su
    `existencia`, porque las dos cosas las escribe la misma transacción en
    `general.servicios.documento._afectar_inventario`.

    Cada informe declara sus propias columnas y sus propios `campos_filtrables`
    en su serializer, así que un filtro válido para uno puede no serlo para otro:
    `existencia` filtra por `nombre` y `existencia_almacen` por `item__nombre`.
    """

    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {clave: ('inventario', 'I', clave) for clave in INFORMES}
    serializer_class = InvExistenciaInformeSerializer

    def _responder(self, request, clave, excel):
        informe = INFORMES[clave]
        return responder_informe(
            self, request,
            informe['modelo'].objects.filter(informe['filtro']),
            informe.get('serializer', InvExistenciaInformeSerializer),
            informe.get('exportar', InvExistenciaInformeExportarSerializer),
            informe['titulo'], excel,
        )

    @_esquema('existencia', 'Existencias', 'Una fila por item que maneja inventario, con el saldo de todos los almacenes.')
    @action(detail=False, methods=['post'], url_path='existencia')
    def existencia(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        return self._responder(request, 'existencia', excel)

    @_esquema('existencia_almacen', 'Existencias por almacén', 'Una fila por item de inventario y almacén.')
    @action(detail=False, methods=['post'], url_path='existencia-almacen')
    def existencia_almacen(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        return self._responder(request, 'existencia_almacen', excel)

    @_esquema('existencia_lote', 'Existencias por lote', 'Una fila por item que maneja lotes, almacén y lote.')
    @action(detail=False, methods=['post'], url_path='existencia-lote')
    def existencia_lote(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        return self._responder(request, 'existencia_lote', excel)

    @_esquema(
        'inventario_valorizado', 'Inventario valorizado',
        'Las filas de existencias con el costo promedio y el costo total.',
    )
    @action(detail=False, methods=['post'], url_path='inventario-valorizado')
    def inventario_valorizado(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        return self._responder(request, 'inventario_valorizado', excel)

    @_esquema(
        'historial_movimiento', 'Historial de movimientos',
        'Las líneas de documentos aprobados que movieron existencia o remisión.',
    )
    @action(detail=False, methods=['post'], url_path='historial-movimiento')
    def historial_movimiento(self, request):
        excel = request.data.get('excel', False)
        if not isinstance(excel, bool):
            return Response({'detail': '`excel` debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST)
        return self._responder(request, 'historial_movimiento', excel)
