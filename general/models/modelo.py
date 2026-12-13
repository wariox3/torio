from django.db import models


class GenModelo(models.Model):
    class Tipo(models.TextChoices):
        ADMINISTRADOR = 'A', 'Administrador'
        MOVIMIENTO = 'M', 'Movimiento'
        DETALLE = 'D', 'Detalle'
        CATALOGO = 'C', 'Catálogo'
        SOPORTE = 'S', 'Soporte'
        FUNCION = 'F', 'Función'

    # Tipos cuyo acceso se decide con permisos de modelo. Su viewset declara
    # `TienePermisoModelo` y `/general/modelo/<id>/permiso/` devuelve el resultado real
    # de `has_perm`, que es lo que el front usa para pintar los botones.
    #
    # Los demás quedan fuera por razones distintas:
    #   - CATALOGO y DETALLE: catálogos compartidos, o filas que se manejan a través de
    #     su documento padre.
    #   - SOPORTE: funcionalidades verticales, que atraviesan los módulos y no se
    #     restringen por rol. Un adjunto lo usa quien esté trabajando el documento, sin
    #     un permiso propio.
    #   - FUNCION: se tiene entera o no, con su `GenSeguridadPermiso` tipo `F`
    #     (`FUNCIONES` en `general/servicios/seguridad.py`).
    #
    # Las dos listas tienen que coincidir: si un tipo está acá, su viewset declara la
    # permission class, y si no está, no la declara. Al revés el front esconde botones
    # que la API sí acepta, o los muestra y la API responde 403.
    TIPOS_CON_PERMISO = (Tipo.ADMINISTRADOR, Tipo.MOVIMIENTO)

    # Excepción: son de un tipo con permiso, pero el suyo no es por modelo. Los documentos
    # se permiten por tipo (`GenSeguridad*Documento`): factura, compra, nómina…
    CLASES_SIN_VALIDACION = ('GenDocumento',)

    id = models.BigIntegerField(primary_key=True)
    clase = models.CharField(max_length=50)
    nombre = models.CharField(max_length=100)
    tabla = models.CharField(max_length=100, null=True)
    tipo = models.CharField(
        max_length=1,
        choices=Tipo.choices,
        default=Tipo.ADMINISTRADOR,
        db_default=Tipo.ADMINISTRADOR,
    )
    aplicacion = models.ForeignKey('general.GenAplicacion', on_delete=models.PROTECT)

    class Meta:
        db_table = 'gen_modelo'
        ordering = ['aplicacion_id', 'nombre']
        verbose_name = 'Modelo'
        verbose_name_plural = 'Modelos'

    def __str__(self):
        return f'{self.app}.{self.clase}'

    @property
    def app(self):
        """Etiqueta de la app de Django. Precargar `aplicacion` si se recorren varias filas."""
        return self.aplicacion.codigo
