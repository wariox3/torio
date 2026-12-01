from rest_framework import serializers

from general.models import GenSeguridadGrupo


class GenSeguridadGrupoSeleccionarSerializer(serializers.ModelSerializer):
    class Meta:
        model = GenSeguridadGrupo
        fields = ['id', 'nombre']
