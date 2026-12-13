"""Pruebas del ingreso con Google: validación del token, vinculación y login."""

import time
from types import SimpleNamespace
from unittest.mock import patch

import jwt
import pyotp
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from seguridad import mfa as servicio_mfa
from seguridad.models import (
    INGRESO_CLAVE,
    INGRESO_GOOGLE,
    METODO_TOTP,
    RESULTADO_GOOGLE,
    RESULTADO_MFA_PENDIENTE,
    RESULTADO_OK,
    SegAcceso,
    SegMfaUsuario,
    SegUsuario,
    SegUsuarioGoogle,
)

_CLIENT_ID = 'torio-pruebas.apps.googleusercontent.com'
_LLAVE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTRA_LLAVE = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@override_settings(
    GOOGLE_CLIENT_ID=_CLIENT_ID,
    MFA_ENCRYPTION_KEY=Fernet.generate_key().decode(),
    TURNSTILE_ENABLED=False,
)
class LoginGoogleTests(TestCase):
    CLAVE = 'clave-de-prueba-123'

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        # La firma se verifica de verdad, contra una llave propia en vez de la de Google.
        parche = patch(
            'seguridad.google._claves.get_signing_key_from_jwt',
            return_value=SimpleNamespace(key=_LLAVE.public_key()),
        )
        self.claves = parche.start()
        self.addCleanup(parche.stop)

    def _token(self, llave=_LLAVE, **cambios):
        ahora = int(time.time())
        datos = {
            'iss': 'https://accounts.google.com',
            'aud': _CLIENT_ID,
            'sub': '1001',
            'email': 'ana@gmail.com',
            'email_verified': True,
            'name': 'Ana Pérez',
            'iat': ahora,
            'exp': ahora + 3600,
            **cambios,
        }
        datos = {k: v for k, v in datos.items() if v is not None}
        return jwt.encode(datos, llave, algorithm='RS256')

    def _entrar(self, **cambios):
        return self.client.post('/seguridad/login/google/', {'credencial': self._token(**cambios)})

    def _usuario(self, email='ana@gmail.com', **campos):
        usuario = SegUsuario(email=email, **{'is_verified': True, **campos})
        usuario.set_password(self.CLAVE)
        usuario.save()
        return usuario

    def _assert_rechazado(self, respuesta, estado):
        self.assertEqual(respuesta.status_code, estado, respuesta.data)
        self.assertIn('detail', respuesta.data)
        self.assertNotIn('access_token', respuesta.cookies)

    # --- Token ---

    def test_tokens_invalidos(self):
        casos = {
            'otra firma': {'llave': _OTRA_LLAVE},
            'otra audiencia': {'aud': 'otra-app.apps.googleusercontent.com'},
            'otro emisor': {'iss': 'https://malo.test'},
            'vencido': {'exp': int(time.time()) - 60},
            'sin vencimiento': {'exp': None},
        }
        for nombre, cambios in casos.items():
            with self.subTest(nombre):
                self._assert_rechazado(self._entrar(**cambios), 401)
        self.assertFalse(SegUsuario.objects.filter(email='ana@gmail.com').exists())
        self.assertEqual(
            SegAcceso.objects.filter(
                resultado=RESULTADO_GOOGLE, metodo_ingreso=INGRESO_GOOGLE,
            ).count(),
            len(casos),
        )

    def test_basura_en_vez_de_token(self):
        self.claves.side_effect = jwt.DecodeError('basura')
        respuesta = self.client.post('/seguridad/login/google/', {'credencial': 'no-es-un-token'})
        self._assert_rechazado(respuesta, 401)

    def test_google_caido(self):
        self.claves.side_effect = jwt.PyJWKClientConnectionError('sin red')
        self._assert_rechazado(self._entrar(), 503)

    @override_settings(GOOGLE_CLIENT_ID='')
    def test_sin_configurar(self):
        self._assert_rechazado(self._entrar(), 503)
        self.claves.assert_not_called()

    def test_correo_sin_verificar_en_google(self):
        self._assert_rechazado(self._entrar(email_verified=False), 401)
        self.assertFalse(SegUsuario.objects.filter(email='ana@gmail.com').exists())

    # --- Cuenta nueva ---

    def test_crea_la_cuenta_verificada_y_sin_clave(self):
        respuesta = self._entrar(email='Ana@Gmail.com')

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertIn('access_token', respuesta.cookies)
        self.assertIn('refresh_token', respuesta.cookies)
        self.assertFalse(respuesta.data['tiene_clave'])

        usuario = SegUsuario.objects.get(email='ana@gmail.com')
        self.assertTrue(usuario.is_verified)
        self.assertEqual(usuario.nombre_corto, 'Ana Pérez')
        self.assertEqual(usuario.google.sub, '1001')
        acceso = SegAcceso.objects.get(usuario=usuario)
        self.assertEqual(acceso.resultado, RESULTADO_OK)
        self.assertEqual(acceso.metodo_ingreso, INGRESO_GOOGLE)

    def test_segundo_ingreso_es_la_misma_cuenta_aunque_cambie_el_correo(self):
        primero = self._entrar().data['id']
        segundo = self._entrar(email='ana.nueva@gmail.com')

        self.assertEqual(segundo.status_code, 200)
        self.assertEqual(segundo.data['id'], primero)
        self.assertEqual(segundo.data['email'], 'ana@gmail.com')
        self.assertEqual(SegUsuarioGoogle.objects.get(sub='1001').email, 'ana.nueva@gmail.com')

    # --- Cuenta existente ---

    def test_vincula_una_cuenta_verificada_y_conserva_la_clave(self):
        usuario = self._usuario()
        respuesta = self._entrar()

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data['id'], usuario.pk)
        usuario.refresh_from_db()
        self.assertTrue(usuario.check_password(self.CLAVE))

    def test_cuenta_sin_verificar_pierde_la_clave_de_quien_la_registro(self):
        usuario = self._usuario(is_verified=False)
        self.assertEqual(self._entrar().status_code, 200)

        usuario.refresh_from_db()
        self.assertTrue(usuario.is_verified)
        self.assertFalse(usuario.has_usable_password())
        login = APIClient().post(
            '/seguridad/login/', {'email': usuario.email, 'password': self.CLAVE},
        )
        self.assertEqual(login.status_code, 401)

    def test_correo_de_otro_proveedor_exige_la_clave(self):
        usuario = self._usuario('ana@empresa.test')
        respuesta = self._entrar(email='ana@empresa.test')

        self._assert_rechazado(respuesta, 409)
        self.assertEqual(respuesta.data['codigo'], 'google_requiere_clave')
        self.assertFalse(SegUsuarioGoogle.objects.exists())
        self.assertEqual(SegAcceso.objects.get(usuario=usuario).resultado, RESULTADO_GOOGLE)

    def test_dominio_de_workspace_vincula(self):
        usuario = self._usuario('ana@empresa.test')
        respuesta = self._entrar(email='ana@empresa.test', hd='empresa.test')
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data['id'], usuario.pk)

    def test_cuenta_vinculada_a_otro_google(self):
        usuario = self._usuario()
        SegUsuarioGoogle.objects.create(usuario=usuario, sub='9999', email=usuario.email)
        self._assert_rechazado(self._entrar(), 409)

    def test_cuenta_anterior_con_mayusculas_no_se_duplica(self):
        usuario = self._usuario('Ana@gmail.com')
        self.assertEqual(self._entrar().data['id'], usuario.pk)

    def test_dos_cuentas_que_difieren_en_mayusculas(self):
        self._usuario('Ana@gmail.com')
        self._usuario('ana@gmail.com')
        self._assert_rechazado(self._entrar(), 409)

    def test_cuenta_desactivada(self):
        usuario = self._usuario(is_active=False)
        self._assert_rechazado(self._entrar(), 403)
        self.assertFalse(SegUsuarioGoogle.objects.exists())

        SegUsuarioGoogle.objects.create(usuario=usuario, sub='1001', email=usuario.email)
        self._assert_rechazado(self._entrar(), 403)

    # --- MFA ---

    def test_google_no_salta_el_mfa(self):
        usuario = self._usuario()
        secreto = servicio_mfa.generar_secreto()
        SegMfaUsuario.objects.create(
            usuario=usuario, metodo=METODO_TOTP, activo=True,
            secreto=servicio_mfa.cifrar_secreto(secreto), fecha_activacion=timezone.now(),
        )

        respuesta = self._entrar()
        self.assertEqual(respuesta.status_code, 200)
        self.assertTrue(respuesta.data['mfa_requerido'])
        self.assertNotIn('access_token', respuesta.cookies)

        segundo = self.client.post('/seguridad/login/mfa/', {
            'mfa_token': respuesta.data['mfa_token'], 'codigo': pyotp.TOTP(secreto).now(),
        })
        self.assertEqual(segundo.status_code, 200, segundo.data)
        self.assertIn('access_token', segundo.cookies)
        self.assertEqual(
            set(SegAcceso.objects.filter(usuario=usuario).values_list('resultado', 'metodo_ingreso')),
            {(RESULTADO_MFA_PENDIENTE, INGRESO_GOOGLE), (RESULTADO_OK, INGRESO_GOOGLE)},
        )

    # --- Correo en minúsculas ---

    def test_el_registro_guarda_minusculas_y_no_duplica(self):
        datos = {'email': 'Beto@Torio.test', 'password': self.CLAVE}
        with patch('seguridad.views.usuario.Zinc'):
            primero = self.client.post('/seguridad/usuario/', datos)
            segundo = self.client.post('/seguridad/usuario/', {**datos, 'email': 'BETO@torio.test'})
        self.assertEqual(primero.status_code, 201, primero.data)
        self.assertEqual(primero.data['email'], 'beto@torio.test')
        self.assertEqual(segundo.status_code, 400)

    def test_login_con_clave_acepta_mayusculas(self):
        self._usuario('beto@torio.test')
        self._usuario('Vieja@torio.test')
        for email in ('Beto@Torio.test', 'Vieja@torio.test'):
            with self.subTest(email):
                respuesta = self.client.post(
                    '/seguridad/login/', {'email': email, 'password': self.CLAVE},
                )
                self.assertEqual(respuesta.status_code, 200, respuesta.data)
                self.assertTrue(respuesta.data['tiene_clave'])
        self.assertEqual(SegAcceso.objects.filter(metodo_ingreso=INGRESO_CLAVE).count(), 2)
