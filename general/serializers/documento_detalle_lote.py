from decimal import Decimal

from rest_framework import serializers

from general.models import GenDocumentoDetalleLote


class GenDocumentoDetalleLoteListSerializer(serializers.ListSerializer):
    def validate(self, lotes):
        codigos = [lote['lote'] for lote in lotes]
        repetidos = sorted({codigo for codigo in codigos if codigos.count(codigo) > 1})
        if repetidos:
            raise serializers.ValidationError(f'Lotes repetidos en la línea: {", ".join(repetidos)}.')
        return lotes


class GenDocumentoDetalleLoteSerializer(serializers.ModelSerializer):
    """El reparto en lotes de una línea; se escribe anidado en ella."""

    # Sin `cantidad` vale la de la línea, y solo si el lote es uno.
    cantidad = serializers.DecimalField(
        max_digits=20, decimal_places=6, min_value=Decimal('0.000001'),
        required=False, allow_null=True,
    )

    class Meta:
        model = GenDocumentoDetalleLote
        list_serializer_class = GenDocumentoDetalleLoteListSerializer
        fields = ['id', 'lote', 'cantidad', 'fecha_vence', 'fecha_fabricacion']
        read_only_fields = ['id']

    def validate_lote(self, valor):
        # Sin maestro de lotes, el código es la identidad: se normaliza para que
        # «l01» y «L01» no terminen siendo dos lotes.
        return valor.strip().upper()

    def validate(self, datos):
        # En el PATCH de la línea DRF trata también estos como parciales y no
        # exige nada, pero la lista reemplaza a la anterior: cada lote va completo.
        if 'lote' not in datos:
            raise serializers.ValidationError({'lote': 'Este campo es requerido.'})
        return datos


class GenDocumentoDetalleLotePendienteSerializer(serializers.Serializer):
    """Un lote de una línea con lo que le queda por devolver o descargar."""

    lote = serializers.CharField()
    cantidad = serializers.DecimalField(max_digits=20, decimal_places=6)
    afectado = serializers.DecimalField(max_digits=20, decimal_places=6)
    pendiente = serializers.DecimalField(max_digits=20, decimal_places=6)
    fecha_vence = serializers.DateField(allow_null=True)
    fecha_fabricacion = serializers.DateField(allow_null=True)
