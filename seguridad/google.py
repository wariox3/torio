"""
Ingreso con Google.

Google solo reemplaza el primer paso del login, el de la clave: acá se valida el
`id_token` que entrega Google Identity Services y se resuelve de qué `SegUsuario` es.
El MFA, la bitácora y las cookies siguen en `seguridad/views/autenticacion.py`.

Diseño completo: `docs/google.md`.
"""

import logging
from typing import NamedTuple

import jwt
from django.conf import settings
from django.db import IntegrityError, transaction

from seguridad.models import SegUsuario, SegUsuarioGoogle

logger = logging.getLogger(__name__)

_URL_CLAVES = 'https://www.googleapis.com/oauth2/v3/certs'
_EMISORES = ['https://accounts.google.com', 'accounts.google.com']
# Margen para el reloj del servidor: sin él, un token recién emitido puede parecer
# del futuro.
_TOLERANCIA = 10

# Guarda las claves públicas de Google en memoria, por proceso; las vuelve a pedir
# cuando vencen o cuando llega un token firmado con una que no conoce.
_claves = jwt.PyJWKClient(_URL_CLAVES, timeout=5)


class GoogleError(Exception):
    """El ingreso con Google se rechaza. El mensaje se le puede mostrar al usuario."""

    def __init__(self, mensaje, usuario=None, email=''):
        super().__init__(mensaje)
        # Para la bitácora: a quién se le atribuye el intento, si ya se sabe.
        self.usuario = usuario
        self.email = email


class GoogleNoDisponible(GoogleError):
    """No se pudo validar el token por algo ajeno al usuario."""


class GoogleCuentaInactiva(GoogleError):
    """La cuenta de torio está desactivada."""


class GoogleRequiereClave(GoogleError):
    """La cuenta existe, pero Google no basta para demostrar que es suya."""


class IdentidadGoogle(NamedTuple):
    sub: str
    email: str
    email_verificado: bool
    # Google responde hoy por ese correo, no solo lo verificó alguna vez.
    es_autoridad: bool
    nombre: str


def validar_token(credencial: str) -> IdentidadGoogle:
    """Valida firma, audiencia, emisor y vencimiento del `id_token`."""
    if not settings.GOOGLE_CLIENT_ID:
        logger.error('Ingreso con Google sin GOOGLE_CLIENT_ID configurado.')
        raise GoogleNoDisponible('El ingreso con Google no está disponible.')

    try:
        clave = _claves.get_signing_key_from_jwt(credencial)
        datos = jwt.decode(
            credencial,
            clave.key,
            algorithms=['RS256'],
            audience=settings.GOOGLE_CLIENT_ID,
            issuer=_EMISORES,
            leeway=_TOLERANCIA,
            options={'require': ['exp', 'iat', 'aud', 'iss', 'sub']},
        )
    except jwt.PyJWKClientConnectionError as e:
        logger.error('No se pudieron obtener las claves de Google: %s', e)
        raise GoogleNoDisponible(
            'No se pudo verificar tu cuenta de Google. Intenta de nuevo.'
        ) from e
    except jwt.PyJWTError as e:
        logger.warning('Token de Google rechazado: %s', e)
        raise GoogleError('No se pudo verificar tu cuenta de Google.') from e

    email = (datos.get('email') or '').strip().lower()
    verificado = datos.get('email_verified') is True
    return IdentidadGoogle(
        sub=datos['sub'],
        email=email,
        email_verificado=verificado,
        # Una cuenta de Google puede tener un correo de otro proveedor. Google lo
        # verificó al crearla, pero el buzón pudo cambiar de dueño desde entonces.
        # Solo responde por él si es Gmail o un dominio de Workspace (`hd`).
        es_autoridad=verificado and (email.endswith('@gmail.com') or bool(datos.get('hd'))),
        nombre=(datos.get('name') or '').strip()[:255],
    )


def resolver_usuario(identidad: IdentidadGoogle) -> SegUsuario:
    """
    El `SegUsuario` de esa cuenta de Google: el ya vinculado, uno existente con el
    mismo correo, que queda vinculado, o uno nuevo.
    """
    try:
        return _resolver(identidad)
    except IntegrityError:
        # Dos primeros ingresos a la vez (doble clic): el otro ya creó la fila, así
        # que en la segunda vuelta se encuentra.
        return _resolver(identidad)


@transaction.atomic
def _resolver(identidad):
    vinculo = (
        SegUsuarioGoogle.objects.select_related('usuario').filter(sub=identidad.sub).first()
    )
    if vinculo is not None:
        _exigir_activa(vinculo.usuario, identidad)
        if identidad.email and vinculo.email != identidad.email:
            vinculo.email = identidad.email
            vinculo.save(update_fields=['email'])
        return vinculo.usuario

    if not identidad.email or not identidad.email_verificado:
        raise GoogleError(
            'Tu cuenta de Google no tiene un correo verificado.', email=identidad.email,
        )

    # `iexact`: hay cuentas anteriores a que el registro pasara el correo a minúsculas,
    # y sin esto se crearía una segunda cuenta para la misma persona.
    candidatos = list(
        SegUsuario.objects.select_for_update(of=('self',))
        .filter(email__iexact=identidad.email)[:2]
    )
    if len(candidatos) > 1:
        # Dos cuentas que solo difieren en mayúsculas: no hay cómo saber cuál es.
        raise GoogleRequiereClave(
            'Ya existe una cuenta con este correo. Entra con tu clave.', email=identidad.email,
        )

    usuario = candidatos[0] if candidatos else _crear_usuario(identidad)
    if candidatos:
        _preparar_existente(usuario, identidad)

    SegUsuarioGoogle.objects.create(
        usuario=usuario, sub=identidad.sub, email=identidad.email,
    )
    return usuario


def _exigir_activa(usuario, identidad):
    # `authenticate()` lo revisa por su cuenta; este camino no pasa por ahí.
    if not usuario.is_active:
        raise GoogleCuentaInactiva(
            'Tu cuenta está desactivada.', usuario=usuario, email=identidad.email,
        )


def _crear_usuario(identidad):
    usuario = SegUsuario(
        email=identidad.email,
        nombre_corto=identidad.nombre or identidad.email.split('@')[0],
        is_verified=True,
    )
    # Sin clave: la crea, si la necesita, con `recuperar-clave`.
    usuario.set_unusable_password()
    usuario.save()
    return usuario


def _preparar_existente(usuario, identidad):
    """Decide si una cuenta que ya existía se puede vincular, y la deja lista."""
    _exigir_activa(usuario, identidad)

    if SegUsuarioGoogle.objects.filter(usuario=usuario).exists():
        raise GoogleRequiereClave(
            'Tu cuenta ya está vinculada a otra cuenta de Google. Entra con tu clave.',
            usuario=usuario, email=identidad.email,
        )

    if usuario.is_verified:
        if not identidad.es_autoridad:
            raise GoogleRequiereClave(
                'Ya existe una cuenta con este correo. Entra con tu clave.',
                usuario=usuario, email=identidad.email,
            )
        return

    # Sin verificar, cualquiera pudo registrarla con este correo y una clave suya. Si
    # la clave sobreviviera, esa persona entraría a la cuenta que hoy reclama su dueño.
    usuario.set_unusable_password()
    usuario.is_verified = True
    usuario.save(update_fields=['password', 'is_verified'])
