from rest_framework import serializers

from general.models import GenSeguridadPermiso


class GenSeguridadPermisoSerializer(serializers.ModelSerializer):
    # Config consumida por FiltrosDinamicosMixin
    campos_filtrables = {'id', 'aplicacion_id', 'aplicacion__codigo', 'codigo', 'nombre', 'tipo', 'orden'}
    select_related_lista = ('aplicacion',)
    ordenamiento_default_lista = ('aplicacion_id', 'tipo', 'orden', 'id')

    # El código de la aplicación (`venta`, `general`…), que es el que usa el front.
    app = serializers.CharField(source='aplicacion.codigo', read_only=True)
    aplicacion_nombre = serializers.CharField(source='aplicacion.nombre', read_only=True)
    tipo_nombre = serializers.CharField(source='get_tipo_display', read_only=True)

    class Meta:
        model = GenSeguridadPermiso
        fields = [
            'id',
            'app',
            'aplicacion',
            'aplicacion_nombre',
            'codigo',
            'nombre',
            'tipo',
            'tipo_nombre',
            'orden',
        ]
        read_only_fields = ['id']
