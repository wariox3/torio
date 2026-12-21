from rest_framework import serializers

from general.models import GenDocumentoDetalle
from general.serializers.item import GenItemImpuestoSerializer


class DetallePorFacturarSerializerMixin(serializers.Serializer):
    """
    Lo que necesita una línea pendiente para pasar a la factura: los impuestos del
    item y si pide lotes. El queryset debe traer `item`, `documento__documento_tipo`
    y el prefetch `PREFETCH_IMPUESTOS`, o es una consulta por fila.
    """

    PREFETCH_IMPUESTOS = 'item__items_impuestos_item_rel__impuesto'

    item_maneja_lote = serializers.BooleanField(source='item.maneja_lote', read_only=True, allow_null=True)
    # Impuestos del item (no del detalle); [] cuando el detalle no tiene item.
    # Solo los del lado del documento: de venta en un tipo de venta, de compra en
    # uno de compra. Un tipo que no es ni venta ni compra no lleva impuestos.
    impuestos = serializers.SerializerMethodField()

    def get_impuestos(self, obj):
        if obj.item_id is None:
            return []
        tipo = obj.documento.documento_tipo
        # Se filtra en Python para no romper el prefetch con una consulta por fila.
        items_impuestos = [
            item_impuesto for item_impuesto in obj.item.items_impuestos_item_rel.all()
            if (tipo.venta and item_impuesto.impuesto.venta)
            or (tipo.compra and item_impuesto.impuesto.compra)
        ]
        return GenItemImpuestoSerializer(items_impuestos, many=True).data


class GenDocumentoDetallePendienteSerializer(DetallePorFacturarSerializerMixin, serializers.ModelSerializer):
    """
    Serializer liviano (plano, solo lectura) para el listado de detalles con saldo
    pendiente (> 0). La invariante `pendiente > 0` la garantiza el ViewSet en
    `get_queryset`; aquí solo se define el contrato de columnas y la whitelist de
    filtros/orden que consume `FiltrosDinamicosMixin`.

    `contacto` proviene del documento (el cliente que adeuda — lógica de cartera).
    """

    campos_filtrables = {
        'id',
        'documento_id',
        'item_id',
        'pendiente',
        'documento__numero',
        'documento__fecha',
        'documento__contacto_id',
        'documento__documento_tipo_id',
    }
    select_related_lista = ('documento', 'documento__documento_tipo', 'documento__contacto', 'item')
    prefetch_related_lista = (DetallePorFacturarSerializerMixin.PREFETCH_IMPUESTOS,)
    ordenamiento_default_lista = ('-documento__fecha', 'id')

    documento_numero = serializers.IntegerField(source='documento.numero', read_only=True)
    documento_fecha = serializers.DateField(source='documento.fecha', read_only=True)
    documento_documento_tipo_nombre = serializers.CharField(
        source='documento.documento_tipo.nombre', read_only=True, allow_null=True,
    )
    contacto_id = serializers.IntegerField(source='documento.contacto_id', read_only=True)
    contacto_nombre_corto = serializers.CharField(
        source='documento.contacto.nombre_corto', read_only=True, allow_null=True,
    )
    item_nombre = serializers.CharField(source='item.nombre', read_only=True, allow_null=True)

    class Meta:
        model = GenDocumentoDetalle
        fields = [
            'id',
            'documento',
            'documento_numero',
            'documento_fecha',
            'documento_documento_tipo_nombre',
            'contacto_id',
            'contacto_nombre_corto',
            'item_id',
            'item_nombre',
            'item_maneja_lote',
            'cantidad',
            'precio',
            'porcentaje_descuento',
            'descuento',
            'total',
            'afectado',
            'pendiente',
            'impuestos',
        ]
