from django.db import connection
from rest_framework import serializers

from general.models import GenSeguridadUsuarioPermiso
from seguridad.models import SegUsuarioCliente


class GenSeguridadUsuarioPermisoSerializer(serializers.ModelSerializer):
    # Config consumida por FiltrosDinamicosMixin
    campos_filtrables = {
        'id', 'usuario_id', 'permiso_id', 'permitir',
        'permiso__aplicacion_id', 'permiso__aplicacion__codigo', 'permiso__nombre', 'permiso__tipo',
    }
    select_related_lista = ('permiso__aplicacion',)
    ordenamiento_default_lista = (
        'usuario_id', 'permiso__aplicacion_id', 'permiso__tipo', 'permiso__orden', 'id',
    )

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
        model = GenSeguridadUsuarioPermiso
        fields = [
            'id',
            'usuario_id',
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
            # La fila es el par (usuario, permiso): al editar solo cambia `permitir`.
            if attrs.get('usuario_id', self.instance.usuario_id) != self.instance.usuario_id:
                raise serializers.ValidationError('El usuario no se puede cambiar.')
            if attrs.get('permiso', self.instance.permiso) != self.instance.permiso:
                raise serializers.ValidationError('El permiso no se puede cambiar.')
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
        if GenSeguridadUsuarioPermiso.objects.filter(
            usuario_id=attrs['usuario_id'], permiso=attrs['permiso'],
        ).exists():
            raise serializers.ValidationError('El usuario ya tiene este permiso.')
        return attrs
