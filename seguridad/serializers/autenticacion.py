from rest_framework import serializers


class SegLoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)


class SegLoginGoogleSerializer(serializers.Serializer):
    # El `credential` que entrega Google Identity Services: un `id_token` firmado.
    credencial = serializers.CharField(write_only=True, max_length=4096)
