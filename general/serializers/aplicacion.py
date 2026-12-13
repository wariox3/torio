from rest_framework import serializers

from general.models import GenAplicacion


class GenAplicacionSeleccionarSerializer(serializers.ModelSerializer):
    class Meta:
        model = GenAplicacion
        fields = ['id', 'nombre']
