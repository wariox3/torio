from rest_framework import serializers

from general.models import GenSeguridadPermiso


class GenSeguridadPermisoSerializer(serializers.ModelSerializer):
    # Config consumida por FiltrosDinamicosMixin
    campos_filtrables = {'id', 'app', 'codigo', 'nombre', 'tipo', 'orden'}
    ordenamiento_default_lista = ('app', 'tipo', 'orden', 'id')

    tipo_nombre = serializers.CharField(source='get_tipo_display', read_only=True)

    class Meta:
        model = GenSeguridadPermiso
        fields = ['id', 'app', 'codigo', 'nombre', 'tipo', 'tipo_nombre', 'orden']
        read_only_fields = ['id']
