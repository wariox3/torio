from rest_framework import serializers

from seguridad.models import SegUsuarioCliente


class SegUsuarioClienteExportarSerializer(serializers.Serializer):
    """Estructura del Excel de los usuarios de un contenedor: las columnas de su pantalla."""

    model = SegUsuarioCliente
    nombre_archivo = 'usuarios'
    hoja = 'Datos'

    campos_excel = (
        ('usuario.nombre_corto', 'Nombre'),
        ('usuario.email', 'Correo'),
        ('rol', 'Rol'),
    )

    @staticmethod
    def valor_excel(obj, campo):
        if campo == 'rol':
            # Uno solo por fila y en este orden, como lo pinta el front.
            if obj.propietario:
                return 'Propietario'
            if obj.administrador:
                return 'Administrador'
            if obj.soporte:
                return 'Soporte'
            return 'Miembro'
        valor = obj
        for parte in campo.split('.'):
            if valor is None:
                return None
            valor = getattr(valor, parte, None)
        return valor
