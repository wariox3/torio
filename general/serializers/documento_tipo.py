from rest_framework import serializers

from general.models import GenDocumentoTipo


class GenDocumentoTipoSeleccionarSerializer(serializers.ModelSerializer):
    aplicacion_nombre = serializers.CharField(source='aplicacion.nombre', read_only=True, allow_null=True)

    class Meta:
        model = GenDocumentoTipo
        fields = ['id', 'nombre', 'aplicacion', 'aplicacion_nombre']


class GenDocumentoTipoSerializer(serializers.ModelSerializer):
    """Lectura del tipo completo, para la pantalla que edita su configuración."""

    # Config consumida por FiltrosDinamicosMixin
    campos_filtrables = {
        'id', 'aplicacion_id', 'nombre', 'consecutivo', 'documento_clase_id', 'resolucion_id',
        'venta', 'compra', 'cobrar', 'pagar',
    }
    ordenamiento_default_lista = ('nombre',)
    select_related_lista = (
        'aplicacion', 'documento_clase', 'resolucion', 'cuenta_cobrar', 'cuenta_pagar', 'comprobante',
    )

    aplicacion_nombre = serializers.CharField(source='aplicacion.nombre', read_only=True, allow_null=True)
    documento_clase_nombre = serializers.CharField(source='documento_clase.nombre', read_only=True, allow_null=True)
    resolucion_prefijo = serializers.CharField(source='resolucion.prefijo', read_only=True, allow_null=True)
    resolucion_numero = serializers.CharField(source='resolucion.numero', read_only=True, allow_null=True)
    cuenta_cobrar_codigo = serializers.CharField(source='cuenta_cobrar.codigo', read_only=True, allow_null=True)
    cuenta_cobrar_nombre = serializers.CharField(source='cuenta_cobrar.nombre', read_only=True, allow_null=True)
    cuenta_pagar_codigo = serializers.CharField(source='cuenta_pagar.codigo', read_only=True, allow_null=True)
    cuenta_pagar_nombre = serializers.CharField(source='cuenta_pagar.nombre', read_only=True, allow_null=True)
    comprobante_nombre = serializers.CharField(source='comprobante.nombre', read_only=True, allow_null=True)

    class Meta:
        model = GenDocumentoTipo
        fields = [
            'id',
            'nombre',
            'codigo',
            'consecutivo',
            'formato',
            'venta',
            'compra',
            'cobrar',
            'pagar',
            'electronico',
            'contabilidad',
            'inventario',
            'pos',
            'operacion',
            'operacion_inventario',
            'operacion_remision',
            'afecta_cantidad',
            'aplicacion',
            'aplicacion_nombre',
            'documento_clase',
            'documento_clase_nombre',
            'resolucion',
            'resolucion_prefijo',
            'resolucion_numero',
            'cuenta_cobrar',
            'cuenta_cobrar_codigo',
            'cuenta_cobrar_nombre',
            'cuenta_pagar',
            'cuenta_pagar_codigo',
            'cuenta_pagar_nombre',
            'comprobante',
            'comprobante_nombre',
        ]
        # Solo se editan los cuatro de `GenDocumentoTipoActualizarSerializer`; el
        # resto describe la naturaleza del tipo y viene del catálogo.
        read_only_fields = fields


class GenDocumentoTipoActualizarSerializer(serializers.ModelSerializer):
    """
    Lo único configurable por tenant de un catálogo que por lo demás es normativo:
    su numeración, la resolución contra la que se numera y las contrapartidas de
    cartera de su plan de cuentas.

    Los demás campos no son escribibles porque no están acá, no por una regla
    aparte: lo que no se declara, DRF lo ignora.
    """

    consecutivo = serializers.IntegerField(min_value=1)

    class Meta:
        model = GenDocumentoTipo
        fields = ['id', 'consecutivo', 'resolucion', 'cuenta_cobrar', 'cuenta_pagar']
        read_only_fields = ['id']
