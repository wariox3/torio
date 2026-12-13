from rest_framework import serializers

from humano.models import HumAporte
from humano.models.aporte import MENSAJE_APORTE_CERRADO


class HumAporteSerializer(serializers.ModelSerializer):
    # Config consumida por FiltrosDinamicosMixin
    campos_filtrables = {
        'id', 'anio', 'mes', 'presentacion', 'estado_aprobado', 'estado_generado', 'sucursal_id',
    }
    select_related_lista = ('sucursal', 'entidad_riesgo', 'entidad_sena', 'entidad_icbf')
    ordenamiento_default_lista = ('-id',)

    sucursal_nombre = serializers.CharField(source='sucursal.nombre', read_only=True, allow_null=True)
    entidad_riesgo_nombre = serializers.CharField(source='entidad_riesgo.nombre', read_only=True, allow_null=True)
    entidad_sena_nombre = serializers.CharField(source='entidad_sena.nombre', read_only=True, allow_null=True)
    entidad_icbf_nombre = serializers.CharField(source='entidad_icbf.nombre', read_only=True, allow_null=True)

    class Meta:
        model = HumAporte
        fields = [
            'id',
            'fecha_desde',
            'fecha_hasta',
            'fecha_hasta_periodo',
            'anio',
            'anio_salud',
            'mes',
            'mes_salud',
            'presentacion',
            'contratos',
            'empleados',
            'lineas',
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
            'estado_aprobado',
            'estado_generado',
            'comentario',
            'sucursal',
            'sucursal_nombre',
            'entidad_riesgo',
            'entidad_riesgo_nombre',
            'entidad_sena',
            'entidad_sena_nombre',
            'entidad_icbf',
            'entidad_icbf_nombre',
        ]
        read_only_fields = [
            'id',
            'fecha_desde',
            'fecha_hasta',
            'fecha_hasta_periodo',
            'anio_salud',
            'mes_salud',
            'contratos',
            'empleados',
            'lineas',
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
            'estado_aprobado',
            'estado_generado',
        ]

    def validate(self, attrs):
        # Generado, sus valores ya están en las líneas de la PILA: solo queda abierto
        # el comentario. Se comparan los valores porque el formulario los manda todos.
        if self.instance is not None and (self.instance.estado_generado or self.instance.estado_aprobado):
            if any(
                campo != 'comentario' and valor != getattr(self.instance, campo)
                for campo, valor in attrs.items()
            ):
                raise serializers.ValidationError(MENSAJE_APORTE_CERRADO)
            return attrs

        anio = attrs.get('anio', getattr(self.instance, 'anio', None))
        mes = attrs.get('mes', getattr(self.instance, 'mes', None))
        if not 1 <= mes <= 12:
            raise serializers.ValidationError('El mes debe estar entre 1 y 12.')
        attrs.update(HumAporte.calcular_fechas(anio, mes))
        return attrs


class HumAporteSeleccionarSerializer(serializers.ModelSerializer):
    class Meta:
        model = HumAporte
        fields = ['id', 'anio', 'mes', 'presentacion']
