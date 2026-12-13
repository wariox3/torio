from django.db import models


class SegUsuarioGoogle(models.Model):
    """
    Cuenta de Google con la que un usuario puede entrar además de su clave.

    Es de la cuenta y no del contenedor, igual que el MFA: vive en el schema público.
    """

    # El `sub` del token: el único identificador que Google garantiza estable. El
    # correo no sirve de llave, porque puede cambiar de dueño.
    sub = models.CharField(max_length=255, unique=True)
    # El correo que tenía la cuenta de Google en el último ingreso, informativo: puede
    # dejar de coincidir con el de `SegUsuario`, que no se toca.
    email = models.CharField(max_length=254)
    fecha_creacion = models.DateTimeField(auto_now_add=True)
    usuario = models.OneToOneField(
        'seguridad.SegUsuario',
        on_delete=models.CASCADE,
        db_column='usuario_id',
        related_name='google',
    )

    class Meta:
        db_table = 'seg_usuario_google'
        verbose_name = 'Usuario de Google'
        verbose_name_plural = 'Usuarios de Google'

    def __str__(self):
        return f'{self.usuario_id} ({self.email})'
