from rest_framework import serializers

from humano.models import HumAporteContrato
from humano.models.aporte import MENSAJE_APORTE_CERRADO


class HumAporteContratoSerializer(serializers.ModelSerializer):
    # Config consumida por FiltrosDinamicosMixin
    campos_filtrables = {
        'id', 'aporte_id', 'contrato_id', 'contrato__contacto__numero_identificacion',
        'contrato__contacto__nombre_corto', 'ingreso', 'retiro',
    }
    select_related_lista = (
        'aporte', 'contrato', 'contrato__contacto', 'ciudad_labora', 'entidad_salud', 'entidad_pension',
        'entidad_caja', 'entidad_riesgo', 'entidad_sena', 'entidad_icbf', 'riesgo',
    )
    ordenamiento_default_lista = ('-id',)

    contrato_contacto_numero_identificacion = serializers.CharField(
        source='contrato.contacto.numero_identificacion', read_only=True, allow_null=True,
    )
    contrato_contacto_nombre_corto = serializers.CharField(source='contrato.contacto.nombre_corto', read_only=True, allow_null=True)

    class Meta:
        model = HumAporteContrato
        fields = [
            'id',
            'fecha_desde',
            'fecha_hasta',
            'dias',
            'salario',
            'base_cotizacion',
            'cotizacion_pension',
            'cotizacion_pension_total',
            'cotizacion_pension_empresa',
            'cotizacion_pension_empleado',
            'cotizacion_voluntario_pension_afiliado',
            'cotizacion_voluntario_pension_aportante',
            'cotizacion_solidaridad_solidaridad',
            'cotizacion_solidaridad_subsistencia',
            'cotizacion_fondo_empresa',
            'cotizacion_fondo_empleado',
            'cotizacion_salud',
            'cotizacion_salud_empresa',
            'cotizacion_salud_empleado',
            'cotizacion_riesgos',
            'cotizacion_caja',
            'cotizacion_sena',
            'cotizacion_icbf',
            'cotizacion_total',
            'ingreso',
            'retiro',
            'error_terminacion',
            'aporte',
            'contrato',
            'contrato_contacto_numero_identificacion',
            'contrato_contacto_nombre_corto',
            'ciudad_labora',
            'entidad_salud',
            'entidad_pension',
            'entidad_caja',
            'entidad_riesgo',
            'entidad_sena',
            'entidad_icbf',
            'riesgo',
        ]
        read_only_fields = ['id']

    def validate(self, attrs):
        # El viewset solo crea: generado, los totales del aporte ya están calculados.
        aporte = attrs.get('aporte')
        if aporte is not None and (aporte.estado_generado or aporte.estado_aprobado):
            raise serializers.ValidationError(MENSAJE_APORTE_CERRADO)
        return attrs
