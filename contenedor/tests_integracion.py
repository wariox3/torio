"""
Pruebas de `/integracion/`: la llave de API y las consultas.

    python manage.py test contenedor.tests_integracion
"""

from datetime import timedelta
from io import StringIO

from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework_simplejwt.tokens import RefreshToken

from contenedor.models import (
    CtnCiudad,
    CtnCliente,
    CtnContacto,
    CtnEstado,
    CtnEventoPago,
    CtnIdentificacion,
    CtnMovimiento,
    CtnPais,
    CtnSuscripcion,
)
from seguridad.models import SegLlaveApi, SegUsuario

RUTAS = {
    'cliente': '/integracion/cliente/',
    'movimiento': '/integracion/movimiento/',
    'evento-pago': '/integracion/evento-pago/',
    'suscripcion': '/integracion/suscripcion/',
}


class IntegracionTests(TestCase):

    def setUp(self):
        cache.clear()
        self.llave, self.credencial = SegLlaveApi.generar(nombre='pruebas', dias=1)

    def _get(self, ruta, credencial=None, **extra):
        return self.client.get(
            ruta, HTTP_AUTHORIZATION=f'Api-Key {credencial or self.credencial}', **extra,
        )

    def _cliente(self, nombre, dias):
        usuario = SegUsuario.objects.create(email=f'{nombre}@prueba.com', is_active=True)
        cliente = CtnCliente(schema_name=nombre, nombre=nombre, celular='1', correo='a@b.com', owner=usuario)
        cliente.auto_create_schema = False
        cliente.save()
        hoy = timezone.localdate()
        suscripcion = CtnSuscripcion.objects.create(
            cliente=cliente, usuario=usuario, fecha_inicio=hoy - timedelta(days=60),
            fecha_fin=hoy + timedelta(days=dias),
        )
        CtnCliente.objects.filter(pk=cliente.pk).update(suscripcion=suscripcion)
        return cliente

    def _movimiento(self, n):
        """Un movimiento con contacto, ciudad, departamento, país e identificación propios."""
        pk = 990000 + n
        pais = CtnPais.objects.create(id=pk, nombre=f'País {n}')
        estado = CtnEstado.objects.create(id=pk, nombre=f'Departamento {n}', pais=pais)
        contacto = CtnContacto.objects.create(
            numero_identificacion=f'90012345{n}', digito_verificacion='7', nombre_corto=f'Empresa {n}',
            direccion='Calle 1 # 2-3', celular='3001234567', correo=f'factura{n}@prueba.com',
            identificacion=CtnIdentificacion.objects.create(id=pk, nombre='NIT', codigo='31'),
            ciudad=CtnCiudad.objects.create(
                id=pk, nombre=f'Ciudad {n}', codigo_postal='050001', estado=estado,
            ),
            usuario=SegUsuario.objects.create(email=f'contacto{n}@prueba.com', is_active=True),
        )
        return CtnMovimiento.objects.create(
            evento_pago=CtnEventoPago.objects.create(transaccion=f'mov{n}', estado='APPROVED'),
            contacto=contacto, tipo='factura', concepto='Plan', valor=1000,
        )

    # ---- la llave ----

    def test_con_llave_responde_todas_las_rutas(self):
        for ruta in RUTAS.values():
            with self.subTest(ruta=ruta):
                self.assertEqual(self._get(ruta).status_code, 200)

    def test_sin_llave_o_invalida_responde_401(self):
        self.assertEqual(self.client.get(RUTAS['evento-pago']).status_code, 401)
        for mala in ('x', 'a.b', 'a.b.c', f'{self.llave.prefijo}.otro', 'a b', 'ñ.ñ'):
            with self.subTest(credencial=mala):
                self.assertEqual(self._get(RUTAS['evento-pago'], mala).status_code, 401)

    def test_inactiva_o_vencida_responde_401(self):
        for cambio in ({'activa': False}, {'activa': True, 'fecha_vence': timezone.now()}):
            SegLlaveApi.objects.filter(pk=self.llave.pk).update(**cambio)
            with self.subTest(cambio=cambio):
                self.assertEqual(self._get(RUTAS['evento-pago']).status_code, 401)

    def test_la_llave_no_abre_otras_rutas_ni_una_sesion_abre_estas(self):
        self.assertIn(self._get('/contenedor/suscripcion/').status_code, (401, 403))

        usuario = SegUsuario.objects.create(email='sesion@prueba.com', is_active=True)
        token = RefreshToken.for_user(usuario).access_token
        respuesta = self.client.get(RUTAS['evento-pago'], HTTP_AUTHORIZATION=f'Bearer {token}')
        self.assertEqual(respuesta.status_code, 401)

    def test_es_solo_lectura(self):
        for ruta in RUTAS.values():
            for metodo in ('post', 'put', 'patch', 'delete'):
                with self.subTest(ruta=ruta, metodo=metodo):
                    respuesta = getattr(self.client, metodo)(
                        ruta, HTTP_AUTHORIZATION=f'Api-Key {self.credencial}',
                    )
                    self.assertEqual(respuesta.status_code, 405)

    def test_con_x_tenant_la_ruta_no_existe(self):
        self._cliente('integra_a', 10)
        respuesta = self._get(RUTAS['evento-pago'], HTTP_X_TENANT='integra_a')
        self.assertEqual(respuesta.status_code, 404)

    def test_el_comando_muestra_una_credencial_que_sirve(self):
        salida = StringIO()
        call_command('crear_llave_api', 'talio', stdout=salida)
        credencial = salida.getvalue().split()[-1]

        self.assertEqual(self._get(RUTAS['evento-pago'], credencial).status_code, 200)
        self.assertNotIn(credencial.split('.')[1], SegLlaveApi.objects.get(nombre='talio').hash_secreto)

    # ---- las consultas ----

    def test_evento_sin_movimiento_y_sin_datos_crudos(self):
        CtnEventoPago.objects.create(transaccion='t1', estado='DECLINED', datos={'secreto': 1})
        CtnEventoPago.objects.create(transaccion='t2', estado='APPROVED')

        resultados = self._get(RUTAS['evento-pago'] + '?estado=DECLINED').json()['results']

        self.assertEqual([r['transaccion'] for r in resultados], ['t1'])
        self.assertIsNone(resultados[0]['movimiento_id'])
        self.assertIsNone(resultados[0]['cliente_nombre'])
        self.assertNotIn('datos', resultados[0])

    def test_vigencia_en_suscripcion_y_cliente(self):
        self._cliente('integra_vigente', 0)
        self._cliente('integra_vencida', -1)

        for ruta, filtro, campo in (
            (RUTAS['suscripcion'], 'vigente', 'cliente_nombre'),
            (RUTAS['cliente'], 'suscripcion_vigente', 'nombre'),
        ):
            for valor, esperado in (('true', 'integra_vigente'), ('false', 'integra_vencida')):
                with self.subTest(ruta=ruta, valor=valor):
                    resultados = self._get(f'{ruta}?{filtro}={valor}').json()['results']
                    nombres = [r[campo] for r in resultados if r[campo].startswith('integra_')]
                    self.assertEqual(nombres, [esperado])
                    self.assertTrue(all(r[filtro] is (valor == 'true') for r in resultados))

    def test_filtro_invalido_responde_400_y_vacio_no_filtra(self):
        self.assertEqual(self._get(RUTAS['evento-pago'] + '?fecha_desde=ayer').status_code, 400)
        self.assertEqual(self._get(RUTAS['evento-pago'] + '?fecha_desde=').status_code, 200)

    def test_el_movimiento_trae_el_contacto_de_facturacion(self):
        movimiento = self._movimiento(1)
        contacto = movimiento.contacto
        esperado = {
            'contacto_id': contacto.pk,
            'contacto_identificacion_id': 990001,
            'contacto_identificacion_nombre': 'NIT',
            'contacto_identificacion_codigo': '31',
            'contacto_numero_identificacion': '900123451',
            'contacto_digito_verificacion': '7',
            'contacto_nombre_corto': 'Empresa 1',
            'contacto_direccion': 'Calle 1 # 2-3',
            'contacto_ciudad_id': 990001,
            'contacto_ciudad_nombre': 'Ciudad 1',
            'contacto_ciudad_codigo_postal': '050001',
            'contacto_departamento_nombre': 'Departamento 1',
            'contacto_pais_nombre': 'País 1',
            'contacto_celular': '3001234567',
            'contacto_correo': 'factura1@prueba.com',
            'contacto_usuario_id': contacto.usuario_id,
        }

        lista = self._get(RUTAS['movimiento']).json()['results']
        detalle = self._get(f"{RUTAS['movimiento']}{movimiento.pk}/").json()

        for origen, datos in (('lista', lista[0]), ('detalle', detalle)):
            with self.subTest(origen=origen):
                self.assertEqual({campo: datos.get(campo) for campo in esperado}, esperado)

    def test_las_consultas_no_crecen_con_los_movimientos(self):
        def consultas():
            with CaptureQueriesContext(connection) as captura:
                respuesta = self._get(RUTAS['movimiento'])
            return len(captura), len(respuesta.json()['results'])

        self._movimiento(1)
        # La primera petición de una llave registra su uso: ese UPDATE no se repite.
        self._get(RUTAS['movimiento'])
        con_uno, _ = consultas()
        for n in range(2, 6):
            self._movimiento(n)
        con_cinco, filas = consultas()

        self.assertEqual(filas, 5)
        self.assertEqual(con_cinco, con_uno)
