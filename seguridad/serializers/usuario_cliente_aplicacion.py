from rest_framework import serializers

from seguridad.models import SegUsuarioCliente, SegUsuarioClienteAplicacion


class SegUsuarioClienteAplicacionSerializer(serializers.ModelSerializer):
    """Una aplicación de un miembro en el contenedor."""

    # Config consumida por FiltrosDinamicosMixin
    campos_filtrables = {'id', 'usuario_cliente_id', 'aplicacion_id'}
    select_related_lista = ('aplicacion',)
    ordenamiento_default_lista = ('aplicacion_id', 'id')

    aplicacion_nombre = serializers.CharField(
        source='aplicacion.nombre', read_only=True, allow_null=True,
    )

    class Meta:
        model = SegUsuarioClienteAplicacion
        fields = ['id', 'usuario_cliente', 'aplicacion', 'aplicacion_nombre']
        read_only_fields = ['id']
        # El unique lo reporta validate(), con un mensaje propio. Se lanza como texto:
        # `manejador_excepciones` lo pone en `detail`; un dict saldría como lista.
        validators = []

    def validate(self, attrs):
        membresia = attrs['usuario_cliente']
        # Una membresía de un contenedor al que no se pertenece se trata como inexistente.
        if not SegUsuarioCliente.objects.filter(
            usuario=self.context['request'].user, cliente_id=membresia.cliente_id,
        ).exists():
            raise serializers.ValidationError('No se encontró el acceso de usuario a cliente.')
        if membresia.soporte:
            raise serializers.ValidationError(
                'Las aplicaciones de un usuario de soporte no se modifican.'
            )
        if SegUsuarioClienteAplicacion.objects.filter(
            usuario_cliente=membresia, aplicacion=attrs['aplicacion'],
        ).exists():
            raise serializers.ValidationError('El usuario ya tiene esa aplicación.')
        return attrs
