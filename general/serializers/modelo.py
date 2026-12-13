from rest_framework import serializers

from general.models import GenModelo


class GenModeloSerializer(serializers.ModelSerializer):
    # Config consumida por FiltrosDinamicosMixin
    campos_filtrables = {'id', 'aplicacion_id', 'aplicacion__codigo', 'clase', 'nombre', 'tabla', 'tipo'}
    select_related_lista = ('aplicacion',)
    ordenamiento_default_lista = ('aplicacion_id', 'nombre')

    # El código de la aplicación (`venta`, `general`…), que es el que usa el front.
    app = serializers.CharField(source='aplicacion.codigo', read_only=True)
    aplicacion_nombre = serializers.CharField(source='aplicacion.nombre', read_only=True)
    tipo_nombre = serializers.CharField(source='get_tipo_display', read_only=True)

    class Meta:
        model = GenModelo
        fields = [
            'id',
            'app',
            'aplicacion',
            'aplicacion_nombre',
            'clase',
            'nombre',
            'tabla',
            'tipo',
            'tipo_nombre',
        ]
        read_only_fields = ['id']
