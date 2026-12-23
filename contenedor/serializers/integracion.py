"""
Serializers de `/integracion/`. Van aparte de los del front a propósito: son el contrato
con herramientas externas, y un cambio pensado para el front no debe alterarlo.
"""

from django.utils import timezone
from rest_framework import serializers

from contenedor.models import CtnCliente, CtnEventoPago, CtnMovimiento, CtnSuscripcion


class IntegracionEventoPagoSerializer(serializers.ModelSerializer):
    # Sin movimiento, el pago no se aplicó: no fue aprobado o su suscripción no existe.
    # `datos` (el JSON crudo de Wompi) no se expone: trae datos personales del pagador.
    movimiento_id = serializers.IntegerField(source='movimiento.id', read_only=True, allow_null=True)
    cliente_id = serializers.IntegerField(source='movimiento.cliente_id', read_only=True, allow_null=True)
    cliente_nombre = serializers.CharField(
        source='movimiento.cliente.nombre', read_only=True, allow_null=True,
    )

    class Meta:
        model = CtnEventoPago
        fields = [
            'id', 'fecha', 'fecha_transaccion', 'evento', 'entorno', 'transaccion', 'referencia',
            'metodo_pago', 'correo', 'estado', 'vr_original',
            'movimiento_id', 'cliente_id', 'cliente_nombre',
        ]
        read_only_fields = fields


class IntegracionMovimientoSerializer(serializers.ModelSerializer):
    transaccion = serializers.CharField(source='evento_pago.transaccion', read_only=True, allow_null=True)
    cliente_nombre = serializers.CharField(source='cliente.nombre', read_only=True, allow_null=True)
    usuario_email = serializers.CharField(source='usuario.email', read_only=True, allow_null=True)

    class Meta:
        model = CtnMovimiento
        fields = [
            'id', 'fecha', 'fecha_vence', 'tipo', 'concepto', 'valor', 'evento_pago_id', 'transaccion',
            'cliente_id', 'cliente_nombre', 'usuario_id', 'usuario_email',
        ]
        read_only_fields = fields


class IntegracionSuscripcionSerializer(serializers.ModelSerializer):
    cliente_nombre = serializers.CharField(source='cliente.nombre', read_only=True)
    usuario_email = serializers.CharField(source='usuario.email', read_only=True)
    suscripcion_tipo_nombre = serializers.CharField(
        source='suscripcion_tipo.nombre', read_only=True, allow_null=True,
    )
    vigente = serializers.SerializerMethodField()
    # La que rige el contenedor: un cliente puede tener suscripciones anteriores.
    actual = serializers.SerializerMethodField()

    class Meta:
        model = CtnSuscripcion
        fields = [
            'id', 'cliente_id', 'cliente_nombre', 'usuario_id', 'usuario_email',
            'suscripcion_tipo_id', 'suscripcion_tipo_nombre', 'frecuencia', 'precio',
            'fecha_inicio', 'fecha_fin', 'vigente', 'actual',
        ]
        read_only_fields = fields

    def get_vigente(self, obj) -> bool:
        return obj.fecha_fin >= timezone.localdate()

    def get_actual(self, obj) -> bool:
        return obj.cliente.suscripcion_id == obj.pk


class IntegracionClienteSerializer(serializers.ModelSerializer):
    owner_email = serializers.CharField(source='owner.email', read_only=True, allow_null=True)
    owner_nombre_corto = serializers.CharField(source='owner.nombre_corto', read_only=True, allow_null=True)
    suscripcion_tipo_nombre = serializers.CharField(
        source='suscripcion.suscripcion_tipo.nombre', read_only=True, allow_null=True,
    )
    suscripcion_frecuencia = serializers.CharField(
        source='suscripcion.frecuencia', read_only=True, allow_null=True,
    )
    suscripcion_fecha_fin = serializers.DateField(
        source='suscripcion.fecha_fin', read_only=True, allow_null=True,
    )
    suscripcion_vigente = serializers.SerializerMethodField()
    # Anotado en la vista.
    usuarios = serializers.IntegerField(read_only=True)

    class Meta:
        model = CtnCliente
        fields = [
            'id', 'schema_name', 'nombre', 'correo', 'celular', 'activo', 'estado',
            'fecha_creacion', 'fecha_ultima_conexion', 'owner_id', 'owner_email', 'owner_nombre_corto',
            'suscripcion_id', 'suscripcion_tipo_nombre', 'suscripcion_frecuencia',
            'suscripcion_fecha_fin', 'suscripcion_vigente', 'usuarios',
        ]
        read_only_fields = fields

    def get_suscripcion_vigente(self, obj) -> bool:
        return obj.suscripcion is not None and obj.suscripcion.fecha_fin >= timezone.localdate()


class _RangoFechasSerializer(serializers.Serializer):
    fecha_desde = serializers.DateField(required=False, help_text='Inclusive.')
    fecha_hasta = serializers.DateField(required=False, help_text='Inclusive.')


class FiltrosEventoPagoSerializer(_RangoFechasSerializer):
    estado = serializers.CharField(required=False, help_text='El de Wompi: APPROVED, DECLINED…')
    transaccion = serializers.CharField(required=False)
    referencia = serializers.CharField(required=False)


class FiltrosMovimientoSerializer(_RangoFechasSerializer):
    cliente_id = serializers.IntegerField(required=False)


class FiltrosSuscripcionSerializer(serializers.Serializer):
    cliente_id = serializers.IntegerField(required=False)
    suscripcion_tipo_id = serializers.IntegerField(required=False)
    vigente = serializers.BooleanField(required=False)
    vence_hasta = serializers.DateField(required=False, help_text='Con `fecha_fin` hasta ese día, inclusive.')


class FiltrosClienteSerializer(serializers.Serializer):
    nombre = serializers.CharField(required=False, help_text='También busca en el schema.')
    estado = serializers.ChoiceField(choices=CtnCliente.ESTADO_CHOICES, required=False)
    activo = serializers.BooleanField(required=False)
    suscripcion_vigente = serializers.BooleanField(required=False)
