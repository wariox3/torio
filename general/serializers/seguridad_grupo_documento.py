from rest_framework import serializers

from general.models import GenSeguridadGrupoDocumento


class GenSeguridadGrupoDocumentoSerializer(serializers.ModelSerializer):
    # Config consumida por FiltrosDinamicosMixin
    campos_filtrables = {
        'id', 'grupo_id', 'documento_tipo_id', 'leer', 'crear', 'editar', 'eliminar',
        'aprobar', 'anular', 'documento_tipo__aplicacion_id', 'documento_tipo__nombre',
        'documento_tipo__documento_clase__grupo',
    }
    select_related_lista = ('grupo', 'documento_tipo__aplicacion', 'documento_tipo__documento_clase')
    ordenamiento_default_lista = ('grupo__nombre', 'documento_tipo__aplicacion_id', 'documento_tipo__nombre', 'id')

    grupo_nombre = serializers.CharField(source='grupo.nombre', read_only=True, allow_null=True)
    documento_tipo_aplicacion_id = serializers.IntegerField(
        source='documento_tipo.aplicacion_id', read_only=True, allow_null=True,
    )
    documento_tipo_aplicacion_nombre = serializers.CharField(
        source='documento_tipo.aplicacion.nombre', read_only=True, allow_null=True,
    )
    documento_tipo_nombre = serializers.CharField(
        source='documento_tipo.nombre', read_only=True, allow_null=True,
    )
    documento_tipo_documento_clase_grupo = serializers.IntegerField(
        source='documento_tipo.documento_clase.grupo', read_only=True, allow_null=True,
    )

    class Meta:
        model = GenSeguridadGrupoDocumento
        fields = [
            'id',
            'grupo',
            'grupo_nombre',
            'documento_tipo',
            'documento_tipo_aplicacion_id',
            'documento_tipo_aplicacion_nombre',
            'documento_tipo_nombre',
            'documento_tipo_documento_clase_grupo',
            'leer',
            'crear',
            'editar',
            'eliminar',
            'aprobar',
            'anular',
        ]
        read_only_fields = ['id']
        # El unique lo reporta validate(), con un mensaje propio. Se lanza como texto:
        # `manejador_excepciones` lo pone en `detail`; un dict saldría como lista.
        validators = []

    def validate(self, attrs):
        if self.instance is not None:
            # La fila es el par (grupo, tipo de documento): al editar solo cambian las acciones.
            if attrs.get('grupo', self.instance.grupo) != self.instance.grupo:
                raise serializers.ValidationError('El grupo no se puede cambiar.')
            if attrs.get('documento_tipo', self.instance.documento_tipo) != self.instance.documento_tipo:
                raise serializers.ValidationError('El tipo de documento no se puede cambiar.')
            return attrs

        if GenSeguridadGrupoDocumento.objects.filter(
            grupo=attrs['grupo'], documento_tipo=attrs['documento_tipo'],
        ).exists():
            raise serializers.ValidationError('El grupo ya tiene este tipo de documento.')
        return attrs
