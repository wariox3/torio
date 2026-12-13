from rest_framework import serializers

from general.models import GenModelo, GenSeguridadGrupoModelo


class GenSeguridadGrupoModeloSerializer(serializers.ModelSerializer):
    # Config consumida por FiltrosDinamicosMixin
    campos_filtrables = {
        'id', 'grupo_id', 'modelo_id', 'leer', 'crear', 'editar', 'eliminar',
        'modelo__aplicacion_id', 'modelo__aplicacion__codigo', 'modelo__nombre', 'modelo__tipo',
    }
    select_related_lista = ('grupo', 'modelo__aplicacion')
    ordenamiento_default_lista = ('grupo__nombre', 'modelo__aplicacion_id', 'modelo__nombre', 'id')

    grupo_nombre = serializers.CharField(source='grupo.nombre', read_only=True, allow_null=True)
    modelo_app = serializers.CharField(
        source='modelo.aplicacion.codigo', read_only=True, allow_null=True,
    )
    modelo_aplicacion_id = serializers.IntegerField(
        source='modelo.aplicacion_id', read_only=True, allow_null=True,
    )
    modelo_aplicacion_nombre = serializers.CharField(
        source='modelo.aplicacion.nombre', read_only=True, allow_null=True,
    )
    modelo_nombre = serializers.CharField(source='modelo.nombre', read_only=True, allow_null=True)
    modelo_tipo = serializers.CharField(source='modelo.tipo', read_only=True, allow_null=True)

    class Meta:
        model = GenSeguridadGrupoModelo
        fields = [
            'id',
            'grupo',
            'grupo_nombre',
            'modelo',
            'modelo_app',
            'modelo_aplicacion_id',
            'modelo_aplicacion_nombre',
            'modelo_nombre',
            'modelo_tipo',
            'leer',
            'crear',
            'editar',
            'eliminar',
        ]
        read_only_fields = ['id']
        # El unique lo reporta validate(), con un mensaje propio. Se lanza como texto:
        # `manejador_excepciones` lo pone en `detail`; un dict saldría como lista.
        validators = []

    def validate(self, attrs):
        if self.instance is not None:
            # La fila es el par (grupo, modelo): al editar solo cambian las acciones.
            if attrs.get('grupo', self.instance.grupo) != self.instance.grupo:
                raise serializers.ValidationError('El grupo no se puede cambiar.')
            if attrs.get('modelo', self.instance.modelo) != self.instance.modelo:
                raise serializers.ValidationError('El modelo no se puede cambiar.')
            return attrs

        modelo = attrs['modelo']
        if modelo.tipo not in GenModelo.TIPOS_CON_PERMISO:
            raise serializers.ValidationError(
                f'El modelo {modelo.nombre} no se maneja con permisos.'
            )
        if GenSeguridadGrupoModelo.objects.filter(grupo=attrs['grupo'], modelo=modelo).exists():
            raise serializers.ValidationError('El grupo ya tiene este modelo.')
        return attrs
