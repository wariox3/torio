from rest_framework import serializers

from inventario.models import InvExistenciaLote


class InvExistenciaLoteSeleccionarSerializer(serializers.ModelSerializer):
    almacen_nombre = serializers.CharField(source='almacen.nombre', read_only=True)

    class Meta:
        model = InvExistenciaLote
        fields = [
            'id', 'lote', 'fecha_vence', 'fecha_fabricacion',
            'almacen_id', 'almacen_nombre', 'existencia', 'remision', 'disponible',
        ]


class InvExistenciaLoteFechasSerializer(serializers.Serializer):
    """Petición de `corregir-fechas`: solo cambia la fecha que llega; `null` la borra."""

    item_id = serializers.IntegerField()
    lote = serializers.CharField(max_length=50)
    fecha_vence = serializers.DateField(required=False, allow_null=True)
    fecha_fabricacion = serializers.DateField(required=False, allow_null=True)

    def validate_lote(self, valor):
        # Igual que al digitarlo en el documento.
        return valor.strip().upper()

    def validate(self, datos):
        if 'fecha_vence' not in datos and 'fecha_fabricacion' not in datos:
            raise serializers.ValidationError('Debe enviar fecha_vence o fecha_fabricacion.')
        return datos
