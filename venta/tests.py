from datetime import date
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django_tenants.test.cases import TenantTestCase
from openpyxl import Workbook, load_workbook
from rest_framework import permissions
from rest_framework.test import APIRequestFactory, force_authenticate

from rest_framework.exceptions import ValidationError

from general.models import (
    GenCuentaBanco,
    GenCuentaBancoTipo,
    GenDocumento,
    GenDocumentoClase,
    GenDocumentoDetalle,
    GenDocumentoPago,
    GenDocumentoTipo,
    GenImpuesto,
    GenItem,
    GenItemImpuesto,
    GenSede,
)
from general.serializers import GenDocumentoCrearSerializer
from general.serializers.item import GenItemImpuestoSerializer
from general.servicios import documento as documento_servicio
from general.servicios.factura_electronica import CAJERO_POS, _cajero_pos
from seguridad.models import SegUsuario
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad
from venta.models import VenCaja, VenTurno
from venta.views import (
    VenCajaViewSet,
    VenInformeViewSet,
    VenProcesoViewSet,
    VenTurnoDetalleViewSet,
    VenTurnoViewSet,
    VenUtilidadViewSet,
)


class _CajaViewSinPermisos(VenCajaViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class VenCajaTests(TenantTestCase):
    """CRUD de cajas más lista, exportar, importar y seleccionar."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test caja'
        tenant.celular = '+573000000000'
        tenant.correo = 'caja@test.com'

    def setUp(self):
        self.factory = APIRequestFactory()
        self.norte = GenSede.objects.create(nombre='Norte')
        self.sur = GenSede.objects.create(nombre='Sur')
        self.caja1 = VenCaja.objects.create(nombre='Caja 1', placa='PL-1', sede=self.norte)
        self.caja2 = VenCaja.objects.create(nombre='Caja 2', sede=self.sur)
        self.inactiva = VenCaja.objects.create(nombre='Caja vieja', sede=self.norte, estado_activo=False)

    def _llamar(self, metodo, accion, url, datos=None, formato='json', **kwargs):
        vista = _CajaViewSinPermisos.as_view({metodo: accion})
        peticion = getattr(self.factory, metodo)(url, datos, format=formato)
        force_authenticate(peticion, user=SegUsuario(id=1))
        return vista(peticion, **kwargs)

    # ---- CRUD ----

    def test_crear_queda_activa_por_defecto(self):
        respuesta = self._llamar('post', 'create', '/venta/caja/', {
            'nombre': 'Caja 3', 'placa': 'PL-3', 'ubicacion': 'Entrada', 'tipo': 'Registradora',
            'sede': self.norte.id,
        })

        self.assertEqual(respuesta.status_code, 201, respuesta.data)
        self.assertIs(respuesta.data['estado_activo'], True)
        self.assertEqual(respuesta.data['sede_nombre'], 'Norte')

    def test_crear_sin_sede_da_400(self):
        respuesta = self._llamar('post', 'create', '/venta/caja/', {'nombre': 'Caja 3'})

        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('detail', respuesta.data)

    def test_actualizar(self):
        respuesta = self._llamar(
            'patch', 'partial_update', f'/venta/caja/{self.caja1.id}/',
            {'estado_activo': False}, pk=self.caja1.id,
        )

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.caja1.refresh_from_db()
        self.assertIs(self.caja1.estado_activo, False)

    def test_eliminar(self):
        respuesta = self._llamar('delete', 'destroy', f'/venta/caja/{self.caja2.id}/', pk=self.caja2.id)

        self.assertEqual(respuesta.status_code, 204)
        self.assertFalse(VenCaja.objects.filter(id=self.caja2.id).exists())

    def test_eliminar_con_documentos_da_400(self):
        tipo = GenDocumentoTipo.objects.create(
            id=24, nombre='POS',
            documento_clase=GenDocumentoClase.objects.create(id=105, nombre='Factura POS'),
        )
        GenDocumento.objects.create(documento_tipo=tipo, fecha=date(2026, 11, 1), caja=self.caja1)

        respuesta = self._llamar('delete', 'destroy', f'/venta/caja/{self.caja1.id}/', pk=self.caja1.id)

        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('detail', respuesta.data)
        self.assertTrue(VenCaja.objects.filter(id=self.caja1.id).exists())

    # ---- lista ----

    def test_lista_filtra_por_sede(self):
        respuesta = self._llamar('post', 'lista', '/venta/caja/lista/', {
            'filtros': [{'propiedad': 'sede_id', 'operador': '=', 'valor': self.norte.id}],
        })

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertEqual(
            sorted(c['nombre'] for c in respuesta.data['results']), ['Caja 1', 'Caja vieja'],
        )

    # ---- seleccionar ----

    def test_seleccionar_solo_trae_activas(self):
        respuesta = self._llamar('get', 'seleccionar', '/venta/caja/seleccionar/')

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual([c['nombre'] for c in respuesta.data['results']], ['Caja 1', 'Caja 2'])

    def test_seleccionar_filtra_por_sede_y_busqueda(self):
        respuesta = self._llamar('get', 'seleccionar', '/venta/caja/seleccionar/', {'sede_id': self.sur.id})
        self.assertEqual([c['nombre'] for c in respuesta.data['results']], ['Caja 2'])

        respuesta = self._llamar('get', 'seleccionar', '/venta/caja/seleccionar/', {'search': 'pl-1'})
        self.assertEqual([c['nombre'] for c in respuesta.data['results']], ['Caja 1'])

    def test_seleccionar_con_sede_invalida_da_400(self):
        respuesta = self._llamar('get', 'seleccionar', '/venta/caja/seleccionar/', {'sede_id': 'x'})

        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('detail', respuesta.data)

    # ---- exportar ----

    def test_exportar(self):
        respuesta = self._llamar('post', 'excel', '/venta/caja/excel/', {})

        self.assertEqual(respuesta.status_code, 200)
        ws = load_workbook(BytesIO(respuesta.content)).active
        filas = [[c.value for c in fila] for fila in ws.iter_rows()]
        self.assertEqual(filas[0], ['ID', 'Nombre', 'Placa', 'Ubicación', 'Tipo', 'Activo', 'Sede', 'Sede nombre'])
        self.assertEqual(len(filas), 4)

    # ---- importar ----

    def _archivo(self, filas):
        wb = Workbook()
        ws = wb.active
        ws.append(['Nombre *', 'Placa', 'Ubicación', 'Tipo', 'Sede (ID) *'])
        for fila in filas:
            ws.append(fila)
        buf = BytesIO()
        wb.save(buf)
        return SimpleUploadedFile(
            'cajas.xlsx', buf.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

    def _importar(self, filas):
        return self._llamar(
            'post', 'importar', '/venta/caja/importar/', {'archivo': self._archivo(filas)}, formato='multipart',
        )

    def test_importar_crea_las_cajas_activas(self):
        respuesta = self._importar([
            ['Caja 3', 'PL-3', 'Entrada', 'Registradora', self.norte.id],
            ['Caja 1', None, None, None, self.sur.id],  # mismo nombre, otra sede: vale
        ])

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertEqual(respuesta.data['creados'], 2)
        nueva = VenCaja.objects.get(nombre='Caja 3')
        self.assertEqual((nueva.placa, nueva.sede_id, nueva.estado_activo), ('PL-3', self.norte.id, True))

    def test_importar_rechaza_repetidas_y_sede_inexistente(self):
        respuesta = self._importar([
            ['Caja 1', None, None, None, self.norte.id],  # ya existe en Norte
            ['Caja 4', None, None, None, 999999],
        ])

        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('detail', respuesta.data)
        self.assertFalse(VenCaja.objects.filter(nombre='Caja 4').exists())

    def test_importar_ejemplo(self):
        respuesta = self._llamar('get', 'importar_ejemplo', '/venta/caja/importar-ejemplo/')

        self.assertEqual(respuesta.status_code, 200)
        ws = load_workbook(BytesIO(respuesta.content)).active
        self.assertEqual(
            [c.value for c in next(ws.iter_rows())],
            ['Nombre *', 'Placa', 'Ubicación', 'Tipo', 'Sede (ID) *'],
        )


class _TurnoViewSinPermisos(VenTurnoViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _TurnoDetalleViewSinPermisos(VenTurnoDetalleViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class VenTurnoTests(TenantTestCase):
    """Abrir, facturar en el turno, resumen y cierre con arqueo."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test turno'
        tenant.celular = '+573000000000'
        tenant.correo = 'turno@test.com'

    def setUp(self):
        self.factory = APIRequestFactory()
        self.cajero = SegUsuario.objects.create(
            email='cajero@ejemplo.com', nombre_corto='Ana Cajera', is_active=True, is_verified=True,
        )
        self.otro = SegUsuario.objects.create(email='otro@ejemplo.com', is_active=True, is_verified=True)
        sede = GenSede.objects.create(nombre='Norte')
        self.caja = VenCaja.objects.create(nombre='Caja 1', sede=sede)
        self.caja2 = VenCaja.objects.create(nombre='Caja 2', sede=sede)
        tipo_cuenta = GenCuentaBancoTipo.objects.create(nombre='Caja')
        self.efectivo = GenCuentaBanco.objects.create(nombre='Efectivo', cuenta_banco_tipo=tipo_cuenta)
        self.datafono = GenCuentaBanco.objects.create(nombre='Datáfono', cuenta_banco_tipo=tipo_cuenta)
        # `operacion` como en el catálogo: el resumen y el arqueo suman con el signo del tipo.
        self.tipo_pos = GenDocumentoTipo.objects.create(
            id=27, nombre='POS', operacion=1,
            documento_clase=GenDocumentoClase.objects.create(id=105, nombre='Factura POS'),
        )
        self.tipo_factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA VENTA', operacion=1,
            documento_clase=GenDocumentoClase.objects.create(id=100, nombre='Factura venta'),
        )

    def _llamar(self, metodo, accion, url, datos=None, usuario=None, **kwargs):
        vista = _TurnoViewSinPermisos.as_view({metodo: accion})
        peticion = getattr(self.factory, metodo)(url, datos, format='json')
        force_authenticate(peticion, user=usuario or self.cajero)
        return vista(peticion, **kwargs)

    def _abrir(self, caja=None, base=0, cuenta_banco=None, usuario=None):
        datos = {'caja': (caja or self.caja).id, 'base': base}
        if cuenta_banco is not None:
            datos['cuenta_banco'] = cuenta_banco.id
        return self._llamar('post', 'abrir', '/venta/turno/abrir/', datos, usuario=usuario)

    def _turno(self, base=Decimal('100000')):
        respuesta = self._abrir(base=base, cuenta_banco=self.efectivo)
        self.assertEqual(respuesta.status_code, 201, respuesta.data)
        return VenTurno.objects.get(pk=respuesta.data['id'])

    def _factura(self, turno, total, pagos=(), **campos):
        documento = GenDocumento.objects.create(
            documento_tipo=self.tipo_pos, fecha=date(2026, 11, 4), turno=turno, caja=turno.caja,
            total=Decimal(total), **{'estado_aprobado': True, **campos},
        )
        for cuenta_banco, valor, *anulado in pagos:
            GenDocumentoPago.objects.create(
                documento=documento, cuenta_banco=cuenta_banco, pago=Decimal(valor),
                estado_anulado=bool(anulado),
            )
        return documento

    def _crear_documento(self, datos, usuario=None):
        serializer = GenDocumentoCrearSerializer(
            data={'fecha': '2026-11-04', **datos},
            context={'request': SimpleNamespace(user=usuario or self.cajero)},
        )
        if not serializer.is_valid():
            return serializer.errors
        return serializer.save()

    # ---- abrir ----

    def test_abrir(self):
        respuesta = self._abrir(base=50000, cuenta_banco=self.efectivo)

        self.assertEqual(respuesta.status_code, 201, respuesta.data)
        self.assertEqual(respuesta.data['usuario'], self.cajero.email)
        self.assertIs(respuesta.data['estado_cerrado'], False)
        self.assertEqual(Decimal(respuesta.data['base']), Decimal('50000'))

    def test_una_caja_no_tiene_dos_turnos_abiertos(self):
        self._turno()

        respuesta = self._abrir(usuario=self.otro)

        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('ya tiene un turno abierto', respuesta.data['detail'])

    def test_un_cajero_no_tiene_dos_turnos_abiertos(self):
        self._turno()

        respuesta = self._abrir(caja=self.caja2)

        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('detail', respuesta.data)

    def test_la_base_pide_cuenta_bancaria(self):
        respuesta = self._abrir(base=1000)

        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('cuenta bancaria', respuesta.data['detail'])

    def test_no_abre_en_caja_inactiva(self):
        self.caja.estado_activo = False
        self.caja.save()

        respuesta = self._abrir()

        self.assertEqual(respuesta.status_code, 400)

    def test_abierto_devuelve_el_turno_del_usuario(self):
        turno = self._turno()

        self.assertEqual(self._llamar('get', 'abierto', '/venta/turno/abierto/').data['id'], turno.id)
        self.assertEqual(self._llamar('get', 'abierto', '/venta/turno/abierto/', usuario=self.otro).status_code, 404)

    # ---- factura POS en el turno ----

    def test_la_factura_pos_toma_la_caja_del_turno(self):
        turno = self._turno()

        documento = self._crear_documento({'documento_tipo': self.tipo_pos.id, 'turno': turno.id})

        self.assertIsInstance(documento, GenDocumento, documento)
        self.assertEqual((documento.turno_id, documento.caja_id), (turno.id, self.caja.id))

    def test_la_factura_pos_sin_turno_no_se_crea(self):
        errores = self._crear_documento({'documento_tipo': self.tipo_pos.id})

        self.assertIn('turno', errores)

    def test_la_factura_pos_no_entra_en_turno_de_otro_cajero(self):
        turno = self._turno()

        errores = self._crear_documento({'documento_tipo': self.tipo_pos.id, 'turno': turno.id}, usuario=self.otro)

        self.assertIn('otro cajero', str(errores['turno']))

    def test_la_factura_pos_no_entra_en_turno_cerrado(self):
        turno = self._turno(base=0)
        self._llamar('post', 'cerrar', '/venta/turno/cerrar/', {'id': turno.id, 'contados': []})

        errores = self._crear_documento({'documento_tipo': self.tipo_pos.id, 'turno': turno.id})

        self.assertIn('cerrado', str(errores['turno']))

    def test_otro_documento_no_lleva_turno(self):
        turno = self._turno()

        errores = self._crear_documento({'documento_tipo': self.tipo_factura.id, 'turno': turno.id})

        self.assertIn('Solo los documentos POS', str(errores['turno']))

    # ---- resumen y cierre ----

    def _escenario(self):
        """Base 100.000 en efectivo; 50.000 en efectivo y 30.000 en datáfono vendidos."""
        turno = self._turno()
        self._factura(turno, '50000', [(self.efectivo, '50000')])
        self._factura(turno, '40000', [(self.datafono, '30000'), (self.efectivo, '10000', 'anulado')])
        # Una factura anulada no cuenta, ni sus pagos.
        self._factura(turno, '7000', [(self.efectivo, '7000')], estado_anulado=True)
        return turno

    def test_resumen_del_turno_abierto(self):
        turno = self._escenario()

        datos = self._llamar('get', 'resumen', f'/venta/turno/{turno.id}/resumen/', pk=turno.id).data

        self.assertEqual(Decimal(datos['total_venta']), Decimal('90000'))
        self.assertEqual(datos['cantidad_documentos'], 2)
        self.assertEqual(
            {c['cuenta_banco_nombre']: Decimal(c['esperado']) for c in datos['cuentas']},
            {'Efectivo': Decimal('150000'), 'Datáfono': Decimal('30000')},
        )

    def test_cerrar_guarda_el_arqueo(self):
        turno = self._escenario()

        respuesta = self._llamar('post', 'cerrar', '/venta/turno/cerrar/', {
            'id': turno.id,
            'contados': [
                {'cuenta_banco': self.efectivo.id, 'valor': '149000'},
                {'cuenta_banco': self.datafono.id, 'valor': '30000'},
            ],
            'comentario': 'Faltan mil',
        })

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertIs(respuesta.data['estado_cerrado'], True)
        self.assertEqual(Decimal(respuesta.data['total_venta']), Decimal('90000'))
        self.assertEqual(respuesta.data['cantidad_documentos'], 2)
        self.assertEqual(
            {d['cuenta_banco_nombre']: (Decimal(d['esperado']), Decimal(d['diferencia']))
             for d in respuesta.data['detalles']},
            {'Efectivo': (Decimal('150000'), Decimal('-1000')), 'Datáfono': (Decimal('30000'), Decimal('0'))},
        )

    def test_el_arqueo_se_lee_por_turno_y_por_id(self):
        turno = self._escenario()
        self._llamar('post', 'cerrar', '/venta/turno/cerrar/', {
            'id': turno.id,
            'contados': [
                {'cuenta_banco': self.efectivo.id, 'valor': '149000'},
                {'cuenta_banco': self.datafono.id, 'valor': '30000'},
            ],
        })
        otro = self._turno(base=0)
        self._llamar('post', 'cerrar', '/venta/turno/cerrar/', {'id': otro.id, 'contados': []})

        peticion = self.factory.get('/venta/turno-detalle/', {'turno_id': turno.id})
        lista = _TurnoDetalleViewSinPermisos.as_view({'get': 'list'})(peticion)

        self.assertEqual(lista.status_code, 200)
        filas = {f['cuenta_banco_nombre']: f for f in lista.data['results']}
        self.assertEqual(set(filas), {'Efectivo', 'Datáfono'})
        self.assertEqual({f['turno'] for f in filas.values()}, {turno.id})
        self.assertEqual(Decimal(filas['Efectivo']['diferencia']), Decimal('-1000'))

        efectivo_id = filas['Efectivo']['id']
        detalle = _TurnoDetalleViewSinPermisos.as_view({'get': 'retrieve'})(
            self.factory.get(f'/venta/turno-detalle/{efectivo_id}/'), pk=efectivo_id,
        )
        self.assertEqual(detalle.status_code, 200)
        self.assertEqual(Decimal(detalle.data['contado']), Decimal('149000'))

    def test_el_arqueo_es_de_solo_lectura(self):
        from django.urls import resolve

        for ruta in ('/venta/turno-detalle/', '/venta/turno-detalle/1/'):
            with self.subTest(ruta=ruta):
                metodos = set(resolve(ruta, urlconf='torioapp.urls_tenant').func.actions)
                self.assertFalse(metodos & {'post', 'put', 'patch', 'delete'})

    def test_cerrar_pide_toda_cuenta_con_algo_esperado(self):
        turno = self._escenario()

        respuesta = self._llamar('post', 'cerrar', '/venta/turno/cerrar/', {
            'id': turno.id, 'contados': [{'cuenta_banco': self.efectivo.id, 'valor': '150000'}],
        })

        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('Datáfono', respuesta.data['detail'])

    def test_no_cierra_con_facturas_sin_aprobar(self):
        turno = self._turno(base=0)
        self._factura(turno, '1000', estado_aprobado=False)

        respuesta = self._llamar('post', 'cerrar', '/venta/turno/cerrar/', {'id': turno.id, 'contados': []})

        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('sin aprobar', respuesta.data['detail'])

    def test_no_cierra_dos_veces(self):
        turno = self._turno(base=0)
        self._llamar('post', 'cerrar', '/venta/turno/cerrar/', {'id': turno.id, 'contados': []})

        respuesta = self._llamar('post', 'cerrar', '/venta/turno/cerrar/', {'id': turno.id, 'contados': []})

        self.assertEqual(respuesta.status_code, 400)

    def test_cerrado_la_caja_puede_abrir_otro_turno(self):
        turno = self._turno(base=0)
        self._llamar('post', 'cerrar', '/venta/turno/cerrar/', {'id': turno.id, 'contados': []})

        self.assertEqual(self._abrir(usuario=self.otro).status_code, 201)

    def test_no_se_desaprueba_una_factura_de_turno_cerrado(self):
        turno = self._turno(base=0)
        documento = self._factura(turno, '1000')
        self._llamar('post', 'cerrar', '/venta/turno/cerrar/', {'id': turno.id, 'contados': []})

        with self.assertRaisesMessage(ValidationError, 'turno cerrado'):
            documento_servicio.desaprobar(documento.id)

    # ---- cajero del bloque POS ----

    def test_el_cajero_del_bloque_pos_es_el_del_turno(self):
        turno = self._turno(base=0)
        documento = self._factura(turno, '1000')
        sin_turno = GenDocumento.objects.create(documento_tipo=self.tipo_pos, fecha=date(2026, 11, 4))

        self.assertEqual(_cajero_pos(documento), 'Ana Cajera')
        self.assertEqual(_cajero_pos(sin_turno), CAJERO_POS)

    # ---- imprimir ----

    def _imprimir(self, turno):
        return self._llamar('get', 'imprimir', f'/venta/turno/{turno.id}/imprimir/', pk=turno.id)

    def test_imprimir_el_cierre(self):
        turno = self._escenario()
        self._llamar('post', 'cerrar', '/venta/turno/cerrar/', {
            'id': turno.id,
            'contados': [
                {'cuenta_banco': self.efectivo.id, 'valor': '149000'},
                {'cuenta_banco': self.datafono.id, 'valor': '30000'},
            ],
            'comentario': 'Faltan mil',
        })

        respuesta = self._imprimir(turno)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta['Content-Type'], 'application/pdf')
        self.assertIn(f'cierre_turno_{turno.id}.pdf', respuesta['Content-Disposition'])
        self.assertTrue(respuesta.content.startswith(b'%PDF'))

    def test_imprimir_un_turno_abierto_es_precierre(self):
        turno = self._escenario()

        respuesta = self._imprimir(turno)

        self.assertEqual(respuesta.status_code, 200)
        self.assertIn(f'precierre_turno_{turno.id}.pdf', respuesta['Content-Disposition'])

    def test_imprimir_un_turno_sin_ventas(self):
        turno = self._turno(base=0)
        self._llamar('post', 'cerrar', '/venta/turno/cerrar/', {'id': turno.id, 'contados': []})

        self.assertEqual(self._imprimir(turno).status_code, 200)


# --------------------------------------------------------------------------- #
# Informes, utilidades y procesos de venta: una ruta por cada uno, con su permiso
# --------------------------------------------------------------------------- #

class _InformeViewSinPermisos(VenInformeViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _UtilidadViewSinPermisos(VenUtilidadViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _ProcesoViewSinPermisos(VenProcesoViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _VentaRutasBase(TenantTestCase):
    """Tipos de venta (grupo 1) y de compra (grupo 3) para ver qué entra y qué no."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test venta rutas'
        tenant.celular = '+573000000000'
        tenant.correo = 'rutas@test.com'

    def setUp(self):
        self.factory = APIRequestFactory()
        clase_factura = GenDocumentoClase.objects.create(id=100, nombre='Factura venta', grupo=1)
        clase_nota = GenDocumentoClase.objects.create(id=101, nombre='Nota credito venta', grupo=1)
        clase_remision = GenDocumentoClase.objects.create(id=107, nombre='Remision', grupo=1)
        clase_pedido = GenDocumentoClase.objects.create(id=110, nombre='Pedido servicio', grupo=1)
        clase_compra = GenDocumentoClase.objects.create(id=300, nombre='Compra', grupo=3)
        self.factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', venta=True, electronico=True, operacion=1, documento_clase=clase_factura,
        )
        self.factura_no_electronica = GenDocumentoTipo.objects.create(
            id=3, nombre='CUENTA COBRO', venta=True, operacion=1, documento_clase=clase_factura,
        )
        self.nota = GenDocumentoTipo.objects.create(
            id=2, nombre='NOTA CREDITO', venta=True, electronico=True, operacion=-1, documento_clase=clase_nota,
        )
        self.remision = GenDocumentoTipo.objects.create(
            id=29, nombre='REMISION', venta=True, operacion=0, documento_clase=clase_remision,
        )
        self.pedido = GenDocumentoTipo.objects.create(
            id=35, nombre='PEDIDO SERVICIO', venta=True, operacion=0, documento_clase=clase_pedido,
        )
        self.pedido_cliente = GenDocumentoTipo.objects.create(
            id=26, nombre='PEDIDO CLIENTE', venta=True, operacion=0,
            documento_clase=GenDocumentoClase.objects.create(id=106, nombre='Pedido cliente', grupo=1),
        )
        self.compra = GenDocumentoTipo.objects.create(
            id=5, nombre='COMPRA', compra=True, electronico=True, operacion=-1, documento_clase=clase_compra,
        )

    def _documento(self, tipo, **overrides):
        datos = {'documento_tipo': tipo, 'fecha': date(2026, 12, 1), 'estado_aprobado': True}
        datos.update(overrides)
        return GenDocumento.objects.create(**datos)

    def _detalle(self, documento, total='1000', **overrides):
        return GenDocumentoDetalle.objects.create(documento=documento, total=Decimal(total), **overrides)

    def _llamar(self, vista_cls, accion, datos=None):
        vista = vista_cls.as_view({'post': accion})
        peticion = self.factory.post('/venta/x/', datos or {}, format='json')
        force_authenticate(peticion, user=SegUsuario(id=1))
        return vista(peticion)

    @staticmethod
    def _ids(respuesta):
        return sorted(fila['id'] for fila in respuesta.data['results'])


class VenInformeTests(_VentaRutasBase):
    """`/venta/informe/venta-item/` y `/venta/informe/pendiente-facturar/`."""

    def test_exige_el_permiso_de_cada_informe(self):
        self.assertEqual(
            VenInformeViewSet.permission_classes,
            [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad],
        )
        self.assertEqual(VenInformeViewSet.permisos_seguridad, {
            'venta_item': ('venta', 'I', 'venta_item'),
            'pendiente_facturar': ('venta', 'I', 'pendiente_facturar'),
        })

    def test_venta_item_solo_lineas_de_venta_aprobadas_y_vigentes(self):
        entra = self._detalle(self._documento(self.factura))
        self._detalle(self._documento(self.factura, estado_aprobado=False))
        self._detalle(self._documento(self.factura, estado_anulado=True))
        self._detalle(self._documento(self.remision))  # operación cero: no es la venta
        self._detalle(self._documento(self.compra))

        respuesta = self._llamar(_InformeViewSinPermisos, 'venta_item')

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertEqual(self._ids(respuesta), [entra.id])

    def test_venta_item_aplica_los_filtros_del_body(self):
        primera = self._detalle(self._documento(self.factura, contacto=None, numero=1))
        self._detalle(self._documento(self.factura, numero=2))

        respuesta = self._llamar(_InformeViewSinPermisos, 'venta_item', {
            'filtros': [{'propiedad': 'documento__numero', 'operador': '=', 'valor': 1}],
        })

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertEqual(self._ids(respuesta), [primera.id])

    def test_pendiente_facturar_se_controla_por_cantidades(self):
        def linea(documento, pendiente, **overrides):
            return self._detalle(
                documento, cantidad=Decimal('10'), cantidad_afectada=Decimal('10') - pendiente,
                cantidad_pendiente=pendiente, **overrides,
            )

        parcial = linea(self._documento(self.pedido_cliente), Decimal('4'))
        # Sin valor pendiente, pero con unidades: también sale.
        sin_valor = linea(self._documento(self.pedido_cliente), Decimal('1'), afectado=Decimal('1000'))
        remision = linea(self._documento(self.remision), Decimal('3'))
        linea(self._documento(self.remision), Decimal('0'))
        linea(self._documento(self.pedido_cliente), Decimal('0'))  # con valor, sin unidades
        linea(self._documento(self.pedido_cliente, estado_aprobado=False), Decimal('10'))
        linea(self._documento(self.pedido_cliente, estado_anulado=True), Decimal('10'))
        linea(self._documento(self.pedido), Decimal('10'))  # pedido servicio
        linea(self._documento(self.factura), Decimal('10'))

        respuesta = self._llamar(_InformeViewSinPermisos, 'pendiente_facturar')

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertEqual(self._ids(respuesta), [parcial.id, sin_valor.id, remision.id])
        fila = next(f for f in respuesta.data['results'] if f['id'] == parcial.id)
        self.assertEqual(Decimal(fila['cantidad_afectada']), Decimal('6'))
        self.assertEqual(Decimal(fila['cantidad_pendiente']), Decimal('4'))

    def test_pendiente_facturar_trae_lo_que_la_linea_necesita_en_la_factura(self):
        item = GenItem.objects.create(nombre='Con lote', producto=True, maneja_lote=True)
        iva = GenImpuesto.objects.create(nombre='IVA', nombre_extendido='IVA venta', venta=True, compra=False)
        de_compra = GenImpuesto.objects.create(
            nombre='RTE', nombre_extendido='Retención compra', venta=False, compra=True,
        )
        for impuesto in (iva, de_compra):
            GenItemImpuesto.objects.create(item=item, impuesto=impuesto)
        pendiente = {'cantidad': Decimal('2'), 'cantidad_pendiente': Decimal('2')}
        con_item = self._detalle(
            self._documento(self.pedido_cliente), item=item, porcentaje_descuento=Decimal('10'), **pendiente,
        )
        sin_item = self._detalle(self._documento(self.remision), **pendiente)

        respuesta = self._llamar(_InformeViewSinPermisos, 'pendiente_facturar')

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        filas = {fila['id']: fila for fila in respuesta.data['results']}
        fila = filas[con_item.id]
        self.assertEqual(Decimal(fila['porcentaje_descuento']), Decimal('10'))
        self.assertIs(fila['item_maneja_lote'], True)
        # Solo los de venta, con la misma forma que `documento-detalle/pendiente/`.
        esperados = GenItemImpuesto.objects.filter(item=item, impuesto=iva)
        self.assertEqual(fila['impuestos'], GenItemImpuestoSerializer(esperados, many=True).data)
        self.assertEqual(filas[sin_item.id]['impuestos'], [])

    def test_con_excel_responde_el_xlsx_con_el_titulo(self):
        self._detalle(self._documento(self.factura))
        self._detalle(self._documento(self.compra))
        casos = {'venta_item': 'Ventas por ítem', 'pendiente_facturar': 'Pendiente por facturar'}
        for accion, titulo in casos.items():
            with self.subTest(accion=accion):
                respuesta = self._llamar(_InformeViewSinPermisos, accion, {'excel': True})

                self.assertEqual(respuesta.status_code, 200)
                self.assertIn('spreadsheetml', respuesta['Content-Type'])
                hoja = load_workbook(BytesIO(respuesta.content)).active
                self.assertEqual(hoja['A1'].value, titulo)

    def test_excel_que_no_es_booleano_da_400(self):
        for valor in ('si', 1, None):
            with self.subTest(valor=valor):
                respuesta = self._llamar(_InformeViewSinPermisos, 'venta_item', {'excel': valor})

                self.assertEqual(respuesta.status_code, 400)
                self.assertIn('excel', respuesta.data['detail'])


class VenUtilidadEmitirElectronicoTests(_VentaRutasBase):
    """`/venta/utilidad/emitir-electronico/` y su `emitir/`."""

    def test_exige_el_permiso_de_la_utilidad_en_las_dos_rutas(self):
        permiso = ('venta', 'U', 'emitir_electronico')
        self.assertEqual(
            VenUtilidadViewSet.permission_classes,
            [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad],
        )
        self.assertEqual(VenUtilidadViewSet.permisos_seguridad, {
            'emitir_electronico': permiso, 'emitir_electronico_emitir': permiso,
        })

    def test_lista_lo_que_falta_emitir_de_venta(self):
        entra = self._documento(self.factura)
        nota = self._documento(self.nota)
        self._documento(self.factura, estado_aprobado=False)
        self._documento(self.factura, estado_anulado=True)  # sigue aprobado: no debe salir
        self._documento(self.factura, estado_electronico=True)
        self._documento(self.factura, estado_electronico_descartado=True)
        self._documento(self.factura_no_electronica)
        self._documento(self.compra)

        respuesta = self._llamar(_UtilidadViewSinPermisos, 'emitir_electronico')

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertEqual(self._ids(respuesta), sorted([entra.id, nota.id]))

    def test_la_lista_aplica_los_filtros_del_body_sobre_la_base(self):
        factura = self._documento(self.factura)
        self._documento(self.nota)

        respuesta = self._llamar(_UtilidadViewSinPermisos, 'emitir_electronico', {
            'filtros': [{'propiedad': 'documento_tipo_id', 'operador': '=', 'valor': self.factura.id}],
        })

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertEqual(self._ids(respuesta), [factura.id])

    @patch('general.views.modulo.factura_electronica_servicio.emitir')
    def test_emitir_documentos_de_venta_responde_lo_del_servicio(self, emitir):
        factura = self._documento(self.factura)
        nota = self._documento(self.nota)
        emitir.return_value = {'emitidos': [factura.id], 'con_error': [nota.id]}

        respuesta = self._llamar(_UtilidadViewSinPermisos, 'emitir_electronico_emitir', {
            'ids': [factura.id, nota.id],
        })

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertEqual(respuesta.data, {'emitidos': [factura.id], 'con_error': [nota.id]})
        emitir.assert_called_once_with([factura.id, nota.id])

    @patch('general.views.modulo.factura_electronica_servicio.emitir')
    def test_un_documento_de_otro_modulo_rechaza_todo_el_lote(self, emitir):
        factura = self._documento(self.factura)
        compra = self._documento(self.compra)

        respuesta = self._llamar(_UtilidadViewSinPermisos, 'emitir_electronico_emitir', {
            'ids': [factura.id, compra.id],
        })

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(respuesta.data['detail'], f'No son documentos de venta: {compra.id}.')
        emitir.assert_not_called()

    @patch('general.views.modulo.factura_electronica_servicio.emitir')
    def test_emitir_sin_ids_da_400(self, emitir):
        for cuerpo in ({}, {'ids': []}):
            with self.subTest(cuerpo=cuerpo):
                respuesta = self._llamar(_UtilidadViewSinPermisos, 'emitir_electronico_emitir', cuerpo)

                self.assertEqual(respuesta.status_code, 400)
                self.assertIn('detail', respuesta.data)
        emitir.assert_not_called()


class VenProcesoRegenerarAfectadoTests(_VentaRutasBase):
    """`/venta/proceso/regenerar-afectado/`."""

    def test_exige_el_permiso_del_proceso(self):
        self.assertEqual(
            VenProcesoViewSet.permission_classes,
            [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad],
        )
        self.assertEqual(VenProcesoViewSet.permisos_seguridad, {
            'regenerar_afectado': ('venta', 'P', 'regenerar_afectado'),
        })

    def _descuadrar(self, detalle, afectado):
        GenDocumentoDetalle.objects.filter(pk=detalle.pk).update(afectado=Decimal(afectado), pendiente=Decimal('0'))

    def test_suma_solo_lo_de_documentos_aprobados_y_no_anulados(self):
        linea = self._detalle(self._documento(self.factura))
        self._detalle(self._documento(self.nota), total='300', documento_detalle_afectado=linea)
        self._detalle(self._documento(self.nota), total='100', documento_detalle_afectado=linea)
        self._detalle(  # borrador: al aprobar todavía no descuenta
            self._documento(self.nota, estado_aprobado=False), total='200', documento_detalle_afectado=linea,
        )
        self._detalle(
            self._documento(self.nota, estado_anulado=True), total='50', documento_detalle_afectado=linea,
        )
        self._descuadrar(linea, '999')

        respuesta = self._llamar(_ProcesoViewSinPermisos, 'regenerar_afectado')

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        linea.refresh_from_db()
        self.assertEqual(linea.afectado, Decimal('400'))
        self.assertEqual(linea.pendiente, Decimal('600'))

    def test_una_linea_sin_afectaciones_vuelve_a_su_total(self):
        linea = self._detalle(self._documento(self.pedido))
        self._descuadrar(linea, '700')

        self._llamar(_ProcesoViewSinPermisos, 'regenerar_afectado')

        linea.refresh_from_db()
        self.assertEqual(linea.afectado, Decimal('0'))
        self.assertEqual(linea.pendiente, Decimal('1000'))

    def test_no_toca_las_lineas_de_otros_modulos(self):
        compra = self._detalle(self._documento(self.compra))
        self._descuadrar(compra, '700')
        venta = self._detalle(self._documento(self.factura))

        respuesta = self._llamar(_ProcesoViewSinPermisos, 'regenerar_afectado')

        self.assertEqual(respuesta.data, {'actualizados': 1})
        compra.refresh_from_db()
        self.assertEqual(compra.afectado, Decimal('700'))
        self.assertEqual(compra.pendiente, Decimal('0'))
        venta.refresh_from_db()
        self.assertEqual(venta.pendiente, Decimal('1000'))
