from rest_framework import serializers

from contenedor.models import CtnAplicacion


class CtnAplicacionSerializer(serializers.ModelSerializer):
    class Meta:
        model = CtnAplicacion
        fields = ['id', 'nombre']
        read_only_fields = fields


class CtnAplicacionSeleccionarSerializer(serializers.ModelSerializer):
    class Meta:
        model = CtnAplicacion
        fields = ['id', 'nombre']
