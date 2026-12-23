import hashlib
from datetime import timedelta
from hmac import compare_digest

from django.db import models
from django.utils import timezone
from django.utils.crypto import get_random_string

LONGITUD_PREFIJO = 8
LONGITUD_SECRETO = 40

# `ultimo_uso` solo dice si la integración sigue viva: no hace falta un UPDATE por
# petición.
INTERVALO_REGISTRO_USO = timedelta(minutes=5)


def _hash_secreto(secreto: str) -> str:
    """
    SHA-256 y no el hasher de contraseñas: el secreto lo genera el servidor con unos
    238 bits, así que encarecer cada intento no protege nada y lo pagaría cada petición.
    """
    return hashlib.sha256(secreto.encode()).hexdigest()


class SegLlaveApi(models.Model):
    """
    Credencial de una herramienta (no de una persona) para las rutas `/integracion/`.

    La llave completa es `<prefijo>.<secreto>` y solo se conoce al crearla
    (`crear_llave_api`): acá queda el prefijo, para ubicar la fila, y el hash del
    secreto. Abre todas esas rutas, que son de solo lectura.
    """

    nombre = models.CharField(max_length=100)
    prefijo = models.CharField(max_length=LONGITUD_PREFIJO, unique=True)
    hash_secreto = models.CharField(max_length=64)
    activa = models.BooleanField(default=True, db_default=True)
    fecha_creacion = models.DateTimeField(auto_now_add=True)
    fecha_vence = models.DateTimeField()
    ultimo_uso = models.DateTimeField(null=True)

    class Meta:
        db_table = 'seg_llave_api'
        verbose_name = 'Llave de API'
        verbose_name_plural = 'Llaves de API'
        ordering = ['-fecha_creacion']

    def __str__(self):
        return f'{self.nombre} ({self.prefijo})'

    @classmethod
    def generar(cls, *, nombre, dias):
        """Crea la llave y devuelve `(llave, credencial)`. La credencial no se recupera después."""
        if dias < 1:
            raise ValueError('La llave tiene que durar al menos un día.')
        secreto = get_random_string(LONGITUD_SECRETO)
        llave = cls.objects.create(
            nombre=nombre,
            prefijo=get_random_string(LONGITUD_PREFIJO),
            hash_secreto=_hash_secreto(secreto),
            fecha_vence=timezone.now() + timedelta(days=dias),
        )
        return llave, f'{llave.prefijo}.{secreto}'

    def verificar_secreto(self, secreto: str) -> bool:
        return compare_digest(self.hash_secreto, _hash_secreto(secreto))

    def esta_vigente(self) -> bool:
        return self.activa and self.fecha_vence > timezone.now()

    def registrar_uso(self):
        ahora = timezone.now()
        if self.ultimo_uso and ahora - self.ultimo_uso < INTERVALO_REGISTRO_USO:
            return
        type(self).objects.filter(pk=self.pk).update(ultimo_uso=ahora)
