from django.db import connection
from rest_framework import serializers

from general.models import GenSeguridadUsuarioGrupo
from seguridad.models import SegUsuarioCliente


class GenSeguridadUsuarioGrupoSerializer(serializers.ModelSerializer):
    # Config consumida por FiltrosDinamicosMixin
    campos_filtrables = {'id', 'usuario_id', 'grupo_id', 'grupo__nombre'}
    select_related_lista = ('grupo',)
    ordenamiento_default_lista = ('usuario_id', 'grupo__nombre', 'id')

    grupo_nombre = serializers.CharField(source='grupo.nombre', read_only=True, allow_null=True)

    class Meta:
        model = GenSeguridadUsuarioGrupo
        fields = ['id', 'usuario_id', 'grupo', 'grupo_nombre']
        read_only_fields = ['id']
        # El unique lo reporta validate(), con un mensaje propio. Se lanza como texto:
        # `manejador_excepciones` lo pone en `detail`; un dict saldría como lista.
        validators = []

    def validate(self, attrs):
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
        if GenSeguridadUsuarioGrupo.objects.filter(
            usuario_id=attrs['usuario_id'], grupo=attrs['grupo'],
        ).exists():
            raise serializers.ValidationError('El usuario ya tiene este grupo.')
        return attrs
