from rest_framework import serializers

from contenedor.models import CtnAplicacion, CtnCliente, CtnInvitacion


class CtnInvitacionSerializer(serializers.ModelSerializer):
    cliente_nombre = serializers.CharField(source='cliente.nombre', read_only=True)
    usuario_nombre_corto = serializers.CharField(source='usuario.nombre_corto', read_only=True)
    usuario_email = serializers.CharField(source='usuario.email', read_only=True)
    aplicaciones_nombres = serializers.SlugRelatedField(
        source='aplicaciones', slug_field='nombre', many=True, read_only=True,
    )
    # Solo de salida, mientras el front deja de leerlos: ya no se reciben.
    grupos_nombres = serializers.SlugRelatedField(
        source='grupos', slug_field='name', many=True, read_only=True,
    )

    class Meta:
        model = CtnInvitacion
        fields = [
            'id', 'cliente', 'cliente_nombre',
            'usuario', 'usuario_nombre_corto', 'usuario_email',
            'usuario_invitado',
            'aplicaciones', 'aplicaciones_nombres', 'grupos', 'grupos_nombres',
            'estado', 'fecha',
        ]
        read_only_fields = ['id', 'cliente', 'cliente_nombre', 'usuario', 'usuario_nombre_corto', 'usuario_email', 'usuario_invitado', 'aplicaciones', 'grupos', 'estado', 'fecha']


class CtnInvitacionClienteSerializer(serializers.ModelSerializer):
    usuario_invitado_nombre_corto = serializers.CharField(source='usuario_invitado.nombre_corto', read_only=True)
    usuario_invitado_correo = serializers.CharField(source='usuario_invitado.email', read_only=True)
    aplicaciones_nombres = serializers.SlugRelatedField(
        source='aplicaciones', slug_field='nombre', many=True, read_only=True,
    )
    # Solo de salida, mientras el front deja de leerlos: ya no se reciben.
    grupos_nombres = serializers.SlugRelatedField(
        source='grupos', slug_field='name', many=True, read_only=True,
    )

    class Meta:
        model = CtnInvitacion
        fields = [
            'id', 'usuario_invitado', 'usuario_invitado_nombre_corto',
            'usuario_invitado_correo',
            'aplicaciones', 'aplicaciones_nombres', 'grupos', 'grupos_nombres',
            'estado', 'fecha',
        ]
        read_only_fields = fields


class CtnInvitacionCrearSerializer(serializers.Serializer):
    cliente_id = serializers.PrimaryKeyRelatedField(
        queryset=CtnCliente.objects.all(),
        source='cliente',
    )
    usuario_id = serializers.IntegerField()
    # Los módulos del invitado, de los que salen sus modelos iniciales al aceptar.
    # Opcional: se puede invitar sin aplicaciones y otorgarlas después.
    aplicacion_ids = serializers.PrimaryKeyRelatedField(
        queryset=CtnAplicacion.objects.all(),
        source='aplicaciones',
        many=True,
        required=False,
        default=list,
    )
