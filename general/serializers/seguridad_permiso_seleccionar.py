from rest_framework import serializers

from general.models import GenSeguridadPermiso


class GenSeguridadPermisoSeleccionarSerializer(serializers.ModelSerializer):
    tipo_nombre = serializers.CharField(source='get_tipo_display', read_only=True)

    class Meta:
        model = GenSeguridadPermiso
        fields = ['id', 'nombre', 'app', 'codigo', 'tipo', 'tipo_nombre']
