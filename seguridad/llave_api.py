"""
Autenticación de las rutas `/integracion/`, para herramientas y no personas.

    Authorization: Api-Key <prefijo>.<secreto>

No va en `DEFAULT_AUTHENTICATION_CLASSES` a propósito: la declara cada vista de
integración, así que una llave no abre ninguna otra ruta y una sesión de usuario no abre
estas. Diseño completo: `docs/integracion.md`.
"""

import logging

from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed

from seguridad.acceso import ip_del_request
from seguridad.models import SegLlaveApi

logger = logging.getLogger(__name__)

PALABRA_CLAVE = 'Api-Key'


class PrincipalLlaveApi:
    """Quien llama con una llave. Imita lo justo de un usuario para DRF; no es ninguno."""

    is_authenticated = True
    is_anonymous = False
    is_active = True
    is_staff = False
    is_superuser = False

    def __init__(self, llave):
        self.llave = llave
        # El throttling cuenta por `user.pk`: con prefijo, para no compartir contador
        # con el usuario del mismo número.
        self.pk = self.id = f'llave-{llave.pk}'

    def __str__(self):
        return str(self.llave)


class LlaveApiAuthentication(BaseAuthentication):

    def authenticate(self, request):
        partes = get_authorization_header(request).split()
        if not partes or partes[0].lower() != PALABRA_CLAVE.lower().encode():
            return None
        try:
            _, credencial = partes
            prefijo, secreto = credencial.decode('ascii').split('.')
        except ValueError:  # Incluye UnicodeDecodeError.
            raise AuthenticationFailed('Llave de API inválida.')

        llave = SegLlaveApi.objects.filter(prefijo=prefijo).first()
        if llave is None or not llave.verificar_secreto(secreto):
            raise AuthenticationFailed('Llave de API inválida.')
        # Solo lo ve quien ya probó tener el secreto, así que decirlo no revela nada.
        if not llave.esta_vigente():
            raise AuthenticationFailed('Llave de API inactiva o vencida.')

        llave.registrar_uso()
        logger.info(
            'integracion llave=%s metodo=%s ruta=%s ip=%s',
            llave.prefijo, request.method, request.path, ip_del_request(request),
        )
        return PrincipalLlaveApi(llave), llave

    def authenticate_header(self, request):
        # Con esto DRF responde 401 y no 403 cuando la llave falta o falla.
        return PALABRA_CLAVE


class LlaveApiScheme(OpenApiAuthenticationExtension):
    target_class = 'seguridad.llave_api.LlaveApiAuthentication'
    name = 'llaveApi'

    def get_security_definition(self, auto_schema):
        return {
            'type': 'apiKey',
            'in': 'header',
            'name': 'Authorization',
            'description': '`Api-Key <prefijo>.<secreto>`',
        }
