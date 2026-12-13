from rest_framework import serializers

from general.models import GenSeguridadPermiso


class GenSeguridadPermisoSeleccionarSerializer(serializers.ModelSerializer):
    # El código de la aplicación (`venta`, `general`…), que es el que usa el front.
    app = serializers.CharField(source='aplicacion.codigo', read_only=True)
    aplicacion_nombre = serializers.CharField(source='aplicacion.nombre', read_only=True)
    tipo_nombre = serializers.CharField(source='get_tipo_display', read_only=True)

    class Meta:
        model = GenSeguridadPermiso
        fields = [
            'id', 'nombre', 'app', 'aplicacion', 'aplicacion_nombre',
            'codigo', 'tipo', 'tipo_nombre',
        ]
