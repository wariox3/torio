from rest_framework import serializers

from general.models import GenSeguridadGrupo


class GenSeguridadGrupoSerializer(serializers.ModelSerializer):
    # Config consumida por FiltrosDinamicosMixin
    campos_filtrables = {'id', 'nombre'}
    ordenamiento_default_lista = ('nombre',)

    class Meta:
        model = GenSeguridadGrupo
        fields = ['id', 'nombre']
        read_only_fields = ['id']
        # El unique lo reporta validate_nombre(), que además no distingue mayúsculas.
        extra_kwargs = {'nombre': {'validators': []}}

    def validate_nombre(self, valor):
        qs = GenSeguridadGrupo.objects.filter(nombre__iexact=valor)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError('Ya existe un grupo con ese nombre.')
        return valor
