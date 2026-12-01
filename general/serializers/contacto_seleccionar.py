from rest_framework import serializers

from general.models import GenContacto


class GenContactoSeleccionarSerializer(serializers.ModelSerializer):
    ciudad_nombre = serializers.CharField(source='ciudad.nombre', read_only=True)
    plazo_pago_dias = serializers.IntegerField(source='plazo_pago.dias', read_only=True, allow_null=True)
    plazo_pago_proveedor_dias = serializers.IntegerField(
        source='plazo_pago_proveedor.dias', read_only=True, allow_null=True,
    )
    asesor_nombre_corto = serializers.CharField(source='asesor.nombre_corto', read_only=True, allow_null=True)
    sede_nombre = serializers.CharField(source='sede.nombre', read_only=True, allow_null=True)

    class Meta:
        model = GenContacto
        fields = [
            'id', 'nombre_corto', 'numero_identificacion',
            'direccion', 'correo', 'ciudad', 'ciudad_nombre', 'telefono',
            'precio_id', 'plazo_pago_id', 'plazo_pago_proveedor_id',
            'plazo_pago_dias', 'plazo_pago_proveedor_dias',
            'asesor_id', 'asesor_nombre_corto',
            'sede_id', 'sede_nombre',
        ]
