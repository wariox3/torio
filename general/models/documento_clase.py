from django.db import models


class GenDocumentoClase(models.Model):
    # `grupo` es el módulo de la clase: de él salen las utilidades y procesos de
    # cada módulo (`general/views/modulo.py`).
    GRUPO_VENTA = 1
    GRUPO_COMPRA = 3
    GRUPO_NOMINA = 7

    nombre = models.CharField(max_length=100)
    grupo = models.IntegerField(null=True)
    codigo_dian = models.CharField(max_length=2, default='01', db_default='01')

    class Meta:
        db_table = 'gen_documento_clase'
        ordering = ['nombre']
        verbose_name = 'Clase de documento'
        verbose_name_plural = 'Clases de documento'

    def __str__(self):
        return self.nombre
