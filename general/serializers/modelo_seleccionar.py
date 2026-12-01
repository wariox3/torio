from rest_framework import serializers

from general.models import GenModelo


class GenModeloSeleccionarSerializer(serializers.ModelSerializer):
    tipo_nombre = serializers.CharField(source='get_tipo_display', read_only=True)

    class Meta:
        model = GenModelo
        fields = ['id', 'nombre', 'app', 'tipo', 'tipo_nombre']
