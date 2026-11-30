from rest_framework import serializers

from general.models import (
    GenDocumento,
    GenDocumentoDetalle,
    GenDocumentoImpuesto,
    GenImpuesto,
)
from general.serializers.documento_detalle_lote import GenDocumentoDetalleLoteSerializer


class GenDocumentoImpuestoSerializer(serializers.ModelSerializer):
    impuesto_nombre = serializers.CharField(source='impuesto.nombre', read_only=True, allow_null=True)
    impuesto_operacion = serializers.IntegerField(source='impuesto.operacion', read_only=True, allow_null=True)

    class Meta:
        model = GenDocumentoImpuesto
        fields = [
            'id',
            'impuesto',
            'impuesto_nombre',
            'impuesto_operacion',
            'base',
            'porcentaje',
            'porcentaje_base',
            'total',
        ]
        read_only_fields = ['id', 'base', 'porcentaje', 'porcentaje_base', 'total']


class GenDocumentoDetalleSerializer(serializers.ModelSerializer):
    campos_filtrables = {'id', 'documento_id', 'documento__documento_tipo__documento_clase_id', 'documento__contrato_id', 'documento__documento_referencia_id', 'documento__fecha', 'documento_detalle_afectado_id', 'documento_afectado_id', 'item_id', 'tipo_registro', 'naturaleza', 'cuenta_id', 'centro_costo_id', 'contacto_id', 'contacto__nombre_corto', 'contacto__numero_identificacion', 'modalidad_id', 'almacen_id', 'credito_id', 'activo_id', 'afectado', 'pendiente'}
    select_related_lista = ('item', 'modalidad', 'cuenta', 'centro_costo', 'contacto', 'puesto', 'almacen',
                            'activo', 'documento__documento_tipo', 'documento_afectado__documento_tipo',
                            'concepto')
    prefetch_related_lista = ('documentos_detalles_lotes_documento_detalle_rel',)
    ordenamiento_default_lista = ('id',)

    documento = serializers.PrimaryKeyRelatedField(
        queryset=GenDocumento.objects.all(), required=False,
    )
    documento_detalle_afectado = serializers.PrimaryKeyRelatedField(
        queryset=GenDocumentoDetalle.objects.all(),
        required=False,
        allow_null=True,
    )
    documento_afectado = serializers.PrimaryKeyRelatedField(
        queryset=GenDocumento.objects.all(),
        required=False,
        allow_null=True,
    )
    documento_documento_tipo_nombre = serializers.CharField(
        source='documento.documento_tipo.nombre', read_only=True, allow_null=True,
    )
    documento_fecha = serializers.DateField(source='documento.fecha', read_only=True, allow_null=True)
    documento_numero = serializers.IntegerField(source='documento.numero', read_only=True, allow_null=True)
    # Datos del documento que cruza esta línea, para que el front liste las
    # afectaciones sin ir a buscarlos documento por documento.
    documento_afectado_numero = serializers.IntegerField(
        source='documento_afectado.numero', read_only=True, allow_null=True,
    )
    documento_afectado_documento_tipo_nombre = serializers.CharField(
        source='documento_afectado.documento_tipo.nombre', read_only=True, allow_null=True,
    )
    item_nombre = serializers.CharField(source='item.nombre', read_only=True, allow_null=True)
    item_maneja_lote = serializers.BooleanField(source='item.maneja_lote', read_only=True, allow_null=True)
    modalidad_nombre = serializers.CharField(source='modalidad.nombre', read_only=True, allow_null=True)
    modalidad_codigo = serializers.CharField(source='modalidad.codigo', read_only=True, allow_null=True)
    puesto_nombre = serializers.CharField(source='puesto.nombre', read_only=True, allow_null=True)
    centro_costo_nombre = serializers.CharField(source='centro_costo.nombre', read_only=True, allow_null=True)
    centro_costo_codigo = serializers.CharField(source='centro_costo.codigo', read_only=True, allow_null=True)
    cuenta_codigo = serializers.CharField(source='cuenta.codigo', read_only=True, allow_null=True)
    cuenta_nombre = serializers.CharField(source='cuenta.nombre', read_only=True, allow_null=True)
    cuenta_exige_base = serializers.BooleanField(source='cuenta.exige_base', read_only=True, allow_null=True)
    cuenta_exige_contacto = serializers.BooleanField(source='cuenta.exige_contacto', read_only=True, allow_null=True)
    cuenta_exige_centro_costo = serializers.BooleanField(
        source='cuenta.exige_centro_costo', read_only=True, allow_null=True,
    )
    contacto_numero_identificacion = serializers.CharField(
        source='contacto.numero_identificacion', read_only=True, allow_null=True,
    )
    contacto_nombre_corto = serializers.CharField(
        source='contacto.nombre_corto', read_only=True, allow_null=True,
    )
    almacen_nombre = serializers.CharField(source='almacen.nombre', read_only=True, allow_null=True)
    activo_codigo = serializers.CharField(source='activo.codigo', read_only=True, allow_null=True)
    activo_nombre = serializers.CharField(source='activo.nombre', read_only=True, allow_null=True)
    concepto_nombre = serializers.CharField(source='concepto.nombre', read_only=True, allow_null=True)
    impuestos = GenDocumentoImpuestoSerializer(
        many=True,
        read_only=True,
        source='documentos_impuestos_documento_detalle_rel',
    )
    impuestos_ids = serializers.PrimaryKeyRelatedField(
        many=True,
        write_only=True,
        required=False,
        queryset=GenImpuesto.objects.all(),
    )
    # En el PATCH, si llegan reemplazan todos los de la línea.
    lotes = GenDocumentoDetalleLoteSerializer(
        many=True,
        required=False,
        source='documentos_detalles_lotes_documento_detalle_rel',
    )
    # Días/festivo: si no llegan en el create, se guardan en False.
    # En el PATCH (partial) los que no lleguen quedan sin cambios.
    lunes = serializers.BooleanField(required=False, default=False)
    martes = serializers.BooleanField(required=False, default=False)
    miercoles = serializers.BooleanField(required=False, default=False)
    jueves = serializers.BooleanField(required=False, default=False)
    viernes = serializers.BooleanField(required=False, default=False)
    sabado = serializers.BooleanField(required=False, default=False)
    domingo = serializers.BooleanField(required=False, default=False)
    festivo = serializers.BooleanField(required=False, default=False)

    class Meta:
        model = GenDocumentoDetalle
        fields = [
            'id',
            'documento',
            'documento_documento_tipo_nombre',
            'documento_fecha',
            'documento_numero',
            'documento_detalle_afectado',
            'documento_afectado',
            'documento_afectado_numero',
            'documento_afectado_documento_tipo_nombre',
            'tipo_registro',
            # Lado del apunte contable (D/C). El valor va en `precio`; ver
            # `GenDocumentoDetalle.calcular`, que no deriva totales para estas líneas.
            'naturaleza',
            'cantidad',
            'precio',
            'precio_minimo',
            'horas',
            'horas_diurnas',
            'horas_nocturnas',
            'horas_programadas',
            'horas_diurnas_programadas',
            'horas_nocturnas_programadas',
            'dias',
            'porcentaje_descuento',
            'detalle',
            'numero',
            'item',
            'item_nombre',
            'item_maneja_lote',
            'modalidad',
            'modalidad_nombre',
            'modalidad_codigo',
            'puesto',
            'puesto_nombre',
            'cuenta',
            'cuenta_codigo',
            'cuenta_nombre',
            'cuenta_exige_base',
            'cuenta_exige_contacto',
            'cuenta_exige_centro_costo',
            'centro_costo',
            'centro_costo_nombre',
            'centro_costo_codigo',
            'contacto',
            'contacto_numero_identificacion',
            'contacto_nombre_corto',
            'almacen',
            'almacen_nombre',
            # Solo lo lee el traslado de almacén; en los demás tipos lo fija
            # `asignar_operacion` desde el tipo del documento.
            'operacion_inventario',
            'credito',
            # El crédito que abona la línea de nómina (lo escribe la liquidación).
            'credito_id',
            'activo',
            'activo_codigo',
            'activo_nombre',
            # Nómina: el concepto y sus valores los escribe la liquidación.
            'concepto_id',
            'concepto_nombre',
            # Valor de una hora; las horas del concepto van en `cantidad`.
            'hora',
            # Porcentaje del concepto (recargo, aporte); no es `porcentaje_descuento`.
            'porcentaje',
            # Cómo opera el concepto: 1 suma, -1 resta (lo copia la liquidación).
            'operacion',
            'devengado',
            'deduccion',
            'base_cotizacion',
            'base_prestacion',
            'base',
            'impuestos',
            'impuestos_ids',
            'lotes',
            'subtotal',
            'descuento',
            'total_bruto',
            'base_impuesto',
            'impuesto',
            'impuesto_retencion',
            'total',
            'hora_desde',
            'hora_hasta',
            'fecha_desde',
            'fecha_hasta',
            'lunes',
            'martes',
            'miercoles',
            'jueves',
            'viernes',
            'sabado',
            'domingo',
            'festivo',
            'programar',
            'cortesia',
            'compuesto',
            'generado',
        ]
        read_only_fields = [
            'id',
            'subtotal',
            'descuento',
            'total_bruto',
            'base_impuesto',
            'impuesto',
            'impuesto_retencion',
            'total',
            'credito_id',
            'hora',
            'porcentaje',
            'operacion',
            'devengado',
            'deduccion',
            'base_cotizacion',
            'base_prestacion',
        ]
