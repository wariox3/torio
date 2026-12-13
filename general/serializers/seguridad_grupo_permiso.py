from rest_framework import serializers

from general.models import GenSeguridadGrupoPermiso


class GenSeguridadGrupoPermisoSerializer(serializers.ModelSerializer):
    # Config consumida por FiltrosDinamicosMixin
    campos_filtrables = {
        'id', 'grupo_id', 'permiso_id', 'permitir',
        'permiso__aplicacion_id', 'permiso__aplicacion__codigo', 'permiso__nombre', 'permiso__tipo',
    }
    select_related_lista = ('grupo', 'permiso__aplicacion')
    ordenamiento_default_lista = (
        'grupo__nombre', 'permiso__aplicacion_id', 'permiso__tipo', 'permiso__orden', 'id',
    )

    grupo_nombre = serializers.CharField(source='grupo.nombre', read_only=True, allow_null=True)
    permiso_app = serializers.CharField(
        source='permiso.aplicacion.codigo', read_only=True, allow_null=True,
    )
    permiso_aplicacion_id = serializers.IntegerField(
        source='permiso.aplicacion_id', read_only=True, allow_null=True,
    )
    permiso_aplicacion_nombre = serializers.CharField(
        source='permiso.aplicacion.nombre', read_only=True, allow_null=True,
    )
    permiso_codigo = serializers.CharField(source='permiso.codigo', read_only=True, allow_null=True)
    permiso_nombre = serializers.CharField(source='permiso.nombre', read_only=True, allow_null=True)
    permiso_tipo = serializers.CharField(source='permiso.tipo', read_only=True, allow_null=True)
    permiso_tipo_nombre = serializers.CharField(
        source='permiso.get_tipo_display', read_only=True, allow_null=True,
    )

    class Meta:
        model = GenSeguridadGrupoPermiso
        fields = [
            'id',
            'grupo',
            'grupo_nombre',
            'permiso',
            'permiso_app',
            'permiso_aplicacion_id',
            'permiso_aplicacion_nombre',
            'permiso_codigo',
            'permiso_nombre',
            'permiso_tipo',
            'permiso_tipo_nombre',
            'permitir',
        ]
        read_only_fields = ['id']
        # El unique lo reporta validate(), con un mensaje propio. Se lanza como texto:
        # `manejador_excepciones` lo pone en `detail`; un dict saldría como lista.
        validators = []

    def validate(self, attrs):
        if self.instance is not None:
            # La fila es el par (grupo, permiso): al editar solo cambia `permitir`.
            if attrs.get('grupo', self.instance.grupo) != self.instance.grupo:
                raise serializers.ValidationError('El grupo no se puede cambiar.')
            if attrs.get('permiso', self.instance.permiso) != self.instance.permiso:
                raise serializers.ValidationError('El permiso no se puede cambiar.')
            return attrs

        if GenSeguridadGrupoPermiso.objects.filter(
            grupo=attrs['grupo'], permiso=attrs['permiso'],
        ).exists():
            raise serializers.ValidationError('El grupo ya tiene este permiso.')
        return attrs
