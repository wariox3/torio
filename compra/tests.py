"""
Utilidad y proceso de compra: los de `general/views/modulo.py` sobre el grupo de
compra. La lógica común la prueban también las de venta (`venta/tests.py`); acá
se cuida que cada módulo quede en su grupo y con su permiso.
"""
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django_tenants.test.cases import TenantTestCase
from rest_framework import permissions
from rest_framework.test import APIRequestFactory, force_authenticate

from compra.views import ComProcesoViewSet, ComUtilidadViewSet
from general.models import GenDocumento, GenDocumentoClase, GenDocumentoDetalle, GenDocumentoTipo
from seguridad.models import SegUsuario
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad


class _UtilidadViewSinPermisos(ComUtilidadViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _ProcesoViewSinPermisos(ComProcesoViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _CompraRutasBase(TenantTestCase):

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test compra rutas'
        tenant.celular = '+573000000000'
        tenant.correo = 'compra.rutas@test.com'

    def setUp(self):
        self.factory = APIRequestFactory()
        clase_soporte = GenDocumentoClase.objects.create(
            id=303, nombre='Documento soporte', grupo=GenDocumentoClase.GRUPO_COMPRA,
        )
        clase_ajuste = GenDocumentoClase.objects.create(
            id=304, nombre='Nota ajuste', grupo=GenDocumentoClase.GRUPO_COMPRA,
        )
        clase_compra = GenDocumentoClase.objects.create(
            id=300, nombre='Compra', grupo=GenDocumentoClase.GRUPO_COMPRA,
        )
        clase_factura = GenDocumentoClase.objects.create(
            id=100, nombre='Factura venta', grupo=GenDocumentoClase.GRUPO_VENTA,
        )
        self.soporte = GenDocumentoTipo.objects.create(
            id=11, nombre='DOCUMENTO SOPORTE', compra=True, electronico=True, documento_clase=clase_soporte,
        )
        self.ajuste = GenDocumentoTipo.objects.create(
            id=12, nombre='NOTA AJUSTE', compra=True, electronico=True, documento_clase=clase_ajuste,
        )
        self.compra = GenDocumentoTipo.objects.create(
            id=5, nombre='COMPRA', compra=True, documento_clase=clase_compra,
        )
        self.factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', venta=True, electronico=True, documento_clase=clase_factura,
        )

    def _documento(self, tipo, **overrides):
        datos = {'documento_tipo': tipo, 'fecha': date(2026, 12, 1), 'estado_aprobado': True}
        datos.update(overrides)
        return GenDocumento.objects.create(**datos)

    def _llamar(self, vista_cls, accion, datos=None):
        vista = vista_cls.as_view({'post': accion})
        peticion = self.factory.post('/compra/x/', datos or {}, format='json')
        force_authenticate(peticion, user=SegUsuario(id=1))
        return vista(peticion)


class ComUtilidadEmitirElectronicoTests(_CompraRutasBase):
    """`/compra/utilidad/emitir-electronico/` y su `emitir/`."""

    def test_exige_el_permiso_de_compra_en_las_dos_rutas(self):
        permiso = ('compra', 'U', 'emitir_electronico')
        self.assertEqual(
            ComUtilidadViewSet.permission_classes,
            [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad],
        )
        self.assertEqual(ComUtilidadViewSet.permisos_seguridad, {
            'emitir_electronico': permiso, 'emitir_electronico_emitir': permiso,
        })

    def test_lista_el_soporte_y_la_nota_de_ajuste_por_emitir(self):
        soporte = self._documento(self.soporte)
        ajuste = self._documento(self.ajuste)
        self._documento(self.soporte, estado_anulado=True)
        self._documento(self.soporte, estado_electronico=True)
        self._documento(self.soporte, estado_aprobado=False)
        self._documento(self.compra)  # no es electrónico
        self._documento(self.factura)  # es de venta

        respuesta = self._llamar(_UtilidadViewSinPermisos, 'emitir_electronico')

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertEqual(sorted(f['id'] for f in respuesta.data['results']), sorted([soporte.id, ajuste.id]))

    @patch('general.views.modulo.factura_electronica_servicio.emitir')
    def test_emitir_documentos_de_compra(self, emitir):
        soporte = self._documento(self.soporte)
        emitir.return_value = {'emitidos': [soporte.id], 'con_error': []}

        respuesta = self._llamar(_UtilidadViewSinPermisos, 'emitir_electronico_emitir', {'ids': [soporte.id]})

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        emitir.assert_called_once_with([soporte.id])

    @patch('general.views.modulo.factura_electronica_servicio.emitir')
    def test_una_factura_de_venta_no_se_emite_por_compra(self, emitir):
        soporte = self._documento(self.soporte)
        factura = self._documento(self.factura)

        respuesta = self._llamar(_UtilidadViewSinPermisos, 'emitir_electronico_emitir', {
            'ids': [soporte.id, factura.id],
        })

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(respuesta.data['detail'], f'No son documentos de compra: {factura.id}.')
        emitir.assert_not_called()


class ComProcesoRegenerarAfectadoTests(_CompraRutasBase):
    """`/compra/proceso/regenerar-afectado/`."""

    def test_exige_el_permiso_de_compra(self):
        self.assertEqual(
            ComProcesoViewSet.permission_classes,
            [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad],
        )
        self.assertEqual(ComProcesoViewSet.permisos_seguridad, {
            'regenerar_afectado': ('compra', 'P', 'regenerar_afectado'),
        })

    def test_regenera_las_lineas_de_compra_y_no_las_de_venta(self):
        compra = GenDocumentoDetalle.objects.create(documento=self._documento(self.compra), total=Decimal('1000'))
        GenDocumentoDetalle.objects.create(
            documento=self._documento(self.ajuste), total=Decimal('250'), documento_detalle_afectado=compra,
        )
        GenDocumentoDetalle.objects.create(  # borrador: no descuenta
            documento=self._documento(self.ajuste, estado_aprobado=False), total=Decimal('100'),
            documento_detalle_afectado=compra,
        )
        venta = GenDocumentoDetalle.objects.create(documento=self._documento(self.factura), total=Decimal('500'))
        GenDocumentoDetalle.objects.filter(pk__in=[compra.pk, venta.pk]).update(afectado=Decimal('999'), pendiente=0)

        respuesta = self._llamar(_ProcesoViewSinPermisos, 'regenerar_afectado')

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        compra.refresh_from_db()
        self.assertEqual((compra.afectado, compra.pendiente), (Decimal('250'), Decimal('750')))
        venta.refresh_from_db()
        self.assertEqual((venta.afectado, venta.pendiente), (Decimal('999'), Decimal('0')))
