from django.db import transaction
from django.db.models import F
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from general.models import GenItem
from inventario.models import InvExistenciaLote
from inventario.serializers import (
    InvExistenciaLoteFechasSerializer,
    InvExistenciaLoteSeleccionarSerializer,
)
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad
from utilidades.paginacion import SeleccionarPaginacion

_SELECCIONAR_PARAMS = [
    OpenApiParameter('item_id', int, required=True, description='Item del que se buscan lotes'),
    OpenApiParameter('almacen_id', int, description='Solo los lotes de ese almacén'),
    OpenApiParameter('search', str, description='Buscar por código de lote'),
]

_CorregirFechasResponse = inline_serializer(
    name='ExistenciaLoteCorregirFechasResponse',
    fields={'actualizados': serializers.IntegerField()},
)


@extend_schema(tags=['Existencia lote'])
class InvExistenciaLoteViewSet(viewsets.GenericViewSet):
    """
    Los lotes con saldo. No hay CRUD: la fila la crea y la mueve la aprobación de
    documentos (`general.servicios.documento_lote`). `seleccionar` es abierto, como en
    los demás; corregir las fechas es una utilidad de inventario y exige su permiso.
    """

    queryset = InvExistenciaLote.objects.all()
    serializer_class = InvExistenciaLoteSeleccionarSerializer
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {
        'corregir_fechas': ('inventario', 'U', 'corregir_fecha_lote'),
    }

    @extend_schema(
        summary='Lotes de un item con disponible',
        description='Primero el que vence antes; los que no tienen vencimiento, al final.',
        parameters=_SELECCIONAR_PARAMS,
        responses=InvExistenciaLoteSeleccionarSerializer(many=True),
    )
    @action(detail=False, methods=['get'], pagination_class=SeleccionarPaginacion)
    def seleccionar(self, request):
        parametros = {}
        for parametro in ('item_id', 'almacen_id'):
            valor = request.query_params.get(parametro, '').strip()
            if not valor:
                continue
            try:
                parametros[parametro] = int(valor)
            except ValueError:
                raise ValidationError({'detail': f'El parámetro {parametro} debe ser un número entero.'})
        if 'item_id' not in parametros:
            raise ValidationError({'detail': 'El parámetro item_id es obligatorio.'})

        qs = (
            self.get_queryset()
            .select_related('almacen')
            .filter(disponible__gt=0, **parametros)
            .order_by(F('fecha_vence').asc(nulls_last=True), 'lote', 'id')
        )
        search = request.query_params.get('search', '').strip()
        if search:
            qs = qs.filter(lote__icontains=search)
        pagina = self.paginate_queryset(qs)
        serializer = InvExistenciaLoteSeleccionarSerializer(pagina, many=True)
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        summary='Corregir las fechas de un lote',
        description=(
            'Cambia el vencimiento o la fabricación del lote en todos sus almacenes. '
            'Solo cambia la fecha que llega; `null` la borra. Los documentos conservan '
            'la que se digitó en ellos.'
        ),
        request=InvExistenciaLoteFechasSerializer,
        responses=_CorregirFechasResponse,
    )
    @action(detail=False, methods=['patch'], url_path='corregir-fechas')
    def corregir_fechas(self, request):
        serializer = InvExistenciaLoteFechasSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        datos = dict(serializer.validated_data)
        item_id, lote = datos.pop('item_id'), datos.pop('lote')

        with transaction.atomic():
            # El mismo bloqueo que toma la aprobación antes de asentar fechas.
            if not GenItem.objects.select_for_update().filter(pk=item_id).first():
                raise NotFound('Item no encontrado.')
            actualizados = self.get_queryset().filter(item_id=item_id, lote=lote).update(**datos)
        if not actualizados:
            raise NotFound('El item no tiene ese lote.')
        return Response({'actualizados': actualizados})
