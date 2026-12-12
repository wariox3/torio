"""
Informes y proceso de cartera por ruta: `/cartera/informe/cobrar-pendiente/`,
`/cartera/informe/cobrar-corte/` y `/cartera/proceso/validar-cartera/`.
"""
from datetime import date
from decimal import Decimal
from io import BytesIO

from django_tenants.test.cases import TenantTestCase
from openpyxl import load_workbook
from rest_framework import permissions
from rest_framework.test import APIRequestFactory, force_authenticate

from general.models import GenDocumento, GenDocumentoClase, GenDocumentoDetalle, GenDocumentoTipo
from seguridad.models import SegUsuario
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad
from cartera.views import CarInformeViewSet, CarProcesoViewSet


class _InformeViewSinPermisos(CarInformeViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class CarInformeTests(TenantTestCase):

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test cartera informe'
        tenant.celular = '+573000000000'
        tenant.correo = 'cartera@test.com'

    def setUp(self):
        self.factory = APIRequestFactory()
        self.compra = GenDocumentoTipo.objects.create(
            id=5, nombre='COMPRA', compra=True, pagar=True,
            documento_clase=GenDocumentoClase.objects.create(id=300, nombre='Compra', grupo=3),
        )
        self.factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', venta=True, cobrar=True,
            documento_clase=GenDocumentoClase.objects.create(id=100, nombre='Factura venta', grupo=1),
        )
        self.recibo = GenDocumentoTipo.objects.create(
            id=4, nombre='PAGO', documento_clase=GenDocumentoClase.objects.create(id=200, nombre='Pago', grupo=2),
        )

    def _documento(self, tipo, **overrides):
        datos = {
            'documento_tipo': tipo, 'fecha': date(2026, 11, 1), 'fecha_vence': date(2026, 11, 15),
            'total': Decimal('1000'), 'pendiente': Decimal('1000'), 'estado_aprobado': True,
        }
        datos.update(overrides)
        return GenDocumento.objects.create(**datos)

    def _recibo(self, afectado, fecha, valor):
        recibo = GenDocumento.objects.create(documento_tipo=self.recibo, fecha=fecha, estado_aprobado=True)
        GenDocumentoDetalle.objects.create(
            documento=recibo, tipo_registro='C', precio=Decimal(valor), documento_afectado=afectado,
        )
        return recibo

    def _llamar(self, accion, datos=None):
        vista = _InformeViewSinPermisos.as_view({'post': accion})
        peticion = self.factory.post('/cartera/informe/x/', datos or {}, format='json')
        force_authenticate(peticion, user=SegUsuario(id=1))
        return vista(peticion)

    @staticmethod
    def _ids(respuesta):
        return sorted(fila['id'] for fila in respuesta.data['results'])

    def test_exige_el_permiso_de_cada_informe(self):
        self.assertEqual(
            CarInformeViewSet.permission_classes,
            [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad],
        )
        self.assertEqual(CarInformeViewSet.permisos_seguridad, {
            'cobrar_pendiente': ('cartera', 'I', 'cobrar_pendiente'),
            'cobrar_corte': ('cartera', 'I', 'cobrar_corte'),
        })

    # ---- cobrar-pendiente ----

    def test_cobrar_pendiente_solo_por_cobrar_aprobados_con_saldo(self):
        entra = self._documento(self.factura)
        self._documento(self.factura, pendiente=Decimal('0'))
        self._documento(self.factura, estado_aprobado=False)
        self._documento(self.factura, estado_anulado=True)
        self._documento(self.compra)  # por pagar: es de tesorería

        respuesta = self._llamar('cobrar_pendiente')

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertEqual(self._ids(respuesta), [entra.id])

    def test_cobrar_pendiente_en_excel(self):
        self._documento(self.factura)

        respuesta = self._llamar('cobrar_pendiente', {'excel': True})

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(load_workbook(BytesIO(respuesta.content)).active['A1'].value, 'Cuentas por cobrar')

    # ---- cobrar-corte ----

    def test_cobrar_corte_cuenta_solo_lo_afectado_hasta_la_fecha(self):
        factura = self._documento(self.factura)
        self._recibo(factura, date(2026, 11, 20), '400')
        self._recibo(factura, date(2026, 12, 5), '600')  # después del corte: no cuenta
        self._documento(self.compra)

        respuesta = self._llamar('cobrar_corte', {'fecha': '2026-11-30'})

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertEqual(self._ids(respuesta), [factura.id])
        fila = respuesta.data['results'][0]
        self.assertEqual(Decimal(fila['afectado_corte']), Decimal('400'))
        self.assertEqual(Decimal(fila['pendiente_corte']), Decimal('600'))
        self.assertEqual(fila['dias_vencido'], 15)
        self.assertEqual(fila['edad'], '1_30')

    def test_cobrar_corte_sin_saldo_o_posterior_al_corte_no_sale(self):
        pagada = self._documento(self.factura)
        self._recibo(pagada, date(2026, 11, 20), '1000')
        self._documento(self.factura, fecha=date(2026, 12, 1))

        respuesta = self._llamar('cobrar_corte', {'fecha': '2026-11-30'})

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertEqual(self._ids(respuesta), [])

    def test_cobrar_corte_en_excel_lleva_la_fecha_en_el_titulo(self):
        self._documento(self.factura)

        respuesta = self._llamar('cobrar_corte', {'fecha': '2026-11-30', 'excel': True})

        self.assertEqual(respuesta.status_code, 200)
        hoja = load_workbook(BytesIO(respuesta.content)).active
        self.assertEqual(hoja['A1'].value, 'Cartera por cobrar al corte 2026/11/30')

    def test_cobrar_corte_exige_una_fecha_valida(self):
        casos = {
            'requerido': {},
            'AAAA-MM-DD': {'fecha': '2026-13-01'},
        }
        for texto, cuerpo in casos.items():
            with self.subTest(cuerpo=cuerpo):
                respuesta = self._llamar('cobrar_corte', cuerpo)

                self.assertEqual(respuesta.status_code, 400)
                self.assertIn(texto, respuesta.data['detail'])

    def test_excel_que_no_es_booleano_da_400(self):
        for accion, cuerpo in (('cobrar_pendiente', {}), ('cobrar_corte', {'fecha': '2026-11-30'})):
            with self.subTest(accion=accion):
                respuesta = self._llamar(accion, {**cuerpo, 'excel': 'si'})

                self.assertEqual(respuesta.status_code, 400)
                self.assertIn('excel', respuesta.data['detail'])

class _ProcesoViewSinPermisos(CarProcesoViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class CarProcesoValidarCarteraTests(CarInformeTests):
    """`/cartera/proceso/validar-cartera/`: el lado `cobrar` de la cartera."""

    def test_exige_el_permiso_del_proceso(self):
        self.assertEqual(
            CarProcesoViewSet.permission_classes,
            [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad],
        )
        self.assertEqual(CarProcesoViewSet.permisos_seguridad, {
            'validar_cartera': ('cartera', 'P', 'validar_cartera'),
        })

    def test_corrige_su_lado_y_no_toca_el_otro(self):
        propio = self._documento(self.factura)
        otro = self._documento(self.compra)
        GenDocumento.objects.filter(pk__in=[propio.pk, otro.pk]).update(pendiente=Decimal('1'))
        vista = _ProcesoViewSinPermisos.as_view({'post': 'validar_cartera'})
        peticion = self.factory.post('/cartera/proceso/validar-cartera/', {}, format='json')
        force_authenticate(peticion, user=SegUsuario(id=1))

        respuesta = vista(peticion)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data, {'ejecutado': True})
        propio.refresh_from_db()
        self.assertEqual(propio.pendiente, Decimal('1000'))
        otro.refresh_from_db()
        self.assertEqual(otro.pendiente, Decimal('1'))
