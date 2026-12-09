from rest_framework import serializers

from general.models import GenItemEquivalencia


def validar_equivalencia(contacto, item, codigo, excluir_id=None):
    """
    Lo que vale para crear o editar una equivalencia, por la API o por Excel.
    Devuelve el mensaje del primer problema, o None.
    """
    if not contacto.proveedor:
        return f'El contacto {contacto.numero_identificacion} no está marcado como proveedor.'
    if item.inactivo:
        return f'El ítem {item.nombre} está inactivo.'
    repetida = GenItemEquivalencia.objects.filter(contacto=contacto, codigo=codigo)
    if excluir_id is not None:
        repetida = repetida.exclude(pk=excluir_id)
    if repetida.exists():
        return f'El proveedor ya tiene una equivalencia con el código {codigo}.'
    return None


class GenItemEquivalenciaSerializer(serializers.ModelSerializer):
    # Config consumida por FiltrosDinamicosMixin y ExportarExcelMixin
    campos_filtrables = {
        'id', 'codigo', 'contacto_id', 'item_id',
        'contacto__numero_identificacion', 'contacto__nombre_corto',
        'item__nombre', 'item__codigo',
    }
    select_related_lista = ('contacto', 'item')
    ordenamiento_default_lista = ('-id',)

    codigo = serializers.CharField(max_length=100, trim_whitespace=True)
    contacto_numero_identificacion = serializers.CharField(
        source='contacto.numero_identificacion', read_only=True, allow_null=True,
    )
    contacto_nombre_corto = serializers.CharField(
        source='contacto.nombre_corto', read_only=True, allow_null=True,
    )
    item_nombre = serializers.CharField(source='item.nombre', read_only=True, allow_null=True)
    item_codigo = serializers.CharField(source='item.codigo', read_only=True, allow_null=True)

    class Meta:
        model = GenItemEquivalencia
        fields = [
            'id',
            'codigo',
            'descripcion',
            'contacto',
            'contacto_numero_identificacion',
            'contacto_nombre_corto',
            'item',
            'item_nombre',
            'item_codigo',
        ]
        read_only_fields = ['id']
        # La unicidad la reporta validate() con `detail`, no con non_field_errors.
        validators = []

    def validate(self, attrs):
        contacto = attrs.get('contacto', getattr(self.instance, 'contacto', None))
        item = attrs.get('item', getattr(self.instance, 'item', None))
        codigo = attrs.get('codigo', getattr(self.instance, 'codigo', None))
        mensaje = validar_equivalencia(
            contacto, item, codigo, excluir_id=getattr(self.instance, 'pk', None),
        )
        if mensaje:
            raise serializers.ValidationError({'detail': mensaje})
        return attrs


class GenItemEquivalenciaSeleccionarSerializer(serializers.ModelSerializer):
    item_nombre = serializers.CharField(source='item.nombre', read_only=True, allow_null=True)

    class Meta:
        model = GenItemEquivalencia
        fields = ['id', 'codigo', 'descripcion', 'item', 'item_nombre']
