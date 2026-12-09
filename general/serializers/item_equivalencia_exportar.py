from rest_framework import serializers

from general.models import GenItemEquivalencia


class GenItemEquivalenciaExportarSerializer(serializers.Serializer):
    """
    Define la estructura del Excel de exportación de equivalencias de ítems.

    Es consumido por `ExportarExcelMixin` a través del atributo
    `serializer_class_exportar` del ViewSet.
    """

    model = GenItemEquivalencia
    nombre_archivo = 'equivalencias_items'
    hoja = 'Datos'

    campos_excel = (
        ('id', 'ID'),
        ('contacto.numero_identificacion', 'NIT proveedor'),
        ('contacto.nombre_corto', 'Proveedor'),
        ('codigo', 'Código proveedor'),
        ('descripcion', 'Descripción'),
        ('item.id', 'Item'),
        ('item.nombre', 'Nombre item'),
    )

    @staticmethod
    def valor_excel(obj, campo):
        """Devuelve el valor a escribir en la celda para `obj` y `campo`."""
        valor = obj
        for parte in campo.split('.'):
            if valor is None:
                return None
            valor = getattr(valor, parte, None)
        if isinstance(valor, bool):
            return 'Sí' if valor else 'No'
        return valor
