from rest_framework import serializers

from inventario.models import InvExistenciaLote


class InvExistenciaLoteInformeSerializer(serializers.ModelSerializer):
    """
    Columnas del informe `existencia_lote`: el saldo de un lote en un almacén.

    Es `existencia_almacen` un nivel más abajo, solo para los items que manejan
    lotes: los lotes de un item en un almacén suman su fila de allá.

    Incluye los lotes agotados, que conservan sus fechas. Para ver los próximos a
    vencer se filtra por `fecha_vence` y por `existencia` distinta de cero.
    """

    campos_filtrables = {
        'id',
        'lote',
        'fecha_vence',
        'fecha_fabricacion',
        'item_id',
        'item__codigo',
        'item__nombre',
        'item__referencia',
        'item__inactivo',
        'almacen_id',
        'almacen__nombre',
        'existencia',
        'remision',
        'disponible',
    }
    select_related_lista = ('item', 'almacen')
    # En PostgreSQL los lotes sin vencimiento quedan al final.
    ordenamiento_default_lista = ('fecha_vence', 'item__nombre', 'lote', 'id')

    item_codigo = serializers.CharField(source='item.codigo', read_only=True, allow_null=True)
    item_nombre = serializers.CharField(source='item.nombre', read_only=True)
    item_referencia = serializers.CharField(
        source='item.referencia', read_only=True, allow_null=True,
    )
    almacen_nombre = serializers.CharField(source='almacen.nombre', read_only=True)

    class Meta:
        model = InvExistenciaLote
        fields = [
            'id',
            'item_id',
            'item_codigo',
            'item_nombre',
            'item_referencia',
            'almacen_id',
            'almacen_nombre',
            'lote',
            'fecha_vence',
            'fecha_fabricacion',
            'existencia',
            'remision',
            'disponible',
        ]


class InvExistenciaLoteInformeExportarSerializer(serializers.Serializer):
    """Estructura del Excel de `existencia_lote` (usada por ExportarExcelMixin)."""

    model = InvExistenciaLote
    nombre_archivo = 'informe_existencia_lote'
    hoja = 'Informe'

    campos_excel = (
        ('id', 'ID'),
        ('item.codigo', 'Código'),
        ('item.nombre', 'Item'),
        ('item.referencia', 'Referencia'),
        ('almacen.nombre', 'Almacén'),
        ('lote', 'Lote'),
        ('fecha_vence', 'Vence'),
        ('fecha_fabricacion', 'Fabricación'),
        ('existencia', 'Existencia'),
        ('remision', 'Remisión'),
        ('disponible', 'Disponible'),
    )

    @staticmethod
    def valor_excel(obj, campo):
        valor = obj
        for parte in campo.split('.'):
            if valor is None:
                return None
            valor = getattr(valor, parte, None)
        if isinstance(valor, bool):
            return 'Sí' if valor else 'No'
        return valor
