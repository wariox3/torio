from django.db import connection
from rest_framework import serializers

from general.models import GenModelo, GenSeguridadUsuarioModelo
from seguridad.models import SegUsuarioCliente


class GenSeguridadUsuarioModeloSerializer(serializers.ModelSerializer):
    # Config consumida por FiltrosDinamicosMixin
    campos_filtrables = {
        'id', 'usuario_id', 'modelo_id', 'leer', 'crear', 'editar', 'eliminar',
        'modelo__aplicacion_id', 'modelo__aplicacion__codigo', 'modelo__nombre', 'modelo__tipo',
    }
    select_related_lista = ('modelo__aplicacion',)
    ordenamiento_default_lista = ('usuario_id', 'modelo__aplicacion_id', 'modelo__nombre', 'id')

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
        model = GenSeguridadUsuarioModelo
        fields = [
            'id',
            'usuario_id',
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
            # La fila es el par (usuario, modelo): al editar solo cambian las acciones.
            if attrs.get('usuario_id', self.instance.usuario_id) != self.instance.usuario_id:
                raise serializers.ValidationError('El usuario no se puede cambiar.')
            if attrs.get('modelo', self.instance.modelo) != self.instance.modelo:
                raise serializers.ValidationError('El modelo no se puede cambiar.')
            return attrs

        # `usuario_id` no es una FK: sin esto se aceptaría cualquier número.
        membresia = SegUsuarioCliente.objects.filter(
            usuario_id=attrs['usuario_id'], cliente_id=connection.tenant.pk,
        ).first()
        if membresia is None:
            raise serializers.ValidationError('El usuario no es miembro del contenedor.')
        if membresia.soporte:
            raise serializers.ValidationError(
                'Los permisos de un usuario de soporte no se modifican.'
            )
        modelo = attrs['modelo']
        if modelo.tipo not in GenModelo.TIPOS_CON_PERMISO:
            raise serializers.ValidationError(
                f'El modelo {modelo.nombre} no se maneja con permisos.'
            )
        if GenSeguridadUsuarioModelo.objects.filter(
            usuario_id=attrs['usuario_id'], modelo=modelo,
        ).exists():
            raise serializers.ValidationError('El usuario ya tiene este modelo.')
        return attrs
