from django.db import models


class GenSeguridadGrupo(models.Model):
    """
    Grupo de permisos propio de la empresa. No es el `auth.Group` de la membresía
    (`SegUsuarioClienteGrupo`, en el público), que solo decide los módulos del menú
    y los pendientes.
    """

    nombre = models.CharField(max_length=100, unique=True)

    class Meta:
        db_table = 'gen_seguridad_grupo'
        ordering = ['nombre']
        verbose_name = 'Grupo'
        verbose_name_plural = 'Grupos'

    def __str__(self):
        return self.nombre
