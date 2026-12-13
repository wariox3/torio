import uuid

from django.db import models

from seguridad.models.acceso import INGRESO_CLAVE, METODOS_INGRESO
from seguridad.models.mfa_usuario import METODOS


class SegMfaDesafio(models.Model):
    """
    Segundo paso pendiente de un login con la clave, o la cuenta de Google, ya validada.

    Va en base de datos y no en cache porque acá queda el conteo de intentos —el freno
    real a la fuerza bruta sobre 6 dígitos— y el cache no sirve para eso: si Redis se
    cae responde vacío y deja pasar. Además queda la traza para auditoría.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    usuario = models.ForeignKey(
        'seguridad.SegUsuario',
        on_delete=models.CASCADE,
        db_column='usuario_id',
        related_name='desafios_mfa',
    )
    # Se copia del `SegMfaUsuario` al crear el desafío: si el usuario cambia de método
    # con un desafío en vuelo, ese desafío se resuelve como fue emitido.
    metodo = models.CharField(max_length=10, choices=METODOS)
    # Cómo se resolvió el primer paso: en el segundo ya solo viaja el `mfa_token`, y la
    # bitácora tiene que saber si el ingreso empezó con clave o con Google.
    metodo_ingreso = models.CharField(
        max_length=10, choices=METODOS_INGRESO, default=INGRESO_CLAVE, db_default=INGRESO_CLAVE,
    )
    # SHA-256 del código enviado. Solo para el método correo: en TOTP el código no se
    # guarda en ningún lado, se recalcula a partir del secreto.
    hash_codigo = models.CharField(max_length=64, null=True)
    # Indexado porque cada desafío nuevo borra los vencidos; así no hace falta un cron.
    expira = models.DateTimeField(db_index=True)
    consumido = models.BooleanField(default=False, db_default=False)
    intentos = models.PositiveSmallIntegerField(default=0, db_default=0)
    ip = models.GenericIPAddressField(null=True)
    fecha_creacion = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'seg_mfa_desafio'
        verbose_name = 'Desafío MFA'
        verbose_name_plural = 'Desafíos MFA'

    def __str__(self):
        return f'{self.usuario_id} ({self.metodo})'
