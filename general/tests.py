import base64
import io
import json
import re
import uuid as uuid_lib
import zipfile
from datetime import date, datetime, time, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal
from unittest import mock

import httpx
from botocore.exceptions import ClientError, ConnectionClosedError
from celery.exceptions import Retry
from django.apps import apps
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django_tenants.test.cases import TenantTestCase
from PIL import Image, ImageDraw
from reportlab.platypus import Paragraph, Spacer
from rest_framework import permissions
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from cartera.views.tarjeta import CarTarjetaViewSet
from compra.views.recepcion import ComRecepcionViewSet
from compra.views.tarjeta import ComTarjetaViewSet
from contabilidad.models import ConCentroCosto, ConComprobante, ConCuenta
from general import tasks as tareas
from general.formatos import (
    FormatoDocumentoCuentaCobro,
    FormatoDocumentoFactura,
    FormatoDocumentoGenerico,
    FormatoDocumentoPos,
    FormatoDocumentoPosElectronico,
    FormatoDocumentoSoporte,
    documento_pos,
)
from general.formatos.documento_factura import URL_CONSULTA_DIAN
from general.models import (
    GenArchivo,
    GenArchivoTipo,
    GenAsesor,
    GenCiudad,
    GenConfiguracion,
    GenConfiguracionUsuario,
    GenContacto,
    GenCuentaBanco,
    GenCuentaBancoTipo,
    GenDocumento,
    GenDocumentoClase,
    GenDocumentoConceptoCorreccion,
    GenDocumentoDetalle,
    GenDocumentoElectronicoError,
    GenDocumentoImpuesto,
    GenDocumentoPago,
    GenDocumentoTipo,
    GenEstado,
    GenFestivo,
    GenFormaPago,
    GenIdentificacion,
    GenImagen,
    GenImpuesto,
    GenImpuestoTipo,
    GenItem,
    GenModelo,
    GenPais,
    GenParametro,
    GenPlazoPago,
    GenPrecio,
    GenPrecioDetalle,
    GenResolucion,
    GenSede,
    GenTipoPersona,
)
from general.serializers import (
    GenAsesorImportarSerializer,
    GenConfiguracionSerializer,
    GenDocumentoCrearSerializer,
    GenDocumentoDetalleImportarSerializer,
    GenDocumentoDetalleSerializer,
    GenDocumentoGenerarRecurrenteSerializer,
    GenDocumentoImportarSerializer,
    GenDocumentoSerializer,
    GenParametroSerializer,
    GenPrecioDetalleImportarSerializer,
)
from general.servicios import archivo as archivo_servicio
from general.servicios import cartera as cartera_servicio
from general.servicios import documento as documento_servicio
from general.servicios import documento_imprimir, factura_electronica, logotipo
from general.servicios import documento_pago as documento_pago_servicio
from general.servicios import imagen as imagen_servicio
from general.servicios import rededoc as rededoc_servicio
from general.servicios import resumen as resumen_servicio
from general.views.archivo import GenArchivoViewSet
from general.views.configuracion import GenConfiguracionViewSet
from general.views.configuracion_usuario import GenConfiguracionUsuarioViewSet
from general.views.documento import GenDocumentoViewSet
from general.views.documento_concepto_correccion import GenDocumentoConceptoCorreccionViewSet
from general.views.documento_detalle import GenDocumentoDetalleViewSet
from general.views.documento_electronico_error import GenDocumentoElectronicoErrorViewSet
from general.views.documento_pago import GenDocumentoPagoViewSet
from general.views.electronico import GenElectronicoViewSet
from general.views.imagen import GenImagenViewSet
from general.views.impuesto import GenImpuestoViewSet
from general.views.item import GenItemViewSet
from general.views.modelo import GenModeloViewSet
from general.views.parametro import GenParametroViewSet
from general.views.precio_detalle import GenPrecioDetalleViewSet
from general.views.resolucion import GenResolucionViewSet
from general.views.tarjeta import (
    CarteraResumenSerializer,
    GenTarjetaViewSet,
    ResumenNegocioRespuestaSerializer,
    ResumenRespuestaSerializer,
)
from inventario.models import InvAlmacen, InvExistencia
from seguridad.models import SegUsuario
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad
from tesoreria.views.tarjeta import TesTarjetaViewSet
from utilidades import backblaze, mime
from utilidades.formatos import EncabezadoEmpresa, datos_empresa
from utilidades.formatos.empresa import LADO_LOGO, SEPARACION_LOGO
from utilidades.formatos.pagina import ANCHO_CONTENIDO
from utilidades.mixins import ImportarExcelMixin
from utilidades.zinc import Zinc
from venta.models import VenCaja
from venta.views.tarjeta import VenTarjetaViewSet


class _ModeloViewSinPermisos(GenModeloViewSet):
    """Variante sin auth ni throttle: el usuario se inyecta con force_authenticate."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _ArchivoViewSinPermisos(GenArchivoViewSet):
    """Misma idea que arriba: acá se prueba la validación, no la membresía."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class GenerarDocumentoTests(TenantTestCase):
    """
    Generación mensual: los detalles del destino se acotan a la ventana del mes y
    los que no se solapan con él no se generan.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        # El origen tiene que ser un contrato de servicio: es el tipo por el que
        # `generar_recurrente` toma el camino de acotar al periodo y recalcular horas.
        self.tipo_origen = GenDocumentoTipo.objects.create(
            id=documento_servicio.DOCUMENTO_TIPO_CONTRATO_SERVICIO, nombre='Contrato',
        )
        self.tipo_destino = GenDocumentoTipo.objects.create(id=900, nombre='Programación')
        self.documento = GenDocumento.objects.create(
            documento_tipo=self.tipo_origen, fecha=date(2026, 1, 1),
        )

    def _detalle(self, fecha_desde, fecha_hasta, documento=None, **overrides):
        datos = {
            'documento': documento or self.documento,
            'fecha_desde': fecha_desde,
            'fecha_hasta': fecha_hasta,
            # Turno diurno de 8h todos los días de la semana por defecto.
            'hora_desde': time(6, 0),
            'hora_hasta': time(14, 0),
            'lunes': True, 'martes': True, 'miercoles': True, 'jueves': True,
            'viernes': True, 'sabado': True, 'domingo': True,
        }
        datos.update(overrides)
        return GenDocumentoDetalle.objects.create(**datos)

    def _generar(self, anio=2026, mes=6, validar_fechas=True):
        return documento_servicio.generar_recurrente(
            documento_ids=list(
                GenDocumento.objects
                .filter(documento_tipo=self.tipo_origen)
                .values_list('id', flat=True)
            ),
            documento_tipo_destino_id=self.tipo_destino.id,
            anio=anio,
            mes=mes,
            validar_fechas=validar_fechas,
        )

    def test_acota_fechas_al_mes(self):
        # Arranca a mitad del mes y termina mucho después: se recorta al fin de mes.
        self._detalle(date(2026, 6, 15), date(2026, 12, 30))

        generados = self._generar()

        self.assertEqual(len(generados), 1)
        detalle = generados[0].documentos_detalles_documento_rel.get()
        self.assertEqual(detalle.fecha_desde, date(2026, 6, 15))
        self.assertEqual(detalle.fecha_hasta, date(2026, 6, 30))

    def test_acota_fecha_desde_anterior_al_mes(self):
        # Empezó antes del periodo: fecha_desde se corre al primer día del mes.
        self._detalle(date(2026, 1, 1), date(2026, 12, 30))

        generados = self._generar()

        detalle = generados[0].documentos_detalles_documento_rel.get()
        self.assertEqual(detalle.fecha_desde, date(2026, 6, 1))
        self.assertEqual(detalle.fecha_hasta, date(2026, 6, 30))

    def test_rango_dentro_del_mes_se_conserva(self):
        self._detalle(date(2026, 6, 10), date(2026, 6, 20))

        generados = self._generar()

        detalle = generados[0].documentos_detalles_documento_rel.get()
        self.assertEqual(detalle.fecha_desde, date(2026, 6, 10))
        self.assertEqual(detalle.fecha_hasta, date(2026, 6, 20))

    def test_no_genera_detalle_que_empieza_despues_del_mes(self):
        # Empieza en julio y se genera junio: no aplica.
        self._detalle(date(2026, 7, 1), date(2026, 12, 30))
        # Uno vigente para que el documento sí se genere.
        self._detalle(date(2026, 6, 1), date(2026, 6, 30))

        generados = self._generar()

        detalles = list(generados[0].documentos_detalles_documento_rel.all())
        self.assertEqual(len(detalles), 1)
        self.assertEqual(detalles[0].fecha_hasta, date(2026, 6, 30))

    def test_no_genera_detalle_que_termino_antes_del_mes(self):
        self._detalle(date(2026, 1, 1), date(2026, 5, 20))
        self._detalle(date(2026, 6, 1), date(2026, 6, 30))

        generados = self._generar()

        detalles = list(generados[0].documentos_detalles_documento_rel.all())
        self.assertEqual(len(detalles), 1)
        self.assertEqual(detalles[0].fecha_desde, date(2026, 6, 1))

    def test_documento_sin_detalles_vigentes_no_se_genera(self):
        self._detalle(date(2026, 7, 1), date(2026, 12, 30))

        with self.assertRaises(ValidationError):
            self._generar()

        self.assertEqual(GenDocumento.objects.filter(documento_tipo=self.tipo_destino).count(), 0)
        # El origen tampoco se toca.
        self.documento.refresh_from_db()
        self.assertEqual(self.documento.fecha, date(2026, 1, 1))

    def test_el_contrato_generado_no_apunta_al_origen(self):
        self._detalle(date(2026, 6, 1), date(2026, 6, 30))

        nuevo = self._generar()[0]

        self.assertIsNone(nuevo.documento_referencia_id)
        detalle = nuevo.documentos_detalles_documento_rel.get()
        self.assertIsNone(detalle.documento_detalle_afectado_id)

    def test_sin_validar_fechas_el_contrato_se_recorta_igual_y_no_avanza(self):
        """
        Sin validar fechas se toma aunque esté fechado después del periodo, pero sus
        detalles se siguen acotando a `anio`/`mes` y su fecha no se mueve.
        """
        self.documento.fecha = date(2026, 8, 1)
        self.documento.save(update_fields=['fecha'])
        self._detalle(date(2026, 1, 1), date(2026, 12, 31))

        generados = self._generar(validar_fechas=False)

        detalle = generados[0].documentos_detalles_documento_rel.get()
        self.assertEqual(detalle.fecha_desde, date(2026, 6, 1))
        self.assertEqual(detalle.fecha_hasta, date(2026, 6, 30))
        self.documento.refresh_from_db()
        self.assertEqual(self.documento.fecha, date(2026, 8, 1))

    def test_detalle_sin_fechas_aborta(self):
        self._detalle(date(2026, 6, 1), date(2026, 6, 30))
        self._detalle(None, None)

        with self.assertRaises(ValidationError):
            self._generar()

        # Transacción revertida: no quedó nada generado.
        self.assertEqual(GenDocumento.objects.filter(documento_tipo=self.tipo_destino).count(), 0)

    def test_detalle_sin_horario_aborta(self):
        self._detalle(date(2026, 6, 1), date(2026, 6, 30), hora_desde=None, hora_hasta=None)

        with self.assertRaises(ValidationError):
            self._generar()

        self.assertEqual(GenDocumento.objects.filter(documento_tipo=self.tipo_destino).count(), 0)

    def test_calcula_horas_diurnas_todo_el_mes(self):
        # Turno 06:00-14:00 (8h diurnas), todos los días marcados, junio = 30 días.
        self._detalle(date(2026, 6, 1), date(2026, 6, 30))

        generados = self._generar()

        detalle = generados[0].documentos_detalles_documento_rel.get()
        self.assertEqual(detalle.dias, 30)
        self.assertEqual(detalle.horas_diurnas, 240)   # 8h × 30
        self.assertEqual(detalle.horas_nocturnas, 0)
        self.assertEqual(detalle.horas, 240)

    def test_calcula_horas_reparte_diurnas_y_nocturnas(self):
        # Turno 18:00-06:00 (12h): 1h diurna [18-19) + 11h nocturnas, cruza medianoche.
        self._detalle(
            date(2026, 6, 1), date(2026, 6, 30),
            hora_desde=time(18, 0), hora_hasta=time(6, 0),
        )

        generados = self._generar()

        detalle = generados[0].documentos_detalles_documento_rel.get()
        self.assertEqual(detalle.dias, 30)
        self.assertEqual(detalle.horas_diurnas, 30)    # 1h × 30
        self.assertEqual(detalle.horas_nocturnas, 330)  # 11h × 30
        self.assertEqual(detalle.horas, 360)

    def test_cuenta_solo_dias_de_semana_marcados(self):
        # Solo lunes marcados. Junio 2026 tiene 5 lunes (1, 8, 15, 22, 29).
        self._detalle(
            date(2026, 6, 1), date(2026, 6, 30),
            lunes=True, martes=False, miercoles=False, jueves=False,
            viernes=False, sabado=False, domingo=False,
        )

        generados = self._generar()

        detalle = generados[0].documentos_detalles_documento_rel.get()
        self.assertEqual(detalle.dias, 5)
        self.assertEqual(detalle.horas_diurnas, 40)    # 8h × 5

    def test_festivo_manda_sobre_dia_de_semana(self):
        # Lunes marcado pero festivo=False: un lunes festivo no cuenta.
        # Junio 2026: los lunes son 1, 8, 15, 22, 29; marcamos el 15 como festivo.
        GenFestivo.objects.create(id=1, fecha=date(2026, 6, 15), nombre='Festivo')
        self._detalle(
            date(2026, 6, 1), date(2026, 6, 30),
            lunes=True, martes=False, miercoles=False, jueves=False,
            viernes=False, sabado=False, domingo=False, festivo=False,
        )

        generados = self._generar()

        detalle = generados[0].documentos_detalles_documento_rel.get()
        # 5 lunes menos el 15 (festivo, no cobrado) = 4.
        self.assertEqual(detalle.dias, 4)

    def test_festivo_cuenta_cuando_flag_activo(self):
        GenFestivo.objects.create(id=1, fecha=date(2026, 6, 15), nombre='Festivo')
        self._detalle(
            date(2026, 6, 1), date(2026, 6, 30),
            lunes=True, martes=False, miercoles=False, jueves=False,
            viernes=False, sabado=False, domingo=False, festivo=True,
        )

        generados = self._generar()

        detalle = generados[0].documentos_detalles_documento_rel.get()
        # 4 lunes ordinarios + el 15 festivo (festivo=True) = 5.
        self.assertEqual(detalle.dias, 5)


class GenerarRecurrenteTests(TenantTestCase):
    """
    `generar_recurrente` por el camino de la factura recurrente (tipos 16 y 32):
    la plantilla se copia entera y solo avanza su fecha. El camino del contrato de servicio
    (tipo 34), que recorta al periodo y recalcula horas, lo cubre
    `GenerarDocumentoTests`.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test recurrente'
        tenant.celular = '0'
        tenant.correo = 'recurrente@test.com'

    def setUp(self):
        self.plazo = GenPlazoPago.objects.create(id=1, nombre='8 días', dias=8)
        self.resolucion = GenResolucion.objects.create(
            numero='18760000001', consecutivo_desde=1, consecutivo_hasta=1000,
            fecha_desde=date(2020, 1, 1), fecha_hasta=date(2030, 12, 31),
        )
        # Todos los tipos de esta clase llevan id explícito. Mezclar ids a mano con
        # ids de la secuencia termina en colisión: la secuencia no se revierte con
        # el rollback de cada test, así que sube hasta chocar con el 16 fijo.
        self.tipo_destino = GenDocumentoTipo.objects.create(
            id=900, nombre='Factura', resolucion=self.resolucion,
        )
        self.impuesto = GenImpuesto.objects.create(
            nombre='IVA', nombre_extendido='IVA 19%', porcentaje=Decimal('19'),
        )
        self.tipo_venta = GenDocumentoTipo.objects.create(id=16, nombre='Venta recurrente')
        self.plantilla = self._plantilla(self.tipo_venta)

    # ------------------------------------------------------------- helpers ----

    def _plantilla(self, tipo, **overrides):
        """Plantilla ya usada: numerada, aprobada y contabilizada."""
        datos = {
            'documento_tipo': tipo,
            'plazo_pago': self.plazo,
            'fecha': date(2020, 1, 1),
            'fecha_contable': date(2020, 1, 1),
            'fecha_vence': date(2020, 1, 31),
            'numero': 999,
            'estado_aprobado': True,
            'estado_contabilizado': True,
        }
        datos.update(overrides)
        documento = GenDocumento.objects.create(**datos)
        for cantidad, precio in [(2, 100), (3, 50)]:
            detalle = GenDocumentoDetalle.objects.create(
                documento=documento, cantidad=cantidad, precio=precio,
                subtotal=Decimal(cantidad * precio), total=Decimal(cantidad * precio),
            )
            GenDocumentoImpuesto.objects.create(
                documento_detalle=detalle, impuesto=self.impuesto,
                base=Decimal(cantidad * precio), porcentaje=Decimal('19'),
                total=Decimal(cantidad * precio) * Decimal('0.19'),
            )
        documento.recalcular_totales()
        documento.save()
        return documento

    def _generar(
        self, documentos=None, tipo_origen=None, anio=2026, mes=9, validar_fechas=True,
    ):
        if documentos is None and tipo_origen is None:
            documentos = [self.plantilla]
        return documento_servicio.generar_recurrente(
            documento_tipo_destino_id=self.tipo_destino.id,
            anio=anio,
            mes=mes,
            validar_fechas=validar_fechas,
            documento_ids=[d.id for d in documentos] if documentos else None,
            documento_tipo_origen_id=tipo_origen.id if tipo_origen else None,
        )

    # --------------------------------------------------------------- copia ----

    def test_copia_los_detalles_y_sus_impuestos(self):
        nuevo = self._generar()[0]

        detalles = list(nuevo.documentos_detalles_documento_rel.order_by('id'))
        self.assertEqual([d.cantidad for d in detalles], [Decimal(2), Decimal(3)])
        self.assertEqual([d.precio for d in detalles], [Decimal(100), Decimal(50)])
        self.assertEqual(
            GenDocumentoImpuesto.objects.filter(documento_detalle__in=detalles).count(), 2,
        )
        self.assertEqual(nuevo.total, self.plantilla.total)

    def test_conserva_el_orden_de_los_detalles(self):
        """
        `GenDocumentoDetalle.Meta.ordering` es `-id`: sin ordenar explícitamente,
        el documento nuevo saldría con las líneas al revés que la plantilla.
        """
        nuevo = self._generar()[0]

        origen = [d.cantidad for d in self.plantilla.documentos_detalles_documento_rel.order_by('id')]
        copia = [d.cantidad for d in nuevo.documentos_detalles_documento_rel.order_by('id')]
        self.assertEqual(copia, origen)

    def test_el_clon_nace_sin_numerar_ni_aprobar(self):
        """
        Lo que separa esto de un `__dict__.copy()`: el consecutivo y los estados
        son del documento que ya se emitió, no de la copia.
        """
        nuevo = self._generar()[0]

        self.assertIsNone(nuevo.numero)
        self.assertFalse(nuevo.estado_aprobado)
        self.assertFalse(nuevo.estado_contabilizado)
        self.assertFalse(nuevo.estado_anulado)

    def test_no_apunta_a_la_plantilla(self):
        """
        Ni el encabezado ni los detalles quedan amarrados a la plantilla: si no, al
        aprobar la factura se afectaría el saldo de la plantilla como si fuera una nota.
        """
        nuevo = self._generar()[0]

        self.assertIsNone(nuevo.documento_referencia_id)
        self.assertFalse(
            nuevo.documentos_detalles_documento_rel
            .filter(documento_detalle_afectado__isnull=False).exists()
        )

    def test_la_resolucion_sale_del_tipo_destino(self):
        """La del origen es de otro tipo y numeraría contra el rango equivocado."""
        otra = GenResolucion.objects.create(
            numero='OTRA', consecutivo_desde=1, consecutivo_hasta=10,
            fecha_desde=date(2020, 1, 1), fecha_hasta=date(2030, 12, 31),
        )
        self.plantilla.resolucion = otra
        self.plantilla.save(update_fields=['resolucion'])

        nuevo = self._generar()[0]

        self.assertEqual(nuevo.resolucion_id, self.resolucion.id)

    def test_de_la_plantilla_solo_avanza_la_fecha(self):
        """Se vuelve a usar el periodo que viene: nada más de lo suyo puede moverse."""
        self._generar()

        self.plantilla.refresh_from_db()
        self.assertEqual(self.plantilla.fecha, date(2026, 10, 1))
        self.assertEqual(self.plantilla.numero, 999)
        self.assertTrue(self.plantilla.estado_aprobado)
        self.assertEqual(self.plantilla.documentos_detalles_documento_rel.count(), 2)

    def test_la_factura_de_compra_recurrente_tambien_se_copia(self):
        tipo_compra = GenDocumentoTipo.objects.create(id=32, nombre='Compra recurrente')
        plantilla = self._plantilla(tipo_compra)

        generados = self._generar([plantilla])

        self.assertEqual(len(generados), 1)
        self.assertEqual(generados[0].documento_tipo_id, self.tipo_destino.id)

    # -------------------------------------------------------------- fechas ----

    def test_se_emite_hoy_y_vence_a_los_dias_del_plazo(self):
        """
        La factura recurrente no se fecha al cierre del periodo como el contrato:
        es una factura de verdad y lleva la fecha del día en que se saca.
        """
        hoy = timezone.localdate()

        nuevo = self._generar()[0]

        self.assertEqual(nuevo.fecha, hoy)
        self.assertEqual(nuevo.fecha_contable, hoy)
        self.assertEqual(nuevo.fecha_vence, hoy + timedelta(days=8))

    def test_sin_plazo_de_pago_vence_el_mismo_dia(self):
        """`plazo_pago` es opcional: sin él no se puede leer `.dias`."""
        self.plantilla.plazo_pago = None
        self.plantilla.save(update_fields=['plazo_pago'])

        nuevo = self._generar()[0]

        self.assertEqual(nuevo.fecha_vence, timezone.localdate())

    def test_el_periodo_no_mueve_la_fecha_de_la_factura(self):
        """`anio`/`mes` solo acotan el camino del contrato."""
        nuevo = self._generar(anio=2026, mes=1)[0]

        self.assertEqual(nuevo.fecha, timezone.localdate())

    # ----------------------------------------------- periodo ya generado ----

    def test_la_plantilla_avanza_al_primer_dia_del_mes_siguiente(self):
        """Creada a mitad de mes, al generarse ese mes queda en el día 1 del siguiente."""
        self.plantilla.fecha = date(2026, 10, 6)
        self.plantilla.save(update_fields=['fecha'])

        self._generar(anio=2026, mes=10)

        self.plantilla.refresh_from_db()
        self.assertEqual(self.plantilla.fecha, date(2026, 11, 1))

    def test_generar_dos_veces_el_mismo_periodo_no_duplica(self):
        """
        La fecha avanzada es la marca de "ya generado": la segunda corrida del mismo
        mes no encuentra nada pendiente.
        """
        self._generar(anio=2026, mes=10)

        with self.assertRaises(ValidationError) as caso:
            self._generar(anio=2026, mes=10)

        self.assertIn('pendientes', str(caso.exception))
        self.assertEqual(
            GenDocumento.objects.filter(documento_tipo=self.tipo_destino).count(), 1,
        )

    def test_una_plantilla_fechada_despues_del_periodo_se_salta(self):
        """Solo se toma la que tiene fecha hasta el último día del mes pedido."""
        otra = self._plantilla(self.tipo_venta, fecha=date(2026, 11, 1))

        generados = self._generar(documentos=[self.plantilla, otra], anio=2026, mes=10)

        self.assertEqual(len(generados), 1)
        otra.refresh_from_db()
        self.assertEqual(otra.fecha, date(2026, 11, 1))
        self.plantilla.refresh_from_db()
        self.assertEqual(self.plantilla.fecha, date(2026, 11, 1))

    def test_una_plantilla_sin_fecha_se_genera(self):
        """`fecha` es opcional: sin ella la plantilla nunca se ha generado."""
        self.plantilla.fecha = None
        self.plantilla.save(update_fields=['fecha'])

        self._generar(anio=2026, mes=10)

        self.plantilla.refresh_from_db()
        self.assertEqual(self.plantilla.fecha, date(2026, 11, 1))

    # --------------------------------------------------------- validación ----

    def test_un_tipo_no_recurrente_se_rechaza(self):
        ajeno = GenDocumento.objects.create(
            documento_tipo=self.tipo_destino, fecha=date(2026, 1, 1),
        )

        with self.assertRaises(ValidationError) as caso:
            self._generar([self.plantilla, ajeno])

        self.assertIn(str(ajeno.id), str(caso.exception))
        # No quedó nada: la validación corre antes de crear. `ajeno` es del tipo
        # destino, así que se descuenta.
        self.assertFalse(
            GenDocumento.objects.filter(documento_tipo=self.tipo_destino)
            .exclude(pk=ajeno.pk).exists(),
        )

    def test_un_id_inexistente_da_404(self):
        with self.assertRaises(NotFound):
            documento_servicio.generar_recurrente(
                documento_ids=[self.plantilla.id, 999999],
                documento_tipo_destino_id=self.tipo_destino.id,
                anio=2026, mes=9, validar_fechas=True,
            )

        self.assertFalse(
            GenDocumento.objects.filter(documento_tipo=self.tipo_destino).exists(),
        )

    # ----------------------------------------------- los dos caminos juntos ----

    def test_una_llamada_atiende_factura_y_contrato_por_su_camino(self):
        contrato = self._contrato()

        generados = self._generar([self.plantilla, contrato])

        # Se generan en orden de id de la plantilla: primero la factura.
        self.assertEqual(len(generados), 2)
        factura, programacion = generados
        # La factura se emite hoy; el contrato cierra el periodo.
        self.assertEqual(factura.fecha, timezone.localdate())
        self.assertEqual(programacion.fecha, date(2026, 9, 30))
        # Solo el contrato recalcula horas; los dos avanzan su fecha.
        detalle = programacion.documentos_detalles_documento_rel.get()
        self.assertEqual(detalle.fecha_desde, date(2026, 9, 1))
        self.assertEqual(detalle.fecha_hasta, date(2026, 9, 30))
        self.assertGreater(detalle.horas, 0)
        contrato.refresh_from_db()
        self.assertEqual(contrato.fecha, date(2026, 10, 1))
        self.plantilla.refresh_from_db()
        self.assertEqual(self.plantilla.fecha, date(2026, 10, 1))

    def test_si_el_contrato_aborta_tampoco_queda_la_factura_copiada(self):
        """
        `generar_recurrente` es una sola transacción, y las copias se hacen antes
        de llegar al contrato: si este falla, las de arriba tienen que irse con él.
        """
        contrato = self._contrato()
        # Un detalle sin fechas aborta el camino del contrato.
        GenDocumentoDetalle.objects.create(documento=contrato, fecha_desde=None, fecha_hasta=None)

        with self.assertRaises(ValidationError):
            self._generar([self.plantilla, contrato])

        self.assertFalse(
            GenDocumento.objects.filter(documento_tipo=self.tipo_destino).exists(),
        )
        contrato.refresh_from_db()
        self.assertEqual(contrato.fecha, date(2026, 1, 1))

    # --------------------------------------------------- selección por tipo ----

    def test_con_el_tipo_origen_toma_todas_sus_plantillas(self):
        """Sin ids: el tipo basta y se generan todas sus plantillas."""
        otra = self._plantilla(self.tipo_venta)

        generados = self._generar(tipo_origen=self.tipo_venta)

        self.assertEqual(len(generados), 2)
        for plantilla in (self.plantilla, otra):
            plantilla.refresh_from_db()
            self.assertEqual(plantilla.fecha, date(2026, 10, 1))

    def test_los_ids_acotan_la_seleccion_del_tipo(self):
        """Mandando los dos, los ids recortan lo que el tipo trajo."""
        otra = self._plantilla(self.tipo_venta)

        generados = self._generar(
            documentos=[self.plantilla], tipo_origen=self.tipo_venta,
        )

        self.assertEqual(len(generados), 1)
        self.plantilla.refresh_from_db()
        self.assertEqual(self.plantilla.fecha, date(2026, 10, 1))
        otra.refresh_from_db()
        self.assertEqual(otra.fecha, date(2020, 1, 1))

    def test_un_id_de_otro_tipo_no_entra_por_el_filtro(self):
        """
        El id queda fuera del queryset por el tipo, así que no llega a la
        validación de recurrencia: el 404 es lo que avisa que no se generó.
        """
        compra = self._plantilla(GenDocumentoTipo.objects.create(id=32, nombre='Compra'))

        with self.assertRaises(NotFound) as caso:
            self._generar(documentos=[compra], tipo_origen=self.tipo_venta)

        self.assertIn(str(compra.id), str(caso.exception))

    def test_un_tipo_origen_no_recurrente_se_rechaza(self):
        with self.assertRaises(ValidationError) as caso:
            self._generar(tipo_origen=self.tipo_destino)

        self.assertIn(str(self.tipo_destino.id), str(caso.exception))

    def test_un_tipo_sin_plantillas_se_rechaza(self):
        vacio = GenDocumentoTipo.objects.create(id=32, nombre='Compra recurrente')

        with self.assertRaises(ValidationError) as caso:
            self._generar(tipo_origen=vacio)

        self.assertIn('No hay documentos para generar', str(caso.exception))

    def test_una_lista_de_ids_vacia_junto_al_tipo_no_estorba(self):
        """
        El front que manda siempre las dos claves envía `documento_ids: []` cuando
        elige por tipo. Eso es "sin ids", no un error.
        """
        serializador = GenDocumentoGenerarRecurrenteSerializer(data={
            'documento_tipo_origen': self.tipo_venta.id,
            'documento_ids': [],
            'documento_tipo_destino': self.tipo_destino.id,
            'anio': 2026, 'mes': 9,
            'validar_fechas': True,
        })

        self.assertTrue(serializador.is_valid(), serializador.errors)

    def test_validar_fechas_es_requerido(self):
        serializador = GenDocumentoGenerarRecurrenteSerializer(data={
            'documento_tipo_origen': self.tipo_venta.id,
            'documento_tipo_destino': self.tipo_destino.id,
            'anio': 2026, 'mes': 9,
        })

        self.assertFalse(serializador.is_valid())
        self.assertIn('validar_fechas', serializador.errors)

    # ------------------------------------------------- sin validar fechas ----

    def test_sin_validar_fechas_toma_la_plantilla_fechada_despues(self):
        """Se genera aunque su fecha diga que el periodo ya salió, y la fecha no se mueve."""
        self.plantilla.fecha = date(2026, 11, 1)
        self.plantilla.save(update_fields=['fecha'])

        generados = self._generar(anio=2026, mes=10, validar_fechas=False)

        self.assertEqual(len(generados), 1)
        self.plantilla.refresh_from_db()
        self.assertEqual(self.plantilla.fecha, date(2026, 11, 1))

    def test_sin_validar_fechas_generar_dos_veces_duplica(self):
        """Sin la fecha como marca de "ya generado", cada corrida genera de nuevo."""
        self._generar(anio=2026, mes=10, validar_fechas=False)
        self._generar(anio=2026, mes=10, validar_fechas=False)

        self.assertEqual(
            GenDocumento.objects.filter(documento_tipo=self.tipo_destino).count(), 2,
        )
        self.plantilla.refresh_from_db()
        self.assertEqual(self.plantilla.fecha, date(2020, 1, 1))

    def test_lista_vacia_sin_tipo_se_rechaza_con_detail(self):
        """
        Con la lista vacía y sin tipo no queda de dónde sacar las plantillas. Lo
        ataja el servicio, no el serializer, para que `detail` salga como texto.
        """
        with self.assertRaises(ValidationError) as ctx:
            documento_servicio.generar_recurrente(
                documento_tipo_destino_id=self.tipo_destino.id, anio=2026, mes=9,
                validar_fechas=True, documento_ids=[],
            )

        self.assertEqual(
            ctx.exception.detail['detail'],
            'Debe enviar documento_tipo_origen o documento_ids.',
        )

    def test_sin_tipo_ni_ids_se_rechaza(self):
        with self.assertRaises(ValidationError):
            documento_servicio.generar_recurrente(
                documento_tipo_destino_id=self.tipo_destino.id, anio=2026, mes=9,
                validar_fechas=True,
            )

    def _contrato(self):
        tipo = GenDocumentoTipo.objects.create(
            id=documento_servicio.DOCUMENTO_TIPO_CONTRATO_SERVICIO, nombre='Contrato',
        )
        contrato = GenDocumento.objects.create(
            documento_tipo=tipo, fecha=date(2026, 1, 1), fecha_contable=date(2026, 1, 1),
        )
        GenDocumentoDetalle.objects.create(
            documento=contrato,
            fecha_desde=date(2026, 1, 1), fecha_hasta=date(2026, 12, 31),
            hora_desde=time(6, 0), hora_hasta=time(14, 0),
            lunes=True, martes=True, miercoles=True, jueves=True,
            viernes=True, sabado=True, domingo=True,
        )
        return contrato


class ModeloPermisoTests(TenantTestCase):
    """
    `GET /general/modelo/<id>/permiso/` decide qué tipos consultan permisos.

    El front pinta los botones de crear/editar/eliminar con esta respuesta, así que la
    lista de tipos que sí se restringen es la que hay que fijar: si alguien agrega un
    tipo nuevo, tiene que decidir a conciencia de qué lado cae.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test permiso'
        tenant.celular = '0'
        tenant.correo = 'permiso@test.com'

    def setUp(self):
        self.factory = APIRequestFactory()
        # Sin `UserTenantPermissions` en este schema, `has_perm` devuelve False para
        # todo: es el usuario recién invitado y sin grupos.
        self.usuario = SegUsuario.objects.create(
            email='sinpermisos@ejemplo.com', is_active=True, is_verified=True,
        )

    def _permiso(self, tipo):
        modelo = GenModelo.objects.create(
            id=90000 + ord(tipo), app='general', clase='GenItem',
            nombre=f'Prueba {tipo}', tabla='gen_item', tipo=tipo,
        )
        peticion = self.factory.get(f'/general/modelo/{modelo.pk}/permiso/')
        force_authenticate(peticion, user=self.usuario)
        vista = _ModeloViewSinPermisos.as_view({'get': 'permiso'})
        return vista(peticion, pk=modelo.pk).data

    def test_los_tipos_restringidos_consultan_permisos(self):
        for tipo in GenModelo.TIPOS_CON_PERMISO:
            with self.subTest(tipo=tipo):
                self.assertEqual(
                    self._permiso(tipo),
                    {'ver': False, 'crear': False, 'editar': False, 'eliminar': False},
                )

    def test_los_demas_tipos_no_se_restringen(self):
        for tipo in (GenModelo.Tipo.CATALOGO, GenModelo.Tipo.DETALLE, GenModelo.Tipo.SOPORTE):
            with self.subTest(tipo=tipo):
                self.assertEqual(
                    self._permiso(tipo),
                    {'ver': True, 'crear': True, 'editar': True, 'eliminar': True},
                )

    def test_movimiento_se_restringe_y_soporte_no(self):
        """
        Explícito porque son las dos decisiones tomadas a mano: Movimiento entró al
        control por permisos, y Soporte se dejó afuera por ser funcionalidad vertical
        (adjuntos, soportes de turno). Cualquiera de las dos se revertiría en silencio.
        """
        self.assertIn(GenModelo.Tipo.MOVIMIENTO, GenModelo.TIPOS_CON_PERMISO)
        self.assertNotIn(GenModelo.Tipo.SOPORTE, GenModelo.TIPOS_CON_PERMISO)


class PermisoDeModeloCoherenteTests(SimpleTestCase):
    """
    La regla, en una sola prueba: un tipo está en `TIPOS_CON_PERMISO` **si y solo si** el
    viewset de sus modelos declara `TienePermisoModelo`.

    Las dos mitades viven en archivos distintos —la taxonomía en `GenModelo`, la
    permission class en cada viewset— y nada obliga a que coincidan. Cuando se separan,
    el front esconde botones que la API acepta, o los muestra y la API responde 403.
    Ambos casos son silenciosos en producción.
    """

    # `seguridad.urls_tenant` no va: no sirve rutas dentro del contenedor.
    MONTAJES = ['general.urls', 'contabilidad.urls', 'turno.urls', 'humano.urls',
                'inventario.urls', 'venta.urls', 'compra.urls', 'cartera.urls', 'tesoreria.urls']

    @staticmethod
    def _modelo_de(viewset):
        # Un detalle que se decide con el permiso de su padre lo declara en `modelo_permiso`.
        if getattr(viewset, 'modelo_permiso', None) is not None:
            return viewset.modelo_permiso
        qs = getattr(viewset, 'queryset', None)
        if qs is not None:
            return qs.model
        return getattr(getattr(getattr(viewset, 'serializer_class', None), 'Meta', None), 'model', None)

    def _viewsets_con_tipo(self):
        """(etiqueta, tipo, ¿debe exigir permiso?, ¿declara TienePermisoModelo?)"""
        import importlib
        import json

        with open('general/catalogos/15_modelo.json') as archivo:
            tipos = {r['clase']: r['tipo'] for r in json.load(archivo)['data']}

        for modulo in self.MONTAJES:
            for prefijo, viewset, _ in importlib.import_module(modulo).router.registry:
                clases = [c.__name__ for c in viewset.permission_classes]
                # Informes, utilidades y procesos se autorizan con `GenSeguridadPermiso`:
                # su `serializer_class` es solo para el esquema, no los hace vista de un modelo.
                if 'TienePermisoSeguridad' in clases:
                    continue
                modelo = self._modelo_de(viewset)
                if modelo is None or modelo.__name__ not in tipos:
                    continue
                tipo = tipos[modelo.__name__]
                # `CLASES_SIN_VALIDACION`: de un tipo con permiso, pero todavía sin exigirlo.
                debe = (
                    tipo in GenModelo.TIPOS_CON_PERMISO
                    and modelo.__name__ not in GenModelo.CLASES_SIN_VALIDACION
                )
                exige = 'TienePermisoModelo' in clases
                yield f'{modulo.split(".")[0]}/{prefijo}', tipo, debe, exige

    def test_los_tipos_restringidos_declaran_la_permission_class(self):
        for etiqueta, tipo, debe, exige in self._viewsets_con_tipo():
            if not debe:
                continue
            with self.subTest(endpoint=etiqueta, tipo=tipo):
                self.assertTrue(exige, f'{etiqueta} es tipo {tipo}: le falta TienePermisoModelo')

    def test_los_tipos_no_restringidos_no_la_declaran(self):
        for etiqueta, tipo, debe, exige in self._viewsets_con_tipo():
            if debe:
                continue
            with self.subTest(endpoint=etiqueta, tipo=tipo):
                self.assertFalse(exige, f'{etiqueta} es tipo {tipo}: le sobra TienePermisoModelo')


class SubirArchivoTests(TenantTestCase):
    """
    Validación de `POST /general/archivo/`.

    Lo que se prueba no es la subida a B2 (que se mockea) sino que ninguna
    entrada inválida llegue a tocarla: cada request rechazado que hubiera
    llegado a `backblaze.subir` deja un objeto huérfano en el bucket, porque
    la fila que lo referencia nunca se crea.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.modelo = GenModelo.objects.create(
            id=99001, app='general', clase='GenDocumentoTipo',
            nombre='Documento tipo', tabla='gen_documento_tipo', tipo=GenModelo.Tipo.CATALOGO,
        )
        # El schema de prueba nace vacío: el id 1 que usa el default del modelo
        # lo trae `cargar_datos_tenant`, que acá no corre.
        GenArchivoTipo.objects.get_or_create(id=1, defaults={'codigo': 'general', 'nombre': 'General'})
        self.archivo_tipo = GenArchivoTipo.objects.create(
            id=99001, codigo='prueba', nombre='Prueba',
        )
        self.objeto = GenDocumentoTipo.objects.create(nombre='Prueba')
        self.vista = _ArchivoViewSinPermisos.as_view({'post': 'create'})
        self.vista_descargar = _ArchivoViewSinPermisos.as_view({'get': 'descargar'})

    def _pdf(self, nombre='a.pdf'):
        return SimpleUploadedFile(nombre, b'%PDF-1.4 contenido', content_type='application/pdf')

    def _zip(self, interno):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as z:
            z.writestr('[Content_Types].xml', '<x/>')
            z.writestr(interno, 'x')
        return buffer.getvalue()

    def _subir(self, **datos):
        peticion = APIRequestFactory().post('/general/archivo/', datos, format='multipart')
        force_authenticate(peticion, user=SegUsuario(id=1))
        return self.vista(peticion)

    def test_sube_y_crea_la_fila(self):
        with mock.patch.object(backblaze, 'subir') as subir:
            respuesta = self._subir(
                archivo=self._pdf(), modelo=self.modelo.pk, objeto_id=self.objeto.pk,
                archivo_tipo=self.archivo_tipo.pk,
            )
        self.assertEqual(respuesta.status_code, 201)
        self.assertEqual(subir.call_count, 1)
        fila = GenArchivo.objects.get(pk=respuesta.data['id'])
        self.assertEqual(fila.objeto_id, str(self.objeto.pk))
        self.assertEqual(fila.archivo_tipo_id, self.archivo_tipo.pk)
        self.assertEqual(fila.almacenamiento_id, subir.call_args.kwargs['key'])

    def test_archivo_tipo_omitido_toma_el_default(self):
        with mock.patch.object(backblaze, 'subir'):
            respuesta = self._subir(archivo=self._pdf(), modelo=self.modelo.pk, objeto_id=self.objeto.pk)
        self.assertEqual(respuesta.status_code, 201)
        self.assertEqual(GenArchivo.objects.get(pk=respuesta.data['id']).archivo_tipo_id, 1)

    def test_archivo_tipo_vacio_toma_el_default(self):
        """En multipart un campo presente pero vacío llega como '', no ausente."""
        with mock.patch.object(backblaze, 'subir'):
            respuesta = self._subir(
                archivo=self._pdf(), modelo=self.modelo.pk, objeto_id=self.objeto.pk, archivo_tipo='',
            )
        self.assertEqual(respuesta.status_code, 201)
        self.assertEqual(GenArchivo.objects.get(pk=respuesta.data['id']).archivo_tipo_id, 1)

    def test_entradas_invalidas_no_tocan_b2(self):
        casos = {
            'sin archivo': {'modelo': self.modelo.pk, 'objeto_id': self.objeto.pk},
            'sin modelo': {'archivo': self._pdf(), 'objeto_id': self.objeto.pk},
            'sin objeto_id': {'archivo': self._pdf(), 'modelo': self.modelo.pk},
            'modelo inexistente': {'archivo': self._pdf(), 'modelo': 999999, 'objeto_id': self.objeto.pk},
            'modelo no numerico': {'archivo': self._pdf(), 'modelo': 'abc', 'objeto_id': self.objeto.pk},
            'archivo_tipo inexistente': {
                'archivo': self._pdf(), 'modelo': self.modelo.pk,
                'objeto_id': self.objeto.pk, 'archivo_tipo': 999999,
            },
            'objeto_id no entero': {
                'archivo': self._pdf(), 'modelo': self.modelo.pk, 'objeto_id': 'x' * 51,
            },
            'objeto_id fuera del rango de bigint': {
                'archivo': self._pdf(), 'modelo': self.modelo.pk, 'objeto_id': 10 ** 25,
            },
            'objeto_id cero': {
                'archivo': self._pdf(), 'modelo': self.modelo.pk, 'objeto_id': 0,
            },
            'objeto_id negativo': {
                'archivo': self._pdf(), 'modelo': self.modelo.pk, 'objeto_id': -1,
            },
            'objeto_id decimal': {
                'archivo': self._pdf(), 'modelo': self.modelo.pk, 'objeto_id': '1.5',
            },
            'archivo_tipo no entero': {
                'archivo': self._pdf(), 'modelo': self.modelo.pk,
                'objeto_id': self.objeto.pk, 'archivo_tipo': 'abc',
            },
            'tipo no permitido': {
                'archivo': SimpleUploadedFile('a.exe', b'MZ', content_type='application/x-msdownload'),
                'modelo': self.modelo.pk, 'objeto_id': self.objeto.pk,
            },
            'objeto_id inexistente': {
                'archivo': self._pdf(), 'modelo': self.modelo.pk, 'objeto_id': 999999,
            },
            'objeto_id no numerico': {
                'archivo': self._pdf(), 'modelo': self.modelo.pk, 'objeto_id': 'abc',
            },
            'ejecutable disfrazado de pdf': {
                'archivo': SimpleUploadedFile('a.pdf', b'MZ\x90\x00\x03\x00', content_type='application/pdf'),
                'modelo': self.modelo.pk, 'objeto_id': self.objeto.pk,
            },
            'zip disfrazado de docx': {
                'archivo': SimpleUploadedFile('a.docx', self._zip('foto.jpg'), content_type=mime.DOCX),
                'modelo': self.modelo.pk, 'objeto_id': self.objeto.pk,
            },
            'png declarado como pdf': {
                'archivo': SimpleUploadedFile('a.pdf', b'\x89PNG\r\n\x1a\n', content_type='application/pdf'),
                'modelo': self.modelo.pk, 'objeto_id': self.objeto.pk,
            },
        }
        for nombre, datos in casos.items():
            with self.subTest(caso=nombre):
                # Se cuenta antes y después en vez de exigir la tabla vacía: si un
                # caso deja una fila, el siguiente no tiene por qué acusar el error.
                antes = GenArchivo.objects.count()
                with mock.patch.object(backblaze, 'subir') as subir:
                    respuesta = self._subir(**datos)
                self.assertEqual(respuesta.status_code, 400)
                subir.assert_not_called()
                self.assertEqual(GenArchivo.objects.count(), antes)

    def test_archivo_demasiado_grande_no_toca_b2(self):
        # Se baja el techo en vez de fabricar 20 MB: el `size` de un archivo
        # trucado se pierde al re-parsear el multipart.
        with mock.patch.object(archivo_servicio, 'TAMANO_MAXIMO_ARCHIVO', 4), \
             mock.patch.object(backblaze, 'subir') as subir:
            respuesta = self._subir(archivo=self._pdf(), modelo=self.modelo.pk, objeto_id=self.objeto.pk)
        self.assertEqual(respuesta.status_code, 400)
        subir.assert_not_called()

    def test_si_falla_la_fila_se_borra_el_objeto_de_b2(self):
        """Sin esto el objeto queda en el bucket sin nada que lo referencie."""
        with (
            mock.patch.object(backblaze, 'subir'),
            mock.patch.object(backblaze, 'eliminar') as eliminar,
            mock.patch.object(GenArchivo.objects, 'create', side_effect=RuntimeError('boom')),
            self.assertRaises(RuntimeError),
        ):
            archivo_servicio.subir_archivo(self._pdf(), modelo=self.modelo, objeto_id=self.objeto.pk)
        self.assertEqual(eliminar.call_count, 1)
        self.assertEqual(eliminar.call_args.args[1].split('/')[-1][-4:], '.pdf')

    def test_el_mensaje_distingue_contenido_desconocido_de_incoherente(self):
        """
        Las dos ramas de `validar_archivo` rechazan lo mismo pero explican
        distinto, y el front muestra el mensaje tal cual.
        """
        desconocido = SimpleUploadedFile('a.pdf', b'MZ\x90\x00\x03\x00', content_type='application/pdf')
        incoherente = SimpleUploadedFile('a.pdf', b'\x89PNG\r\n\x1a\n', content_type='application/pdf')

        with self.assertRaises(ValueError) as c:
            archivo_servicio.validar_archivo(desconocido)
        self.assertIn('ningún tipo permitido', str(c.exception))

        with self.assertRaises(ValueError) as c:
            archivo_servicio.validar_archivo(incoherente)
        self.assertIn('application/pdf', str(c.exception))

    def test_acepta_los_tipos_ambiguos_dentro_de_su_grupo(self):
        """
        doc/xls comparten contenedor OLE2 y txt/csv no tienen firma: en esos dos
        grupos se acepta lo declarado, pero solo dentro del grupo.
        """
        ole2 = b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1' + b'\x00' * 40
        casos = [
            (ole2, mime.DOC, True),
            (ole2, mime.XLS, True),
            (ole2, mime.PDF, False),
            (b'nombre,valor\nx,1\n', mime.CSV, True),
            (b'nombre,valor\nx,1\n', mime.TXT, True),
            (b'nombre,valor\nx,1\n', mime.DOCX, False),
        ]
        for contenido, declarado, acepta in casos:
            with self.subTest(declarado=declarado, acepta=acepta):
                archivo = SimpleUploadedFile('a.bin', contenido, content_type=declarado)
                if acepta:
                    self.assertEqual(archivo_servicio.validar_archivo(archivo), declarado)
                else:
                    with self.assertRaises(ValueError):
                        archivo_servicio.validar_archivo(archivo)

    def test_objeto_id_se_rechaza_por_rango_y_no_por_inexistencia(self):
        """
        Cero, negativo y desbordado también fallarían al buscar el registro, así
        que se comprueba el *código* del error: lo tiene que parar el campo.
        """
        for nombre, valor, codigo in (
            ('cero', 0, 'min_value'),
            ('negativo', -1, 'min_value'),
            ('mayor que un bigint', 10 ** 25, 'max_value'),
            ('decimal', '1.5', 'invalid'),
        ):
            with self.subTest(caso=nombre):
                with mock.patch.object(backblaze, 'subir'):
                    respuesta = self._subir(
                        archivo=self._pdf(), modelo=self.modelo.pk, objeto_id=valor,
                    )
                self.assertEqual(respuesta.status_code, 400)
                self.assertEqual(respuesta.data['objeto_id'][0].code, codigo)

    def test_los_identificadores_no_enteros_explican_por_que(self):
        """El mensaje lo muestra el front tal cual, así que no puede hablar de pks."""
        for campo, datos in (
            ('modelo', {'archivo': self._pdf(), 'modelo': 'abc', 'objeto_id': self.objeto.pk}),
            ('objeto_id', {'archivo': self._pdf(), 'modelo': self.modelo.pk, 'objeto_id': 'abc'}),
            ('archivo_tipo', {
                'archivo': self._pdf(), 'modelo': self.modelo.pk,
                'objeto_id': self.objeto.pk, 'archivo_tipo': 'abc',
            }),
        ):
            with self.subTest(campo=campo):
                with mock.patch.object(backblaze, 'subir'):
                    respuesta = self._subir(**datos)
                self.assertEqual(respuesta.status_code, 400)
                self.assertEqual([str(m) for m in respuesta.data[campo]], ['Debe ser un número entero.'])

    def test_si_b2_no_responde_devuelve_502_y_no_deja_fila(self):
        """
        Un corte contra B2 salía como 500 con traceback. No es un error del
        cliente ni un bug: es un tercero que no respondió.
        """
        corte = ConnectionClosedError(endpoint_url='https://s3.us-east-005.backblazeb2.com/x')
        # Se mockea el cliente y no `subir`: la traducción a 502 vive dentro de
        # `subir`, así que mockearla saltaría justo lo que se quiere probar.
        with mock.patch.object(backblaze, '_cliente_s3') as cliente:
            cliente.return_value.put_object.side_effect = corte
            respuesta = self._subir(
                archivo=self._pdf(), modelo=self.modelo.pk, objeto_id=self.objeto.pk,
            )
        self.assertEqual(respuesta.status_code, 502)
        self.assertEqual(respuesta.data['detail'].code, 'error_almacenamiento')
        self.assertFalse(GenArchivo.objects.exists())

    def test_el_corte_de_b2_se_traduce_en_la_capa_de_backblaze(self):
        """
        La traducción vive en `backblaze.subir` y no en la vista, así que
        cualquier llamador la hereda — incluida la subida de foto de perfil.
        """
        corte = ConnectionClosedError(endpoint_url='https://s3.us-east-005.backblazeb2.com/x')
        with mock.patch.object(backblaze, '_cliente_s3') as cliente:
            cliente.return_value.put_object.side_effect = corte
            with self.assertRaises(backblaze.ErrorDeAlmacenamiento) as c:
                backblaze.subir('bucket', 'key', b'x', 'text/plain')
        self.assertEqual(c.exception.status_code, 502)

    def test_si_falla_el_borrado_en_b2_la_fila_no_se_pierde(self):
        """Borrar la fila y dejar el objeto arriba sería perderle el rastro."""
        with mock.patch.object(backblaze, 'subir'):
            respuesta = self._subir(
                archivo=self._pdf(), modelo=self.modelo.pk, objeto_id=self.objeto.pk,
            )
        instancia = GenArchivo.objects.get(pk=respuesta.data['id'])

        corte = ConnectionClosedError(endpoint_url='https://s3.us-east-005.backblazeb2.com/x')
        with mock.patch.object(backblaze, '_cliente_s3') as cliente:
            cliente.return_value.delete_object.side_effect = corte
            with self.assertRaises(backblaze.ErrorDeAlmacenamiento):
                archivo_servicio.eliminar_archivo(instancia)
        self.assertTrue(GenArchivo.objects.filter(pk=instancia.pk).exists())

    def test_la_ruta_en_b2_sigue_el_layout_acordado(self):
        """
        `<cliente>/archivos/<modelo>/<anio>/<mes>/<uuid>.<ext>`.

        La ruta se guarda en la fila, así que cambiarla no rompe lo ya subido —
        pero sí cambia dónde aterriza lo nuevo, y el primer segmento es el que
        separa un contenedor de otro dentro del bucket.
        """
        with mock.patch.object(backblaze, 'subir') as subir:
            respuesta = self._subir(
                archivo=self._pdf(), modelo=self.modelo.pk, objeto_id=self.objeto.pk,
            )
        self.assertEqual(respuesta.status_code, 201)

        key = subir.call_args.kwargs['key']
        cliente_pk, carpeta, modelo_id, anio, mes, nombre = key.split('/')
        ahora = timezone.now()

        self.assertEqual(cliente_pk, str(connection.tenant.pk))
        self.assertEqual(carpeta, 'archivos')
        self.assertEqual(modelo_id, str(self.modelo.pk))
        self.assertEqual(anio, f'{ahora:%Y}')
        self.assertEqual(mes, f'{ahora:%m}')
        self.assertEqual(len(mes), 2)  # con cero adelante, para que ordene
        self.assertTrue(nombre.endswith('.pdf'))
        uuid_lib.UUID(nombre.removesuffix('.pdf'))  # revienta si no es un uuid

        # La fila guarda exactamente la key que se mandó a B2.
        self.assertEqual(GenArchivo.objects.get(pk=respuesta.data['id']).almacenamiento_id, key)

    def test_el_objeto_id_ya_no_aparece_en_la_ruta(self):
        """Se sigue guardando en la fila; en la ruta manda la fecha."""
        with mock.patch.object(backblaze, 'subir') as subir:
            self._subir(archivo=self._pdf(), modelo=self.modelo.pk, objeto_id=self.objeto.pk)
        self.assertNotIn(f'/{self.objeto.pk}/', subir.call_args.kwargs['key'])

    def _fila(self, nombre='a.pdf'):
        """Deja la fila creada sin tocar B2; la subida ya está probada aparte."""
        with mock.patch.object(backblaze, 'subir'):
            respuesta = self._subir(
                archivo=self._pdf(nombre), modelo=self.modelo.pk, objeto_id=self.objeto.pk,
            )
        return GenArchivo.objects.get(pk=respuesta.data['id'])

    def _descargar(self, pk):
        peticion = APIRequestFactory().get(f'/general/archivo/{pk}/descargar/')
        force_authenticate(peticion, user=SegUsuario(id=1))
        return self.vista_descargar(peticion, pk=pk)

    def test_descargar_devuelve_el_contenido_de_b2(self):
        fila = self._fila()
        contenido = b'%PDF-1.4 contenido real'

        with mock.patch.object(backblaze, 'descargar', return_value=contenido) as descargar:
            respuesta = self._descargar(fila.pk)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.content, contenido)
        self.assertEqual(respuesta['Content-Type'], 'application/pdf')
        # Se pide la key que guarda la fila, no una reconstruida.
        self.assertEqual(descargar.call_args.args[1], fila.almacenamiento_id)

    def test_descargar_usa_el_bucket_privado(self):
        """Si esto apunta al bucket público, la descarga rompe: la key no está ahí."""
        fila = self._fila()
        with mock.patch.object(backblaze, 'descargar', return_value=b'x') as descargar:
            self._descargar(fila.pk)
        self.assertEqual(descargar.call_args.args[0], settings.B2_BUCKET_PRIVADO)

    def test_el_nombre_del_archivo_va_escapado(self):
        """
        El nombre lo eligió quien subió: con comillas o acentos, un header armado
        a mano se rompe o se corta.
        """
        fila = self._fila(nombre='año "raro".pdf')
        with mock.patch.object(backblaze, 'descargar', return_value=b'x'):
            respuesta = self._descargar(fila.pk)

        disposicion = respuesta['Content-Disposition']
        self.assertIn('attachment', disposicion)
        self.assertIn("utf-8''a%C3%B1o%20%22raro%22.pdf", disposicion)
        self.assertNotIn('\n', disposicion)

    def test_si_el_objeto_ya_no_esta_en_b2_devuelve_404(self):
        """404 y no 502: el almacenamiento respondió bien, lo que falta es el archivo."""
        fila = self._fila()
        falta = ClientError({'Error': {'Code': 'NoSuchKey'}}, 'GetObject')
        with mock.patch.object(backblaze, '_cliente_s3') as cliente:
            cliente.return_value.get_object.side_effect = falta
            respuesta = self._descargar(fila.pk)

        self.assertEqual(respuesta.status_code, 404)
        self.assertEqual(respuesta.data['detail'].code, 'archivo_no_encontrado')

    def test_si_b2_no_responde_la_descarga_devuelve_502(self):
        fila = self._fila()
        corte = ConnectionClosedError(endpoint_url='https://s3.us-east-005.backblazeb2.com/x')
        with mock.patch.object(backblaze, '_cliente_s3') as cliente:
            cliente.return_value.get_object.side_effect = corte
            respuesta = self._descargar(fila.pk)

        self.assertEqual(respuesta.status_code, 502)
        self.assertEqual(respuesta.data['detail'].code, 'error_almacenamiento')

    def test_descargar_una_fila_inexistente_devuelve_404_sin_llamar_a_b2(self):
        with mock.patch.object(backblaze, 'descargar') as descargar:
            respuesta = self._descargar(999999)
        self.assertEqual(respuesta.status_code, 404)
        descargar.assert_not_called()


class RededocTests(SimpleTestCase):
    """
    El cliente de api.rededoc.uk. No sale a la red: se reemplaza httpx.request,
    que es el único punto por donde el cliente habla con el mundo.
    """

    def _respuesta(self, status=200, json_datos=None, texto=''):
        respuesta = mock.Mock(status_code=status, text=texto)
        if json_datos is None:
            respuesta.json.side_effect = ValueError('no es json')
        else:
            respuesta.json.return_value = json_datos
        return respuesta

    def test_estado_devuelve_los_datos_del_servicio(self):
        with mock.patch.object(
            rededoc_servicio.httpx, 'request',
            return_value=self._respuesta(200, {'servicio': 'nobelio', 'estado': 'ok'}),
        ) as peticion:
            resultado = rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k').estado()

        self.assertEqual(resultado, {'error': False, 'status': 200, 'datos': {'servicio': 'nobelio', 'estado': 'ok'}})
        metodo, url = peticion.call_args.args
        self.assertEqual((metodo, url), ('GET', 'https://api.rededoc.uk/estado/'))

    def test_notificar_manda_el_pdf_en_multipart_con_timeout_largo(self):
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(200, {'enviado': True}),
        ) as peticion:
            rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k').notificar_documento(
                'abc-uuid', b'%PDF-1.4', 'factura2813.pdf', 'compras@cliente.com',
            )

        metodo, url = peticion.call_args.args
        self.assertEqual((metodo, url), ('POST', 'https://api.rededoc.uk/api/documentos/documento/abc-uuid/notificar/'))
        self.assertEqual(peticion.call_args.kwargs['files'],
                         {'pdf': ('factura2813.pdf', b'%PDF-1.4', 'application/pdf')})
        self.assertEqual(peticion.call_args.kwargs['data'], {'correo': 'compras@cliente.com'})
        self.assertIsNone(peticion.call_args.kwargs['json'])
        self.assertEqual(peticion.call_args.kwargs['timeout'], rededoc_servicio.Rededoc.TIMEOUT_NOTIFICAR)

    def test_consultar_software_manda_modulo_solo_si_viene(self):
        cliente = rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k')
        for modulo, esperado in ((None, {'emisor': 77}), ('nomina', {'emisor': 77, 'modulo': 'nomina'})):
            with self.subTest(modulo=modulo):
                with mock.patch.object(
                    rededoc_servicio.httpx, 'request', return_value=self._respuesta(200, {'results': []}),
                ) as peticion:
                    cliente.consultar_software(77, modulo)

                metodo, url = peticion.call_args.args
                self.assertEqual((metodo, url), ('GET', 'https://api.rededoc.uk/api/emisores/software/'))
                self.assertEqual(peticion.call_args.kwargs['params'], esperado)

    def test_importar_resoluciones_manda_el_emisor_con_timeout_largo(self):
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(200, {'creadas': 2}),
        ) as peticion:
            rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k').importar_resoluciones(77)

        metodo, url = peticion.call_args.args
        self.assertEqual(
            (metodo, url), ('POST', 'https://api.rededoc.uk/api/emisores/resolucion/importar-dian/'),
        )
        self.assertEqual(peticion.call_args.kwargs['json'], {'emisor': 77})
        self.assertIsNone(peticion.call_args.kwargs['params'])
        self.assertEqual(
            peticion.call_args.kwargs['timeout'], rededoc_servicio.Rededoc.TIMEOUT_VALIDAR_RESOLUCIONES,
        )

    def test_importar_resoluciones_manda_en_la_url_solo_los_filtros_que_vienen(self):
        cliente = rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k')
        casos = (
            ((77, 1), {'ambiente': 1}),
            ((77, 1, 'compras'), {'ambiente': 1, 'modulo': 'compras'}),
            ((77, 1, None, 3), {'ambiente': 1, 'page': 3}),
        )
        for argumentos, esperado in casos:
            with self.subTest(argumentos=argumentos):
                with mock.patch.object(
                    rededoc_servicio.httpx, 'request', return_value=self._respuesta(200, {'results': []}),
                ) as peticion:
                    cliente.importar_resoluciones(*argumentos)

                # El emisor va en el cuerpo, los filtros del listado en la URL.
                self.assertEqual(peticion.call_args.kwargs['json'], {'emisor': 77})
                self.assertEqual(peticion.call_args.kwargs['params'], esperado)

    def test_consultar_resolucion_pide_la_del_id_con_el_emisor(self):
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(200, {'id': 9}),
        ) as peticion:
            rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k').consultar_resolucion(9, 77)

        metodo, url = peticion.call_args.args
        self.assertEqual((metodo, url), ('GET', 'https://api.rededoc.uk/api/emisores/resolucion/9/'))
        self.assertEqual(peticion.call_args.kwargs['params'], {'emisor': 77})

    def test_descargar_xml_devuelve_los_bytes_del_archivo(self):
        respuesta = self._respuesta(200, None, texto='<Invoice/>')
        respuesta.content = b'<Invoice/>'
        with mock.patch.object(rededoc_servicio.httpx, 'request', return_value=respuesta) as peticion:
            resultado = rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k').descargar_xml('abc-uuid')

        self.assertEqual(resultado, {'error': False, 'status': 200, 'datos': b'<Invoice/>'})
        metodo, url = peticion.call_args.args
        self.assertEqual(
            (metodo, url), ('GET', 'https://api.rededoc.uk/api/documentos/documento/abc-uuid/xml/'),
        )

    def test_descargar_xml_con_error_devuelve_el_json_y_no_los_bytes(self):
        respuesta = self._respuesta(400, {'detail': 'El documento aún no está firmado.'})
        respuesta.content = b'{"detail": "..."}'
        with mock.patch.object(rededoc_servicio.httpx, 'request', return_value=respuesta):
            resultado = rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k').descargar_xml('abc-uuid')

        self.assertEqual(resultado, {
            'error': True, 'status': 400, 'datos': {'detail': 'El documento aún no está firmado.'},
        })

    def test_crear_software_manda_los_datos_en_json(self):
        datos = {'emisor': 77, 'tipo': 'facturacion', 'identificador': 'sw', 'pin': '12345', 'test_set_id': 'ts'}
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(201, {'id': 3}),
        ) as peticion:
            rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k').crear_software(datos)

        metodo, url = peticion.call_args.args
        self.assertEqual((metodo, url), ('POST', 'https://api.rededoc.uk/api/emisores/software/'))
        self.assertEqual(peticion.call_args.kwargs['json'], datos)

    def test_validar_resoluciones_manda_el_emisor_y_la_lista_en_json(self):
        resoluciones = [{'id': 4, 'numero_resolucion': '18760000001', 'prefijo': 'SETP'}]
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(200, []),
        ) as peticion:
            rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k').validar_resoluciones(77, resoluciones)

        metodo, url = peticion.call_args.args
        self.assertEqual((metodo, url), ('POST', 'https://api.rededoc.uk/api/emisores/resolucion/validar/'))
        self.assertEqual(peticion.call_args.kwargs['json'], {'emisor': 77, 'resoluciones': resoluciones})

    def test_actualizar_software_hace_patch_sobre_su_id(self):
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(200, {'id': 3}),
        ) as peticion:
            rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k').actualizar_software(3, {'pin': '999'})

        metodo, url = peticion.call_args.args
        self.assertEqual((metodo, url), ('PATCH', 'https://api.rededoc.uk/api/emisores/software/3/'))
        self.assertEqual(peticion.call_args.kwargs['json'], {'pin': '999'})

    def test_consultar_documentos_recibidos_pasa_los_parametros(self):
        parametros = {'emisor': 77, 'desde': '2026-10-01', 'page': 2}
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(200, {'count': 0, 'results': []}),
        ) as peticion:
            rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k').consultar_documentos_recibidos(parametros)

        metodo, url = peticion.call_args.args
        self.assertEqual((metodo, url), ('GET', 'https://api.rededoc.uk/api/recepcion/documento/'))
        self.assertEqual(peticion.call_args.kwargs['params'], parametros)

    def test_cargar_documentos_recibidos_va_en_multipart_con_timeout_largo(self):
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(201, {'creados': []}),
        ) as peticion:
            resultado = rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k').cargar_documentos_recibidos(
                77, b'PK', 'factura.zip', 'application/zip',
            )

        metodo, url = peticion.call_args.args
        self.assertEqual((metodo, url), ('POST', 'https://api.rededoc.uk/api/recepcion/documento/cargar/'))
        self.assertEqual(peticion.call_args.kwargs['data'], {'emisor': 77})
        self.assertEqual(peticion.call_args.kwargs['files'], {'archivo': ('factura.zip', b'PK', 'application/zip')})
        self.assertEqual(peticion.call_args.kwargs['timeout'], rededoc_servicio.Rededoc.TIMEOUT_CARGAR)
        self.assertEqual(resultado['status'], 201)

    def test_cargar_por_cufe_va_en_json_a_su_endpoint(self):
        casos = (
            ('cargar_cufe_recibido', 'a' * 96, 'cargar-cufe', 'cufe', 'TIMEOUT_CARGAR_CUFE'),
            ('cargar_cufes_recibidos', ['a' * 96], 'cargar-cufes', 'cufes', 'TIMEOUT_CARGAR_CUFES'),
        )
        for metodo_cliente, valor, ruta, campo, timeout in casos:
            with self.subTest(ruta=ruta):
                with mock.patch.object(
                    rededoc_servicio.httpx, 'request', return_value=self._respuesta(201, {}),
                ) as peticion:
                    cliente = rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k')
                    resultado = getattr(cliente, metodo_cliente)(77, valor)

                metodo, url = peticion.call_args.args
                self.assertEqual(
                    (metodo, url), ('POST', f'https://api.rededoc.uk/api/recepcion/documento/{ruta}/'),
                )
                self.assertEqual(peticion.call_args.kwargs['json'], {'emisor': 77, campo: valor})
                self.assertEqual(
                    peticion.call_args.kwargs['timeout'], getattr(rededoc_servicio.Rededoc, timeout),
                )
                self.assertEqual(resultado['status'], 201)

    def test_consultar_correos_recibidos_pasa_los_parametros(self):
        parametros = {'emisor': 77, 'origen': 'carga'}
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(200, {'count': 0, 'results': []}),
        ) as peticion:
            rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k').consultar_correos_recibidos(parametros)

        metodo, url = peticion.call_args.args
        self.assertEqual((metodo, url), ('GET', 'https://api.rededoc.uk/api/recepcion/correo/'))
        self.assertEqual(peticion.call_args.kwargs['params'], parametros)

    def test_consultar_eventos_recibidos_pasa_los_parametros(self):
        parametros = {'emisor': 77, 'codigo': '031'}
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(200, {'count': 0, 'results': []}),
        ) as peticion:
            rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k').consultar_eventos_recibidos(parametros)

        metodo, url = peticion.call_args.args
        self.assertEqual((metodo, url), ('GET', 'https://api.rededoc.uk/api/recepcion/evento/'))
        self.assertEqual(peticion.call_args.kwargs['params'], parametros)

    def test_consultar_adjuntos_recibidos_pasa_los_parametros(self):
        parametros = {'emisor': 77, 'documento': '3f2a9c1e-8b7d-4e6f-a5b4-c3d2e1f0a9b8', 'page': 2}
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(200, {'count': 0, 'results': []}),
        ) as peticion:
            rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k').consultar_adjuntos_recibidos(parametros)

        metodo, url = peticion.call_args.args
        self.assertEqual((metodo, url), ('GET', 'https://api.rededoc.uk/api/recepcion/adjunto/'))
        self.assertEqual(peticion.call_args.kwargs['params'], parametros)

    def test_las_acciones_sobre_un_documento_recibido_mandan_el_emisor_en_la_url(self):
        """Con `?emisor=` rededoc responde 404 si el documento es de otra empresa."""
        cliente = rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k')
        base = 'https://api.rededoc.uk/api/recepcion/documento/d1/'
        casos = {
            'descartar': (lambda: cliente.descartar_documento_recibido('d1', 77), 'POST', base + 'descartar/', None),
            'restaurar': (lambda: cliente.restaurar_documento_recibido('d1', 77), 'POST', base + 'restaurar/', None),
            'evento': (
                lambda: cliente.registrar_evento_recibido('d1', 77, {'codigo': '033'}),
                'POST', base + 'evento/', {'codigo': '033'},
            ),
            'eliminar': (lambda: cliente.eliminar_documento_recibido('d1', 77), 'DELETE', base, None),
        }
        for nombre, (llamada, metodo, url, cuerpo) in casos.items():
            with self.subTest(accion=nombre):
                with mock.patch.object(
                    rededoc_servicio.httpx, 'request', return_value=self._respuesta(200, {}),
                ) as peticion:
                    llamada()

                self.assertEqual(peticion.call_args.args, (metodo, url))
                self.assertEqual(peticion.call_args.kwargs['params'], {'emisor': 77})
                self.assertEqual(peticion.call_args.kwargs['json'], cuerpo)

    def test_descargar_adjunto_recibido_devuelve_los_bytes_y_las_cabeceras(self):
        respuesta = self._respuesta(200, {})
        respuesta.content = b'%PDF-1.7'
        respuesta.headers = {'Content-Type': 'application/pdf', 'Content-Disposition': 'attachment; filename="f.pdf"'}
        with mock.patch.object(rededoc_servicio.httpx, 'request', return_value=respuesta) as peticion:
            resultado = rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k').descargar_adjunto_recibido('a1', 77)

        self.assertEqual(
            peticion.call_args.args, ('GET', 'https://api.rededoc.uk/api/recepcion/adjunto/a1/descargar/'),
        )
        self.assertEqual(peticion.call_args.kwargs['params'], {'emisor': 77})
        self.assertEqual(resultado, {
            'error': False, 'status': 200, 'datos': b'%PDF-1.7',
            'cabeceras': {'Content-Type': 'application/pdf', 'Content-Disposition': 'attachment; filename="f.pdf"'},
        })

    def test_peticion_con_cabeceras_trae_en_none_las_que_no_vinieron(self):
        respuesta = self._respuesta(200, {})
        respuesta.content = b'x'
        respuesta.headers = {'Content-Type': 'text/plain'}
        with mock.patch.object(rededoc_servicio.httpx, 'request', return_value=respuesta):
            resultado = rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k')._peticion(
                'GET', '/x/', binario=True, cabeceras=('Content-Type', 'Content-Disposition'),
            )

        self.assertEqual(resultado['cabeceras'], {'Content-Type': 'text/plain', 'Content-Disposition': None})

    def test_peticion_con_error_no_trae_cabeceras(self):
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(404, {'detail': 'No encontrado.'}),
        ):
            resultado = rededoc_servicio.Rededoc(url='https://api.rededoc.uk', key='k')._peticion(
                'GET', '/x/', binario=True, cabeceras=('Content-Type',),
            )

        self.assertEqual(resultado, {'error': True, 'status': 404, 'datos': {'detail': 'No encontrado.'}})

    def test_la_llave_viaja_en_el_header_authorization(self):
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(200, {}),
        ) as peticion:
            rededoc_servicio.Rededoc(key='PGwRslxy.secreto').estado()

        headers = peticion.call_args.kwargs['headers']
        self.assertEqual(headers['Authorization'], 'Api-Key PGwRslxy.secreto')

    def test_sin_llave_no_manda_authorization(self):
        """Vale para endpoints públicos como /estado/, pero queda en el log."""
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(200, {}),
        ) as peticion:
            rededoc_servicio.Rededoc(key='').estado()

        self.assertNotIn('Authorization', peticion.call_args.kwargs['headers'])

    def test_la_url_base_no_duplica_la_barra(self):
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(200, {}),
        ) as peticion:
            rededoc_servicio.Rededoc(url='https://api.rededoc.uk/', key='k').estado()

        self.assertEqual(peticion.call_args.args[1], 'https://api.rededoc.uk/estado/')

    def test_un_error_http_marca_error_y_conserva_el_status(self):
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(401, {'detail': 'sin permiso'}),
        ):
            resultado = rededoc_servicio.Rededoc(key='mala').estado()

        self.assertEqual(resultado, {'error': True, 'status': 401, 'datos': {'detail': 'sin permiso'}})

    def test_una_respuesta_que_no_es_json_no_revienta(self):
        """Un 502 del proxy llega en HTML; el cliente lo entrega como mensaje."""
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', return_value=self._respuesta(502, None, '<html>Bad Gateway</html>'),
        ):
            resultado = rededoc_servicio.Rededoc(key='k').estado()

        self.assertTrue(resultado['error'])
        self.assertEqual(resultado['status'], 502)
        self.assertIn('Bad Gateway', resultado['datos']['mensaje'])

    def test_si_no_hay_red_devuelve_status_0_sin_propagar_la_excepcion(self):
        with mock.patch.object(
            rededoc_servicio.httpx, 'request', side_effect=httpx.ConnectError('sin ruta al host'),
        ):
            resultado = rededoc_servicio.Rededoc(key='k').estado()

        self.assertTrue(resultado['error'])
        self.assertEqual(resultado['status'], 0)
        self.assertIn('sin ruta al host', resultado['datos']['mensaje'])

    def test_por_defecto_toma_url_y_llave_de_settings(self):
        with self.settings(REDEDOC_URL='https://api.ejemplo.test', REDEDOC_KEY='llave-de-settings'):
            cliente = rededoc_servicio.Rededoc()
        self.assertEqual(cliente.url, 'https://api.ejemplo.test')
        self.assertEqual(cliente.key, 'llave-de-settings')


class _ParametroViewSinPermisos(GenParametroViewSet):
    """Variante sin auth ni throttle: acá se prueba la vista, no la membresía."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _ElectronicoViewSinPermisos(GenElectronicoViewSet):
    """Sin auth ni permisos: acá se prueba la traducción a HTTP, no la membresía."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _RecepcionViewSinPermisos(ComRecepcionViewSet):
    """Sin auth ni permisos: acá se prueba la traducción a HTTP, no la membresía."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _ResolucionViewSinPermisos(GenResolucionViewSet):
    """Sin auth ni permisos: acá se prueba la traducción a HTTP, no la membresía."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _ConfiguracionViewSinPermisos(GenConfiguracionViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _ConfiguracionUsuarioViewSinPermisos(GenConfiguracionUsuarioViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class GenConfiguracionUsuarioViewTests(TenantTestCase):
    """
    La configuración del usuario: siempre la de `request.user`, una fila por usuario.
    """

    def setUp(self):
        self.factory = APIRequestFactory()
        self.sede = GenSede.objects.create(nombre='Norte')
        self.otra_sede = GenSede.objects.create(nombre='Sur')
        self.caja = VenCaja.objects.create(nombre='Caja 1', sede=self.sede)
        self.almacen = InvAlmacen.objects.create(nombre='Principal')

    def _llamar(self, accion, usuario_id=1, cuerpo=None):
        metodo = 'patch' if accion == 'actualizar' else 'get'
        vista = _ConfiguracionUsuarioViewSinPermisos.as_view({metodo: accion})
        url = f'/general/configuracion-usuario/{accion}/'
        if metodo == 'patch':
            peticion = self.factory.patch(url, cuerpo, format='json')
        else:
            peticion = self.factory.get(url)
        force_authenticate(peticion, user=SegUsuario(id=usuario_id))
        return vista(peticion)

    def test_obtener_crea_la_fila_vacia(self):
        respuesta = self._llamar('obtener')

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data, {
            'sede': None, 'sede_nombre': None,
            'almacen': None, 'almacen_nombre': None,
            'caja': None, 'caja_nombre': None,
        })
        self.assertTrue(GenConfiguracionUsuario.objects.filter(usuario_id=1).exists())

    def test_actualizar_guarda_los_tres_y_null_los_quita(self):
        cuerpo = {'sede': self.sede.id, 'almacen': self.almacen.id, 'caja': self.caja.id}
        respuesta = self._llamar('actualizar', cuerpo=cuerpo)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data['sede_nombre'], 'Norte')
        self.assertEqual(respuesta.data['almacen_nombre'], 'Principal')
        self.assertEqual(respuesta.data['caja_nombre'], 'Caja 1')

        respuesta = self._llamar('actualizar', cuerpo={'almacen': None})

        self.assertEqual(respuesta.status_code, 200)
        self.assertIsNone(respuesta.data['almacen'])
        self.assertEqual(respuesta.data['sede'], self.sede.id)

    def test_cada_usuario_tiene_la_suya(self):
        self._llamar('actualizar', usuario_id=1, cuerpo={'sede': self.sede.id})
        self._llamar('actualizar', usuario_id=2, cuerpo={'sede': self.otra_sede.id})

        self.assertEqual(self._llamar('obtener', usuario_id=1).data['sede'], self.sede.id)
        self.assertEqual(self._llamar('obtener', usuario_id=2).data['sede'], self.otra_sede.id)

    def test_la_caja_tiene_que_ser_de_la_sede(self):
        respuesta = self._llamar('actualizar', cuerpo={'sede': self.otra_sede.id, 'caja': self.caja.id})

        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('detail', respuesta.data)

    def test_cambiar_la_sede_valida_contra_la_caja_guardada(self):
        self._llamar('actualizar', cuerpo={'sede': self.sede.id, 'caja': self.caja.id})

        respuesta = self._llamar('actualizar', cuerpo={'sede': self.otra_sede.id})

        self.assertEqual(respuesta.status_code, 400)

    def test_la_caja_inactiva_no_se_acepta(self):
        self.caja.estado_activo = False
        self.caja.save()

        respuesta = self._llamar('actualizar', cuerpo={'caja': self.caja.id})

        self.assertEqual(respuesta.status_code, 400)

    def test_borrar_la_sede_solo_quita_el_valor(self):
        sede = GenSede.objects.create(nombre='Temporal')
        self._llamar('actualizar', cuerpo={'sede': sede.id})

        sede.delete()

        self.assertIsNone(GenConfiguracionUsuario.objects.get(usuario_id=1).sede_id)


class GenParametroViewTests(TenantTestCase):
    """
    La vista de `GenParametro`: se lee por campos, y no se escribe.
    """

    def setUp(self):
        self.factory = APIRequestFactory()
        GenParametro.objects.all().delete()

    def _llamar(self, accion, metodo='get', datos=None, **query):
        vista = _ParametroViewSinPermisos.as_view({metodo: accion})
        peticion = getattr(self.factory, metodo)(f'/general/parametro/{accion}/', datos or query)
        force_authenticate(peticion, user=SegUsuario(id=1))
        return vista(peticion)

    def test_leer_crea_la_fila_si_el_tenant_todavia_no_la_tiene(self):
        respuesta = self._llamar('campos', campos='id,gen_asistente_electronico_venta')

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data['id'], 1)
        self.assertIs(respuesta.data['gen_asistente_electronico_venta'], True)
        self.assertEqual(GenParametro.objects.count(), 1)

    def test_leer_dos_veces_no_duplica_la_fila(self):
        self._llamar('campos', campos='id')
        self._llamar('campos', campos='id')
        self.assertEqual(GenParametro.objects.count(), 1)

    def test_devuelve_el_valor_guardado(self):
        GenParametro.objects.create(id=1, gen_asistente_electronico_venta=False)
        respuesta = self._llamar('campos', campos='gen_asistente_electronico_venta')
        self.assertIs(respuesta.data['gen_asistente_electronico_venta'], False)

    def test_campos_devuelve_solo_lo_pedido(self):
        GenParametro.objects.create(id=1, gen_asistente_electronico_venta=False)
        respuesta = self._llamar('campos', campos='gen_asistente_electronico_venta')

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data, {'gen_asistente_electronico_venta': False})

    def test_campos_sin_parametro_devuelve_400(self):
        respuesta = self._llamar('campos')
        self.assertEqual(respuesta.status_code, 400)

    def test_campos_rechaza_una_columna_inexistente(self):
        """Sin esta validación, `campos` sería un .values() con entrada del cliente."""
        respuesta = self._llamar('campos', campos='gen_asistente_electronico_venta,inventado')

        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('inventado', respuesta.data['detail'])

    def test_campos_repetidos_no_rompen_la_consulta(self):
        respuesta = self._llamar(
            'campos', campos='gen_asistente_electronico_venta,gen_asistente_electronico_venta',
        )
        self.assertEqual(respuesta.status_code, 200)

    def test_la_vista_no_expone_ninguna_accion_de_escritura(self):
        """
        El punto entero del modelo: si el front pudiera escribir, por ejemplo,
        apagar el asistente de facturación electrónica, se saltaría el flujo que lo
        apaga.
        """
        acciones = {
            nombre for nombre in dir(GenParametroViewSet)
            if getattr(getattr(GenParametroViewSet, nombre, None), 'mapping', None)
        }
        # `campos` es la única: el mixin ya no ofrece lectura completa.
        self.assertEqual(acciones, {'campos'})

        metodos = set()
        for nombre in acciones:
            metodos.update(getattr(GenParametroViewSet, nombre).mapping)
        self.assertEqual(metodos, {'get'})

    def test_el_serializer_no_acepta_escritura(self):
        serializer = GenParametroSerializer(
            GenParametro.objects.create(id=1),
            data={'gen_asistente_electronico_venta': False},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data, {})


class GenConfiguracionViewTests(TenantTestCase):
    """
    `GenConfiguracion` comparte el mixin con `GenParametro`, pero sí se escribe.
    """

    def setUp(self):
        self.factory = APIRequestFactory()

    def test_campos_lee_lo_que_se_le_pide(self):
        vista = _ConfiguracionViewSinPermisos.as_view({'get': 'campos'})
        peticion = self.factory.get('/general/configuracion/campos/', {'campos': 'gen_uvt'})
        force_authenticate(peticion, user=SegUsuario(id=1))
        respuesta = vista(peticion)
        self.assertEqual(respuesta.status_code, 200)
        self.assertIn('gen_uvt', respuesta.data)
        # Solo lo pedido: `campos` existe justamente para no traer el resto.
        self.assertEqual(set(respuesta.data), {'gen_uvt'})

    def test_campos_sin_parametro_no_devuelve_la_fila(self):
        """
        Sin `campos` no hay lectura, y no hay otra que la reemplace.

        El mixin no expone una lectura completa a propósito: si la tuviera, toda
        pantalla la usaría y nadie sabría cuánto está trayendo (ver el docstring
        de `SingletonMixin`). Esta prueba fija esa decisión.
        """
        vista = _ConfiguracionViewSinPermisos.as_view({'get': 'campos'})
        peticion = self.factory.get('/general/configuracion/campos/')
        force_authenticate(peticion, user=SegUsuario(id=1))
        self.assertEqual(vista(peticion).status_code, 400)

        self.assertFalse(hasattr(_ConfiguracionViewSinPermisos, 'obtener'))

    def test_correo_copia_se_guarda_limpio(self):
        from general.serializers.configuracion import GenConfiguracionSerializer

        serializer = GenConfiguracionSerializer(
            data={'gen_empresa_correo_copia': ' cartera@ejemplo.com ; ;gerencia@ejemplo.com; '}, partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(
            serializer.validated_data['gen_empresa_correo_copia'], 'cartera@ejemplo.com;gerencia@ejemplo.com',
        )

    def test_correo_copia_vacio_es_sin_copia(self):
        from general.serializers.configuracion import GenConfiguracionSerializer

        serializer = GenConfiguracionSerializer(data={'gen_empresa_correo_copia': ''}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data['gen_empresa_correo_copia'], '')

    def test_correo_copia_rechaza_un_correo_invalido(self):
        from general.serializers.configuracion import GenConfiguracionSerializer

        serializer = GenConfiguracionSerializer(
            data={'gen_empresa_correo_copia': 'cartera@ejemplo.com;no-es-correo'}, partial=True,
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn('no-es-correo', str(serializer.errors['gen_empresa_correo_copia'][0]))

    def _campos(self, campos):
        vista = _ConfiguracionViewSinPermisos.as_view({'get': 'campos'})
        peticion = self.factory.get('/general/configuracion/campos/', {'campos': campos})
        force_authenticate(peticion, user=SegUsuario(id=1))
        return vista(peticion)

    def test_campos_lee_el_nombre_de_un_relacionado_que_expone_el_serializer(self):
        item = GenItem.objects.create(nombre='Administración AIU')
        GenConfiguracion.objects.update_or_create(id=1, defaults={'ven_item_administracion': item})

        respuesta = self._campos(
            'ven_item_utilidad_nombre,ven_item_administracion,gen_uvt,ven_item_administracion_nombre,'
            'ven_item_administracion_nombre',
        )

        self.assertEqual(respuesta.status_code, 200)
        # En el orden pedido, sin repetidos, y un FK vacío da su nombre en null.
        self.assertEqual(list(respuesta.data), [
            'ven_item_utilidad_nombre', 'ven_item_administracion', 'gen_uvt', 'ven_item_administracion_nombre',
        ])
        self.assertEqual(respuesta.data['ven_item_administracion'], item.id)
        self.assertEqual(respuesta.data['ven_item_administracion_nombre'], 'Administración AIU')
        self.assertIsNone(respuesta.data['ven_item_utilidad_nombre'])

    def test_campos_lee_hum_entidad_riesgo_nombre_aunque_no_haya_fila(self):
        GenConfiguracion.objects.all().delete()

        respuesta = self._campos('hum_entidad_riesgo_nombre')

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data, {'hum_entidad_riesgo_nombre': None})

    def test_campos_rechaza_un_relacionado_que_el_serializer_no_declara(self):
        for campo in ('ven_item_administracion__nombre', 'ven_item_administracion_codigo', 'gen_uvt_nombre'):
            with self.subTest(campo=campo):
                respuesta = self._campos(f'gen_uvt,{campo}')

                self.assertEqual(respuesta.status_code, 400)
                self.assertEqual(respuesta.data, {'detail': f'Campos no válidos: {campo}'})

    def test_actualizar_sigue_escribiendo(self):
        vista = _ConfiguracionViewSinPermisos.as_view({'patch': 'actualizar'})
        peticion = self.factory.patch('/general/configuracion/actualizar/', {'gen_uvt': '47065'})
        force_authenticate(peticion, user=SegUsuario(id=1))
        respuesta = vista(peticion)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(GenConfiguracion.objects.get(id=1).gen_uvt, Decimal('47065'))

    def _actualizar(self, cuerpo):
        vista = _ConfiguracionViewSinPermisos.as_view({'patch': 'actualizar'})
        peticion = self.factory.patch('/general/configuracion/actualizar/', cuerpo, format='json')
        force_authenticate(peticion, user=SegUsuario(id=1))
        return vista(peticion)

    def test_actualizar_no_escribe_el_id(self):
        respuesta = self._actualizar({'id': 5, 'gen_uvt': '1'})

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data['id'], 1)
        self.assertFalse(GenConfiguracion.objects.filter(id=5).exists())

    def test_com_recepcion_recibe_guarda_la_persona_y_null_la_quita(self):
        GenIdentificacion.objects.update_or_create(id=3, defaults={'nombre': 'Cédula', 'codigo': '13'})
        persona = {
            'identificacion': 3, 'numero_identificacion': '1020304050',
            'nombres': 'Ana', 'apellidos': 'Ruiz', 'cargo': 'Almacén',
        }

        respuesta = self._actualizar({'com_recepcion_recibe': {**persona, 'sobra': 'x'}})

        self.assertEqual(respuesta.status_code, 200)
        # Solo los campos de la persona: lo que sobra no se guarda en el JSON.
        self.assertEqual(GenConfiguracion.objects.get(id=1).com_recepcion_recibe, persona)
        self.assertEqual(respuesta.data['com_recepcion_recibe'], persona)

        respuesta = self._actualizar({'com_recepcion_recibe': None})

        self.assertEqual(respuesta.status_code, 200)
        self.assertIsNone(GenConfiguracion.objects.get(id=1).com_recepcion_recibe)

    def test_com_recepcion_recibe_valida_la_persona(self):
        GenIdentificacion.objects.update_or_create(id=3, defaults={'nombre': 'Cédula', 'codigo': '13'})
        persona = {'identificacion': 3, 'numero_identificacion': '1020304050', 'nombres': 'Ana', 'apellidos': 'Ruiz'}
        invalidos = (
            {**persona, 'identificacion': 999},
            {k: v for k, v in persona.items() if k != 'apellidos'},
            {**persona, 'nombres': 'x' * 101},
            'Ana Ruiz',
        )
        for valor in invalidos:
            with self.subTest(valor=valor):
                respuesta = self._actualizar({'com_recepcion_recibe': valor})

                self.assertEqual(respuesta.status_code, 400)
                self.assertIn('detail', respuesta.data)
                self.assertIsNone(GenConfiguracion.objects.get(id=1).com_recepcion_recibe)


class FacturaElectronicaCrearEmisorTests(TenantTestCase):
    """
    La creación del emisor en rededoc. No sale a la red: se reemplaza el cliente.
    """

    def setUp(self):
        GenParametro.objects.all().delete()
        self.configuracion = GenConfiguracion.objects.get_or_create(id=1)[0]
        # El tenant de pruebas no carga los catálogos, así que el catálogo mínimo
        # se arma acá: ciudad -> estado -> país es la cadena que usa el payload.
        pais = GenPais.objects.create(id=250, nombre='Colombia', codigo='CO')
        estado = GenEstado.objects.create(id=1, nombre='Antioquia', codigo='05', pais=pais)
        ciudad = GenCiudad.objects.create(id=1, nombre='Medellín', codigo='05001', estado=estado)
        identificacion = GenIdentificacion.objects.create(
            id=6, nombre='Número de identificación tributaria', codigo='31',
        )
        tipo_persona = GenTipoPersona.objects.create(id=1, nombre='Jurídica')
        self.configuracion.gen_empresa_razon_social = 'Semantica Digital S.A.S'
        self.configuracion.gen_empresa_numero_identificacion = '901192048'
        self.configuracion.gen_empresa_digito_verificacion = '8'
        self.configuracion.gen_empresa_identificacion = identificacion
        self.configuracion.gen_empresa_tipo_persona = tipo_persona
        self.configuracion.gen_empresa_ciudad = ciudad
        self.configuracion.gen_empresa_direccion = 'Calle 10 # 20-30'
        self.configuracion.gen_empresa_telefono = '3205015059'
        self.configuracion.gen_empresa_correo = 'contacto@ejemplo.com'
        self.configuracion.save()
        self.ciudad = ciudad

    def _cliente(self, crear=None):
        cliente = mock.Mock(spec=rededoc_servicio.Rededoc)
        cliente.crear_emisor.return_value = crear or {
            'error': False, 'status': 201, 'datos': {'id': 77},
        }
        return cliente

    def test_guarda_el_id_del_emisor_y_no_termina_el_asistente(self):
        """Tener emisor no es haber terminado: `gen_asistente_electronico_venta` va aparte."""
        cliente = self._cliente()
        parametro = factura_electronica.emisor_crear(cliente=cliente)

        self.assertEqual(parametro.gen_rededoc_emisor, 77)
        self.assertEqual(GenParametro.objects.get(id=1).gen_rededoc_emisor, 77)
        self.assertIs(GenParametro.objects.get(id=1).gen_asistente_electronico_venta, True)

    def test_el_payload_sale_de_la_configuracion(self):
        cliente = self._cliente()
        factura_electronica.emisor_crear(cliente=cliente)

        payload = cliente.crear_emisor.call_args.args[0]
        self.assertEqual(payload['cuenta'], 1)
        # El tenant: rededoc lo devuelve como `cliente` en los avisos del webhook.
        self.assertEqual(payload['referencia_externa'], str(self.tenant.id))
        self.assertEqual(payload['razon_social'], 'Semantica Digital S.A.S')
        self.assertEqual(payload['numero_identificacion'], '901192048')
        self.assertEqual(payload['direccion'], 'Calle 10 # 20-30')
        self.assertEqual(payload['telefono'], '3205015059')
        self.assertEqual(payload['correo'], 'contacto@ejemplo.com')
        # Tipo de identificación por código DIAN; el resto por id.
        self.assertEqual(payload['tipo_identificacion'], 31)
        self.assertEqual(payload['tipo_organizacion'], 1)
        self.assertEqual(payload['municipio'], 1)
        self.assertEqual(payload['departamento'], 1)
        self.assertEqual(payload['pais'], 250)
        self.assertNotIn('nombre_comercial', payload)
        self.assertNotIn('digito_verificacion', payload)

    def test_si_falta_un_dato_dice_cual_y_no_llama_a_rededoc(self):
        cliente = self._cliente()
        faltantes = {
            'gen_empresa_razon_social': ('', 'razón social'),
            'gen_empresa_numero_identificacion': ('', 'número de identificación'),
            'gen_empresa_identificacion': (None, 'tipo de identificación'),
            'gen_empresa_tipo_persona': (None, 'tipo de organización'),
            'gen_empresa_ciudad': (None, 'ciudad'),
            'gen_empresa_direccion': (None, 'dirección'),
            'gen_empresa_correo': ('', 'correo'),
        }
        for campo, (vacio, esperado) in faltantes.items():
            with self.subTest(campo=campo):
                original = getattr(self.configuracion, campo)
                setattr(self.configuracion, campo, vacio)
                self.configuracion.save()

                with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                    factura_electronica.emisor_crear(cliente=cliente)

                self.assertEqual(caso.exception.status, 400)
                self.assertIn(esperado, caso.exception.cuerpo['detail'])

                setattr(self.configuracion, campo, original)
                self.configuracion.save()

        cliente.crear_emisor.assert_not_called()

    def test_si_el_emisor_ya_existe_es_un_error_que_lo_dice(self):
        """
        La unicidad del NIT la valida rededoc, no nosotros: acá no se consulta
        antes de crear, y su rechazo es el que ve el usuario.
        """
        cliente = self._cliente(crear={
            'error': True, 'status': 400,
            'datos': {'detail': 'Ya existe un emisor con ese número de identificación.'},
        })
        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.emisor_crear(cliente=cliente)

        self.assertEqual(caso.exception.cuerpo, {
            'detail': 'Ya existe un emisor con ese número de identificación.',
        })
        self.assertEqual(caso.exception.status, 400)
        self.assertFalse(GenParametro.objects.filter(gen_rededoc_emisor__isnull=False).exists())

    def test_un_rechazo_de_rededoc_es_400_y_no_guarda_el_emisor(self):
        cliente = self._cliente(crear={
            'error': True, 'status': 400, 'datos': {'razon_social': ['Requerido']},
        })
        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.emisor_crear(cliente=cliente)

        self.assertEqual(caso.exception.status, 400)
        self.assertFalse(GenParametro.objects.filter(gen_rededoc_emisor__isnull=False).exists())

    def test_el_error_de_rededoc_sube_tal_cual(self):
        """
        Rededoc responde con la misma forma que nosotros, así que envolverlo dejaba
        al front con el error anidado dentro del error y un mensaje externo que no
        era el de verdad.
        """
        cuerpo = {'detail': 'No se pudo validar el NIT contra el RUES.', 'errores': {}}
        cliente = self._cliente(crear={'error': True, 'status': 503, 'datos': cuerpo})
        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.emisor_crear(cliente=cliente)

        self.assertEqual(caso.exception.cuerpo, cuerpo)
        self.assertEqual(caso.exception.status, 502)

    def test_un_rechazo_por_campos_tambien_sube_tal_cual(self):
        cliente = self._cliente(crear={
            'error': True, 'status': 400, 'datos': {'razon_social': ['Requerido']},
        })
        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.emisor_crear(cliente=cliente)

        # Sube sin envolver, con el `detail` que exige el estándar de errores.
        self.assertEqual(caso.exception.cuerpo, {
            'detail': 'razon_social: Requerido', 'razon_social': ['Requerido'],
        })
        self.assertEqual(caso.exception.status, 400)

    def test_si_rededoc_no_responde_es_502_y_no_guarda_el_emisor(self):
        cliente = self._cliente(crear={'error': True, 'status': 0, 'datos': {'mensaje': 'timeout'}})
        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.emisor_crear(cliente=cliente)

        self.assertEqual(caso.exception.status, 502)
        self.assertFalse(GenParametro.objects.filter(gen_rededoc_emisor__isnull=False).exists())


class FacturaElectronicaEmisorConsultarActualizarTests(TenantTestCase):
    """
    Consulta, actualización y desvinculación del emisor. No sale a la red: se
    reemplaza el cliente.
    """

    def setUp(self):
        GenParametro.objects.all().delete()
        GenParametro.objects.create(id=1, gen_rededoc_emisor=77)
        self.cliente = mock.Mock(spec=rededoc_servicio.Rededoc)

    def test_crear_con_emisor_guardado_es_error_y_no_llama_a_rededoc(self):
        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.emisor_crear(cliente=self.cliente)

        self.assertEqual(caso.exception.status, 400)
        self.assertEqual(caso.exception.cuerpo['detail'], 'El emisor ya está registrado.')
        self.cliente.crear_emisor.assert_not_called()

    def test_consultar_pide_el_emisor_guardado(self):
        self.cliente.consultar_emisor.return_value = {'error': False, 'status': 200, 'datos': {'id': 77}}

        datos = factura_electronica.emisor_consultar(cliente=self.cliente)

        self.cliente.consultar_emisor.assert_called_once_with(77)
        self.assertEqual(datos, {'id': 77})

    def test_actualizar_hace_patch_al_emisor_guardado_con_la_configuracion(self):
        configuracion = GenConfiguracion.objects.get_or_create(id=1)[0]
        pais = GenPais.objects.create(id=46, nombre='Colombia', codigo='CO')
        estado = GenEstado.objects.create(id=1, nombre='Antioquia', codigo='05', pais=pais)
        configuracion.gen_empresa_ciudad = GenCiudad.objects.create(id=1, nombre='Medellín', codigo='05001', estado=estado)
        configuracion.gen_empresa_tipo_persona = GenTipoPersona.objects.create(id=1, nombre='Jurídica')
        configuracion.gen_empresa_razon_social = 'Semantica Digital S.A.S'
        configuracion.gen_empresa_direccion = 'Calle 10 # 20-30'
        configuracion.gen_empresa_correo = 'contacto@ejemplo.com'
        configuracion.gen_empresa_numero_identificacion = '900111222'
        configuracion.save()
        self.cliente.actualizar_emisor.return_value = {'error': False, 'status': 200, 'datos': {'id': 77}}

        factura_electronica.emisor_actualizar(cliente=self.cliente)

        # Solo lo que rededoc deja cambiar: la identificación se fija en el alta.
        self.cliente.actualizar_emisor.assert_called_once_with(77, {
            'razon_social': 'Semantica Digital S.A.S',
            'tipo_organizacion': 1,
            'direccion': 'Calle 10 # 20-30',
            'pais': 46,
            'departamento': 1,
            'municipio': 1,
            'correo': 'contacto@ejemplo.com',
            'correo_copia': '',
        })

    def test_actualizar_manda_el_correo_en_copia(self):
        configuracion = GenConfiguracion.objects.get_or_create(id=1)[0]
        pais = GenPais.objects.create(id=46, nombre='Colombia', codigo='CO')
        estado = GenEstado.objects.create(id=1, nombre='Antioquia', codigo='05', pais=pais)
        configuracion.gen_empresa_ciudad = GenCiudad.objects.create(id=1, nombre='Medellín', codigo='05001', estado=estado)
        configuracion.gen_empresa_tipo_persona = GenTipoPersona.objects.create(id=1, nombre='Jurídica')
        configuracion.gen_empresa_razon_social = 'Semantica Digital S.A.S'
        configuracion.gen_empresa_direccion = 'Calle 10 # 20-30'
        configuracion.gen_empresa_correo = 'contacto@ejemplo.com'
        configuracion.gen_empresa_correo_copia = 'cartera@ejemplo.com;gerencia@ejemplo.com'
        configuracion.save()
        self.cliente.actualizar_emisor.return_value = {'error': False, 'status': 200, 'datos': {'id': 77}}

        factura_electronica.emisor_actualizar(cliente=self.cliente)

        payload = self.cliente.actualizar_emisor.call_args.args[1]
        self.assertEqual(payload['correo_copia'], 'cartera@ejemplo.com;gerencia@ejemplo.com')

    def test_actualizar_si_falta_un_dato_no_llama_a_rededoc(self):
        GenConfiguracion.objects.get_or_create(id=1)

        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.emisor_actualizar(cliente=self.cliente)

        self.assertEqual(caso.exception.status, 400)
        self.cliente.actualizar_emisor.assert_not_called()

    def test_certificado_consultar_pide_los_del_emisor_guardado(self):
        self.cliente.consultar_certificados.return_value = {
            'error': False, 'status': 200, 'datos': {'count': 1, 'results': [{'id': 5}]},
        }

        datos = factura_electronica.certificado_consultar(cliente=self.cliente)

        self.cliente.consultar_certificados.assert_called_once_with(77)
        self.assertEqual(datos, {'count': 1, 'results': [{'id': 5}]})

    def test_software_consultar_pide_los_del_emisor_guardado_con_su_modulo(self):
        self.cliente.consultar_software.return_value = {
            'error': False, 'status': 200, 'datos': {'count': 1, 'results': [{'id': 3}]},
        }
        for modulo in (None, 'facturacion'):
            with self.subTest(modulo=modulo):
                self.cliente.consultar_software.reset_mock()

                datos = factura_electronica.software_consultar(modulo, cliente=self.cliente)

                self.cliente.consultar_software.assert_called_once_with(77, modulo)
                self.assertEqual(datos, {'count': 1, 'results': [{'id': 3}]})

    def test_software_crear_manda_el_emisor_guardado_y_devuelve_lo_de_rededoc(self):
        self.cliente.crear_software.return_value = {'error': False, 'status': 201, 'datos': {'id': 3}}

        datos = factura_electronica.software_crear(
            'nomina', '94966156-8084-428b-b1b1-a903a053aed1', '12345', '0d26ba8c-8584-4199-b210-2ddc063c3ddd',
            cliente=self.cliente,
        )

        self.cliente.crear_software.assert_called_once_with({
            'emisor': 77,
            'tipo': 'nomina',
            'identificador': '94966156-8084-428b-b1b1-a903a053aed1',
            'pin': '12345',
            'test_set_id': '0d26ba8c-8584-4199-b210-2ddc063c3ddd',
        })
        self.assertEqual(datos, {'id': 3})

    def test_software_crear_rechazado_por_rededoc_sube_su_mensaje(self):
        cuerpo = {'detail': 'El emisor ya tiene un software DIAN de nómina electrónica.', 'errores': []}
        self.cliente.crear_software.return_value = {'error': True, 'status': 400, 'datos': cuerpo}

        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.software_crear('nomina', 'sw', '12345', 'ts', cliente=self.cliente)

        self.assertEqual(caso.exception.status, 400)
        self.assertEqual(caso.exception.cuerpo['detail'], cuerpo['detail'])

    def test_software_actualizar_verifica_el_emisor_y_manda_solo_lo_recibido(self):
        self.cliente.consultar_un_software.return_value = {
            'error': False, 'status': 200, 'datos': {'id': 3, 'emisor': 77, 'tipo': 'facturacion'},
        }
        self.cliente.actualizar_software.return_value = {'error': False, 'status': 200, 'datos': {'id': 3}}

        datos = factura_electronica.software_actualizar(3, {'pin': '999'}, cliente=self.cliente)

        self.cliente.consultar_un_software.assert_called_once_with(3)
        self.cliente.actualizar_software.assert_called_once_with(3, {'pin': '999'})
        self.assertEqual(datos, {'id': 3})

    def test_software_actualizar_ajeno_o_inexistente_es_404_y_no_hace_patch(self):
        casos = {
            'de otro emisor': {'error': False, 'status': 200, 'datos': {'id': 3, 'emisor': 88}},
            'inexistente': {'error': True, 'status': 404, 'datos': {'detail': 'No encontrado.'}},
        }
        for nombre, consulta in casos.items():
            with self.subTest(caso=nombre):
                self.cliente.consultar_un_software.return_value = consulta

                with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                    factura_electronica.software_actualizar(3, {'pin': '999'}, cliente=self.cliente)

                self.assertEqual(caso.exception.status, 404)
                self.assertEqual(caso.exception.cuerpo['detail'], 'El software no existe.')
        self.cliente.actualizar_software.assert_not_called()

    def test_software_actualizar_con_rededoc_caido_es_502_y_no_hace_patch(self):
        self.cliente.consultar_un_software.return_value = {'error': True, 'status': 0, 'datos': {'mensaje': 'x'}}

        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.software_actualizar(3, {'pin': '999'}, cliente=self.cliente)

        self.assertEqual(caso.exception.status, 502)
        self.cliente.actualizar_software.assert_not_called()

    def _recepcion(self, filtros):
        return factura_electronica.recepcion_documento(filtros, cliente=self.cliente)

    def test_recepcion_manda_el_emisor_guardado_y_sin_fechas_no_filtra_por_fecha(self):
        self.cliente.consultar_documentos_recibidos.return_value = {
            'error': False, 'status': 200,
            'datos': {
                'count': 47, 'next': 'https://api.rededoc.uk/api/recepcion/documento/?emisor=77&page=2',
                'previous': None, 'results': [{'id': 'abc'}],
            },
        }

        datos = self._recepcion({})

        # Sin rango por defecto: un documento emitido hace meses y recibido hoy se ve igual.
        self.cliente.consultar_documentos_recibidos.assert_called_once_with({
            'emisor': 77, 'page': 1, 'page_size': 25,
        })
        # Ni `next` ni `previous`: son URL de la API de rededoc.
        self.assertEqual(datos, {
            'count': 47, 'page': 1, 'page_size': 25,
            'desde': None, 'hasta': None, 'results': [{'id': 'abc'}],
        })

    def test_recepcion_sin_datos_responde_vacio(self):
        self.cliente.consultar_documentos_recibidos.return_value = {'error': False, 'status': 200, 'datos': {}}

        datos = self._recepcion({})

        self.assertEqual((datos['count'], datos['results']), (0, []))

    def test_recepcion_pasa_los_filtros_y_con_una_sola_fecha_deja_el_rango_abierto(self):
        self.cliente.consultar_documentos_recibidos.return_value = {'error': False, 'status': 200, 'datos': {}}

        self._recepcion({
            'desde': date(2026, 9, 15), 'page': 3, 'page_size': 100, 'search': 'Andina',
            'documento_tipo': 'nota_credito', 'proveedor': '800111222', 'correo': 9, 'ordering': '-total_a_pagar',
        })

        self.cliente.consultar_documentos_recibidos.assert_called_once_with({
            'emisor': 77, 'desde': '2026-09-15', 'page': 3, 'page_size': 100, 'search': 'Andina',
            'documento_tipo': 'nota_credito', 'proveedor': '800111222', 'correo': 9, 'ordering': '-total_a_pagar',
        })

    def test_recepcion_no_deja_que_un_emisor_del_filtro_reemplace_el_guardado(self):
        self.cliente.consultar_documentos_recibidos.return_value = {'error': False, 'status': 200, 'datos': {}}

        self._recepcion({'emisor': 88})

        self.assertEqual(self.cliente.consultar_documentos_recibidos.call_args.args[0]['emisor'], 77)

    def test_recepcion_un_rechazo_de_rededoc_es_400_y_una_caida_502(self):
        for status_rededoc, esperado in ((400, 400), (0, 502)):
            with self.subTest(status_rededoc=status_rededoc):
                self.cliente.consultar_documentos_recibidos.return_value = {
                    'error': True, 'status': status_rededoc, 'datos': {'detail': 'Falló'},
                }

                with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                    self._recepcion({})

                self.assertEqual(caso.exception.status, esperado)

    def _correos(self, filtros):
        return factura_electronica.recepcion_correo(filtros, cliente=self.cliente)

    def test_recepcion_correo_manda_el_emisor_guardado_y_sin_fechas_no_filtra_por_fecha(self):
        self.cliente.consultar_correos_recibidos.return_value = {
            'error': False, 'status': 200,
            'datos': {'count': 3, 'next': 'https://api.rededoc.uk/x?page=2', 'previous': None, 'results': []},
        }

        datos = self._correos({'emisor': 88})

        self.cliente.consultar_correos_recibidos.assert_called_once_with({
            'emisor': 77, 'page': 1, 'page_size': 25,
        })
        self.assertEqual(datos, {
            'count': 3, 'page': 1, 'page_size': 25,
            'desde': None, 'hasta': None, 'results': [],
        })

    def test_recepcion_correo_pasa_los_filtros(self):
        self.cliente.consultar_correos_recibidos.return_value = {'error': False, 'status': 200, 'datos': {}}

        self._correos({
            'hasta': date(2026, 10, 5), 'page': 2, 'page_size': 50, 'search': 'proveedor@',
            'estado': 'error', 'origen': 'correo', 'ordering': 'estado',
        })

        self.cliente.consultar_correos_recibidos.assert_called_once_with({
            'emisor': 77, 'hasta': '2026-10-05', 'page': 2, 'page_size': 50, 'search': 'proveedor@',
            'estado': 'error', 'origen': 'correo', 'ordering': 'estado',
        })

    def test_recepcion_correo_deja_solo_los_documentos_del_emisor_y_oculta_lo_de_rededoc(self):
        self.cliente.consultar_correos_recibidos.return_value = {
            'error': False, 'status': 200,
            'datos': {'count': 2, 'results': [
                {
                    'id': 1, 'emisor': 77, 'asunto': 'Factura', 'estado': 'procesado',
                    'raw_key': 'inbound/2026/10/abc.eml', 'usuario': 'torio@rededoc.co',
                    'documentos': [{'id': 'a', 'emisor': 77}, {'id': 'b', 'emisor': 88}, {'id': 'c', 'emisor': '77'}],
                },
                {'id': 2, 'emisor': 77, 'asunto': 'Sin nada', 'raw_key': 'x', 'usuario': None, 'documentos': None},
            ]},
        }

        datos = self._correos({})

        self.assertEqual(datos['results'], [
            {'id': 1, 'emisor': 77, 'asunto': 'Factura', 'estado': 'procesado',
             'documentos': [{'id': 'a', 'emisor': 77}, {'id': 'c', 'emisor': '77'}]},
            {'id': 2, 'emisor': 77, 'asunto': 'Sin nada', 'documentos': []},
        ])

    def test_recepcion_correo_un_rechazo_de_rededoc_es_400_y_una_caida_502(self):
        for status_rededoc, esperado in ((400, 400), (0, 502)):
            with self.subTest(status_rededoc=status_rededoc):
                self.cliente.consultar_correos_recibidos.return_value = {
                    'error': True, 'status': status_rededoc, 'datos': {'detail': 'Falló'},
                }

                with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                    self._correos({})

                self.assertEqual(caso.exception.status, esperado)

    def test_recepcion_evento_manda_el_emisor_guardado_sin_rango_de_fechas(self):
        self.cliente.consultar_eventos_recibidos.return_value = {
            'error': False, 'status': 200,
            'datos': {'count': 30, 'next': 'https://api.rededoc.uk/x?page=2', 'previous': None, 'results': []},
        }

        datos = factura_electronica.recepcion_evento({'emisor': 88}, cliente=self.cliente)

        self.cliente.consultar_eventos_recibidos.assert_called_once_with({'emisor': 77, 'page': 1, 'page_size': 25})
        self.assertEqual(datos, {
            'count': 30, 'page': 1, 'page_size': 25, 'desde': None, 'hasta': None, 'results': [],
        })

    def test_recepcion_evento_pasa_los_filtros_con_el_documento_como_texto(self):
        self.cliente.consultar_eventos_recibidos.return_value = {'error': False, 'status': 200, 'datos': {}}
        documento = uuid_lib.UUID('3f2a9c1e-8b7d-4e6f-a5b4-c3d2e1f0a9b8')

        factura_electronica.recepcion_evento({
            'documento': documento, 'estado': 'rechazado', 'codigo': '031', 'ordering': '-numero',
            'page': 2, 'page_size': 50,
        }, cliente=self.cliente)

        self.cliente.consultar_eventos_recibidos.assert_called_once_with({
            'emisor': 77, 'documento': '3f2a9c1e-8b7d-4e6f-a5b4-c3d2e1f0a9b8', 'estado': 'rechazado',
            'codigo': '031', 'ordering': '-numero', 'page': 2, 'page_size': 50,
        })

    def test_recepcion_evento_oculta_el_usuario_de_rededoc(self):
        self.cliente.consultar_eventos_recibidos.return_value = {
            'error': False, 'status': 200,
            'datos': {'count': 1, 'results': [
                {'id': 'e1', 'emisor': 77, 'codigo': '030', 'estado': 'registrado', 'usuario': 5},
            ]},
        }

        datos = factura_electronica.recepcion_evento({}, cliente=self.cliente)

        self.assertEqual(datos['results'], [{'id': 'e1', 'emisor': 77, 'codigo': '030', 'estado': 'registrado'}])

    def test_recepcion_evento_un_rechazo_de_rededoc_es_400_y_una_caida_502(self):
        for status_rededoc, esperado in ((400, 400), (0, 502)):
            with self.subTest(status_rededoc=status_rededoc):
                self.cliente.consultar_eventos_recibidos.return_value = {
                    'error': True, 'status': status_rededoc, 'datos': {'detail': 'Falló'},
                }

                with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                    factura_electronica.recepcion_evento({}, cliente=self.cliente)

                self.assertEqual(caso.exception.status, esperado)

    def test_software_consultar_ordena_por_id_descendente(self):
        self.cliente.consultar_software.return_value = {
            'error': False, 'status': 200,
            'datos': {'count': 3, 'results': [{'id': 4}, {'id': 9}, {'id': 6}]},
        }

        datos = factura_electronica.software_consultar(cliente=self.cliente)

        self.assertEqual([software['id'] for software in datos['results']], [9, 6, 4])
        self.assertEqual(datos['count'], 3)

    def test_recepcion_pasa_los_filtros_de_estado(self):
        self.cliente.consultar_documentos_recibidos.return_value = {'error': False, 'status': 200, 'datos': {}}

        self._recepcion({
            'verificacion_estado': 'invalido', 'radian_estado': 'acuse',
            'estado_recepcion': 'false', 'estado_descartado': 'true',
        })

        parametros = self.cliente.consultar_documentos_recibidos.call_args.args[0]
        self.assertEqual(
            {clave: parametros[clave] for clave in (
                'verificacion_estado', 'radian_estado', 'estado_recepcion', 'estado_descartado',
            )},
            {'verificacion_estado': 'invalido', 'radian_estado': 'acuse',
             'estado_recepcion': 'false', 'estado_descartado': 'true'},
        )

    # ---- adjuntos ----

    def test_recepcion_adjunto_manda_el_emisor_guardado_y_el_documento_como_texto(self):
        self.cliente.consultar_adjuntos_recibidos.return_value = {
            'error': False, 'status': 200,
            'datos': {'count': 12, 'next': 'https://api.rededoc.uk/x?page=2', 'previous': None,
                      'results': [{'id': 'a1'}]},
        }
        documento = uuid_lib.UUID('3f2a9c1e-8b7d-4e6f-a5b4-c3d2e1f0a9b8')

        datos = factura_electronica.recepcion_adjunto(
            {'emisor': 88, 'documento': documento, 'rol': 'pdf', 'search': ''}, cliente=self.cliente,
        )

        self.cliente.consultar_adjuntos_recibidos.assert_called_once_with({
            'emisor': 77, 'documento': '3f2a9c1e-8b7d-4e6f-a5b4-c3d2e1f0a9b8', 'rol': 'pdf', 'page': 1,
        })
        self.assertEqual(datos, {'count': 12, 'page': 1, 'page_size': 10, 'results': [{'id': 'a1'}]})

    def test_recepcion_adjunto_un_rechazo_de_rededoc_es_400_y_una_caida_502(self):
        for status_rededoc, esperado in ((400, 400), (0, 502)):
            with self.subTest(status_rededoc=status_rededoc):
                self.cliente.consultar_adjuntos_recibidos.return_value = {
                    'error': True, 'status': status_rededoc, 'datos': {'detail': 'Falló'},
                }

                with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                    factura_electronica.recepcion_adjunto({}, cliente=self.cliente)

                self.assertEqual(caso.exception.status, esperado)

    def _descarga(self, cabeceras):
        self.cliente.descargar_adjunto_recibido.return_value = {
            'error': False, 'status': 200, 'datos': b'contenido', 'cabeceras': cabeceras,
        }
        return factura_electronica.recepcion_adjunto_descargar('a1', cliente=self.cliente)

    def test_recepcion_adjunto_descargar_devuelve_contenido_tipo_y_disposicion(self):
        resultado = self._descarga({
            'Content-Type': 'application/pdf', 'Content-Disposition': 'attachment; filename="factura.pdf"',
        })

        self.cliente.descargar_adjunto_recibido.assert_called_once_with('a1', 77)
        self.assertEqual(resultado, (b'contenido', 'application/pdf', 'attachment; filename="factura.pdf"'))

    def test_recepcion_adjunto_descargar_siempre_es_descarga(self):
        """Un HTML o SVG de un tercero nunca se abre en el navegador con el origen de torio."""
        casos = (
            ({'Content-Type': 'text/html', 'Content-Disposition': 'inline; filename="x.html"'}, 'text/html'),
            ({'Content-Type': None, 'Content-Disposition': None}, 'application/octet-stream'),
            ({}, 'application/octet-stream'),
        )
        for cabeceras, tipo in casos:
            with self.subTest(cabeceras=cabeceras):
                _, tipo_contenido, disposicion = self._descarga(cabeceras)

                self.assertEqual(tipo_contenido, tipo)
                self.assertEqual(disposicion, 'attachment')

    def test_recepcion_adjunto_descargar_ajeno_o_inexistente_es_404(self):
        for status_rededoc, esperado in ((404, 404), (400, 400), (0, 502)):
            with self.subTest(status_rededoc=status_rededoc):
                self.cliente.descargar_adjunto_recibido.return_value = {
                    'error': True, 'status': status_rededoc, 'datos': {'detail': 'Falló'},
                }

                with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                    factura_electronica.recepcion_adjunto_descargar('a1', cliente=self.cliente)

                self.assertEqual(caso.exception.status, esperado)
                if esperado == 404:
                    self.assertEqual(caso.exception.cuerpo['detail'], 'El adjunto no existe.')

    # ---- acciones sobre un documento recibido ----

    def _acciones_documento(self):
        return {
            'descartar': (
                'descartar_documento_recibido',
                lambda: factura_electronica.recepcion_documento_descartar('d1', cliente=self.cliente),
            ),
            'restaurar': (
                'restaurar_documento_recibido',
                lambda: factura_electronica.recepcion_documento_restaurar('d1', cliente=self.cliente),
            ),
            'eliminar': (
                'eliminar_documento_recibido',
                lambda: factura_electronica.recepcion_documento_eliminar('d1', cliente=self.cliente),
            ),
        }

    def test_recepcion_acciones_sobre_documento_mandan_el_emisor_guardado(self):
        for nombre, (metodo, llamada) in self._acciones_documento().items():
            with self.subTest(accion=nombre):
                getattr(self.cliente, metodo).return_value = {
                    'error': False, 'status': 200, 'datos': {'id': 'd1', 'estado_descartado': True},
                }

                resultado = llamada()

                getattr(self.cliente, metodo).assert_called_once_with('d1', 77)
                if nombre == 'eliminar':
                    self.assertIsNone(resultado)
                else:
                    self.assertEqual(resultado, {'id': 'd1', 'estado_descartado': True})

    def test_recepcion_acciones_sobre_documento_traducen_los_errores(self):
        for nombre, (metodo, llamada) in self._acciones_documento().items():
            for status_rededoc, esperado, mensaje in (
                (404, 404, 'El documento no existe.'),
                (400, 400, 'Ya está descartado.'),
                (0, 502, None),
            ):
                with self.subTest(accion=nombre, status_rededoc=status_rededoc):
                    getattr(self.cliente, metodo).return_value = {
                        'error': True, 'status': status_rededoc, 'datos': {'detail': 'Ya está descartado.'},
                    }

                    with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                        llamada()

                    self.assertEqual(caso.exception.status, esperado)
                    if mensaje:
                        self.assertEqual(caso.exception.cuerpo['detail'], mensaje)

    # ---- evento sobre un documento recibido ----

    def _persona(self, **overrides):
        GenIdentificacion.objects.update_or_create(id=3, defaults={'nombre': 'Cédula', 'codigo': '13'})
        persona = {
            'identificacion': 3, 'numero_identificacion': '1020304050',
            'nombres': 'Ana', 'apellidos': 'Ruiz', 'cargo': 'Almacén',
        }
        persona.update(overrides)
        return persona

    def test_recepcion_evento_con_persona_convierte_la_identificacion_al_codigo_dian(self):
        self.cliente.registrar_evento_recibido.return_value = {
            'error': False, 'status': 201,
            'datos': {'id': 'e1', 'codigo': '030', 'estado': 'pendiente', 'usuario': 5},
        }
        for codigo in ('030', '032'):
            with self.subTest(codigo=codigo):
                self.cliente.registrar_evento_recibido.reset_mock()

                evento = factura_electronica.recepcion_documento_evento(
                    'd1', {'codigo': codigo, 'persona': self._persona(), 'concepto_reclamo': '01'},
                    cliente=self.cliente,
                )

                # Torio guarda el id de GenIdentificacion; rededoc espera el código DIAN.
                # El concepto no viaja: solo es del 031.
                self.cliente.registrar_evento_recibido.assert_called_once_with('d1', 77, {
                    'codigo': codigo,
                    'persona': {
                        'tipo_identificacion': 13, 'numero_identificacion': '1020304050',
                        'nombres': 'Ana', 'apellidos': 'Ruiz', 'cargo': 'Almacén',
                    },
                })
                self.assertEqual(evento, {'id': 'e1', 'codigo': '030', 'estado': 'pendiente'})

    def test_recepcion_evento_solo_manda_lo_del_codigo(self):
        self.cliente.registrar_evento_recibido.return_value = {'error': False, 'status': 201, 'datos': {}}
        casos = (
            ({'codigo': '031', 'concepto_reclamo': '02', 'persona': self._persona()},
             {'codigo': '031', 'concepto_reclamo': '02'}),
            ({'codigo': '033', 'concepto_reclamo': '02', 'persona': self._persona()}, {'codigo': '033'}),
        )
        for datos, cuerpo in casos:
            with self.subTest(codigo=datos['codigo']):
                self.cliente.registrar_evento_recibido.reset_mock()

                factura_electronica.recepcion_documento_evento('d1', datos, cliente=self.cliente)

                self.cliente.registrar_evento_recibido.assert_called_once_with('d1', 77, cuerpo)

    def test_recepcion_evento_traduce_los_errores(self):
        for status_rededoc, esperado in ((404, 404), (400, 400), (0, 502)):
            with self.subTest(status_rededoc=status_rededoc):
                self.cliente.registrar_evento_recibido.return_value = {
                    'error': True, 'status': status_rededoc, 'datos': {'detail': 'Fuera de plazo.'},
                }

                with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                    factura_electronica.recepcion_documento_evento('d1', {'codigo': '033'}, cliente=self.cliente)

                self.assertEqual(caso.exception.status, esperado)
                if esperado == 404:
                    self.assertEqual(caso.exception.cuerpo['detail'], 'El documento no existe.')
                if esperado == 400:
                    self.assertEqual(caso.exception.cuerpo['detail'], 'Fuera de plazo.')

    def test_sin_emisor_es_404_y_no_llama_a_rededoc(self):
        GenParametro.objects.filter(id=1).update(gen_rededoc_emisor=None)

        llamadas = {
            'emisor_consultar': lambda: factura_electronica.emisor_consultar(cliente=self.cliente),
            'emisor_actualizar': lambda: factura_electronica.emisor_actualizar(cliente=self.cliente),
            'emisor_desvincular': factura_electronica.emisor_desvincular,
            'certificado_consultar': lambda: factura_electronica.certificado_consultar(cliente=self.cliente),
            'software_consultar': lambda: factura_electronica.software_consultar(cliente=self.cliente),
            'software_crear': lambda: factura_electronica.software_crear('facturacion', 'sw', '1', 'ts', cliente=self.cliente),
            'software_actualizar': lambda: factura_electronica.software_actualizar(3, {'pin': '1'}, cliente=self.cliente),
            'recepcion_documento': lambda: factura_electronica.recepcion_documento({}, cliente=self.cliente),
            'recepcion_correo': lambda: factura_electronica.recepcion_correo({}, cliente=self.cliente),
            'recepcion_evento': lambda: factura_electronica.recepcion_evento({}, cliente=self.cliente),
            'recepcion_adjunto': lambda: factura_electronica.recepcion_adjunto({}, cliente=self.cliente),
            'recepcion_adjunto_descargar': (
                lambda: factura_electronica.recepcion_adjunto_descargar('a1', cliente=self.cliente)
            ),
            'recepcion_documento_descartar': (
                lambda: factura_electronica.recepcion_documento_descartar('d1', cliente=self.cliente)
            ),
            'recepcion_documento_restaurar': (
                lambda: factura_electronica.recepcion_documento_restaurar('d1', cliente=self.cliente)
            ),
            'recepcion_documento_eliminar': (
                lambda: factura_electronica.recepcion_documento_eliminar('d1', cliente=self.cliente)
            ),
            'recepcion_documento_evento': (
                lambda: factura_electronica.recepcion_documento_evento('d1', {'codigo': '033'}, cliente=self.cliente)
            ),
            'resoluciones_validar': lambda: factura_electronica.resoluciones_validar(cliente=self.cliente),
            'resoluciones_consultar': lambda: factura_electronica.resoluciones_consultar(cliente=self.cliente),
            'resolucion_importar': lambda: factura_electronica.resolucion_importar(9, cliente=self.cliente),
        }
        for nombre, llamada in llamadas.items():
            with self.subTest(funcion=nombre):
                with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                    llamada()
                self.assertEqual(caso.exception.status, 404)

        self.cliente.consultar_emisor.assert_not_called()
        self.cliente.actualizar_emisor.assert_not_called()
        self.cliente.consultar_certificados.assert_not_called()
        self.cliente.consultar_software.assert_not_called()
        self.cliente.crear_software.assert_not_called()
        self.cliente.consultar_un_software.assert_not_called()
        self.cliente.actualizar_software.assert_not_called()
        self.cliente.consultar_documentos_recibidos.assert_not_called()
        self.cliente.consultar_correos_recibidos.assert_not_called()
        self.cliente.consultar_eventos_recibidos.assert_not_called()
        self.cliente.validar_resoluciones.assert_not_called()
        # Lo de arriba, y cualquier otro método: sin emisor no se llama a rededoc.
        self.assertEqual(self.cliente.method_calls, [])

    def _resolucion(self, vence_en=30, **overrides):
        hoy = timezone.localdate()
        datos = {
            'prefijo': 'SETP', 'numero': '18760000001', 'consecutivo_desde': 990000000,
            'consecutivo_hasta': 995000000, 'fecha_desde': hoy - timedelta(days=365),
            'fecha_hasta': hoy + timedelta(days=vence_en), 'venta': True,
        }
        datos.update(overrides)
        return GenResolucion.objects.create(**datos)

    def _rededoc_valida(self, *resultados):
        self.cliente.validar_resoluciones.return_value = {
            'error': False, 'status': 200,
            'datos': [{'validado': True, 'inconsistencia': False, **resultado} for resultado in resultados],
        }

    def test_resoluciones_validar_manda_las_vigentes_con_su_id(self):
        resolucion = self._resolucion()
        sin_prefijo = self._resolucion(prefijo=None, numero='18760000002', vence_en=0)
        self._resolucion(numero='18760000003', vence_en=-1)
        self._resolucion(numero=None)
        self._rededoc_valida({}, {})

        factura_electronica.resoluciones_validar(cliente=self.cliente)

        self.cliente.validar_resoluciones.assert_called_once_with(77, [
            {
                'id': resolucion.id, 'numero_resolucion': '18760000001', 'prefijo': 'SETP',
                'rango_desde': 990000000, 'rango_hasta': 995000000,
                'vigente_desde': resolucion.fecha_desde.isoformat(),
                'vigente_hasta': resolucion.fecha_hasta.isoformat(),
            },
            {
                'id': sin_prefijo.id, 'numero_resolucion': '18760000002', 'prefijo': '',
                'rango_desde': 990000000, 'rango_hasta': 995000000,
                'vigente_desde': sin_prefijo.fecha_desde.isoformat(),
                'vigente_hasta': sin_prefijo.fecha_hasta.isoformat(),
            },
        ])

    def test_resoluciones_validar_marca_cada_una_segun_lo_que_responde_rededoc(self):
        validada = self._resolucion(numero='1')
        inconsistente = self._resolucion(numero='2')
        rechazada = self._resolucion(numero='3', estado_validado=True)
        self._rededoc_valida(
            {'numero_resolucion': '1'},
            {'numero_resolucion': '2', 'inconsistencia': True},
            {'numero_resolucion': '3', 'validado': False},
        )

        datos = factura_electronica.resoluciones_validar(cliente=self.cliente)

        self.assertEqual(datos['validadas'], 2)
        self.assertEqual(
            [(r['id'], r['validado'], r['inconsistencia']) for r in datos['resoluciones']],
            [(validada.id, True, False), (inconsistente.id, True, True), (rechazada.id, False, False)],
        )
        for resolucion, esperado in ((validada, True), (inconsistente, True), (rechazada, False)):
            resolucion.refresh_from_db()
            self.assertEqual(resolucion.estado_validado, esperado)

    def test_resoluciones_validar_inactiva_las_vencidas_y_no_las_manda(self):
        vencida = self._resolucion(numero='1', vence_en=-1)
        vence_hoy = self._resolucion(numero='2', vence_en=0)
        self._rededoc_valida({})

        datos = factura_electronica.resoluciones_validar(cliente=self.cliente)

        self.assertEqual(datos['inactivadas'], 1)
        self.assertEqual([r['id'] for r in datos['resoluciones']], [vence_hoy.id])
        vencida.refresh_from_db()
        vence_hoy.refresh_from_db()
        self.assertTrue(vencida.estado_inactivo)
        self.assertFalse(vencida.estado_validado)
        self.assertFalse(vence_hoy.estado_inactivo)

    def test_resoluciones_validar_sin_vigentes_no_llama_a_rededoc(self):
        vencida = self._resolucion(vence_en=-1)

        datos = factura_electronica.resoluciones_validar(cliente=self.cliente)

        self.cliente.validar_resoluciones.assert_not_called()
        self.assertEqual(datos, {'inactivadas': 1, 'validadas': 0, 'resoluciones': []})
        vencida.refresh_from_db()
        self.assertTrue(vencida.estado_inactivo)

    def test_resoluciones_validar_filtra_por_venta_y_compra(self):
        venta = self._resolucion(numero='1')
        compra = self._resolucion(numero='2', venta=False, compra=True)
        venta_vencida = self._resolucion(numero='3', vence_en=-1)
        compra_vencida = self._resolucion(numero='4', venta=False, compra=True, vence_en=-1)
        casos = [
            ({'venta': True}, venta, venta_vencida, compra_vencida),
            ({'venta': False}, compra, compra_vencida, venta_vencida),
            ({'compra': True}, compra, compra_vencida, venta_vencida),
            ({'compra': False}, venta, venta_vencida, compra_vencida),
        ]
        for filtros, enviada, inactivada, intacta in casos:
            with self.subTest(filtros=filtros):
                GenResolucion.objects.update(estado_inactivo=False)
                self.cliente.validar_resoluciones.reset_mock()
                self._rededoc_valida({})

                datos = factura_electronica.resoluciones_validar(cliente=self.cliente, **filtros)

                enviadas = self.cliente.validar_resoluciones.call_args.args[1]
                self.assertEqual([r['id'] for r in enviadas], [enviada.id])
                self.assertEqual(datos['inactivadas'], 1)
                inactivada.refresh_from_db()
                intacta.refresh_from_db()
                self.assertTrue(inactivada.estado_inactivo)
                self.assertFalse(intacta.estado_inactivo)

    def test_resoluciones_validar_si_rededoc_falla_no_cambia_nada(self):
        cuerpo = {'detail': 'El emisor no tiene un software aceptado por la DIAN.'}
        vigente = self._resolucion(numero='1', estado_validado=True)
        vencida = self._resolucion(numero='2', vence_en=-1)
        for status_rededoc, esperado in ((400, 400), (0, 502)):
            with self.subTest(status_rededoc=status_rededoc):
                self.cliente.validar_resoluciones.return_value = {
                    'error': True, 'status': status_rededoc, 'datos': cuerpo,
                }
                with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                    factura_electronica.resoluciones_validar(cliente=self.cliente)

                self.assertEqual(caso.exception.status, esperado)
                self.assertEqual(caso.exception.cuerpo['detail'], cuerpo['detail'])
                vigente.refresh_from_db()
                vencida.refresh_from_db()
                self.assertTrue(vigente.estado_validado)
                self.assertFalse(vencida.estado_inactivo)

    def test_resoluciones_validar_con_otra_cantidad_de_resultados_es_502_y_no_marca(self):
        self._resolucion(numero='1')
        self._resolucion(numero='2')
        vencida = self._resolucion(numero='3', vence_en=-1)
        self._rededoc_valida({})

        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.resoluciones_validar(cliente=self.cliente)

        self.assertEqual(caso.exception.status, 502)
        self.assertFalse(GenResolucion.objects.filter(estado_validado=True).exists())
        vencida.refresh_from_db()
        self.assertFalse(vencida.estado_inactivo)

    def test_un_rechazo_de_rededoc_es_400_y_una_caida_502(self):
        for status_rededoc, esperado in ((400, 400), (0, 502)):
            with self.subTest(status_rededoc=status_rededoc):
                self.cliente.consultar_emisor.return_value = {
                    'error': True, 'status': status_rededoc, 'datos': {'detail': 'No.'},
                }
                with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                    factura_electronica.emisor_consultar(cliente=self.cliente)
                self.assertEqual(caso.exception.status, esperado)

    def test_desvincular_borra_el_emisor_y_permite_crear_otro(self):
        factura_electronica.emisor_desvincular()

        self.assertIsNone(GenParametro.objects.get(id=1).gen_rededoc_emisor)


class FacturaElectronicaEmisorReasignarTests(TenantTestCase):
    """
    Reasignar el emisor: solo uno cuya `referencia_externa` en rededoc sea este
    tenant. No sale a la red: se reemplaza el cliente.
    """

    def setUp(self):
        GenParametro.objects.all().delete()
        GenParametro.objects.create(id=1, gen_rededoc_emisor=77)
        self.cliente = mock.Mock(spec=rededoc_servicio.Rededoc)

    def _rededoc_responde(self, status_rededoc=200, datos=None):
        self.cliente.consultar_emisor.return_value = {
            'error': status_rededoc >= 400 or status_rededoc == 0,
            'status': status_rededoc, 'datos': datos or {},
        }

    def test_asigna_un_emisor_de_este_tenant(self):
        self._rededoc_responde(datos={'id': 88, 'referencia_externa': str(self.tenant.id)})

        factura_electronica.emisor_reasignar(88, cliente=self.cliente)

        self.cliente.consultar_emisor.assert_called_once_with(88)
        self.assertEqual(GenParametro.objects.get(id=1).gen_rededoc_emisor, 88)

    def test_un_emisor_ajeno_o_inexistente_es_400_y_no_cambia_nada(self):
        casos = {
            'de otro tenant': (200, {'id': 88, 'referencia_externa': str(self.tenant.id + 1)}),
            'sin referencia': (200, {'id': 88, 'referencia_externa': None}),
            'no existe': (404, {'detail': 'No encontrado.'}),
        }
        for nombre, (status_rededoc, datos) in casos.items():
            with self.subTest(caso=nombre):
                self._rededoc_responde(status_rededoc, datos)
                with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                    factura_electronica.emisor_reasignar(88, cliente=self.cliente)

                self.assertEqual(caso.exception.status, 400)
                self.assertEqual(
                    caso.exception.cuerpo['detail'], 'El emisor no existe o no pertenece a esta empresa.',
                )
                self.assertEqual(GenParametro.objects.get(id=1).gen_rededoc_emisor, 77)

    def test_si_rededoc_no_responde_es_502(self):
        self._rededoc_responde(0, {'mensaje': 'timeout'})

        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.emisor_reasignar(88, cliente=self.cliente)

        self.assertEqual(caso.exception.status, 502)
        self.assertEqual(GenParametro.objects.get(id=1).gen_rededoc_emisor, 77)

    def test_la_vista_recibe_el_emisor_en_json(self):
        vista = _ElectronicoViewSinPermisos.as_view({'post': 'emisor_reasignar'})
        factory = APIRequestFactory()

        for cuerpo, esperado in (({'emisor': 88}, 200), ({}, 400), ({'emisor': 'x'}, 400)):
            with self.subTest(cuerpo=cuerpo):
                peticion = factory.post('/general/electronico/emisor-reasignar/', cuerpo, format='json')
                force_authenticate(peticion, user=SegUsuario(id=1))
                with mock.patch.object(factura_electronica, 'emisor_reasignar') as servicio:
                    respuesta = vista(peticion)

                self.assertEqual(respuesta.status_code, esperado)
                if esperado == 200:
                    servicio.assert_called_once_with(88)
                else:
                    self.assertIn('detail', respuesta.data)
                    servicio.assert_not_called()


class FacturaElectronicaCertificadoEliminarTests(TenantTestCase):
    """
    Borrar el certificado del emisor guardado. No sale a la red: se reemplaza el
    cliente.
    """

    def setUp(self):
        GenParametro.objects.all().delete()
        GenParametro.objects.create(id=1, gen_rededoc_emisor=77, gen_certificado_vence=date(2027, 1, 1))
        self.cliente = mock.Mock(spec=rededoc_servicio.Rededoc)
        self.cliente.consultar_certificados.return_value = {
            'error': False, 'status': 200, 'datos': {'count': 1, 'results': [{'id': 5, 'emisor': 77}]},
        }
        self.cliente.eliminar_certificado.return_value = {'error': False, 'status': 204, 'datos': {'mensaje': ''}}

    def test_borra_el_certificado_del_emisor_guardado_y_limpia_el_vencimiento(self):
        factura_electronica.certificado_eliminar(cliente=self.cliente)

        self.cliente.consultar_certificados.assert_called_once_with(77)
        self.cliente.eliminar_certificado.assert_called_once_with(5)
        self.assertIsNone(GenParametro.objects.get(id=1).gen_certificado_vence)

    def test_sin_certificado_es_404_y_no_borra_nada(self):
        self.cliente.consultar_certificados.return_value = {
            'error': False, 'status': 200, 'datos': {'count': 0, 'results': []},
        }

        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.certificado_eliminar(cliente=self.cliente)

        self.assertEqual(caso.exception.status, 404)
        self.cliente.eliminar_certificado.assert_not_called()

    def test_sin_emisor_es_404_y_no_llama_a_rededoc(self):
        GenParametro.objects.filter(id=1).update(gen_rededoc_emisor=None)

        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.certificado_eliminar(cliente=self.cliente)

        self.assertEqual(caso.exception.status, 404)
        self.cliente.consultar_certificados.assert_not_called()
        self.cliente.eliminar_certificado.assert_not_called()

    def test_si_rededoc_falla_al_borrar_conserva_el_vencimiento(self):
        self.cliente.eliminar_certificado.return_value = {'error': True, 'status': 0, 'datos': {'mensaje': 'timeout'}}

        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.certificado_eliminar(cliente=self.cliente)

        self.assertEqual(caso.exception.status, 502)
        self.assertEqual(GenParametro.objects.get(id=1).gen_certificado_vence, date(2027, 1, 1))


class FacturaElectronicaCertificadoTests(TenantTestCase):
    """
    La carga del certificado. No sale a la red: se reemplaza el cliente.
    """

    def setUp(self):
        GenParametro.objects.all().delete()
        GenParametro.objects.create(id=1, gen_rededoc_emisor=77)

    def _archivo(self, nombre='certificado.p12', contenido=b'\x30\x82binario', tamano=None):
        archivo = SimpleUploadedFile(nombre, contenido, content_type='application/x-pkcs12')
        if tamano is not None:
            archivo.size = tamano
        return archivo

    def _cliente(self, respuesta=None):
        cliente = mock.Mock(spec=rededoc_servicio.Rededoc)
        cliente.cargar_certificado.return_value = respuesta or {
            'error': False, 'status': 200, 'datos': {'vigente_hasta': '2027-01-31'},
        }
        return cliente

    def test_manda_emisor_archivo_y_clave_a_rededoc(self):
        cliente = self._cliente()
        datos = factura_electronica.certificado_cargar(self._archivo(), 'secreta', cliente=cliente)

        args, kwargs = cliente.cargar_certificado.call_args
        self.assertEqual(args[0], 77)                      # el emisor guardado, no uno del front
        self.assertEqual(args[2], 'secreta')
        self.assertEqual(kwargs['nombre'], 'certificado.p12')
        self.assertEqual(datos, {'vigente_hasta': '2027-01-31'})

    def test_guarda_el_vencimiento_que_devuelve_rededoc(self):
        factura_electronica.certificado_cargar(self._archivo(), 'secreta', cliente=self._cliente())

        self.assertEqual(
            GenParametro.objects.get(id=1).gen_certificado_vence, date(2027, 1, 31),
        )

    def test_si_rededoc_no_manda_vencimiento_el_campo_queda_vacio(self):
        cliente = self._cliente({'error': False, 'status': 200, 'datos': {}})
        factura_electronica.certificado_cargar(self._archivo(), 'secreta', cliente=cliente)

        self.assertIsNone(GenParametro.objects.get(id=1).gen_certificado_vence)

    def test_un_rechazo_no_toca_el_vencimiento_guardado(self):
        """Si rededoc no aceptó el certificado nuevo, sigue vigente el anterior."""
        GenParametro.objects.filter(id=1).update(gen_certificado_vence=date(2026, 12, 31))
        cliente = self._cliente({'error': True, 'status': 400, 'datos': {'detail': 'Clave mala.'}})
        with self.assertRaises(factura_electronica.ErrorFacturaElectronica):
            factura_electronica.certificado_cargar(self._archivo(), 'mala', cliente=cliente)

        self.assertEqual(
            GenParametro.objects.get(id=1).gen_certificado_vence, date(2026, 12, 31),
        )

    def test_sin_archivo_o_sin_clave_no_llama_a_rededoc(self):
        cliente = self._cliente()
        faltantes = (
            ((None, 'secreta'), 'archivo'),
            ((self._archivo(), ''), 'clave'),
        )
        for (archivo, clave), esperado in faltantes:
            with self.subTest(falta=esperado):
                with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                    factura_electronica.certificado_cargar(archivo, clave, cliente=cliente)
                self.assertIn(esperado, caso.exception.cuerpo['detail'])
                self.assertEqual(caso.exception.status, 400)

        cliente.cargar_certificado.assert_not_called()

    def test_sin_emisor_no_llama_a_rededoc(self):
        """El certificado se cuelga del emisor: sin emisor no hay dónde ponerlo."""
        GenParametro.objects.filter(id=1).update(gen_rededoc_emisor=None)
        cliente = self._cliente()
        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.certificado_cargar(self._archivo(), 'secreta', cliente=cliente)

        self.assertIn('crear el emisor', caso.exception.cuerpo['detail'])
        self.assertEqual(caso.exception.status, 400)
        cliente.cargar_certificado.assert_not_called()

    def test_rechaza_una_extension_que_no_es_de_certificado(self):
        cliente = self._cliente()
        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.certificado_cargar(
                self._archivo(nombre='contrato.pdf'), 'secreta', cliente=cliente,
            )

        self.assertIn('.p12', caso.exception.cuerpo['detail'])
        cliente.cargar_certificado.assert_not_called()

    def test_acepta_pfx_y_no_distingue_mayusculas(self):
        cliente = self._cliente()
        factura_electronica.certificado_cargar(
            self._archivo(nombre='FIRMA.PFX'), 'secreta', cliente=cliente,
        )
        cliente.cargar_certificado.assert_called_once()

    def test_rechaza_un_archivo_demasiado_grande(self):
        cliente = self._cliente()
        grande = self._archivo(tamano=factura_electronica.TAMANO_MAXIMO_CERTIFICADO + 1)
        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.certificado_cargar(grande, 'secreta', cliente=cliente)

        self.assertIn('límite', caso.exception.cuerpo['detail'])
        cliente.cargar_certificado.assert_not_called()

    def test_un_rechazo_de_rededoc_sube_tal_cual(self):
        """Típico: la clave no abre el certificado."""
        cuerpo = {'detail': 'La clave no corresponde al certificado.', 'errores': {}}
        cliente = self._cliente({'error': True, 'status': 400, 'datos': cuerpo})
        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.certificado_cargar(self._archivo(), 'mala', cliente=cliente)

        self.assertEqual(caso.exception.cuerpo, cuerpo)
        self.assertEqual(caso.exception.status, 400)

    def test_si_rededoc_no_responde_es_502(self):
        cliente = self._cliente({'error': True, 'status': 0, 'datos': {'mensaje': 'timeout'}})
        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            factura_electronica.certificado_cargar(self._archivo(), 'secreta', cliente=cliente)

        self.assertEqual(caso.exception.status, 502)

    def test_el_cliente_manda_multipart_con_los_tres_campos(self):
        """Contrato con rededoc: `emisor` y `clave` como campos, `archivo` como file."""
        respuesta = {'error': False, 'status': 200, 'datos': {}}
        with mock.patch.object(rededoc_servicio.Rededoc, '_peticion', return_value=respuesta) as peticion:
            rededoc_servicio.Rededoc(key='k').cargar_certificado(77, b'x', 'secreta')

        _, kwargs = peticion.call_args
        self.assertEqual(kwargs['datos'], {'emisor': 77, 'clave': 'secreta'})
        self.assertIn('archivo', kwargs['archivos'])


class FacturaElectronicaRecepcionCargarTests(TenantTestCase):
    """La carga de documentos recibidos. No sale a la red: se reemplaza el cliente."""

    def setUp(self):
        GenParametro.objects.all().delete()
        GenParametro.objects.create(id=1, gen_rededoc_emisor=77)
        self.cliente = mock.Mock(spec=rededoc_servicio.Rededoc)

    def _archivo(self, nombre='factura.zip', contenido=b'PK\x03\x04', tamano=None):
        archivo = SimpleUploadedFile(nombre, contenido)
        if tamano is not None:
            archivo.size = tamano
        return archivo

    def _cargar(self, archivo):
        return factura_electronica.recepcion_documento_cargar(archivo, cliente=self.cliente)

    def test_manda_el_emisor_guardado_con_el_tipo_de_cada_extension(self):
        for nombre, tipo in (('Factura.ZIP', 'application/zip'), ('factura.xml', 'application/xml')):
            with self.subTest(nombre=nombre):
                self.cliente.reset_mock()
                self.cliente.cargar_documentos_recibidos.return_value = {
                    'error': False, 'status': 201, 'datos': {'creados': [{'id': 'a'}], 'repetidos': [], 'rechazados': []},
                }
                archivo = self._archivo(nombre)

                self._cargar(archivo)

                self.cliente.cargar_documentos_recibidos.assert_called_once_with(77, archivo, nombre, tipo)

    def test_devuelve_cuerpo_y_status_de_rededoc(self):
        for status_rededoc in (201, 200):
            with self.subTest(status_rededoc=status_rededoc):
                cuerpo = {'creados': [], 'repetidos': [{'id': 'a'}], 'rechazados': []}
                self.cliente.cargar_documentos_recibidos.return_value = {
                    'error': False, 'status': status_rededoc, 'datos': cuerpo,
                }

                self.assertEqual(self._cargar(self._archivo()), (cuerpo, status_rededoc))

    def test_valida_archivo_extension_y_tamano_sin_llamar_a_rededoc(self):
        casos = {
            'sin archivo': (None, 'Falta el archivo.'),
            'otra extensión': (self._archivo('factura.pdf'), 'El archivo debe ser un .zip o un .xml.'),
            'sin extensión': (self._archivo('factura'), 'El archivo debe ser un .zip o un .xml.'),
            'muy grande': (self._archivo(tamano=10 * 1024 * 1024 + 1), 'El archivo supera el límite de 10 MB.'),
        }
        for nombre, (archivo, mensaje) in casos.items():
            with self.subTest(caso=nombre):
                with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                    self._cargar(archivo)

                self.assertEqual(caso.exception.status, 400)
                self.assertEqual(caso.exception.cuerpo['detail'], mensaje)
        self.cliente.cargar_documentos_recibidos.assert_not_called()

    def test_justo_en_el_limite_se_acepta(self):
        self.cliente.cargar_documentos_recibidos.return_value = {'error': False, 'status': 200, 'datos': {}}

        self._cargar(self._archivo(tamano=10 * 1024 * 1024))

        self.cliente.cargar_documentos_recibidos.assert_called_once()

    def test_sin_emisor_es_404_y_no_llama_a_rededoc(self):
        GenParametro.objects.filter(id=1).update(gen_rededoc_emisor=None)

        with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
            self._cargar(self._archivo())

        self.assertEqual(caso.exception.status, 404)
        self.cliente.cargar_documentos_recibidos.assert_not_called()

    def test_un_rechazo_de_rededoc_sube_su_mensaje_y_una_caida_es_502(self):
        for status_rededoc, esperado in ((400, 400), (0, 502)):
            with self.subTest(status_rededoc=status_rededoc):
                self.cliente.cargar_documentos_recibidos.return_value = {
                    'error': True, 'status': status_rededoc,
                    'datos': {'detail': 'Todos los documentos son de otro receptor.'},
                }

                with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                    self._cargar(self._archivo())

                self.assertEqual(caso.exception.status, esperado)
                self.assertEqual(caso.exception.cuerpo['detail'], 'Todos los documentos son de otro receptor.')


class FacturaElectronicaRecepcionCargarCufeTests(TenantTestCase):
    """La carga por CUFE, de uno y de varios. No sale a la red: se reemplaza el cliente."""

    # (función del servicio, método del cliente, lo que recibe, statuses buenos)
    CASOS = (
        ('recepcion_documento_cargar_cufe', 'cargar_cufe_recibido', 'a' * 96, (201, 200)),
        ('recepcion_documento_cargar_cufes', 'cargar_cufes_recibidos', ['a' * 96], (202,)),
    )

    def setUp(self):
        GenParametro.objects.all().delete()
        GenParametro.objects.create(id=1, gen_rededoc_emisor=77)
        self.cliente = mock.Mock(spec=rededoc_servicio.Rededoc)

    def _cargar(self, funcion, valor):
        return getattr(factura_electronica, funcion)(valor, cliente=self.cliente)

    def test_manda_el_emisor_guardado_y_devuelve_cuerpo_y_status(self):
        for funcion, metodo, valor, codigos in self.CASOS:
            for codigo in codigos:
                with self.subTest(funcion=funcion, codigo=codigo):
                    self.cliente.reset_mock()
                    cuerpo = {'id': 'a'}
                    getattr(self.cliente, metodo).return_value = {
                        'error': False, 'status': codigo, 'datos': cuerpo,
                    }

                    self.assertEqual(self._cargar(funcion, valor), (cuerpo, codigo))
                    getattr(self.cliente, metodo).assert_called_once_with(77, valor)

    def test_sin_emisor_es_404_y_no_llama_a_rededoc(self):
        GenParametro.objects.filter(id=1).update(gen_rededoc_emisor=None)
        for funcion, metodo, valor, _ in self.CASOS:
            with self.subTest(funcion=funcion):
                with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                    self._cargar(funcion, valor)

                self.assertEqual(caso.exception.status, 404)
                getattr(self.cliente, metodo).assert_not_called()

    def test_traduce_los_errores_de_rededoc(self):
        for funcion, metodo, valor, _ in self.CASOS:
            for status_rededoc, esperado in ((400, 400), (429, 429), (502, 502), (0, 502)):
                with self.subTest(funcion=funcion, status_rededoc=status_rededoc):
                    getattr(self.cliente, metodo).return_value = {
                        'error': True, 'status': status_rededoc, 'datos': {'detail': 'No se pudo.'},
                    }

                    with self.assertRaises(factura_electronica.ErrorFacturaElectronica) as caso:
                        self._cargar(funcion, valor)

                    self.assertEqual(caso.exception.status, esperado)
                    self.assertEqual(caso.exception.cuerpo['detail'], 'No se pudo.')


class FacturaElectronicaVistaTests(TenantTestCase):
    """La vista: solo traduce el servicio a HTTP."""

    def setUp(self):
        self.factory = APIRequestFactory()

    def _llamar(self, vista_clase=None):
        vista = (vista_clase or _ElectronicoViewSinPermisos).as_view({'post': 'emisor_crear'})
        peticion = self.factory.post('/general/electronico/emisor-crear/')
        force_authenticate(peticion, user=SegUsuario(id=1))
        return vista(peticion)

    def test_una_creacion_correcta_responde_200(self):
        parametro = GenParametro(id=1, gen_rededoc_emisor=77)
        with mock.patch.object(factura_electronica, 'emisor_crear', return_value=parametro):
            respuesta = self._llamar()

        self.assertEqual(respuesta.status_code, 200)

    def test_traduce_el_error_del_servicio_con_su_status(self):
        error = factura_electronica.ErrorFacturaElectronica(
            {'detail': 'Faltan datos', 'errores': {'campos': ['Razón social']}}, status=400,
        )
        with mock.patch.object(factura_electronica, 'emisor_crear', side_effect=error):
            respuesta = self._llamar()

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(respuesta.data, {
            'detail': 'Faltan datos', 'errores': {'campos': ['Razón social']},
        })

    def test_un_mensaje_propio_del_servicio_sale_como_detail(self):
        error = factura_electronica.ErrorFacturaElectronica('Falta la ciudad de la empresa.')
        with mock.patch.object(factura_electronica, 'emisor_crear', side_effect=error):
            respuesta = self._llamar()

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(respuesta.data, {'detail': 'Falta la ciudad de la empresa.'})

    def test_un_502_del_servicio_llega_como_502(self):
        error = factura_electronica.ErrorFacturaElectronica('Sin respuesta', status=502)
        with mock.patch.object(factura_electronica, 'emisor_crear', side_effect=error):
            respuesta = self._llamar()
        self.assertEqual(respuesta.status_code, 502)

    def test_software_consultar_valida_el_modulo_de_la_query(self):
        vista = _ElectronicoViewSinPermisos.as_view({'get': 'software_consultar'})
        casos = (
            ({}, 200, None),
            ({'modulo': 'facturacion'}, 200, 'facturacion'),
            ({'modulo': 'nomina'}, 200, 'nomina'),
            ({'modulo': 'documento_equivalente'}, 400, None),
            ({'modulo': ''}, 200, None),
        )
        for query, esperado, modulo in casos:
            with self.subTest(query=query):
                peticion = self.factory.get('/general/electronico/software-consultar/', query)
                force_authenticate(peticion, user=SegUsuario(id=1))
                with mock.patch.object(factura_electronica, 'software_consultar', return_value={'results': []}) as servicio:
                    respuesta = vista(peticion)

                self.assertEqual(respuesta.status_code, esperado)
                if esperado == 200:
                    servicio.assert_called_once_with(modulo)
                else:
                    self.assertIn('detail', respuesta.data)
                    servicio.assert_not_called()

    def _resolucion(self):
        return GenResolucion.objects.create(
            prefijo='SETP', numero='18764000001', consecutivo_desde=990000000,
            consecutivo_hasta=995000000, fecha_desde=date(2019, 1, 19), fecha_hasta=date(2030, 1, 19),
        )

    def test_resolucion_validar_pasa_los_filtros_y_devuelve_lo_del_servicio(self):
        vista = _ResolucionViewSinPermisos.as_view({'post': 'validar_dian'})
        resultado = {'inactivadas': 1, 'validadas': 2, 'resoluciones': []}
        casos = [
            ({}, 200, (None, None)),
            ({'venta': True}, 200, (True, None)),
            ({'compra': False}, 200, (None, False)),
            ({'venta': False, 'compra': True}, 200, (False, True)),
            ({'venta': 'quizas'}, 400, None),
            ({'compra': 'quizas'}, 400, None),
        ]
        for cuerpo, esperado, argumentos in casos:
            with self.subTest(cuerpo=cuerpo):
                peticion = self.factory.post('/general/resolucion/validar-dian/', cuerpo, format='json')
                force_authenticate(peticion, user=SegUsuario(id=1))
                with mock.patch.object(
                    factura_electronica, 'resoluciones_validar', return_value=resultado,
                ) as servicio:
                    respuesta = vista(peticion)

                self.assertEqual(respuesta.status_code, esperado)
                if esperado == 200:
                    servicio.assert_called_once_with(*argumentos)
                    self.assertEqual(respuesta.data, resultado)
                else:
                    self.assertIn('detail', respuesta.data)
                    servicio.assert_not_called()

    def test_resolucion_validar_devuelve_el_error_del_servicio(self):
        vista = _ResolucionViewSinPermisos.as_view({'post': 'validar_dian'})
        peticion = self.factory.post('/general/resolucion/validar-dian/', {}, format='json')
        force_authenticate(peticion, user=SegUsuario(id=1))
        error = factura_electronica.ErrorFacturaElectronica('La empresa no tiene emisor configurado.', status=404)

        with mock.patch.object(factura_electronica, 'resoluciones_validar', side_effect=error):
            respuesta = vista(peticion)

        self.assertEqual(respuesta.status_code, 404)
        self.assertEqual(respuesta.data['detail'], 'La empresa no tiene emisor configurado.')

    def test_resolucion_estado_inactivo_se_puede_escribir(self):
        resolucion = self._resolucion()
        vista = _ResolucionViewSinPermisos.as_view({'patch': 'partial_update'})
        peticion = self.factory.patch(
            f'/general/resolucion/{resolucion.id}/', {'estado_inactivo': True}, format='json',
        )
        force_authenticate(peticion, user=SegUsuario(id=1))

        respuesta = vista(peticion, pk=resolucion.id)

        self.assertEqual(respuesta.status_code, 200)
        self.assertTrue(respuesta.data['estado_inactivo'])
        resolucion.refresh_from_db()
        self.assertTrue(resolucion.estado_inactivo)

    def test_resolucion_estado_validado_no_se_puede_escribir(self):
        resolucion = self._resolucion()
        vista = _ResolucionViewSinPermisos.as_view({'patch': 'partial_update'})
        peticion = self.factory.patch(
            f'/general/resolucion/{resolucion.id}/', {'estado_validado': True}, format='json',
        )
        force_authenticate(peticion, user=SegUsuario(id=1))

        respuesta = vista(peticion, pk=resolucion.id)

        self.assertEqual(respuesta.status_code, 200)
        resolucion.refresh_from_db()
        self.assertFalse(resolucion.estado_validado)

    def test_resolucion_validar_se_publica_como_validar_dian(self):
        self.assertEqual(GenResolucionViewSet.validar_dian.url_path, 'validar-dian')

    def test_software_crear_exige_los_cuatro_campos(self):
        vista = _ElectronicoViewSinPermisos.as_view({'post': 'software_crear'})
        completo = {
            'tipo': 'facturacion',
            'identificador': '94966156-8084-428b-b1b1-a903a053aed1',
            'pin': '12345',
            'test_set_id': '0d26ba8c-8584-4199-b210-2ddc063c3ddd',
        }
        casos = [(completo, 201), ({**completo, 'tipo': 'nomina'}, 201), ({**completo, 'tipo': 'documento_equivalente'}, 201)]
        casos += [({k: v for k, v in completo.items() if k != campo}, 400) for campo in completo]
        casos += [({**completo, 'tipo': 'otro'}, 400), ({**completo, 'pin': ''}, 400)]
        for campo in ('identificador', 'test_set_id'):
            for invalido in (
                'sw',
                '94966156-8084-428b-b1b1-a903a053aed',  # 35 caracteres
                '94966156-8084-428b-b1b1-a903a053aed12',  # 37 caracteres
                '949661568084428bb1b1a903a053aed1',  # sin guiones
                '94966156-8084-428b-b1b1-a903a053aedz',  # caracter que no es hex
            ):
                casos.append(({**completo, campo: invalido}, 400))
        for cuerpo, esperado in casos:
            with self.subTest(cuerpo=cuerpo):
                peticion = self.factory.post('/general/electronico/software-crear/', cuerpo, format='json')
                force_authenticate(peticion, user=SegUsuario(id=1))
                with mock.patch.object(factura_electronica, 'software_crear', return_value={'id': 3}) as servicio:
                    respuesta = vista(peticion)

                self.assertEqual(respuesta.status_code, esperado)
                if esperado == 201:
                    servicio.assert_called_once_with(**cuerpo)
                    self.assertEqual(respuesta.data, {'id': 3})
                else:
                    self.assertIn('detail', respuesta.data)
                    servicio.assert_not_called()

    def test_software_actualizar_exige_id_y_al_menos_un_campo(self):
        vista = _ElectronicoViewSinPermisos.as_view({'patch': 'software_actualizar'})
        uuid_valido = '94966156-8084-428b-b1b1-a903a053aed1'
        casos = (
            ({'id': 3, 'pin': '999'}, 200, {'pin': '999'}),
            ({'id': 3, 'identificador': uuid_valido, 'test_set_id': uuid_valido},
             200, {'identificador': uuid_valido, 'test_set_id': uuid_valido}),
            ({'id': 3}, 400, None),
            ({'pin': '999'}, 400, None),
            ({'id': 0, 'pin': '999'}, 400, None),
            ({'id': 3, 'identificador': 'sw'}, 400, None),
            ({'id': 3, 'test_set_id': 'ts'}, 400, None),
            ({'id': 3, 'pin': ''}, 400, None),
        )
        for cuerpo, esperado, datos in casos:
            with self.subTest(cuerpo=cuerpo):
                peticion = self.factory.patch('/general/electronico/software-actualizar/', cuerpo, format='json')
                force_authenticate(peticion, user=SegUsuario(id=1))
                with mock.patch.object(factura_electronica, 'software_actualizar', return_value={'id': 3}) as servicio:
                    respuesta = vista(peticion)

                self.assertEqual(respuesta.status_code, esperado)
                if esperado == 200:
                    servicio.assert_called_once_with(3, datos)
                    self.assertEqual(respuesta.data, {'id': 3})
                else:
                    self.assertIn('detail', respuesta.data)
                    servicio.assert_not_called()

    def _terminar_asistente(self, cuerpo):
        vista = _ElectronicoViewSinPermisos.as_view({'post': 'asistente_terminar'})
        peticion = self.factory.post('/general/electronico/asistente-terminar/', cuerpo, format='json')
        force_authenticate(peticion, user=SegUsuario(id=1))
        return vista(peticion)

    def test_asistente_terminar_apaga_solo_el_del_modulo_y_repetirlo_deja_todo_igual(self):
        campos = {'venta': 'gen_asistente_electronico_venta', 'nomina': 'gen_asistente_electronico_nomina'}
        for modulo, campo in campos.items():
            with self.subTest(modulo=modulo):
                GenParametro.objects.all().delete()
                for _ in range(2):
                    respuesta = self._terminar_asistente({'modulo': modulo})

                    self.assertEqual(respuesta.status_code, 200)
                    self.assertEqual(respuesta.data, {campo: False})
                    parametro = GenParametro.objects.get(id=1)
                    for otro in campos.values():
                        self.assertIs(getattr(parametro, otro), otro != campo)

    def test_asistente_terminar_exige_un_modulo_valido(self):
        GenParametro.objects.all().delete()
        for cuerpo in ({}, {'modulo': 'compra'}):
            with self.subTest(cuerpo=cuerpo):
                respuesta = self._terminar_asistente(cuerpo)

                self.assertEqual(respuesta.status_code, 400)
                self.assertIn('detail', respuesta.data)
        self.assertFalse(GenParametro.objects.exists())

    def test_recepcion_documento_valida_la_query(self):
        vista = _RecepcionViewSinPermisos.as_view({'get': 'documento'})
        validos = (
            ({}, {'page': 1, 'page_size': 25}),
            ({'desde': '2026-10-01', 'hasta': '2026-10-01', 'page': '2', 'page_size': '100'},
             {'desde': date(2026, 10, 1), 'hasta': date(2026, 10, 1), 'page': 2, 'page_size': 100}),
            ({'documento_tipo': 'factura_venta', 'proveedor': '800111222', 'correo': '4', 'ordering': '-numero',
              'search': 'a1b2'},
             {'documento_tipo': 'factura_venta', 'proveedor': '800111222', 'correo': 4, 'ordering': '-numero',
              'search': 'a1b2', 'page': 1, 'page_size': 25}),
            ({'verificacion_estado': 'no_verificable', 'radian_estado': 'reclamada',
              'estado_recepcion': 'false', 'estado_descartado': 'true'},
             {'verificacion_estado': 'no_verificable', 'radian_estado': 'reclamada',
              'estado_recepcion': 'false', 'estado_descartado': 'true', 'page': 1, 'page_size': 25}),
        )
        invalidos = (
            {'desde': '2026-10-31', 'hasta': '2026-10-01'},
            {'desde': '01/10/2026'},
            {'page': '0'},
            {'page_size': '101'},
            {'documento_tipo': 'factura_compra'},
            {'proveedor': '800111222-1'},
            {'correo': 'x'},
            {'ordering': 'proveedor_razon_social'},
            {'search': 'x' * 151},
            {'verificacion_estado': 'aprobado'},
            {'radian_estado': 'rechazada'},
            {'estado_recepcion': 'si'},
            {'estado_descartado': '1'},
        )
        casos = [(query, 200, filtros) for query, filtros in validos] + [(query, 400, None) for query in invalidos]
        for query, esperado, filtros in casos:
            with self.subTest(query=query):
                peticion = self.factory.get('/compra/utilidad/recepcion/documento/', query)
                force_authenticate(peticion, user=SegUsuario(id=1))
                with mock.patch.object(factura_electronica, 'recepcion_documento', return_value={'count': 0}) as servicio:
                    respuesta = vista(peticion)

                self.assertEqual(respuesta.status_code, esperado)
                if esperado == 200:
                    servicio.assert_called_once_with(filtros)
                else:
                    self.assertIn('detail', respuesta.data)
                    servicio.assert_not_called()

    def test_recepcion_documento_cargar_responde_con_el_status_del_servicio(self):
        vista = _RecepcionViewSinPermisos.as_view({'post': 'documento_cargar'})
        for codigo in (201, 200):
            with self.subTest(codigo=codigo):
                peticion = self.factory.post(
                    '/compra/utilidad/recepcion/documento-cargar/',
                    {'archivo': SimpleUploadedFile('factura.zip', b'PK')}, format='multipart',
                )
                force_authenticate(peticion, user=SegUsuario(id=1))
                with mock.patch.object(
                    factura_electronica, 'recepcion_documento_cargar', return_value=({'creados': []}, codigo),
                ) as servicio:
                    respuesta = vista(peticion)

                self.assertEqual(respuesta.status_code, codigo)
                self.assertEqual(respuesta.data, {'creados': []})
                self.assertEqual(servicio.call_args.args[0].name, 'factura.zip')

    def test_recepcion_documento_cargar_por_cufe_valida_y_responde_con_el_status_del_servicio(self):
        maximo = factura_electronica.RECEPCION_CUFES_MAXIMO
        casos = (
            ('cufe', 'aB' * 48, 201),
            ('cufe', 'a' * 96, 200),
            ('cufe', None, 400),
            ('cufe', '', 400),
            ('cufe', 'a' * 95, 400),
            ('cufe', 'z' * 96, 400),
            ('cufes', ['a' * 96] * maximo, 202),
            ('cufes', None, 400),
            ('cufes', [], 400),
            ('cufes', ['a' * 95], 400),
            ('cufes', ['a' * 96] * (maximo + 1), 400),
        )
        for campo, valor, esperado in casos:
            with self.subTest(campo=campo, valor=str(valor)[:100], esperado=esperado):
                vista = _RecepcionViewSinPermisos.as_view({'post': f'documento_cargar_{campo}'})
                peticion = self.factory.post(
                    f'/compra/utilidad/recepcion/documento-cargar-{campo}/',
                    {} if valor is None else {campo: valor}, format='json',
                )
                force_authenticate(peticion, user=SegUsuario(id=1))
                with mock.patch.object(
                    factura_electronica, f'recepcion_documento_cargar_{campo}',
                    return_value=({'id': 'a'}, esperado),
                ) as servicio:
                    respuesta = vista(peticion)

                self.assertEqual(respuesta.status_code, esperado)
                if esperado == 400:
                    self.assertIn('detail', respuesta.data)
                    servicio.assert_not_called()
                else:
                    servicio.assert_called_once_with(valor)

    def test_recepcion_documento_cargar_sin_archivo_responde_400_con_detail(self):
        vista = _RecepcionViewSinPermisos.as_view({'post': 'documento_cargar'})
        peticion = self.factory.post('/compra/utilidad/recepcion/documento-cargar/', {}, format='multipart')
        force_authenticate(peticion, user=SegUsuario(id=1))

        respuesta = vista(peticion)

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(respuesta.data, {'detail': 'Falta el archivo.'})

    def test_recepcion_correo_valida_la_query(self):
        vista = _RecepcionViewSinPermisos.as_view({'get': 'correo'})
        validos = (
            ({}, {'page': 1, 'page_size': 25}),
            ({'desde': '2026-10-01', 'hasta': '2026-10-31', 'estado': 'confirmacion_reenvio', 'origen': 'carga',
              'ordering': '-recibido_en', 'search': 'asunto', 'page': '3', 'page_size': '10'},
             {'desde': date(2026, 10, 1), 'hasta': date(2026, 10, 31), 'estado': 'confirmacion_reenvio',
              'origen': 'carga', 'ordering': '-recibido_en', 'search': 'asunto', 'page': 3, 'page_size': 10}),
        )
        invalidos = (
            {'desde': '2026-10-31', 'hasta': '2026-10-01'},
            {'hasta': '2026-13-01'},
            {'page': '-1'},
            {'page_size': '0'},
            {'estado': 'leido'},
            {'origen': 'api'},
            {'ordering': 'asunto'},
            {'search': 'x' * 151},
        )
        casos = [(query, 200, filtros) for query, filtros in validos] + [(query, 400, None) for query in invalidos]
        for query, esperado, filtros in casos:
            with self.subTest(query=query):
                peticion = self.factory.get('/compra/utilidad/recepcion/correo/', query)
                force_authenticate(peticion, user=SegUsuario(id=1))
                with mock.patch.object(factura_electronica, 'recepcion_correo', return_value={'count': 0}) as servicio:
                    respuesta = vista(peticion)

                self.assertEqual(respuesta.status_code, esperado)
                if esperado == 200:
                    servicio.assert_called_once_with(filtros)
                else:
                    self.assertIn('detail', respuesta.data)
                    servicio.assert_not_called()

    def test_recepcion_evento_valida_la_query(self):
        vista = _RecepcionViewSinPermisos.as_view({'get': 'evento'})
        documento = '3f2a9c1e-8b7d-4e6f-a5b4-c3d2e1f0a9b8'
        validos = (
            ({}, {'page': 1, 'page_size': 25}),
            ({'documento': documento, 'estado': 'error', 'codigo': '033', 'ordering': '-creado_en',
              'page': '2', 'page_size': '100'},
             {'documento': uuid_lib.UUID(documento), 'estado': 'error', 'codigo': '033', 'ordering': '-creado_en',
              'page': 2, 'page_size': 100}),
        )
        invalidos = (
            {'documento': '123'},
            {'estado': 'aceptado'},
            {'codigo': '034'},
            {'codigo': '30'},
            {'ordering': 'estado'},
            {'page': '0'},
            {'page_size': '101'},
        )
        casos = [(query, 200, filtros) for query, filtros in validos] + [(query, 400, None) for query in invalidos]
        for query, esperado, filtros in casos:
            with self.subTest(query=query):
                peticion = self.factory.get('/compra/utilidad/recepcion/evento/', query)
                force_authenticate(peticion, user=SegUsuario(id=1))
                with mock.patch.object(factura_electronica, 'recepcion_evento', return_value={'count': 0}) as servicio:
                    respuesta = vista(peticion)

                self.assertEqual(respuesta.status_code, esperado)
                if esperado == 200:
                    servicio.assert_called_once_with(filtros)
                else:
                    self.assertIn('detail', respuesta.data)
                    servicio.assert_not_called()


    def test_recepcion_adjunto_valida_la_query(self):
        vista = _RecepcionViewSinPermisos.as_view({'get': 'adjunto'})
        documento = '3f2a9c1e-8b7d-4e6f-a5b4-c3d2e1f0a9b8'
        validos = (
            ({}, {'page': 1}),
            ({'page': '2', 'correo': '5', 'documento': documento, 'rol': 'xml_documento', 'search': 'fac'},
             {'page': 2, 'correo': 5, 'documento': uuid_lib.UUID(documento), 'rol': 'xml_documento', 'search': 'fac'}),
        )
        invalidos = (
            {'page': '0'},
            {'correo': 'x'},
            {'documento': '123'},
            {'rol': 'zip'},
            {'search': 'x' * 151},
        )
        casos = [(query, 200, filtros) for query, filtros in validos] + [(query, 400, None) for query in invalidos]
        for query, esperado, filtros in casos:
            with self.subTest(query=query):
                peticion = self.factory.get('/compra/utilidad/recepcion/adjunto/', query)
                force_authenticate(peticion, user=SegUsuario(id=1))
                with mock.patch.object(factura_electronica, 'recepcion_adjunto', return_value={'count': 0}) as servicio:
                    respuesta = vista(peticion)

                self.assertEqual(respuesta.status_code, esperado)
                if esperado == 200:
                    servicio.assert_called_once_with(filtros)
                else:
                    self.assertIn('detail', respuesta.data)
                    servicio.assert_not_called()

    def _adjunto_descargar(self, query, **servicio_kwargs):
        vista = _RecepcionViewSinPermisos.as_view({'get': 'adjunto_descargar'})
        peticion = self.factory.get('/compra/utilidad/recepcion/adjunto-descargar/', query)
        force_authenticate(peticion, user=SegUsuario(id=1))
        with mock.patch.object(factura_electronica, 'recepcion_adjunto_descargar', **servicio_kwargs) as servicio:
            return vista(peticion), servicio

    def test_recepcion_adjunto_descargar_responde_el_archivo_como_descarga(self):
        adjunto = '3f2a9c1e-8b7d-4e6f-a5b4-c3d2e1f0a9b8'
        respuesta, servicio = self._adjunto_descargar(
            {'id': adjunto},
            return_value=(b'%PDF-1.7', 'application/pdf', 'attachment; filename="factura.pdf"'),
        )

        self.assertEqual(respuesta.status_code, 200)
        servicio.assert_called_once_with(uuid_lib.UUID(adjunto))
        self.assertEqual(respuesta.content, b'%PDF-1.7')
        self.assertEqual(respuesta['Content-Type'], 'application/pdf')
        self.assertEqual(respuesta['Content-Disposition'], 'attachment; filename="factura.pdf"')

    def test_recepcion_adjunto_descargar_exige_un_id_uuid(self):
        for query in ({}, {'id': '123'}):
            with self.subTest(query=query):
                respuesta, servicio = self._adjunto_descargar(query, return_value=(b'', 'x', 'attachment'))

                self.assertEqual(respuesta.status_code, 400)
                self.assertIn('detail', respuesta.data)
                servicio.assert_not_called()

    def test_recepcion_adjunto_descargar_traduce_el_error_del_servicio(self):
        respuesta, _ = self._adjunto_descargar(
            {'id': '3f2a9c1e-8b7d-4e6f-a5b4-c3d2e1f0a9b8'},
            side_effect=factura_electronica.ErrorFacturaElectronica('El adjunto no existe.', status=404),
        )

        self.assertEqual(respuesta.status_code, 404)
        self.assertEqual(respuesta.data, {'detail': 'El adjunto no existe.'})

    def test_recepcion_acciones_sobre_documento_validan_el_id_y_responden(self):
        documento = '3f2a9c1e-8b7d-4e6f-a5b4-c3d2e1f0a9b8'
        acciones = (
            ('documento_descartar', 'recepcion_documento_descartar', {'id': documento, 'estado_descartado': True}),
            ('documento_restaurar', 'recepcion_documento_restaurar', {'id': documento, 'estado_descartado': False}),
            ('documento_eliminar', 'recepcion_documento_eliminar', None),
        )
        for accion, funcion, datos in acciones:
            vista = _RecepcionViewSinPermisos.as_view({'post': accion})
            url = f"/compra/utilidad/recepcion/{accion.replace('_', '-')}/"
            for cuerpo, esperado in (({'id': documento}, 200), ({}, 400), ({'id': 'abc'}, 400)):
                with self.subTest(accion=accion, cuerpo=cuerpo):
                    peticion = self.factory.post(url, cuerpo, format='json')
                    force_authenticate(peticion, user=SegUsuario(id=1))
                    with mock.patch.object(factura_electronica, funcion, return_value=datos) as servicio:
                        respuesta = vista(peticion)

                    self.assertEqual(respuesta.status_code, esperado)
                    if esperado == 200:
                        servicio.assert_called_once_with(uuid_lib.UUID(documento))
                        self.assertEqual(respuesta.data, datos)
                    else:
                        self.assertIn('detail', respuesta.data)
                        servicio.assert_not_called()

    def test_recepcion_acciones_sobre_documento_traducen_el_error_del_servicio(self):
        for accion, funcion in (
            ('documento_descartar', 'recepcion_documento_descartar'),
            ('documento_restaurar', 'recepcion_documento_restaurar'),
            ('documento_eliminar', 'recepcion_documento_eliminar'),
        ):
            with self.subTest(accion=accion):
                vista = _RecepcionViewSinPermisos.as_view({'post': accion})
                peticion = self.factory.post(
                    '/x/', {'id': '3f2a9c1e-8b7d-4e6f-a5b4-c3d2e1f0a9b8'}, format='json',
                )
                force_authenticate(peticion, user=SegUsuario(id=1))
                with mock.patch.object(
                    factura_electronica, funcion,
                    side_effect=factura_electronica.ErrorFacturaElectronica('El documento no existe.', status=404),
                ):
                    respuesta = vista(peticion)

                self.assertEqual(respuesta.status_code, 404)
                self.assertEqual(respuesta.data, {'detail': 'El documento no existe.'})

    def _documento_evento(self, cuerpo, **servicio_kwargs):
        vista = _RecepcionViewSinPermisos.as_view({'post': 'documento_evento'})
        peticion = self.factory.post('/compra/utilidad/recepcion/documento-evento/', cuerpo, format='json')
        force_authenticate(peticion, user=SegUsuario(id=1))
        servicio_kwargs.setdefault('return_value', {'id': 'e1', 'estado': 'pendiente'})
        with mock.patch.object(factura_electronica, 'recepcion_documento_evento', **servicio_kwargs) as servicio:
            return vista(peticion), servicio

    def test_recepcion_documento_evento_valida_el_cuerpo(self):
        GenIdentificacion.objects.update_or_create(id=3, defaults={'nombre': 'Cédula', 'codigo': '13'})
        documento = '3f2a9c1e-8b7d-4e6f-a5b4-c3d2e1f0a9b8'
        persona = {'identificacion': 3, 'numero_identificacion': '1020304050', 'nombres': 'Ana', 'apellidos': 'Ruiz'}
        validos = (
            {'id': documento, 'codigo': '030', 'persona': persona},
            {'id': documento, 'codigo': '032', 'persona': {**persona, 'cargo': '', 'area': 'Compras'}},
            {'id': documento, 'codigo': '031', 'concepto_reclamo': '01'},
            {'id': documento, 'codigo': '033'},
        )
        invalidos = (
            ({'codigo': '033'}, None),
            ({'id': 'abc', 'codigo': '033'}, None),
            ({'id': documento, 'codigo': '034'}, None),
            ({'id': documento, 'codigo': '030'}, 'El evento 030 lleva la persona que recibe.'),
            ({'id': documento, 'codigo': '032'}, 'El evento 032 lleva la persona que recibe.'),
            ({'id': documento, 'codigo': '031'}, 'El reclamo (031) lleva su concepto.'),
            ({'id': documento, 'codigo': '030', 'persona': {**persona, 'identificacion': 999}}, None),
            ({'id': documento, 'codigo': '030', 'persona': {k: v for k, v in persona.items() if k != 'nombres'}}, None),
            ({'id': documento, 'codigo': '030', 'persona': {**persona, 'numero_identificacion': '1' * 21}}, None),
        )
        for cuerpo in validos:
            with self.subTest(cuerpo=cuerpo):
                respuesta, servicio = self._documento_evento(cuerpo)

                self.assertEqual(respuesta.status_code, 201)
                self.assertEqual(respuesta.data, {'id': 'e1', 'estado': 'pendiente'})
                documento_id, datos = servicio.call_args.args
                self.assertEqual(documento_id, uuid_lib.UUID(documento))
                self.assertEqual(datos['codigo'], cuerpo['codigo'])
                self.assertNotIn('id', datos)
        for cuerpo, mensaje in invalidos:
            with self.subTest(cuerpo=cuerpo):
                respuesta, servicio = self._documento_evento(cuerpo)

                self.assertEqual(respuesta.status_code, 400)
                self.assertIn('detail', respuesta.data)
                if mensaje:
                    self.assertEqual(respuesta.data['detail'], mensaje)
                servicio.assert_not_called()

    def test_recepcion_documento_evento_traduce_el_error_del_servicio(self):
        respuesta, _ = self._documento_evento(
            {'id': '3f2a9c1e-8b7d-4e6f-a5b4-c3d2e1f0a9b8', 'codigo': '033'},
            side_effect=factura_electronica.ErrorFacturaElectronica('Fuera de plazo.', status=400),
        )

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(respuesta.data, {'detail': 'Fuera de plazo.'})

class ResolucionDianTests(TenantTestCase):
    """
    Las resoluciones que se traen de rededoc: la lista de las que tiene del emisor
    y la importación de una. Rededoc se reemplaza: acá no se sale a la red.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        GenParametro.objects.create(id=1, gen_rededoc_emisor=77)
        self.factory = APIRequestFactory()

    def _remota(self, **overrides):
        datos = {
            'id': 9, 'emisor': 77, 'tipo_factura': 1, 'modulo': 'facturacion',
            'numero_resolucion': '18764000001', 'prefijo': 'FE',
            'rango_desde': 1, 'rango_hasta': 5000,
            'vigente_desde': '2026-01-01', 'vigente_hasta': '2028-01-01',
        }
        datos.update(overrides)
        return datos

    def _cliente(self, resultados=(), importar=None, una=None):
        cliente = mock.Mock(spec=rededoc_servicio.Rededoc)
        # `importar-dian` de rededoc responde como su listado: paginado.
        cliente.importar_resoluciones.return_value = importar or {
            'error': False, 'status': 200,
            'datos': {
                'count': len(resultados), 'next': 'https://rededoc/x?page=2', 'previous': None,
                'results': list(resultados),
            },
        }
        cliente.consultar_resolucion.return_value = una or {
            'error': False, 'status': 200, 'datos': self._remota(),
        }
        return cliente

    def _local(self, **overrides):
        datos = {
            'numero': '18764000001', 'prefijo': 'FE', 'consecutivo_desde': 1,
            'consecutivo_hasta': 5000, 'fecha_desde': date(2026, 1, 1), 'fecha_hasta': date(2028, 1, 1),
        }
        datos.update(overrides)
        return GenResolucion.objects.create(**datos)

    # ---- lista-dian ----

    def _lista(self, query, cliente=None):
        cliente = cliente or self._cliente()
        vista = _ResolucionViewSinPermisos.as_view({'get': 'lista_dian'})
        peticion = self.factory.get('/general/resolucion/lista-dian/', query)
        force_authenticate(peticion, user=SegUsuario(id=1))
        with mock.patch.object(factura_electronica, 'Rededoc', return_value=cliente):
            return vista(peticion)

    def test_lista_importa_en_rededoc_solo_las_de_produccion(self):
        cliente = self._cliente([self._remota()])

        respuesta = self._lista({}, cliente)

        self.assertEqual(respuesta.status_code, 200)
        # Ambiente 1, producción: las de habilitación no sirven para numerar.
        cliente.importar_resoluciones.assert_called_once_with(77, 1, None, None)
        self.assertEqual([llamada[0] for llamada in cliente.method_calls], ['importar_resoluciones'])

    def test_lista_pasa_el_modulo_y_la_pagina(self):
        cliente = self._cliente()

        self._lista({'modulo': 'compras', 'page': '2'}, cliente)

        cliente.importar_resoluciones.assert_called_once_with(77, 1, 'compras', 2)

    def test_lista_devuelve_count_y_results_sin_las_direcciones_de_rededoc(self):
        respuesta = self._lista({}, self._cliente([self._remota()]))

        self.assertEqual(sorted(respuesta.data), ['count', 'results'])
        self.assertEqual(respuesta.data['count'], 1)
        self.assertEqual(respuesta.data['results'], [{**self._remota(), 'importada': False}])

    def test_lista_sin_resoluciones_no_es_un_error(self):
        respuesta = self._lista({}, self._cliente([]))

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data, {'count': 0, 'results': []})

    def test_lista_marca_importada_la_que_la_empresa_ya_tiene(self):
        self._local()
        self._local(numero='18764000002', prefijo=None)
        self._local(numero='18764000003', prefijo='OTRO')
        cliente = self._cliente([
            self._remota(id=1),
            # Sin prefijo se guarda nulo o vacío: es la misma resolución.
            self._remota(id=2, numero_resolucion='18764000002', prefijo=''),
            # Mismo número con otro prefijo no es la misma.
            self._remota(id=3, numero_resolucion='18764000003', prefijo='FE'),
            self._remota(id=4, numero_resolucion='18764000004'),
        ])

        respuesta = self._lista({}, cliente)

        self.assertEqual(
            [(r['id'], r['importada']) for r in respuesta.data['results']],
            [(1, True), (2, True), (3, False), (4, False)],
        )

    def test_lista_valida_modulo_y_pagina(self):
        for query in (
            {'modulo': 'nomina'}, {'modulo': 'FACTURACION'},
            {'page': '0'}, {'page': '-1'}, {'page': 'abc'}, {'page': '1.5'},
        ):
            with self.subTest(query=query):
                cliente = self._cliente()

                respuesta = self._lista(query, cliente)

                self.assertEqual(respuesta.status_code, 400)
                self.assertEqual(list(respuesta.data), ['detail'])
                self.assertEqual(cliente.method_calls, [])

    def test_lista_sube_el_error_de_rededoc(self):
        for status_rededoc, esperado in ((400, 400), (0, 502)):
            with self.subTest(status_rededoc=status_rededoc):
                cliente = self._cliente(importar={
                    'error': True, 'status': status_rededoc,
                    'datos': {'detail': 'El emisor no tiene software.'},
                })

                respuesta = self._lista({}, cliente)

                self.assertEqual(respuesta.status_code, esperado)
                self.assertIn('detail', respuesta.data)
                if esperado == 400:
                    self.assertEqual(respuesta.data['detail'], 'El emisor no tiene software.')

    def test_lista_sin_emisor_responde_404_sin_llamar_a_rededoc(self):
        GenParametro.objects.filter(id=1).update(gen_rededoc_emisor=None)
        cliente = self._cliente()

        respuesta = self._lista({}, cliente)

        self.assertEqual(respuesta.status_code, 404)
        self.assertEqual(cliente.method_calls, [])

    # ---- importar-dian ----

    def _importar(self, cuerpo, cliente=None):
        cliente = cliente or self._cliente()
        vista = _ResolucionViewSinPermisos.as_view({'post': 'importar_dian'})
        peticion = self.factory.post('/general/resolucion/importar-dian/', cuerpo, format='json')
        force_authenticate(peticion, user=SegUsuario(id=1))
        with mock.patch.object(factura_electronica, 'Rededoc', return_value=cliente):
            return vista(peticion)

    def test_importar_crea_la_resolucion_ya_validada(self):
        cliente = self._cliente()

        respuesta = self._importar({'id': 9}, cliente)

        self.assertEqual(respuesta.status_code, 201)
        # Con el emisor: rededoc no encuentra la resolución de otra empresa.
        cliente.consultar_resolucion.assert_called_once_with(9, 77)
        resolucion = GenResolucion.objects.get()
        self.assertEqual(respuesta.data['id'], resolucion.id)
        self.assertEqual(resolucion.numero, '18764000001')
        self.assertEqual(resolucion.prefijo, 'FE')
        self.assertEqual((resolucion.consecutivo_desde, resolucion.consecutivo_hasta), (1, 5000))
        self.assertEqual(
            (resolucion.fecha_desde, resolucion.fecha_hasta), (date(2026, 1, 1), date(2028, 1, 1)),
        )
        self.assertTrue(resolucion.estado_validado)
        self.assertFalse(resolucion.estado_inactivo)
        self.assertEqual((resolucion.venta, resolucion.compra), (True, False))

    def test_importar_la_de_documento_soporte_queda_de_compra(self):
        cliente = self._cliente(una={
            'error': False, 'status': 200,
            'datos': self._remota(tipo_factura=factura_electronica.REDEDOC_TIPO_FACTURA_DOCUMENTO_SOPORTE),
        })

        self._importar({'id': 9}, cliente)

        resolucion = GenResolucion.objects.get()
        self.assertEqual((resolucion.venta, resolucion.compra), (False, True))

    def test_importar_una_que_ya_existe_responde_400_y_no_la_toca(self):
        existente = self._local(estado_validado=False, consecutivo_hasta=10)

        respuesta = self._importar({'id': 9})

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(
            respuesta.data, {'detail': 'La resolución 18764000001 con prefijo FE ya existe.'},
        )
        self.assertEqual(GenResolucion.objects.count(), 1)
        existente.refresh_from_db()
        self.assertFalse(existente.estado_validado)
        self.assertEqual(existente.consecutivo_hasta, 10)

    def test_importar_sin_prefijo_choca_con_la_guardada_nula_o_vacia(self):
        for guardado in (None, ''):
            with self.subTest(guardado=guardado):
                GenResolucion.objects.all().delete()
                self._local(prefijo=guardado)
                cliente = self._cliente(una={
                    'error': False, 'status': 200, 'datos': self._remota(prefijo=''),
                })

                respuesta = self._importar({'id': 9}, cliente)

                self.assertEqual(respuesta.status_code, 400)
                self.assertIn('sin prefijo ya existe', respuesta.data['detail'])

    def test_importar_el_mismo_numero_con_otro_prefijo_si_se_crea(self):
        self._local(prefijo='OTRO')

        respuesta = self._importar({'id': 9})

        self.assertEqual(respuesta.status_code, 201)
        self.assertEqual(GenResolucion.objects.count(), 2)

    def test_importar_la_de_otro_emisor_responde_como_si_no_existiera(self):
        """Todos los emisores cuelgan de la misma llave: rededoc respondería la de otra empresa."""
        casos = {
            'de otro emisor': {'error': False, 'status': 200, 'datos': self._remota(emisor=78)},
            'no existe': {'error': True, 'status': 404, 'datos': {'detail': 'No encontrado.'}},
        }
        for nombre, una in casos.items():
            with self.subTest(caso=nombre):
                respuesta = self._importar({'id': 9}, self._cliente(una=una))

                self.assertEqual(respuesta.status_code, 404)
                self.assertEqual(respuesta.data, {'detail': 'La resolución no existe.'})
                self.assertFalse(GenResolucion.objects.exists())

    def test_importar_exige_un_id_entero(self):
        for cuerpo in ({}, {'id': None}, {'id': 'abc'}, {'id': True}, {'id': '1.5'}, {'id': -3}):
            with self.subTest(cuerpo=cuerpo):
                cliente = self._cliente()

                respuesta = self._importar(cuerpo, cliente)

                self.assertEqual(respuesta.status_code, 400)
                self.assertEqual(list(respuesta.data), ['detail'])
                self.assertEqual(cliente.method_calls, [])

    def test_importar_con_rededoc_caido_responde_502(self):
        cliente = self._cliente(una={'error': True, 'status': 0, 'datos': {'mensaje': 'timeout'}})

        respuesta = self._importar({'id': 9}, cliente)

        self.assertEqual(respuesta.status_code, 502)
        self.assertFalse(GenResolucion.objects.exists())

    def test_importar_sin_emisor_responde_404_sin_llamar_a_rededoc(self):
        GenParametro.objects.filter(id=1).update(gen_rededoc_emisor=None)
        cliente = self._cliente()

        respuesta = self._importar({'id': 9}, cliente)

        self.assertEqual(respuesta.status_code, 404)
        self.assertEqual(cliente.method_calls, [])

    # ---- seleccionar ----

    def _seleccionar(self, query):
        vista = _ResolucionViewSinPermisos.as_view({'get': 'seleccionar'})
        peticion = self.factory.get('/general/resolucion/seleccionar/', query)
        force_authenticate(peticion, user=SegUsuario(id=1))
        respuesta = vista(peticion)
        self.assertEqual(respuesta.status_code, 200)
        return [fila['numero'] for fila in respuesta.data['results']]

    def test_seleccionar_filtra_por_venta_compra_y_estado_inactivo(self):
        self._local(numero='1', venta=True)
        self._local(numero='2', compra=True)
        self._local(numero='3', venta=True, estado_inactivo=True)
        self._local(numero='4')
        casos = (
            ({}, ['1', '2', '3', '4']),
            ({'venta': 'True'}, ['1', '3']),
            ({'venta': 'true'}, ['1', '3']),
            ({'compra': 'true'}, ['2']),
            ({'estado_inactivo': 'false'}, ['1', '2', '4']),
            ({'estado_inactivo': 'False'}, ['1', '2', '4']),
            ({'estado_inactivo': 'true'}, ['3']),
            ({'venta': 'true', 'estado_inactivo': 'false'}, ['1']),
            # Un valor que no se entiende no filtra.
            ({'venta': 'false'}, ['1', '2', '3', '4']),
            ({'estado_inactivo': 'quizas'}, ['1', '2', '3', '4']),
            ({'venta': 'true', 'search': '3'}, ['3']),
        )
        for query, esperado in casos:
            with self.subTest(query=query):
                self.assertEqual(self._seleccionar(query), esperado)


class _PrecioDetalleViewSinPermisos(GenPrecioDetalleViewSet):
    """Variante sin auth ni throttle: acá se prueba la validación, no la membresía."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _PrecioDetalleBaseTests(TenantTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.precio = GenPrecio.objects.create(
            nombre='Lista 1', fecha_vence=date(2026, 12, 31),
        )
        self.item = GenItem.objects.create(nombre='Item 1')


class CrudPrecioDetalleTests(_PrecioDetalleBaseTests):
    def _crear_detalle(self, **overrides):
        return GenPrecioDetalle.objects.create(**{
            'precio': self.precio,
            'item': self.item,
            'vr_precio': Decimal('100.00'),
            **overrides,
        })

    def test_crea_detalle(self):
        view = _PrecioDetalleViewSinPermisos.as_view({'post': 'create'})
        payload = {'precio': self.precio.id, 'item': self.item.id, 'vr_precio': '150.00'}
        request = self.factory.post('/precio-detalle/', payload, format='json')
        response = view(request)

        self.assertEqual(response.status_code, 201)
        detalle = GenPrecioDetalle.objects.get()
        self.assertEqual(detalle.precio_id, self.precio.id)
        self.assertEqual(detalle.item_id, self.item.id)
        self.assertEqual(detalle.vr_precio, Decimal('150.00'))

    def test_crear_requiere_item(self):
        view = _PrecioDetalleViewSinPermisos.as_view({'post': 'create'})
        payload = {'precio': self.precio.id, 'vr_precio': '150.00'}
        request = self.factory.post('/precio-detalle/', payload, format='json')
        response = view(request)

        self.assertEqual(response.status_code, 400)
        self.assertIn('item', response.data)
        self.assertEqual(GenPrecioDetalle.objects.count(), 0)

    def test_crear_rechaza_precio_item_duplicado(self):
        self._crear_detalle()

        view = _PrecioDetalleViewSinPermisos.as_view({'post': 'create'})
        payload = {'precio': self.precio.id, 'item': self.item.id, 'vr_precio': '999.00'}
        request = self.factory.post('/precio-detalle/', payload, format='json')
        response = view(request)

        self.assertEqual(response.status_code, 400)
        self.assertIn('detail', response.data)
        self.assertEqual(GenPrecioDetalle.objects.count(), 1)

    def test_mismo_item_en_otro_precio_si_se_permite(self):
        self._crear_detalle()
        precio2 = GenPrecio.objects.create(nombre='Lista 2', fecha_vence=date(2026, 12, 31))

        view = _PrecioDetalleViewSinPermisos.as_view({'post': 'create'})
        payload = {'precio': precio2.id, 'item': self.item.id, 'vr_precio': '200.00'}
        request = self.factory.post('/precio-detalle/', payload, format='json')
        response = view(request)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(GenPrecioDetalle.objects.count(), 2)

    def test_actualizar_no_choca_consigo_mismo(self):
        detalle = self._crear_detalle()

        view = _PrecioDetalleViewSinPermisos.as_view({'patch': 'partial_update'})
        request = self.factory.patch('/precio-detalle/', {'vr_precio': '300.00'}, format='json')
        response = view(request, pk=detalle.pk)

        self.assertEqual(response.status_code, 200)
        detalle.refresh_from_db()
        self.assertEqual(detalle.vr_precio, Decimal('300.00'))

    def test_actualizar_rechaza_duplicado(self):
        item2 = GenItem.objects.create(nombre='Item 2')
        self._crear_detalle()
        detalle2 = self._crear_detalle(item=item2)

        # Mover detalle2 al item ya ocupado por el primero dentro del mismo precio.
        view = _PrecioDetalleViewSinPermisos.as_view({'patch': 'partial_update'})
        request = self.factory.patch('/precio-detalle/', {'item': self.item.id}, format='json')
        response = view(request, pk=detalle2.pk)

        self.assertEqual(response.status_code, 400)
        self.assertIn('detail', response.data)
        detalle2.refresh_from_db()
        self.assertEqual(detalle2.item_id, item2.id)

    def test_la_bd_tambien_rechaza_el_duplicado(self):
        self._crear_detalle()

        with self.assertRaises(IntegrityError), transaction.atomic():
            GenPrecioDetalle.objects.create(
                precio=self.precio, item=self.item, vr_precio=Decimal('50.00'),
            )


class ImportarPrecioDetalleTests(_PrecioDetalleBaseTests):
    def _procesar(self, fila):
        serializer = GenPrecioDetalleImportarSerializer()
        # (indice, dict de datos por campo del campos_excel)
        return serializer.procesar_lote([(2, fila)])

    def _fila_valida(self, **overrides):
        return {
            'precio.id': self.precio.id,
            'item.id': self.item.id,
            'vr_precio': '120.50',
            **overrides,
        }

    def test_importa_fila_valida(self):
        creados, errores = self._procesar(self._fila_valida())

        self.assertEqual(errores, [])
        self.assertEqual(creados, 1)
        detalle = GenPrecioDetalle.objects.get()
        self.assertEqual(detalle.precio_id, self.precio.id)
        self.assertEqual(detalle.item_id, self.item.id)
        self.assertEqual(detalle.vr_precio, Decimal('120.50'))

    def test_item_vacio_da_error(self):
        creados, errores = self._procesar(self._fila_valida(**{'item.id': ''}))

        self.assertEqual(creados, 0)
        self.assertEqual(len(errores), 1)
        self.assertIn('Item', errores[0]['mensaje'])
        self.assertEqual(GenPrecioDetalle.objects.count(), 0)

    def test_item_inexistente_da_error(self):
        creados, errores = self._procesar(self._fila_valida(**{'item.id': 9999}))

        self.assertEqual(creados, 0)
        self.assertEqual(len(errores), 1)
        self.assertIn('Item', errores[0]['mensaje'])

    def test_item_es_obligatorio_en_la_plantilla(self):
        self.assertIn('item.id', GenPrecioDetalleImportarSerializer.campos_requeridos)

    def test_duplicado_contra_bd_da_error(self):
        GenPrecioDetalle.objects.create(
            precio=self.precio, item=self.item, vr_precio=Decimal('100.00'),
        )

        creados, errores = self._procesar(self._fila_valida())

        self.assertEqual(creados, 0)
        self.assertEqual(len(errores), 1)
        self.assertIn('Ya existe un detalle', errores[0]['mensaje'])
        self.assertEqual(GenPrecioDetalle.objects.count(), 1)

    def test_duplicado_dentro_del_archivo_da_error(self):
        serializer = GenPrecioDetalleImportarSerializer()
        filas = [(2, self._fila_valida()), (3, self._fila_valida(vr_precio='999.00'))]

        creados, errores = serializer.procesar_lote(filas)

        self.assertEqual(creados, 0)
        self.assertEqual(len(errores), 1)
        self.assertEqual(errores[0]['fila'], 3)
        self.assertIn('Ya existe un detalle', errores[0]['mensaje'])
        self.assertEqual(GenPrecioDetalle.objects.count(), 0)

    def test_mismo_item_en_otro_precio_si_se_importa(self):
        precio2 = GenPrecio.objects.create(nombre='Lista 2', fecha_vence=date(2026, 12, 31))
        serializer = GenPrecioDetalleImportarSerializer()
        filas = [
            (2, self._fila_valida()),
            (3, self._fila_valida(**{'precio.id': precio2.id})),
        ]

        creados, errores = serializer.procesar_lote(filas)

        self.assertEqual(errores, [])
        self.assertEqual(creados, 2)
        self.assertEqual(GenPrecioDetalle.objects.count(), 2)


class ImportarCelularTests(TenantTestCase):
    """
    El importador es la otra puerta de escritura: sin esto entraría por Excel la
    basura que el serializer rechaza en la API. Un celular inválido invalida la fila,
    y el mixin no guarda nada si alguna falla.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def _procesar(self, celular):
        serializer = GenAsesorImportarSerializer()
        return serializer.procesar_lote([
            (2, {'nombre_corto': 'Asesor', 'celular': celular, 'correo': 'a@b.com'}),
        ])

    def test_guarda_el_celular_en_e164(self):
        creados, errores = self._procesar('+57 300 123 4567')

        self.assertEqual(errores, [])
        self.assertEqual(creados, 1)
        self.assertEqual(GenAsesor.objects.get().celular, '+573001234567')

    def test_acepta_un_numero_internacional(self):
        self._procesar('+44 7911 123456')
        self.assertEqual(GenAsesor.objects.get().celular, '+447911123456')

    def test_una_celda_numerica_de_excel_se_rechaza(self):
        """
        Excel devuelve un int cuando el celular se escribió como número, y un número
        pelado no trae indicativo. Para importar, la columna tiene que ser texto y
        traer el `+`; el `00` también sirve y sobrevive mejor a Excel.
        """
        creados, errores = self._procesar(3001234567)

        self.assertEqual(creados, 0)
        self.assertIn('Celular no es válido', errores[0]['mensaje'])

    def test_acepta_el_prefijo_de_salida(self):
        self._procesar('00573001234567')
        self.assertEqual(GenAsesor.objects.get().celular, '+573001234567')

    def test_un_celular_invalido_invalida_la_fila(self):
        creados, errores = self._procesar('123')

        self.assertEqual(creados, 0)
        self.assertEqual(errores[0]['fila'], 2)
        self.assertIn('Celular no es válido', errores[0]['mensaje'])
        self.assertFalse(GenAsesor.objects.exists())

    def test_la_columna_vacia_se_guarda_vacia(self):
        """`celular` no es requerido en la plantilla y el campo no admite null."""
        creados, errores = self._procesar(None)

        self.assertEqual(errores, [])
        self.assertEqual(creados, 1)
        self.assertEqual(GenAsesor.objects.get().celular, '')


class CargarDatosTenantTests(TenantTestCase):
    """
    El cargador corre dentro del request que crea el contenedor, así que su costo es
    latencia de creación: por eso los catálogos van en bloque (`bulk_create`) y no
    fila por fila. Estas pruebas fijan las tres propiedades que ese cambio no puede
    romper: que cargue todo, que las filas con claves distintas no se pisen entre sí,
    y que siga siendo idempotente.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '+573000000000'
        tenant.correo = 'test@test.com'

    def setUp(self):
        # `general.signals` cachea en memoria los ids de GenAccion/GenModelo por
        # schema. Acá se siembran esas dos tablas y el rollback del test las vacía,
        # pero la caché no se revierte: sin esto, el primer modelo auditado que
        # guarde cualquier test posterior escribe en `gen_log` una FK que ya no
        # existe. Es la misma limpieza que hace `contenedor/tests.py`.
        from general.signals import limpiar_caches

        self.addCleanup(limpiar_caches)

    def _cargar(self):
        call_command(
            'cargar_datos_tenant',
            schema=self.tenant.schema_name,
            inicial=True,
            stdout=io.StringIO(),
        )

    @staticmethod
    def _catalogos():
        """[(modelo, filas del json)] de todos los archivos que carga el comando."""
        from general.management.commands.cargar_datos_tenant import (
            CATALOGOS_DIRS,
            DATOS_INICIAL_DIRS,
        )

        archivos = []
        for carpeta in CATALOGOS_DIRS + DATOS_INICIAL_DIRS:
            archivos += sorted(carpeta.glob('*.json'), key=lambda f: f.name)
        return [json.loads(a.read_text(encoding='utf-8')) for a in archivos]

    def _huella(self):
        """Contenido de todas las tablas sembradas, para comparar entre corridas."""
        huella = {}
        for contenido in self._catalogos():
            modelo = apps.get_model(contenido['model'])
            campos = [f.attname for f in modelo._meta.concrete_fields]
            huella[contenido['model']] = list(
                modelo.objects.order_by('pk').values_list(*campos)
            )
        return huella

    def test_carga_todas_las_filas_de_todos_los_catalogos(self):
        self._cargar()

        for contenido in self._catalogos():
            modelo = apps.get_model(contenido['model'])
            with self.subTest(modelo=contenido['model']):
                self.assertEqual(modelo.objects.count(), len(contenido['data']))

    def test_las_claves_ausentes_no_pisan_a_las_presentes(self):
        """
        `11_documento_tipo.json` tiene diecinueve formas de fila distintas. Al volcar
        en bloque hay que agrupar por conjunto de claves: si se usara la unión, una
        fila que omite una columna la escribiría con el default del modelo y le
        borraría el valor a las que sí la traen.
        """
        self._cargar()

        contenido = next(
            c for c in self._catalogos() if c['model'] == 'general.GenDocumentoTipo'
        )
        for fila in contenido['data']:
            tipo = GenDocumentoTipo.objects.get(pk=fila['id'])
            for clave, esperado in fila.items():
                with self.subTest(id=fila['id'], clave=clave):
                    self.assertEqual(getattr(tipo, clave), esperado)

    def test_es_idempotente_y_no_consulta_por_fila(self):
        self._cargar()
        antes = self._huella()

        with CaptureQueriesContext(connection) as consultas:
            self._cargar()

        self.assertEqual(self._huella(), antes)
        # Medido: 9.000 consultas fila por fila contra 283 en bloque. El tope es
        # holgado a propósito: fija el orden de magnitud, no un número exacto.
        self.assertLess(len(consultas), 500, f'{len(consultas)} consultas')


class _DocumentoDetalleViewSinPermisos(GenDocumentoDetalleViewSet):
    """Variante sin auth ni throttle: acá se prueba la importación, no la membresía."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _ImportarDetalleBaseTests(TenantTestCase):
    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '+573000000000'
        tenant.correo = 'test@test.com'

    def setUp(self):
        # Los ids importan: PERFIL_POR_TIPO mapea por documento_tipo_id.
        self.tipo_asiento = GenDocumentoTipo.objects.create(id=13, nombre='ASIENTO', contabilidad=True)
        self.tipo_entrada = GenDocumentoTipo.objects.create(
            id=9, nombre='ENTRADA ALMACEN', inventario=True, operacion_inventario=1,
        )
        self.tipo_salida = GenDocumentoTipo.objects.create(
            id=10, nombre='SALIDA ALMACEN', inventario=True, operacion_inventario=-1,
        )
        # Factura y compra importan con la estructura de la entrada; el signo de la
        # operación sale de su tipo, como en el catálogo.
        self.tipo_venta = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', venta=True, operacion_inventario=-1,
        )
        self.tipo_compra = GenDocumentoTipo.objects.create(
            id=5, nombre='COMPRA', compra=True, operacion_inventario=1,
        )
        # Tipos sin perfil: uno comercial, uno contable y uno de inventario, para
        # que quede fijado que compartir familia con un tipo habilitado no alcanza.
        self.tipo_nota_credito = GenDocumentoTipo.objects.create(
            id=2, nombre='NOTA CRÉDITO DE VENTA', venta=True,
        )
        self.tipo_depreciacion = GenDocumentoTipo.objects.create(
            id=23, nombre='DEPRECIACION', contabilidad=True,
        )
        self.tipo_sin_perfil = GenDocumentoTipo.objects.create(
            id=31, nombre='TRASLADO ALMACEN', inventario=True, operacion_inventario=1,
        )

        self.documento = self._documento(self.tipo_asiento)
        self.factura = self._documento(self.tipo_venta)
        self.item = GenItem.objects.create(nombre='Servicio')

    def _documento(self, tipo, **overrides):
        return GenDocumento.objects.create(
            documento_tipo=tipo, fecha=date(2026, 1, 15), **overrides,
        )

    def _archivo(self, serializer, filas, nombre='detalles.xlsx'):
        """Arma un .xlsx real con los encabezados que espera la plantilla."""
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.append([
            ImportarExcelMixin._encabezado_importar(campo, encabezado, serializer.campos_requeridos)
            for campo, encabezado in serializer.campos_excel
        ])
        for fila in filas:
            ws.append(fila)
        buf = io.BytesIO()
        wb.save(buf)
        return SimpleUploadedFile(
            nombre, buf.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

    def _importar(self, filas, documento=None, serializer=None):
        documento = documento or self.documento
        serializer = serializer or GenDocumentoDetalleImportarSerializer(documento)
        archivo = self._archivo(serializer, filas)
        request = APIRequestFactory().post(
            '/general/documento-detalle/importar/',
            {'archivo': archivo, 'documento': documento.id},
            format='multipart',
        )
        return _DocumentoDetalleViewSinPermisos.as_view({'post': 'importar'})(request)

    def _plantilla(self, params):
        request = APIRequestFactory().get('/general/documento-detalle/importar-ejemplo/', params)
        return _DocumentoDetalleViewSinPermisos.as_view({'get': 'importar_ejemplo'})(request)


class ImportarDetallePadreTests(_ImportarDetalleBaseTests):
    """
    El padre es parte del contrato, no un dato del archivo: sin él no hay tipo, y
    sin tipo no hay columnas. Las cuatro puertas se cierran antes de leer el Excel.
    """

    def test_sin_documento_da_400(self):
        response = self._plantilla({})

        self.assertEqual(response.status_code, 400)
        self.assertIn('documento', response.data)

    def test_documento_inexistente_da_404(self):
        response = self._plantilla({'documento': 999999})

        self.assertEqual(response.status_code, 404)

    def test_la_plantilla_no_exige_que_el_documento_sea_modificable(self):
        """
        Bajar la plantilla es una lectura: solo necesita el `documento_tipo`, y
        un documento aprobado tiene tipo igual que uno en borrador. Negarla
        obligaba a buscar otro documento del mismo tipo para ver las columnas.
        """
        aprobado = self._documento(self.tipo_asiento, estado_aprobado=True)

        response = self._plantilla({'documento': aprobado.id})

        self.assertEqual(response.status_code, 200)

    def test_importar_si_exige_que_el_documento_sea_modificable(self):
        aprobado = self._documento(self.tipo_asiento, estado_aprobado=True)

        response = self._importar([[1, '150505', None, None, 100, 0, None, None]],
                                  documento=aprobado)

        self.assertEqual(response.status_code, 400)
        self.assertIn('no es modificable', str(response.data))
        self.assertFalse(GenDocumentoDetalle.objects.exists())

    def test_tipo_sin_estructura_da_400(self):
        documento = self._documento(self.tipo_sin_perfil)

        response = self._plantilla({'documento': documento.id})

        self.assertEqual(response.status_code, 400)
        self.assertIn('no tiene establecida una estructura', str(response.data))

    def test_un_tipo_fuera_del_mapa_no_tiene_estructura(self):
        """
        El perfil sale de `PERFIL_POR_TIPO`, no de la familia del tipo: una nota
        crédito y una depreciación no importan, aunque la primera sea comercial
        como la factura y la segunda comparta columnas con el asiento. Agregar un
        tipo es agregar su entrada.
        """
        for tipo in (self.tipo_nota_credito, self.tipo_depreciacion, self.tipo_sin_perfil):
            with self.subTest(tipo=tipo.nombre):
                documento = self._documento(tipo)

                response = self._plantilla({'documento': documento.id})

                self.assertEqual(response.status_code, 400)
                self.assertIn('no tiene establecida una estructura', str(response.data))

        self.assertEqual(self._plantilla({'documento': self.documento.id}).status_code, 200)

    def test_documento_aprobado_entre_validar_y_escribir_no_guarda(self):
        """
        El ViewSet valida el padre antes de leer el archivo; para cuando se
        escribe pudo aprobarse en otra petición. Por eso `procesar_lote` lo
        relee bloqueado en vez de confiar en la instancia que ya tiene.
        """
        serializer = GenDocumentoDetalleImportarSerializer(self.documento)
        GenDocumento.objects.filter(pk=self.documento.pk).update(estado_aprobado=True)

        creados, errores = serializer.procesar_lote([
            (2, {'cuenta.codigo': '150505', 'debito': 100, 'credito': 0}),
        ])

        self.assertEqual(creados, 0)
        self.assertIn('no es modificable', errores[0]['mensaje'])
        self.assertFalse(GenDocumentoDetalle.objects.exists())


class ImportarDetalleInventarioTests(_ImportarDetalleBaseTests):
    """
    Entrada y salida de almacén. Lo que se comprueba acá, además de las columnas,
    son las dos derivadas que no vienen en el Excel y sin las cuales aprobar el
    documento no movería nada: `operacion_inventario` y el signo de
    `cantidad_operada`.
    """

    def setUp(self):
        super().setUp()
        # Solo un item que lleva inventario opera: el 'Servicio' de la base no.
        self.item = GenItem.objects.create(nombre='Martillo', inventario=True)
        self.almacen = InvAlmacen.objects.create(nombre='Principal')
        self.entrada = self._documento(self.tipo_entrada)
        self.salida = self._documento(self.tipo_salida)

    def _fila(self, **overrides):
        """Item | Almacén | Cantidad | Precio | Centro de costo | Detalle"""
        fila = {
            'item': self.item.id,
            'almacen': self.almacen.id,
            'cantidad': 5,
            'precio': 1000,
            'centro_costo': None,
            'detalle': 'Ingreso inicial',
        }
        fila.update(overrides)
        return list(fila.values())

    def _importar_en(self, documento, filas):
        return self._importar(filas, documento=documento)

    def test_los_encabezados_de_la_entrada_piden_precio(self):
        from openpyxl import load_workbook

        response = self._plantilla({'documento': self.entrada.id})

        self.assertEqual(response.status_code, 200)
        ws = load_workbook(io.BytesIO(response.content)).active
        self.assertEqual([c.value for c in next(ws.iter_rows())], [
            'Item (ID) *',
            'Almacén (ID) *',
            'Cantidad *',
            'Precio *',
            'Centro de costo (ID)',
            'Detalle',
        ])

    def test_los_encabezados_de_la_salida_no_piden_precio(self):
        """
        La entrada promedia el costo del item con ese precio; la salida lo toma
        del promedio que el item ya tiene, así que ahí la columna es opcional.
        """
        from openpyxl import load_workbook

        response = self._plantilla({'documento': self.salida.id})

        self.assertEqual(response.status_code, 200)
        ws = load_workbook(io.BytesIO(response.content)).active
        encabezados = [c.value for c in next(ws.iter_rows())]
        self.assertIn('Precio', encabezados)
        self.assertNotIn('Precio *', encabezados)

    def test_la_entrada_suma_y_deja_la_operacion_en_mas_uno(self):
        response = self._importar_en(self.entrada, [self._fila()])

        self.assertEqual(response.status_code, 200, response.data)
        detalle = GenDocumentoDetalle.objects.get()
        self.assertEqual(detalle.tipo_registro, 'I')
        self.assertEqual(detalle.almacen_id, self.almacen.id)
        self.assertEqual(detalle.cantidad, Decimal('5'))
        self.assertEqual(detalle.operacion_inventario, 1)
        self.assertEqual(detalle.cantidad_operada, Decimal('5'))

    def test_la_salida_resta_y_deja_la_operacion_en_menos_uno(self):
        """
        `cantidad` queda positiva y el signo va en `cantidad_operada`, que es lo
        que `_afectar_inventario` suma al saldo.
        """
        response = self._importar_en(self.salida, [self._fila(precio=None)])

        self.assertEqual(response.status_code, 200, response.data)
        detalle = GenDocumentoDetalle.objects.get()
        self.assertEqual(detalle.cantidad, Decimal('5'))
        self.assertEqual(detalle.operacion_inventario, -1)
        self.assertEqual(detalle.cantidad_operada, Decimal('-5'))

    def test_sin_operacion_inventario_la_aprobacion_no_moveria_nada(self):
        """
        Por qué `crear_detalle` deriva `operacion_inventario` también en el import:
        `_afectar_inventario` saltea la línea que lo tiene en cero, que es el
        default del modelo.
        """
        self.assertEqual(
            self._importar_en(self.entrada, [self._fila()]).status_code, 200,
        )

        self.assertFalse(
            GenDocumentoDetalle.objects.filter(operacion_inventario=0).exists()
        )

    def test_el_almacen_es_obligatorio(self):
        response = self._importar_en(self.entrada, [self._fila(almacen=None)])

        self.assertEqual(response.status_code, 400)
        self.assertIn('Almacén', str(response.data))

    def test_el_almacen_inexistente_da_error(self):
        response = self._importar_en(self.entrada, [self._fila(almacen=999999)])

        self.assertEqual(response.status_code, 400)
        self.assertIn('Almacén con id=999999 no existe', str(response.data))
        self.assertFalse(GenDocumentoDetalle.objects.exists())

    def test_la_entrada_exige_precio(self):
        response = self._importar_en(self.entrada, [self._fila(precio=None)])

        self.assertEqual(response.status_code, 400)
        self.assertIn('Precio', str(response.data))
        self.assertFalse(GenDocumentoDetalle.objects.exists())

    def test_la_cantidad_negativa_se_rechaza(self):
        """El sentido lo pone el tipo, no el signo de la celda: un -5 en una
        salida metería mercancía en vez de sacarla."""
        response = self._importar_en(self.salida, [self._fila(cantidad=-5, precio=None)])

        self.assertEqual(response.status_code, 400)
        self.assertIn('mayor que cero', str(response.data))
        self.assertFalse(GenDocumentoDetalle.objects.exists())

    def test_la_cantidad_en_cero_se_rechaza(self):
        response = self._importar_en(self.entrada, [self._fila(cantidad=0)])

        self.assertEqual(response.status_code, 400)
        self.assertIn('mayor que cero', str(response.data))

    def test_el_traslado_no_tiene_estructura(self):
        """Mueve dos almacenes por línea y el detalle tiene uno solo."""
        traslado = self._documento(self.tipo_sin_perfil)

        response = self._plantilla({'documento': traslado.id})

        self.assertEqual(response.status_code, 400)
        self.assertIn('no tiene establecida una estructura', str(response.data))

    def test_los_totales_del_padre_se_recalculan(self):
        response = self._importar_en(self.entrada, [
            self._fila(cantidad=5, precio=1000),
            self._fila(cantidad=2, precio=500),
        ])

        self.assertEqual(response.status_code, 200, response.data)
        self.entrada.refresh_from_db()
        self.assertEqual(self.entrada.subtotal, Decimal('6000'))
        self.assertEqual(self.entrada.total, Decimal('6000'))

    # ---- factura y compra ----

    def test_la_factura_y_la_compra_usan_la_plantilla_de_la_entrada(self):
        from openpyxl import load_workbook

        def encabezados(documento):
            response = self._plantilla({'documento': documento.id})
            self.assertEqual(response.status_code, 200)
            ws = load_workbook(io.BytesIO(response.content)).active
            return [c.value for c in next(ws.iter_rows())]

        esperados = encabezados(self.entrada)
        for tipo in (self.tipo_venta, self.tipo_compra):
            with self.subTest(tipo=tipo.nombre):
                self.assertEqual(encabezados(self._documento(tipo)), esperados)

    def test_la_factura_importa_con_el_signo_de_su_tipo(self):
        response = self._importar_en(self.factura, [self._fila()])

        self.assertEqual(response.status_code, 200, response.data)
        detalle = GenDocumentoDetalle.objects.get()
        self.assertEqual(detalle.operacion_inventario, -1)
        self.assertEqual(detalle.cantidad_operada, Decimal('-5'))

    def test_la_compra_importa_con_el_signo_de_su_tipo(self):
        compra = self._documento(self.tipo_compra)

        response = self._importar_en(compra, [self._fila()])

        self.assertEqual(response.status_code, 200, response.data)
        detalle = GenDocumentoDetalle.objects.get()
        self.assertEqual(detalle.operacion_inventario, 1)
        self.assertEqual(detalle.cantidad_operada, Decimal('5'))

    def test_la_factura_exige_precio_como_la_entrada(self):
        response = self._importar_en(self.factura, [self._fila(precio=None)])

        self.assertEqual(response.status_code, 400)
        self.assertIn('Precio', str(response.data))


class _ImportarDetalleContableBaseTests(_ImportarDetalleBaseTests):
    """Documento de tipo ASIENTO, catálogo contable mínimo y el renglón de referencia."""

    def setUp(self):
        super().setUp()
        self.asiento = self.documento
        # La cuenta del renglón de referencia exige las tres: por eso ese renglón
        # trae tercero, grupo y base.
        self.cuenta = ConCuenta.objects.create(
            codigo='150505', nombre='Terrenos', permite_movimiento=True,
            exige_base=True, exige_contacto=True, exige_centro_costo=True,
        )
        self.cuenta_simple = ConCuenta.objects.create(
            codigo='240805', nombre='Impuesto a las ventas', permite_movimiento=True,
        )
        self.centro_costo = ConCentroCosto.objects.create(codigo='01', nombre='Administración')
        self.contacto = self._contacto('123456789')
        self.serializer = GenDocumentoDetalleImportarSerializer(self.asiento)

    def _contacto(self, numero_identificacion):
        """El tenant de pruebas no carga catálogos: la cadena ciudad -> estado -> país va acá."""
        pais, _ = GenPais.objects.get_or_create(id=250, nombre='Colombia', codigo='CO')
        estado, _ = GenEstado.objects.get_or_create(
            id=1, nombre='Antioquia', codigo='05', pais=pais,
        )
        ciudad, _ = GenCiudad.objects.get_or_create(
            id=1, nombre='Medellín', codigo='05001', estado=estado,
        )
        identificacion, _ = GenIdentificacion.objects.get_or_create(
            id=6, nombre='Número de identificación tributaria', codigo='31',
        )
        tipo_persona, _ = GenTipoPersona.objects.get_or_create(id=1, nombre='Jurídica')
        return GenContacto.objects.create(
            numero_identificacion=numero_identificacion, nombre_corto='Contacto',
            ciudad=ciudad, identificacion=identificacion, tipo_persona=tipo_persona,
            direccion='calle 1', telefono='1', correo='t@t.com',
        )

    def _importar_asiento(self, filas):
        return self._importar(filas, documento=self.asiento, serializer=self.serializer)

    def _fila(self, **overrides):
        """Número | Cuenta | Contacto | Centro de costo | Débito | Crédito | Base | Detalle"""
        fila = {
            'numero': 15,
            'cuenta': '150505',
            'contacto': '123456789',
            'centro_costo': '01',
            'debito': 15000,
            'credito': 0,
            'base': 1000,
            'detalle': 'Ajustes',
        }
        fila.update(overrides)
        return list(fila.values())

    def _fila_simple(self, **overrides):
        """Contra una cuenta que no exige tercero, grupo ni base."""
        sin_exigencias = {
            'cuenta': '240805', 'contacto': None, 'centro_costo': None, 'base': None,
        }
        return self._fila(**{**sin_exigencias, **overrides})


class ImportarDetalleContableTests(_ImportarDetalleContableBaseTests):
    """
    El perfil contable trae las mismas columnas que `ConMovimientoImportarSerializer`
    menos las que pone el padre (comprobante, periodo, fecha, documento). El Excel
    habla de débito y crédito; el modelo guarda naturaleza + valor.
    """

    def test_un_asiento_no_deja_cartera(self):
        """
        `precio` guarda el valor del apunte, pero los derivados quedan en cero.
        Si `calcular()` corriera, cada línea del asiento —incluida la del crédito—
        saldría en `/documento-detalle/pendiente/` como una cuenta por cobrar
        abierta, y el total del documento sería débitos más créditos.
        """
        response = self._importar_asiento([
            self._fila(),
            self._fila(numero=16, debito=0, credito=15000),
        ])

        self.assertEqual(response.status_code, 200, response.data)
        for detalle in GenDocumentoDetalle.objects.all():
            self.assertEqual(detalle.precio, Decimal('15000'))
            self.assertEqual(detalle.subtotal, Decimal('0'))
            self.assertEqual(detalle.total_bruto, Decimal('0'))
            self.assertEqual(detalle.base_impuesto, Decimal('0'))
            self.assertEqual(detalle.total, Decimal('0'))
            self.assertEqual(detalle.pendiente, Decimal('0'))

        self.assertFalse(GenDocumentoDetalle.objects.filter(pendiente__gt=0).exists())

        self.asiento.refresh_from_db()
        self.assertEqual(self.asiento.total, Decimal('0'))

    def test_la_linea_comercial_si_calcula(self):
        """
        El corte es por `tipo_registro`, no por el importador: una línea de item
        sigue calculando. Se arma con `crear_detalle` porque la factura ya no
        tiene estructura de importación, pero sí se puede crear por el POST.
        """
        from general.servicios.documento_detalle import crear_detalle

        detalle = crear_detalle(self.factura, {
            'tipo_registro': 'I',
            'item': self.item,
            'cantidad': Decimal('2'),
            'precio': Decimal('100'),
        })

        self.assertEqual(detalle.tipo_registro, 'I')
        self.assertEqual(detalle.total, Decimal('200'))
        self.assertEqual(detalle.pendiente, Decimal('200'))

    def test_los_encabezados_son_los_del_estandar_contable(self):
        from openpyxl import load_workbook

        response = self._plantilla({'documento': self.asiento.id})

        ws = load_workbook(io.BytesIO(response.content)).active
        self.assertEqual([c.value for c in next(ws.iter_rows())], [
            'Número',
            'Cuenta (Código) *',
            'Contacto (Número identificación)',
            'Centro de costo (Código)',
            'Débito',
            'Crédito',
            'Base',
            'Detalle',
        ])

    def test_el_ejemplo_muestra_un_par_cuadrado(self):
        """Débito y crédito no son campos del modelo: sin ejemplo saldría 'ejemplo 1'."""
        from openpyxl import load_workbook

        response = self._plantilla({'documento': self.asiento.id})

        ws = load_workbook(io.BytesIO(response.content)).active
        debitos = [ws.cell(row=f, column=5).value for f in (2, 3)]
        creditos = [ws.cell(row=f, column=6).value for f in (2, 3)]
        self.assertEqual(debitos, [15000, 0])
        self.assertEqual(creditos, [0, 15000])

    def test_importa_un_asiento(self):
        response = self._importar_asiento([
            self._fila(),
            self._fila(numero=16, debito=0, credito=15000),
        ])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, {'creados': 2})

        detalles = GenDocumentoDetalle.objects.order_by('id')
        self.assertEqual([d.numero for d in detalles], [15, 16])
        self.assertEqual([d.naturaleza for d in detalles], ['D', 'C'])
        # La línea apunta a una cuenta: el default 'I' del modelo es el comercial.
        self.assertEqual([d.tipo_registro for d in detalles], ['C', 'C'])
        # El par débito/crédito se traduce a naturaleza + valor en `precio`.
        self.assertEqual([d.precio for d in detalles], [Decimal('15000'), Decimal('15000')])
        self.assertEqual([d.base for d in detalles], [Decimal('1000'), Decimal('1000')])
        self.assertEqual(detalles[0].contacto_id, self.contacto.id)
        self.assertEqual(detalles[0].centro_costo_id, self.centro_costo.id)
        self.assertEqual(detalles[0].detalle, 'Ajustes')

    def test_credito_guarda_naturaleza_c(self):
        response = self._importar_asiento([self._fila_simple(debito=0, credito=15000)])

        self.assertEqual(response.status_code, 200, response.data)
        detalle = GenDocumentoDetalle.objects.get()
        self.assertEqual(detalle.naturaleza, 'C')
        self.assertEqual(detalle.precio, Decimal('15000'))

    def test_las_celdas_vacias_valen_cero(self):
        """El contador deja en blanco el lado que no usa en vez de escribir 0."""
        response = self._importar_asiento([self._fila_simple(debito=None, credito=15000)])

        self.assertEqual(response.status_code, 200, response.data)
        detalle = GenDocumentoDetalle.objects.get()
        self.assertEqual(detalle.naturaleza, 'C')
        self.assertEqual(detalle.base, Decimal('0'))

    def test_debito_y_credito_a_la_vez_da_error(self):
        response = self._importar_asiento([self._fila(debito=15000, credito=15000)])

        self.assertEqual(response.status_code, 400)
        self.assertIn('Débito y Crédito a la vez', response.data['errores'][0]['mensaje'])
        self.assertFalse(GenDocumentoDetalle.objects.exists())

    def test_linea_sin_valor_da_error(self):
        response = self._importar_asiento([self._fila(debito=0, credito=0)])

        self.assertEqual(response.status_code, 400)
        self.assertIn('Débito o Crédito mayor que cero', response.data['errores'][0]['mensaje'])

    def test_valor_negativo_da_error(self):
        """Un crédito negativo es un débito mal escrito: el lado lo dice la columna."""
        response = self._importar_asiento([self._fila(debito=0, credito=-15000)])

        self.assertEqual(response.status_code, 400)
        self.assertIn('no puede ser negativo', response.data['errores'][0]['mensaje'])

    def test_cuenta_de_agrupacion_se_rechaza(self):
        """
        Una cuenta que no permite movimiento descuadra los informes del periodo;
        el importador la para acá y no cuando ya está en la BD.
        """
        ConCuenta.objects.create(codigo='1505', nombre='Terrenos', permite_movimiento=False)

        response = self._importar_asiento([self._fila(cuenta='1505')])

        self.assertEqual(response.status_code, 400)
        self.assertIn('no permite movimientos', response.data['errores'][0]['mensaje'])
        self.assertFalse(GenDocumentoDetalle.objects.exists())

    def test_cuenta_inexistente_da_error(self):
        response = self._importar_asiento([self._fila(cuenta='999999')])

        self.assertEqual(response.status_code, 400)
        self.assertIn('Cuenta con código "999999" no existe', response.data['errores'][0]['mensaje'])

    def test_contacto_inexistente_da_error(self):
        response = self._importar_asiento([self._fila(contacto='999')])

        self.assertEqual(response.status_code, 400)
        self.assertIn(
            'Contacto con número de identificación "999" no existe',
            response.data['errores'][0]['mensaje'],
        )

    def test_nit_repetido_es_ambiguo(self):
        """
        `numero_identificacion` no es único en el modelo. Escoger uno de los dos en
        silencio deja el asiento contra el tercero equivocado, así que se rechaza.
        """
        self._contacto('123456789')  # el segundo con el mismo NIT

        response = self._importar_asiento([self._fila(contacto='123456789')])

        self.assertEqual(response.status_code, 400)
        self.assertIn('está repetido', response.data['errores'][0]['mensaje'])
        self.assertFalse(GenDocumentoDetalle.objects.exists())

    def test_una_celda_numerica_cruza_contra_el_codigo(self):
        """
        Excel devuelve int cuando el código parece número: 150505 llega como 150505,
        no como '150505', y sin normalizar no cruzaría contra el CharField.
        """
        response = self._importar_asiento([self._fila(cuenta=150505, contacto=123456789)])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(GenDocumentoDetalle.objects.get().cuenta_id, self.cuenta.id)

    def test_un_codigo_con_cero_a_la_izquierda_escrito_como_numero_no_cruza(self):
        """
        Lo que la normalización no puede arreglar: '01' escrito como número llega
        como 1. La columna tiene que ser texto, y el error lo dice.
        """
        response = self._importar_asiento([self._fila(centro_costo=1)])

        self.assertEqual(response.status_code, 400)
        self.assertIn(
            'Centro de costo con código "1" no existe',
            response.data['errores'][0]['mensaje'],
        )

    def test_importar_sobre_un_tipo_sin_estructura_se_corta_antes_del_archivo(self):
        """
        El padre se valida antes de mirar el Excel: una nota crédito no llega ni a
        la fase de encabezados aunque el archivo venga bien armado.
        """
        nota_credito = self._documento(self.tipo_nota_credito)
        archivo = self._archivo(self.serializer, [self._fila()])
        request = APIRequestFactory().post(
            '/general/documento-detalle/importar/',
            {'archivo': archivo, 'documento': nota_credito.id},
            format='multipart',
        )

        response = _DocumentoDetalleViewSinPermisos.as_view({'post': 'importar'})(request)

        self.assertEqual(response.status_code, 400)
        self.assertIn('no tiene establecida una estructura', str(response.data))
        self.assertFalse(GenDocumentoDetalle.objects.exists())


class ImportarDetalleExigenciasCuentaTests(_ImportarDetalleContableBaseTests):
    """
    La cuenta decide qué debe traer la fila, en los dos sentidos. El informe de
    inconsistencias del periodo (`contabilidad/servicios/movimiento.py`) ya reporta
    la mitad de esto, pero cuando el dato ya entró; acá se para en la puerta.
    """

    def _mensaje(self, response):
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(GenDocumentoDetalle.objects.exists())
        return response.data['errores'][0]['mensaje']

    def test_exige_base_y_no_la_trae(self):
        mensaje = self._mensaje(self._importar_asiento([self._fila(base=None)]))

        self.assertIn('exige base y la fila no lo trae', mensaje)

    def test_no_exige_base_y_la_trae(self):
        mensaje = self._mensaje(self._importar_asiento([self._fila_simple(base=1000)]))

        self.assertIn('no exige base y la fila lo trae', mensaje)

    def test_exige_contacto_y_no_lo_trae(self):
        mensaje = self._mensaje(self._importar_asiento([self._fila(contacto=None)]))

        self.assertIn('exige contacto y la fila no lo trae', mensaje)

    def test_no_exige_contacto_y_lo_trae(self):
        mensaje = self._mensaje(
            self._importar_asiento([self._fila_simple(contacto='123456789')])
        )

        self.assertIn('no exige contacto y la fila lo trae', mensaje)

    def test_exige_centro_costo_y_no_lo_trae(self):
        mensaje = self._mensaje(self._importar_asiento([self._fila(centro_costo=None)]))

        self.assertIn('exige centro de costo y la fila no lo trae', mensaje)

    def test_no_exige_centro_costo_y_lo_trae(self):
        mensaje = self._mensaje(
            self._importar_asiento([self._fila_simple(centro_costo='01')])
        )

        self.assertIn('no exige centro de costo y la fila lo trae', mensaje)

    def test_las_exigencias_incumplidas_salen_todas(self):
        """
        Tres exigencias incumplidas se ven de una vez, no de a una por intento.
        Salen como tres errores de la misma fila, no como un mensaje largo.
        """
        response = self._importar_asiento([
            self._fila(contacto=None, centro_costo=None, base=None),
        ])

        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(GenDocumentoDetalle.objects.exists())
        self.assertEqual(response.data['total_errores'], 3)
        self.assertEqual({e['fila'] for e in response.data['errores']}, {2})
        mensajes = ' | '.join(e['mensaje'] for e in response.data['errores'])
        self.assertIn('exige base', mensajes)
        self.assertIn('exige contacto', mensajes)
        self.assertIn('exige centro de costo', mensajes)

    def test_la_base_en_cero_cuenta_como_ausente(self):
        """Una base de 0 no es una base: la celda vacía y el 0 significan lo mismo."""
        mensaje = self._mensaje(self._importar_asiento([self._fila(base=0)]))

        self.assertIn('exige base y la fila no lo trae', mensaje)


class ImportarDetalleErroresCompletosTests(_ImportarDetalleContableBaseTests):
    """
    Un asiento se arma una vez y se sube una vez: descubrir los errores de tipo en
    un intento y los de cuenta en el siguiente son dos vueltas por el mismo archivo.
    """

    def test_reporta_las_dos_fases_de_una_vez(self):
        response = self._importar(
            [
                # fila 2: falta el requerido -> estructural
                self._fila(cuenta=None),
                # fila 3: 'x' no es un número -> estructural
                self._fila(numero='x'),
                # fila 4: pasa la estructura, la cuenta no existe -> negocio
                self._fila(cuenta='999999'),
            ],
            documento=self.asiento,
            serializer=self.serializer,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['fase'], 'validacion')
        self.assertEqual(response.data['total_errores'], 3)
        self.assertEqual(
            [(e['fila'], e['fase']) for e in response.data['errores']],
            [(2, 'estructural'), (3, 'estructural'), (4, 'negocio')],
        )
        self.assertFalse(GenDocumentoDetalle.objects.exists())

    def test_sin_errores_estructurales_la_fase_sigue_siendo_negocio(self):
        response = self._importar(
            [self._fila(cuenta='999999')], documento=self.asiento, serializer=self.serializer,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['fase'], 'negocio')
        self.assertNotIn('fase', response.data['errores'][0])

    def test_los_demas_importadores_siguen_cortando_en_estructural(self):
        """
        `errores_completos` es opt-in: los otros 35 importadores no consultan la BD
        por un archivo que ya se sabe malo.
        """
        serializer = GenPrecioDetalleImportarSerializer()
        precio = GenPrecio.objects.create(nombre='Lista 1', fecha_vence=date(2026, 12, 31))
        item = GenItem.objects.create(nombre='Item 1')

        self.assertFalse(getattr(serializer, 'errores_completos', False))

        archivo = self._archivo(serializer, [
            [precio.id, item.id, 'no es un decimal'],  # estructural
            [precio.id, 999999, '100'],                # negocio
        ])
        request = APIRequestFactory().post(
            '/general/precio-detalle/importar/', {'archivo': archivo}, format='multipart',
        )
        response = _PrecioDetalleViewSinPermisos.as_view({'post': 'importar'})(request)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['fase'], 'estructural')
        self.assertEqual(response.data['total_errores'], 1)

    def test_cada_problema_de_la_fila_es_un_error(self):
        """
        `construir` cortaba en el primero: el usuario arreglaba la cuenta, volvía a
        subir, y recién ahí se enteraba de que el contacto tampoco existía. Ahora
        cada problema es un error propio, con el número de fila repetido.
        """
        response = self._importar(
            [self._fila(cuenta='999999', contacto='888', centro_costo='99')],
            documento=self.asiento,
            serializer=self.serializer,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            [(e['fila'], e['mensaje']) for e in response.data['errores']],
            [
                (2, 'Cuenta con código "999999" no existe'),
                (2, 'Centro de costo con código "99" no existe'),
                (2, 'Contacto con número de identificación "888" no existe'),
            ],
        )

    def test_lo_que_trae_la_fila_no_depende_de_que_la_fk_resuelva(self):
        """
        Un contacto que no existe igual lo escribió el usuario. Si "la fila lo trae"
        se juzgara por el objeto resuelto, el error de "no exige contacto" se caería
        justo cuando el dato está peor: mal escrito Y contra una cuenta que no lo pide.
        """
        response = self._importar_asiento([
            self._fila_simple(contacto='999', centro_costo='99'),
        ])

        self.assertEqual(response.status_code, 400, response.data)
        mensajes = [e['mensaje'] for e in response.data['errores']]
        self.assertEqual(mensajes, [
            'Centro de costo con código "99" no existe',
            'Contacto con número de identificación "999" no existe',
            'La cuenta 240805 no exige contacto y la fila lo trae',
            'La cuenta 240805 no exige centro de costo y la fila lo trae',
        ])
        self.assertFalse(GenDocumentoDetalle.objects.exists())


class DocumentoDetalleRespuestaTests(_ImportarDetalleContableBaseTests):
    """
    La lista de detalles trae el código y el nombre de cuenta y contacto además
    del id: en un asiento el front muestra el PUC y el tercero, y sin esto tendría
    que pedir cada uno por aparte. `cuenta` y `contacto` ya están en
    `select_related_lista`, así que no agregan consultas.
    """

    def test_la_lista_trae_los_denormalizados_de_cuenta_y_contacto(self):
        self.assertEqual(self._importar_asiento([self._fila()]).status_code, 200)

        request = APIRequestFactory().get(
            '/general/documento-detalle/', {'documento_id': self.asiento.id},
        )
        response = _DocumentoDetalleViewSinPermisos.as_view({'get': 'list'})(request)

        self.assertEqual(response.status_code, 200)
        detalle = response.data['results'][0]
        self.assertEqual(detalle['cuenta_codigo'], '150505')
        self.assertEqual(detalle['cuenta_nombre'], 'Terrenos')
        self.assertEqual(detalle['contacto_numero_identificacion'], '123456789')
        self.assertEqual(detalle['contacto_nombre_corto'], 'Contacto')

    def test_la_lista_trae_naturaleza_y_base_del_apunte(self):
        """
        Sin `naturaleza` el front no puede pintar la columna D/C, y `base` es lo que
        exigen las cuentas de retención. Todo el asiento se armó sobre esos dos.
        """
        self.assertEqual(self._importar_asiento([self._fila()]).status_code, 200)

        request = APIRequestFactory().get(
            '/general/documento-detalle/', {'documento_id': self.asiento.id},
        )
        response = _DocumentoDetalleViewSinPermisos.as_view({'get': 'list'})(request)

        detalle = response.data['results'][0]
        self.assertEqual(detalle['naturaleza'], 'D')
        self.assertEqual(Decimal(detalle['base']), Decimal('1000'))
        self.assertEqual(detalle['tipo_registro'], 'C')

    def test_naturaleza_se_puede_filtrar(self):
        """El front lista los débitos y los créditos por separado."""
        self.assertIn('naturaleza', GenDocumentoDetalleSerializer.campos_filtrables)

    def test_una_linea_sin_cuenta_ni_contacto_los_trae_en_null(self):
        """El detalle de una venta no tiene cuenta: las claves siguen estando."""
        from general.servicios.documento_detalle import crear_detalle

        crear_detalle(self.factura, {
            'tipo_registro': 'I',
            'item': self.item,
            'cantidad': Decimal('1'),
            'precio': Decimal('100'),
        })

        request = APIRequestFactory().get(
            '/general/documento-detalle/', {'documento_id': self.factura.id},
        )
        response = _DocumentoDetalleViewSinPermisos.as_view({'get': 'list'})(request)

        detalle = response.data['results'][0]
        self.assertIsNone(detalle['cuenta_codigo'])
        self.assertIsNone(detalle['contacto_nombre_corto'])


class OperacionDetalleTests(TenantTestCase):
    """
    Una línea de item toma del tipo del documento el sentido en que mueve saldos.
    Si no lo hiciera, `operacion_inventario` quedaría en cero y aprobar se
    saltaría la línea sin mover nada.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '+573000000000'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.tipo_factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', operacion_inventario=-1,
        )
        self.tipo_entrada = GenDocumentoTipo.objects.create(
            id=9, nombre='ENTRADA ALMACEN', operacion_inventario=1,
        )
        self.tipo_traslado = GenDocumentoTipo.objects.create(
            id=31, nombre='TRASLADO ALMACEN', operacion_inventario=1,
        )
        self.tipo_remision = GenDocumentoTipo.objects.create(
            id=29, nombre='REMISION', operacion_remision=-1,
        )
        self.tipo_asiento = GenDocumentoTipo.objects.create(id=13, nombre='ASIENTO')
        self.almacen = InvAlmacen.objects.create(nombre='Principal')
        self.producto = GenItem.objects.create(nombre='Martillo', inventario=True)
        self.servicio = GenItem.objects.create(nombre='Instalación', inventario=False)

    def _documento(self, tipo):
        return GenDocumento.objects.create(documento_tipo=tipo, fecha=date(2026, 1, 15))

    def _crear(self, tipo, **datos):
        from general.servicios.documento_detalle import crear_detalle

        base = {
            'tipo_registro': 'I', 'item': self.producto, 'almacen': self.almacen,
            'cantidad': Decimal('5'), 'precio': Decimal('100'),
        }
        base.update(datos)
        detalle = crear_detalle(self._documento(tipo), base)
        detalle.refresh_from_db()
        return detalle

    def test_la_factura_saca_con_el_signo_del_tipo(self):
        detalle = self._crear(self.tipo_factura)

        self.assertEqual(detalle.operacion_inventario, -1)
        self.assertEqual(detalle.cantidad_operada, Decimal('-5'))
        self.assertEqual(detalle.cantidad_pendiente, Decimal('5'))

    def test_la_entrada_mete(self):
        detalle = self._crear(self.tipo_entrada)

        self.assertEqual(detalle.operacion_inventario, 1)
        self.assertEqual(detalle.cantidad_operada, Decimal('5'))

    def test_un_item_sin_inventario_no_opera(self):
        """Un servicio no tiene existencias: la línea queda pendiente pero no mueve saldo."""
        detalle = self._crear(self.tipo_factura, item=self.servicio)

        self.assertEqual(detalle.operacion_inventario, 0)
        self.assertEqual(detalle.cantidad_operada, Decimal('0'))
        self.assertEqual(detalle.cantidad_pendiente, Decimal('5'))

    def test_el_cliente_no_elige_la_operacion(self):
        """Fuera del traslado, lo que venga en la línea se ignora: manda el tipo."""
        detalle = self._crear(self.tipo_entrada, operacion_inventario=-1)

        self.assertEqual(detalle.operacion_inventario, 1)
        self.assertEqual(detalle.cantidad_operada, Decimal('5'))

    def test_el_traslado_toma_la_operacion_de_la_linea(self):
        detalle = self._crear(self.tipo_traslado, operacion_inventario=-1)

        self.assertEqual(detalle.operacion_inventario, -1)
        self.assertEqual(detalle.cantidad_operada, Decimal('-5'))

    def test_el_traslado_sin_operacion_valida_se_rechaza(self):
        for operacion in (0, 2):
            with self.subTest(operacion=operacion):
                with self.assertRaises(ValidationError) as caso:
                    self._crear(self.tipo_traslado, operacion_inventario=operacion)

                self.assertIn('operacion_inventario', caso.exception.detail)
        self.assertFalse(GenDocumentoDetalle.objects.exists())

    def test_la_remision_opera_sobre_disponible(self):
        """La remisión no saca existencia: el signo va por `operacion_remision`."""
        detalle = self._crear(self.tipo_remision)

        self.assertEqual(detalle.operacion_inventario, 0)
        self.assertEqual(detalle.operacion_remision, -1)
        self.assertEqual(detalle.cantidad_operada, Decimal('-5'))

    def test_una_linea_contable_no_opera(self):
        detalle = self._crear(
            self.tipo_asiento, tipo_registro='C', item=None, almacen=None,
            operacion_inventario=1,
        )

        self.assertEqual(detalle.operacion_inventario, 0)
        self.assertEqual(detalle.cantidad_operada, Decimal('0'))
        self.assertEqual(detalle.cantidad_pendiente, Decimal('0'))

    def test_el_post_recibe_la_operacion_del_traslado(self):
        documento = self._documento(self.tipo_traslado)
        request = APIRequestFactory().post('/general/documento-detalle/', {
            'documento': documento.id, 'item': self.producto.id,
            'almacen': self.almacen.id, 'cantidad': '5', 'precio': '100',
            'operacion_inventario': -1,
        }, format='json')

        response = _DocumentoDetalleViewSinPermisos.as_view({'post': 'create'})(request)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['operacion_inventario'], -1)
        detalle = GenDocumentoDetalle.objects.get()
        self.assertEqual(detalle.cantidad_operada, Decimal('-5'))

    def test_editar_la_cantidad_recalcula_lo_operado(self):
        """Sin esto, aprobar movería la cantidad de antes de la edición."""
        detalle = self._crear(self.tipo_factura)
        request = APIRequestFactory().patch(
            f'/general/documento-detalle/{detalle.pk}/', {'cantidad': '8'}, format='json',
        )

        response = _DocumentoDetalleViewSinPermisos.as_view(
            {'patch': 'partial_update'}
        )(request, pk=detalle.pk)

        self.assertEqual(response.status_code, 200, response.data)
        detalle.refresh_from_db()
        self.assertEqual(detalle.cantidad_operada, Decimal('-8'))
        self.assertEqual(detalle.cantidad_pendiente, Decimal('8'))


class _DocumentoPagoViewSinPermisos(GenDocumentoPagoViewSet):
    """Variante sin auth ni throttle: acá se prueba el pago, no la membresía."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _DocumentoViewSinPermisos(GenDocumentoViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


def _tarjeta_sin_permisos(viewset):
    """La vista de una tarjeta sin auth/permiso/throttle, para probar la acción aislada."""
    return type(f'{viewset.__name__}SinPermisos', (viewset,), {
        'authentication_classes': [],
        'permission_classes': [permissions.AllowAny],
        'throttle_classes': [],
    })


class _DocumentoElectronicoErrorViewSinPermisos(GenDocumentoElectronicoErrorViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class DocumentoPagoTests(TenantTestCase):
    """
    `GenDocumento.pago` sale de las filas de `GenDocumentoPago` y de ningún otro
    lado: es lo que `aprobar` resta para dejar la cartera y lo que contabilizar
    lleva al banco. Si se desincronizan, cartera y mayor muestran saldos distintos.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '+573000000000'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.tipo_factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', cobrar=True,
            documento_clase=GenDocumentoClase.objects.create(id=100, nombre='Factura venta'),
        )
        self.item = GenItem.objects.create(nombre='Servicio')
        self.cuenta_banco = GenCuentaBanco.objects.create(
            nombre='Bancolombia',
            cuenta=ConCuenta.objects.create(
                codigo='111005', nombre='Bancos', permite_movimiento=True,
            ),
            cuenta_banco_tipo=GenCuentaBancoTipo.objects.create(nombre='Ahorros'),
        )
        self.factura = self._documento('1000')

    def _documento(self, total, tipo=None, **overrides):
        documento = GenDocumento.objects.create(
            documento_tipo=tipo or self.tipo_factura, fecha=date(2026, 1, 15),
            total=Decimal(total), **overrides,
        )
        GenDocumentoDetalle.objects.create(
            documento=documento, item=self.item, cantidad=Decimal('1'),
            precio=Decimal(total), total=Decimal(total),
        )
        return documento

    def _registrar(self, valor, documento=None):
        return documento_pago_servicio.registrar(
            (documento or self.factura).pk, self.cuenta_banco, Decimal(valor),
        )

    def _refrescado(self, documento=None):
        return GenDocumento.objects.get(pk=(documento or self.factura).pk)

    # ---- registro ----

    def test_registrar_suma_los_pagos_en_el_documento(self):
        self._registrar('300')
        self._registrar('200')

        self.assertEqual(self._refrescado().pago, Decimal('500'))

    def test_eliminar_descuenta_el_pago(self):
        primero = self._registrar('300')
        self._registrar('200')

        documento_pago_servicio.eliminar(primero.pk)

        self.assertEqual(self._refrescado().pago, Decimal('200'))
        self.assertFalse(GenDocumentoPago.objects.filter(pk=primero.pk).exists())

    def test_editar_recalcula_el_pago(self):
        pago = self._registrar('300')

        documento_pago_servicio.actualizar(pago.pk, {'pago': Decimal('450')})

        self.assertEqual(self._refrescado().pago, Decimal('450'))

    def test_el_pago_digitado_queda_en_centavos(self):
        """Un pago con fracciones de centavo dejaría un residuo eterno en cartera."""
        pago = self._registrar('300.125')
        self.assertEqual(pago.pago, Decimal('300.13'))

        documento_pago_servicio.actualizar(pago.pk, {'pago': Decimal('450.004')})

        self.assertEqual(self._refrescado().pago, Decimal('450.00'))

    def test_un_tipo_que_no_cobra_no_recibe_pagos(self):
        """Contabilizar solo lleva al banco los pagos de los tipos que cobran."""
        compra = self._documento('1000', tipo=GenDocumentoTipo.objects.create(
            id=5, nombre='COMPRA', pagar=True,
        ))

        with self.assertRaises(ValidationError) as caso:
            self._registrar('100', documento=compra)

        self.assertIn('no recibe pagos', str(caso.exception))
        self.assertFalse(GenDocumentoPago.objects.exists())

    def test_una_cuenta_bancaria_sin_cuenta_contable_recibe_el_pago(self):
        """La cuenta contable la exige `contabilizar`, no el registro del pago."""
        self.cuenta_banco.cuenta = None
        self.cuenta_banco.save(update_fields=['cuenta'])

        pago = self._registrar('100')
        documento_pago_servicio.actualizar(pago.pk, {'cuenta_banco': self.cuenta_banco})

        self.factura.refresh_from_db()
        self.assertEqual(self.factura.pago, Decimal('100'))

    def test_un_documento_aprobado_no_recibe_pagos_nuevos(self):
        documento_servicio.aprobar(self.factura.pk)

        with self.assertRaises(ValidationError) as caso:
            self._registrar('100')

        self.assertIn('no es modificable', str(caso.exception))

    def test_un_pago_de_un_documento_aprobado_no_se_elimina(self):
        pago = self._registrar('100')
        documento_servicio.aprobar(self.factura.pk)

        with self.assertRaises(ValidationError):
            documento_pago_servicio.eliminar(pago.pk)

        self.assertTrue(GenDocumentoPago.objects.filter(pk=pago.pk).exists())

    # ---- aprobar ----

    def test_aprobar_deja_en_cartera_lo_que_no_se_pago(self):
        self._registrar('400')

        aprobado = documento_servicio.aprobar(self.factura.pk)

        self.assertEqual(aprobado.pendiente, Decimal('600'))

    def test_pagos_mayores_al_total_no_se_aprueban(self):
        self._registrar('1500')

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(self.factura.pk)

        self.assertIn('superan el total', str(caso.exception))
        self.assertFalse(self._refrescado().estado_aprobado)

    # ---- anular ----

    def test_anular_devuelve_el_saldo_a_cartera(self):
        pago = self._registrar('400')
        documento_servicio.aprobar(self.factura.pk)

        documento_pago_servicio.anular(pago.pk)

        documento = self._refrescado()
        self.assertEqual(documento.pago, Decimal('0'))
        self.assertEqual(documento.pendiente, Decimal('1000'))
        pago.refresh_from_db()
        self.assertTrue(pago.estado_anulado)
        self.assertEqual(pago.pago, Decimal('400'))

    def test_anular_uno_de_varios_pagos(self):
        self._registrar('300')
        segundo = self._registrar('200')
        documento_servicio.aprobar(self.factura.pk)

        documento_pago_servicio.anular(segundo.pk)

        documento = self._refrescado()
        self.assertEqual(documento.pago, Decimal('300'))
        self.assertEqual(documento.pendiente, Decimal('700'))

    def test_un_pago_no_se_anula_dos_veces(self):
        pago = self._registrar('400')
        documento_servicio.aprobar(self.factura.pk)
        documento_pago_servicio.anular(pago.pk)

        with self.assertRaises(ValidationError) as caso:
            documento_pago_servicio.anular(pago.pk)

        self.assertIn('ya está anulado', str(caso.exception))
        self.assertEqual(self._refrescado().pendiente, Decimal('1000'))

    def test_un_pago_de_un_documento_sin_aprobar_se_elimina_no_se_anula(self):
        pago = self._registrar('400')

        with self.assertRaises(ValidationError) as caso:
            documento_pago_servicio.anular(pago.pk)

        self.assertIn('se elimina, no se anula', str(caso.exception))

    def test_un_pago_de_un_documento_contabilizado_no_se_anula(self):
        pago = self._registrar('400')
        documento_servicio.aprobar(self.factura.pk)
        GenDocumento.objects.filter(pk=self.factura.pk).update(estado_contabilizado=True)

        with self.assertRaises(ValidationError) as caso:
            documento_pago_servicio.anular(pago.pk)

        self.assertIn('contabilizado', str(caso.exception))
        pago.refresh_from_db()
        self.assertFalse(pago.estado_anulado)

    def test_el_pago_de_una_nota_credito_no_se_anula(self):
        """
        La nota descargó `total - pago` de la factura al aprobarse: cambiar el pago
        después haría que desaprobarla devolviera otro valor.
        """
        documento_servicio.aprobar(self.factura.pk)
        tipo_nota = GenDocumentoTipo.objects.create(
            id=2, nombre='NOTA CRÉDITO DE VENTA', cobrar=True,
            documento_clase=GenDocumentoClase.objects.create(id=101, nombre='Nota crédito venta'),
        )
        nota = self._documento('400', tipo=tipo_nota, documento_referencia=self.factura)
        pago = self._registrar('100', documento=nota)
        documento_servicio.aprobar(nota.pk)

        with self.assertRaises(ValidationError) as caso:
            documento_pago_servicio.anular(pago.pk)

        self.assertIn('nota crédito', str(caso.exception))

    # ---- el documento ----

    def test_anular_el_documento_exige_anular_antes_sus_pagos(self):
        pago = self._registrar('400')
        documento_servicio.aprobar(self.factura.pk)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.anular(self.factura.pk)

        self.assertIn('pagos sin anular', str(caso.exception))

        documento_pago_servicio.anular(pago.pk)
        self.assertTrue(documento_servicio.anular(self.factura.pk).estado_anulado)

    def test_eliminar_el_documento_borra_sus_pagos(self):
        self._registrar('400')
        request = APIRequestFactory().delete(f'/general/documento/{self.factura.pk}/')

        response = _DocumentoViewSinPermisos.as_view({'delete': 'destroy'})(
            request, pk=self.factura.pk,
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(GenDocumentoPago.objects.exists())
        self.assertFalse(GenDocumento.objects.filter(pk=self.factura.pk).exists())

    # ---- API ----

    def test_el_post_registra_el_pago(self):
        request = APIRequestFactory().post('/general/documento-pago/', {
            'documento': self.factura.pk, 'cuenta_banco': self.cuenta_banco.pk, 'pago': '250',
        }, format='json')

        response = _DocumentoPagoViewSinPermisos.as_view({'post': 'create'})(request)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['cuenta_banco_nombre'], 'Bancolombia')
        self.assertEqual(self._refrescado().pago, Decimal('250'))

    def test_el_post_rechaza_un_pago_en_cero(self):
        request = APIRequestFactory().post('/general/documento-pago/', {
            'documento': self.factura.pk, 'cuenta_banco': self.cuenta_banco.pk, 'pago': '0',
        }, format='json')

        response = _DocumentoPagoViewSinPermisos.as_view({'post': 'create'})(request)

        self.assertEqual(response.status_code, 400)
        self.assertIn('pago', response.data)
        self.assertFalse(GenDocumentoPago.objects.exists())

    def test_la_lista_filtra_por_documento(self):
        self._registrar('100')
        self._registrar('100', documento=self._documento('500'))
        request = APIRequestFactory().get(
            '/general/documento-pago/', {'documento_id': self.factura.pk},
        )

        response = _DocumentoPagoViewSinPermisos.as_view({'get': 'list'})(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['results']), 1)

    def test_el_endpoint_anular_responde_el_pago_anulado(self):
        pago = self._registrar('400')
        documento_servicio.aprobar(self.factura.pk)
        request = APIRequestFactory().post(
            '/general/documento-pago/anular/', {'id': pago.pk}, format='json',
        )

        response = _DocumentoPagoViewSinPermisos.as_view({'post': 'anular'})(request)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['estado_anulado'])


class TotalDocumentoContableTests(TenantTestCase):
    """
    El pago y el egreso no derivan el total de sus líneas: es el neto del asiento
    sobre `precio`, con el signo del lado contrario al banco. Contabilizar pone el
    banco por ese total, así que un signo al revés descuadra el asiento.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '+573000000000'
        tenant.correo = 'test@test.com'

    def _documento(self, tipo_id, nombre, lineas):
        tipo = GenDocumentoTipo.objects.create(id=tipo_id, nombre=nombre)
        documento = GenDocumento.objects.create(documento_tipo=tipo, fecha=date(2026, 1, 15))
        for naturaleza, precio in lineas:
            GenDocumentoDetalle.objects.create(
                documento=documento, tipo_registro='C', naturaleza=naturaleza,
                precio=Decimal(precio),
            )
        documento.recalcular_totales()
        return documento

    def test_el_egreso_es_debitos_menos_creditos(self):
        """Lo que paga va al débito (la cuenta por pagar) y la retención al crédito."""
        egreso = self._documento(8, 'EGRESO', [('D', '700'), ('D', '400'), ('C', '100')])

        self.assertEqual(egreso.total, Decimal('1000'))

    def test_el_pago_es_creditos_menos_debitos(self):
        """Lo que cobra va al crédito (la cuenta por cobrar) y la retención al débito."""
        pago = self._documento(4, 'PAGO', [('C', '700'), ('C', '400'), ('D', '100')])

        self.assertEqual(pago.total, Decimal('1000'))

    def test_un_pago_con_mas_debitos_queda_negativo(self):
        """Negativo es un pago mal armado: `aprobar` lo rechaza por total menor a cero."""
        pago = self._documento(4, 'PAGO', [('D', '500'), ('C', '200')])

        self.assertEqual(pago.total, Decimal('-300'))

    def test_otro_tipo_sigue_sumando_el_total_de_las_lineas(self):
        """Un asiento no toma el neto: sus líneas no llevan banco por el total."""
        asiento = self._documento(13, 'ASIENTO', [('D', '500'), ('C', '500')])

        self.assertEqual(asiento.total, Decimal('0'))

    def _mixto(self, tipo_id, nombre, operacion, lineas, venta=False):
        """Un ítem de 10.000 más líneas de cuenta, en una compra o una venta."""
        tipo = GenDocumentoTipo.objects.create(
            id=tipo_id, nombre=nombre, operacion=operacion, pagar=not venta, cobrar=venta,
        )
        documento = GenDocumento.objects.create(documento_tipo=tipo, fecha=date(2026, 1, 15))
        GenDocumentoDetalle.objects.create(
            documento=documento, tipo_registro='I', cantidad=1, precio=Decimal('10000'),
            subtotal=Decimal('10000'), total_bruto=Decimal('10000'), total=Decimal('10000'),
        )
        for naturaleza, precio in lineas:
            GenDocumentoDetalle.objects.create(
                documento=documento, tipo_registro='C', naturaleza=naturaleza,
                precio=Decimal(precio),
            )
        documento.recalcular_totales()
        return documento

    def test_en_la_compra_la_cuenta_debito_suma_y_la_credito_resta(self):
        """El proveedor se acredita por el total: tiene que cubrir el gasto y descontar la retención."""
        compra = self._mixto(5, 'COMPRA', 1, [('D', '10000'), ('C', '500')])

        self.assertEqual(compra.subtotal, Decimal('19500'))
        self.assertEqual(compra.total, Decimal('19500'))

    def test_en_la_venta_la_cuenta_credito_suma_y_la_debito_resta(self):
        venta = self._mixto(1, 'FACTURA', 1, [('C', '2000'), ('D', '300')], venta=True)

        self.assertEqual(venta.subtotal, Decimal('11700'))
        self.assertEqual(venta.total, Decimal('11700'))

    def test_en_la_nota_de_compra_el_signo_se_invierte_con_la_operacion(self):
        """Con operación -1 el ítem va al crédito y el proveedor al débito: ahí suma la cuenta crédito."""
        nota = self._mixto(6, 'NOTA CREDITO COMPRA', -1, [('C', '1000')])

        self.assertEqual(nota.total, Decimal('11000'))

    def test_debito_y_credito_suman_solo_las_lineas_de_cuenta(self):
        """El ítem no entra: el asiento completo solo existe al contabilizar."""
        compra = self._mixto(5, 'COMPRA', 1, [('D', '10000'), ('D', '2000'), ('C', '500')])

        self.assertEqual(compra.debito, Decimal('12000'))
        self.assertEqual(compra.credito, Decimal('500'))

    def test_un_asiento_guarda_sus_debitos_y_creditos(self):
        asiento = self._documento(13, 'ASIENTO', [('D', '700'), ('D', '300'), ('C', '1000')])

        self.assertEqual(asiento.debito, Decimal('1000'))
        self.assertEqual(asiento.credito, Decimal('1000'))

    def test_sin_lineas_de_cuenta_quedan_en_cero(self):
        compra = self._mixto(5, 'COMPRA', 1, [])

        self.assertEqual(compra.debito, Decimal('0'))
        self.assertEqual(compra.credito, Decimal('0'))

    def test_cuenta_todos_los_detalles_sin_importar_el_tipo(self):
        compra = self._mixto(5, 'COMPRA', 1, [('D', '10000'), ('C', '500')])

        self.assertEqual(compra.cantidad_detalles, 3)

    def test_sin_detalles_la_cantidad_es_cero(self):
        documento = self._documento(13, 'ASIENTO', [])

        self.assertEqual(documento.cantidad_detalles, 0)


class DocumentoRespuestaTests(TenantTestCase):
    """El GET de documento trae código y nombre del comprobante, no solo el id."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '+573000000000'
        tenant.correo = 'test@test.com'

    def test_trae_los_denormalizados_del_comprobante(self):
        comprobante = ConComprobante.objects.create(
            id=10, nombre='AJUSTE CONTABLE', codigo='AJU', permite_asiento=True,
        )
        documento = GenDocumento.objects.create(
            documento_tipo=GenDocumentoTipo.objects.create(id=13, nombre='ASIENTO'),
            fecha=date(2026, 1, 15),
            comprobante=comprobante,
        )

        datos = GenDocumentoSerializer(documento).data

        self.assertEqual(datos['comprobante'], comprobante.id)
        self.assertEqual(datos['comprobante_codigo'], 'AJU')
        self.assertEqual(datos['comprobante_nombre'], 'AJUSTE CONTABLE')

    def test_un_documento_sin_comprobante_los_trae_en_null(self):
        documento = GenDocumento.objects.create(
            documento_tipo=GenDocumentoTipo.objects.create(nombre='FACTURA'),
            fecha=date(2026, 1, 15),
        )

        datos = GenDocumentoSerializer(documento).data

        self.assertIsNone(datos['comprobante_codigo'])
        self.assertIsNone(datos['comprobante_nombre'])

    def test_el_comprobante_va_en_select_related(self):
        """Sin esto la lista hace una consulta por fila para leer el código."""
        self.assertIn('comprobante', GenDocumentoSerializer.select_related_lista)


class AprobarAsientoTests(TenantTestCase):
    """
    Un asiento descuadrado aprobado es un descuadre contable que después hay que
    perseguir en el informe del periodo. La validación va en `aprobar`, que es el
    único punto por donde el documento pasa a firme.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '+573000000000'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.tipo_asiento = GenDocumentoTipo.objects.create(id=13, nombre='ASIENTO')
        self.tipo_factura = GenDocumentoTipo.objects.create(id=1, nombre='FACTURA', venta=True)
        self.cuenta = ConCuenta.objects.create(
            codigo='150505', nombre='Terrenos', permite_movimiento=True,
        )

    def _documento(self, tipo):
        return GenDocumento.objects.create(documento_tipo=tipo, fecha=date(2026, 1, 15))

    def _apunte(self, documento, naturaleza, valor):
        return GenDocumentoDetalle.objects.create(
            documento=documento, cuenta=self.cuenta, tipo_registro='C',
            naturaleza=naturaleza, precio=Decimal(valor),
        )

    def test_un_asiento_cuadrado_se_aprueba(self):
        documento = self._documento(self.tipo_asiento)
        self._apunte(documento, 'D', '15000')
        self._apunte(documento, 'C', '10000')
        self._apunte(documento, 'C', '5000')

        aprobado = documento_servicio.aprobar(documento.id)

        self.assertTrue(aprobado.estado_aprobado)

    def test_un_asiento_descuadrado_no_se_aprueba(self):
        documento = self._documento(self.tipo_asiento)
        self._apunte(documento, 'D', '15000')
        self._apunte(documento, 'C', '9000')

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(documento.id)

        self.assertIn('no cuadra', str(caso.exception))
        self.assertIn('6,000.00', str(caso.exception))
        documento.refresh_from_db()
        self.assertFalse(documento.estado_aprobado)

    def test_el_descuadre_no_consume_consecutivo(self):
        """
        La validación va antes de tomar el consecutivo del tipo: si no, cada intento
        fallido dejaría un hueco en la numeración.
        """
        documento = self._documento(self.tipo_asiento)
        self._apunte(documento, 'D', '15000')
        consecutivo = self.tipo_asiento.consecutivo

        with self.assertRaises(ValidationError):
            documento_servicio.aprobar(documento.id)

        self.tipo_asiento.refresh_from_db()
        self.assertEqual(self.tipo_asiento.consecutivo, consecutivo)
        documento.refresh_from_db()
        self.assertIsNone(documento.numero)

    def test_la_suma_va_sobre_precio_y_no_sobre_total(self):
        """En una línea contable `total` queda en cero: sumar por ahí cuadraría siempre."""
        documento = self._documento(self.tipo_asiento)
        debito = self._apunte(documento, 'D', '15000')
        self._apunte(documento, 'C', '9000')

        self.assertEqual(debito.total, Decimal('0'))
        with self.assertRaises(ValidationError):
            documento_servicio.aprobar(documento.id)

    def test_otro_tipo_de_documento_no_se_valida(self):
        """Una factura no es partida doble: sus detalles no tienen naturaleza."""
        documento = self._documento(self.tipo_factura)
        GenDocumentoDetalle.objects.create(
            documento=documento, item=GenItem.objects.create(nombre='Item'),
            cantidad=1, precio=Decimal('15000'),
        )

        aprobado = documento_servicio.aprobar(documento.id)

        self.assertTrue(aprobado.estado_aprobado)


class ValidarAprobacionTests(TenantTestCase):
    """
    Aprobar es el punto sin retorno: asigna consecutivo, afecta cartera y deja el
    documento inmutable. Cada regla acá impide un documento que después no se
    puede deshacer.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '+573000000000'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.clase_factura = GenDocumentoClase.objects.create(id=100, nombre='Factura venta')
        self.clase_nomina = GenDocumentoClase.objects.create(id=702, nombre='Nomina electronica')
        self.tipo_factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', venta=True, documento_clase=self.clase_factura,
        )
        self.item = GenItem.objects.create(nombre='Item')

    def _documento(self, tipo=None, **overrides):
        datos = {'documento_tipo': tipo or self.tipo_factura, 'fecha': date(2026, 1, 15)}
        datos.update(overrides)
        return GenDocumento.objects.create(**datos)

    def _detalle(self, documento, **overrides):
        datos = {'documento': documento, 'item': self.item, 'cantidad': 1,
                 'precio': Decimal('100')}
        datos.update(overrides)
        return GenDocumentoDetalle.objects.create(**datos)

    def _resolucion(self, **overrides):
        datos = {
            'numero': '18760000001', 'consecutivo_desde': 1, 'consecutivo_hasta': 1000,
            'fecha_desde': date(2020, 1, 1), 'fecha_hasta': date(2030, 12, 31),
        }
        datos.update(overrides)
        return GenResolucion.objects.create(**datos)

    def _contacto(self, **overrides):
        pais = GenPais.objects.create(id=250, nombre='Colombia', codigo='CO')
        estado = GenEstado.objects.create(id=1, nombre='Antioquia', codigo='05', pais=pais)
        ciudad = GenCiudad.objects.create(id=1, nombre='Medellín', codigo='05001', estado=estado)
        identificacion = GenIdentificacion.objects.create(id=6, nombre='NIT', codigo='31')
        tipo_persona = GenTipoPersona.objects.create(id=1, nombre='Natural')
        datos = {
            'numero_identificacion': '123', 'nombre_corto': 'Empleado',
            'ciudad': ciudad, 'identificacion': identificacion, 'tipo_persona': tipo_persona,
            'direccion': 'x', 'telefono': '1', 'correo': 'a@b.com',
        }
        datos.update(overrides)
        return GenContacto.objects.create(**datos)

    # ---- total ----

    def test_un_total_negativo_no_se_aprueba(self):
        documento = self._documento(total=Decimal('-1'))
        self._detalle(documento)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(documento.id)

        self.assertIn('no puede ser menor a cero', str(caso.exception))

    # ---- resolución ----

    def test_una_factura_sin_detalles_no_se_aprueba(self):
        documento = self._documento()

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(documento.id)

        self.assertIn('no tiene detalles', str(caso.exception))

    def test_una_resolucion_vencida_no_se_aprueba(self):
        documento = self._documento(resolucion=self._resolucion(fecha_hasta=date(2020, 1, 1)))
        self._detalle(documento)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(documento.id)

        self.assertIn('resolución está vencida', str(caso.exception))

    def test_un_consecutivo_fuera_del_rango_no_se_aprueba(self):
        documento = self._documento(
            resolucion=self._resolucion(consecutivo_desde=500, consecutivo_hasta=600),
        )
        self._detalle(documento)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(documento.id)

        self.assertIn('desde 500 hasta 600', str(caso.exception))

    def test_el_rango_se_valida_contra_el_numero_que_va_a_quedar(self):
        """
        El consecutivo se toma del tipo pero se valida antes de incrementarlo: si se
        validara después, se compararía contra el número del documento siguiente.
        """
        self.tipo_factura.consecutivo = 1000
        self.tipo_factura.save(update_fields=['consecutivo'])
        documento = self._documento(
            resolucion=self._resolucion(consecutivo_desde=1, consecutivo_hasta=1000),
        )
        self._detalle(documento)

        aprobado = documento_servicio.aprobar(documento.id)

        self.assertEqual(aprobado.numero, 1000)

    def test_una_factura_fechada_antes_de_la_vigencia_no_se_aprueba(self):
        documento = self._documento(
            fecha=date(2019, 12, 31), resolucion=self._resolucion(fecha_desde=date(2020, 1, 1)),
        )
        self._detalle(documento)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(documento.id)

        self.assertIn('fuera de la vigencia', str(caso.exception))

    def test_una_factura_fechada_despues_de_la_vigencia_no_se_aprueba(self):
        documento = self._documento(
            fecha=date(2031, 1, 1), resolucion=self._resolucion(fecha_hasta=date(2030, 12, 31)),
        )
        self._detalle(documento)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(documento.id)

        self.assertIn('fuera de la vigencia', str(caso.exception))

    def test_una_factura_en_los_extremos_de_la_vigencia_se_aprueba(self):
        desde = self._documento(
            fecha=date(2026, 1, 1),
            resolucion=self._resolucion(fecha_desde=date(2026, 1, 1)),
        )
        self._detalle(desde)
        hasta = self._documento(
            fecha=date(2030, 12, 31),
            resolucion=self._resolucion(numero='2', fecha_hasta=date(2030, 12, 31)),
        )
        self._detalle(hasta)

        self.assertTrue(documento_servicio.aprobar(desde.id).estado_aprobado)
        self.assertTrue(documento_servicio.aprobar(hasta.id).estado_aprobado)

    def test_una_factura_sin_fecha_no_se_aprueba(self):
        documento = self._documento(fecha=None, resolucion=self._resolucion())
        self._detalle(documento)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(documento.id)

        self.assertIn('no tiene fecha', str(caso.exception))

    def test_la_vigencia_por_fecha_solo_se_exige_a_la_factura_de_venta(self):
        """Otro tipo de la misma clase conserva solo las reglas de siempre."""
        otro = GenDocumentoTipo.objects.create(
            id=99, nombre='OTRA FACTURA', venta=True, documento_clase=self.clase_factura,
        )
        documento = self._documento(
            tipo=otro, fecha=date(2019, 12, 31), resolucion=self._resolucion(fecha_desde=date(2020, 1, 1)),
        )
        self._detalle(documento)

        self.assertTrue(documento_servicio.aprobar(documento.id).estado_aprobado)

    def test_una_factura_sin_resolucion_se_aprueba(self):
        documento = self._documento()
        self._detalle(documento)

        self.assertTrue(documento_servicio.aprobar(documento.id).estado_aprobado)

    def test_un_rechazo_de_resolucion_no_gasta_consecutivo(self):
        documento = self._documento(resolucion=self._resolucion(consecutivo_desde=500))
        self._detalle(documento)
        consecutivo = self.tipo_factura.consecutivo

        with self.assertRaises(ValidationError):
            documento_servicio.aprobar(documento.id)

        self.tipo_factura.refresh_from_db()
        self.assertEqual(self.tipo_factura.consecutivo, consecutivo)

    # ---- nómina electrónica ----

    def test_nomina_electronica_exige_nombre_y_apellido(self):
        tipo = GenDocumentoTipo.objects.create(
            id=15, nombre='NOMINA ELECTRONICA', documento_clase=self.clase_nomina,
        )
        documento = self._documento(tipo=tipo, contacto=self._contacto(nombre1='Ana'))
        self._detalle(documento)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(documento.id)

        self.assertIn('nombre1 o apellido1', str(caso.exception))

    def test_nomina_electronica_con_nombre_y_apellido_se_aprueba(self):
        tipo = GenDocumentoTipo.objects.create(
            id=15, nombre='NOMINA ELECTRONICA', documento_clase=self.clase_nomina,
        )
        documento = self._documento(
            tipo=tipo, contacto=self._contacto(nombre1='Ana', apellido1='Pérez'),
        )
        self._detalle(documento)

        self.assertTrue(documento_servicio.aprobar(documento.id).estado_aprobado)

    # ---- cantidad afectada ----

    def test_no_se_afecta_mas_cantidad_de_la_que_tiene_el_detalle_afectado(self):
        origen = self._documento()
        afectado = self._detalle(origen, cantidad=Decimal('10'))
        documento = self._documento()
        self._detalle(documento, cantidad=Decimal('6'), documento_detalle_afectado=afectado)
        self._detalle(documento, cantidad=Decimal('5'), documento_detalle_afectado=afectado)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(documento.id)

        # Se suman las dos líneas que apuntan al mismo detalle: 6 + 5 contra 10.
        self.assertIn('No se pueden afectar 11', str(caso.exception))

    # ---- nota crédito ----

    def test_una_nota_credito_no_devuelve_mas_de_lo_pendiente(self):
        """Una factura de 1000 con 100 pendiente: una nota de 500 cabe en el total, no en el pendiente."""
        factura = self._documento(total=Decimal('1000'), pendiente=Decimal('100'), estado_aprobado=True)

        tipo_nota = GenDocumentoTipo.objects.create(
            id=2, nombre='NOTA CRÉDITO DE VENTA',
            documento_clase=GenDocumentoClase.objects.create(id=101, nombre='Nota credito venta'),
        )
        nota = self._documento(
            tipo=tipo_nota, documento_referencia=factura, total=Decimal('500'),
        )
        self._detalle(nota)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(nota.id)

        self.assertIn('pendiente y la nota intenta afectar', str(caso.exception))

    def test_una_referencia_sin_aprobar_no_se_afecta(self):
        factura = self._documento(total=Decimal('1000'), pendiente=Decimal('1000'))
        nota = self._nota_contra(factura)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(nota.id)

        self.assertIn('no está aprobado o está anulado', str(caso.exception))

    def _tipo_nota_venta(self):
        return GenDocumentoTipo.objects.create(
            id=2, nombre='NOTA CRÉDITO DE VENTA', venta=True,
            documento_clase=GenDocumentoClase.objects.create(id=101, nombre='Nota credito venta'),
        )

    def _nota_contra(self, referencia, **overrides):
        nota = self._documento(
            tipo=self._tipo_nota_venta(), documento_referencia=referencia,
            total=Decimal('100'), **overrides,
        )
        self._detalle(nota)
        return nota

    def test_una_nota_credito_sin_referencia_se_aprueba(self):
        nota = self._nota_contra(None)

        self.assertTrue(documento_servicio.aprobar(nota.id).estado_aprobado)

    def test_una_nota_credito_contra_otro_contacto_no_se_aprueba(self):
        contacto = self._contacto()
        factura = self._documento(contacto=contacto, pendiente=Decimal('1000'), total=Decimal('1000'), estado_aprobado=True)
        otro = GenContacto.objects.create(
            numero_identificacion='900999888', nombre_corto='Otro', ciudad=contacto.ciudad,
            direccion='x', telefono='1', correo='o@b.com',
            identificacion=contacto.identificacion, tipo_persona=contacto.tipo_persona,
        )
        nota = self._nota_contra(factura, contacto=otro)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(nota.id)

        self.assertIn('es de otro contacto', str(caso.exception))

    def test_una_nota_credito_de_venta_no_afecta_una_compra(self):
        tipo_compra = GenDocumentoTipo.objects.create(
            id=5, nombre='COMPRA', compra=True,
            documento_clase=GenDocumentoClase.objects.create(id=300, nombre='Compra'),
        )
        compra = self._documento(tipo=tipo_compra, pendiente=Decimal('1000'), total=Decimal('1000'), estado_aprobado=True)
        nota = self._nota_contra(compra)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(nota.id)

        self.assertIn('no puede afectar el documento referencia', str(caso.exception))

    def test_una_nota_credito_del_mismo_contacto_contra_una_factura_se_aprueba(self):
        contacto = self._contacto()
        factura = self._documento(contacto=contacto, pendiente=Decimal('1000'), total=Decimal('1000'), estado_aprobado=True)
        nota = self._nota_contra(factura, contacto=contacto)

        self.assertTrue(documento_servicio.aprobar(nota.id).estado_aprobado)


class CarteraTests(TenantTestCase):
    """
    `cartera.validar` reconstruye `pago`, `afectado` y `pendiente` desde su origen y
    corrige lo que difiere. Lo que importa fijar es que el cálculo desde cero dé lo
    mismo que dejan aprobar y los pagos al aplicarse por incrementos: si no,
    "corregiría" documentos sanos.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test cartera'
        tenant.celular = '+573000000000'
        tenant.correo = 'cartera@test.com'

    def setUp(self):
        self.tipo_factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', cobrar=True,
            documento_clase=GenDocumentoClase.objects.create(id=100, nombre='Factura venta'),
        )
        self.tipo_nota = GenDocumentoTipo.objects.create(
            id=2, nombre='NOTA CRÉDITO DE VENTA', cobrar=True,
            documento_clase=GenDocumentoClase.objects.create(id=101, nombre='Nota crédito venta'),
        )
        self.tipo_recibo = GenDocumentoTipo.objects.create(
            id=4, nombre='PAGO',
            documento_clase=GenDocumentoClase.objects.create(id=200, nombre='Pago'),
        )
        self.tipo_compra = GenDocumentoTipo.objects.create(
            id=5, nombre='COMPRA', pagar=True,
            documento_clase=GenDocumentoClase.objects.create(id=300, nombre='Compra'),
        )
        self.item = GenItem.objects.create(nombre='Servicio')
        self.cuenta_banco = GenCuentaBanco.objects.create(
            nombre='Bancolombia',
            cuenta=ConCuenta.objects.create(
                codigo='111005', nombre='Bancos', permite_movimiento=True,
            ),
            cuenta_banco_tipo=GenCuentaBancoTipo.objects.create(nombre='Ahorros'),
        )

    def _documento(self, total, tipo=None, **overrides):
        documento = GenDocumento.objects.create(
            documento_tipo=tipo or self.tipo_factura, fecha=date(2026, 1, 15),
            total=Decimal(total), **overrides,
        )
        GenDocumentoDetalle.objects.create(
            documento=documento, item=self.item, cantidad=Decimal('1'),
            precio=Decimal(total), total=Decimal(total),
        )
        return documento

    def _aprobado(self, total, tipo=None, **overrides):
        """Aprobado directo en la base, con la cartera que dejaría aprobar."""
        return self._documento(
            total, tipo=tipo, estado_aprobado=True, pendiente=Decimal(total), **overrides,
        )

    def _recibo(self, afectado, valor, aprobado=True):
        recibo = GenDocumento.objects.create(
            documento_tipo=self.tipo_recibo, fecha=date(2026, 1, 20),
            estado_aprobado=aprobado,
        )
        GenDocumentoDetalle.objects.create(
            documento=recibo, tipo_registro='C', naturaleza='C',
            precio=Decimal(valor), documento_afectado=afectado,
        )
        return recibo

    def _desfasar(self, documento, **valores):
        """Toca la cartera por fuera, como lo haría un camino que falló a medias."""
        GenDocumento.objects.filter(pk=documento.pk).update(**valores)

    def _refrescado(self, documento):
        return GenDocumento.objects.get(pk=documento.pk)

    # ---- documentos sanos ----

    def test_un_documento_aprobado_por_el_flujo_real_no_se_corrige(self):
        factura = self._documento('1000')
        documento_pago_servicio.registrar(factura.pk, self.cuenta_banco, Decimal('300'))
        documento_servicio.aprobar(factura.pk)

        with mock.patch.object(GenDocumento.objects, 'bulk_update') as bulk_update:
            cartera_servicio.validar('cobrar')

        bulk_update.assert_called_once_with([], cartera_servicio.CAMPOS_CARTERA)
        factura = self._refrescado(factura)
        self.assertEqual((factura.pago, factura.pendiente), (Decimal('300'), Decimal('700')))

    # ---- reconstrucción ----

    def test_detecta_y_corrige_un_pendiente_desfasado(self):
        factura = self._aprobado('1000')
        self._desfasar(factura, pendiente=Decimal('999'))

        cartera_servicio.validar('cobrar')

        self.assertEqual(self._refrescado(factura).pendiente, Decimal('1000'))

    def test_el_pago_sale_de_los_pagos_no_anulados(self):
        factura = self._aprobado('1000')
        GenDocumentoPago.objects.create(
            documento=factura, cuenta_banco=self.cuenta_banco, pago=Decimal('300'),
        )
        GenDocumentoPago.objects.create(
            documento=factura, cuenta_banco=self.cuenta_banco, pago=Decimal('200'),
            estado_anulado=True,
        )
        self._desfasar(factura, pago=Decimal('500'))

        cartera_servicio.validar('cobrar')

        factura = self._refrescado(factura)
        self.assertEqual(factura.pago, Decimal('300'))
        self.assertEqual(factura.pendiente, Decimal('700'))

    def test_el_afectado_cuenta_los_recibos_aprobados_por_su_precio(self):
        factura = self._aprobado('1000')
        self._recibo(factura, '400')
        # Sin aprobar no ha afectado nada todavía.
        self._recibo(factura, '100', aprobado=False)

        cartera_servicio.validar('cobrar')

        factura = self._refrescado(factura)
        self.assertEqual(factura.afectado, Decimal('400'))
        self.assertEqual(factura.pendiente, Decimal('600'))

    def test_la_nota_credito_descarga_su_referencia_y_a_si_misma(self):
        factura = self._aprobado('1000')
        nota = self._aprobado('250', tipo=self.tipo_nota, documento_referencia=factura)
        self._desfasar(factura, afectado=0, pendiente=Decimal('1000'))
        self._desfasar(nota, afectado=0, pendiente=Decimal('250'))

        cartera_servicio.validar('cobrar')

        factura = self._refrescado(factura)
        nota = self._refrescado(nota)
        self.assertEqual((factura.afectado, factura.pendiente), (Decimal('250'), Decimal('750')))
        self.assertEqual((nota.afectado, nota.pendiente), (Decimal('250'), Decimal('0')))

    def test_sin_aprobar_o_anulado_no_tiene_pendiente(self):
        borrador = self._documento('1000', pendiente=Decimal('1000'))
        anulado = self._documento(
            '0', estado_aprobado=True, estado_anulado=True, pendiente=Decimal('50'),
        )

        cartera_servicio.validar('cobrar')

        self.assertEqual(self._refrescado(borrador).pendiente, Decimal('0'))
        self.assertEqual(self._refrescado(anulado).pendiente, Decimal('0'))

    # ---- lado de la cartera ----

    def test_cada_lado_solo_revisa_sus_documentos(self):
        factura = self._aprobado('1000')
        compra = self._aprobado('800', tipo=self.tipo_compra)
        self._desfasar(factura, pendiente=Decimal('1'))
        self._desfasar(compra, pendiente=Decimal('1'))

        cartera_servicio.validar('pagar')

        self.assertEqual(self._refrescado(compra).pendiente, Decimal('800'))
        self.assertEqual(self._refrescado(factura).pendiente, Decimal('1'))


class CarteraResumenTests(TenantTestCase):
    """
    `cartera.resumen`: los totales de la tarjeta. Se fija `hoy` para que lo vencido
    no dependa del día en que corre la prueba.
    """

    HOY = date(2026, 10, 6)

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test resumen'
        tenant.celular = '+573000000000'
        tenant.correo = 'resumen@test.com'

    def setUp(self):
        self.tipo_factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', cobrar=True,
            documento_clase=GenDocumentoClase.objects.create(id=100, nombre='Factura venta'),
        )
        self.tipo_compra = GenDocumentoTipo.objects.create(
            id=5, nombre='COMPRA', pagar=True,
            documento_clase=GenDocumentoClase.objects.create(id=300, nombre='Compra'),
        )

    def _factura(self, pendiente, dias_vencido, tipo=None, **overrides):
        """`dias_vencido` negativo es una factura que todavía no vence."""
        datos = {
            'documento_tipo': tipo or self.tipo_factura,
            'fecha': self.HOY - timedelta(days=max(dias_vencido, 0) + 30),
            'fecha_vence': self.HOY - timedelta(days=dias_vencido),
            'total': Decimal(pendiente),
            'pendiente': Decimal(pendiente),
            'estado_aprobado': True,
        }
        datos.update(overrides)
        return GenDocumento.objects.create(**datos)

    def _resumen(self, tipo='cobrar'):
        return cartera_servicio.resumen(tipo, hoy=self.HOY)

    def test_totales_pendiente_vencido_y_vigente(self):
        self._factura('100', dias_vencido=-30)
        self._factura('300', dias_vencido=0)     # vence hoy: todavía vigente
        self._factura('400', dias_vencido=1)
        self._factura('200', dias_vencido=45)

        resumen = self._resumen()

        self.assertEqual(resumen['total_pendiente'], Decimal('1000'))
        self.assertEqual(resumen['total_pendiente_vencido'], Decimal('600'))
        self.assertEqual(resumen['total_pendiente_vigente'], Decimal('400'))

    def test_sin_documentos_los_totales_son_cero(self):
        resumen = self._resumen()

        self.assertEqual(
            (resumen['total_pendiente'], resumen['total_pendiente_vencido'],
             resumen['total_pendiente_vigente']),
            (Decimal('0'), Decimal('0'), Decimal('0')),
        )

    def test_sin_fecha_vence_vence_en_su_fecha(self):
        self._factura('50', dias_vencido=0, fecha=self.HOY - timedelta(days=10), fecha_vence=None)

        self.assertEqual(self._resumen()['total_pendiente_vencido'], Decimal('50'))

    def test_solo_cuenta_lo_que_listan_los_informes(self):
        """Sin pendiente, sin aprobar, anulado o del otro lado: no entra."""
        self._factura('100', dias_vencido=5)
        self._factura('0', dias_vencido=5)
        self._factura('100', dias_vencido=5, estado_aprobado=False)
        self._factura('100', dias_vencido=5, estado_anulado=True)
        self._factura('100', dias_vencido=5, tipo=self.tipo_compra)

        self.assertEqual(self._resumen()['total_pendiente'], Decimal('100'))
        self.assertEqual(self._resumen('pagar')['total_pendiente'], Decimal('100'))

    def test_cada_ruta_aplica_su_lado(self):
        """Cartera responde lo por cobrar y tesorería lo por pagar: el lado sale de la ruta."""
        self._factura('100', dias_vencido=5)
        self._factura('40', dias_vencido=5, tipo=self.tipo_compra)

        for viewset, ruta, total in (
            (CarTarjetaViewSet, '/cartera/tarjeta/resumen/', Decimal('100')),
            (TesTarjetaViewSet, '/tesoreria/tarjeta/resumen/', Decimal('40')),
        ):
            with self.subTest(ruta=ruta):
                vista = _tarjeta_sin_permisos(viewset).as_view({'get': 'resumen'})
                respuesta = vista(APIRequestFactory().get(ruta))

                self.assertEqual(respuesta.status_code, 200)
                self.assertEqual(respuesta.data['total_pendiente'], total)

    def test_resumen_negocio_trae_las_mismas_cifras(self):
        self._factura('100', dias_vencido=5)
        self._factura('40', dias_vencido=5, tipo=self.tipo_compra)
        vista = _tarjeta_sin_permisos(GenTarjetaViewSet).as_view({'get': 'resumen_negocio'})

        respuesta = vista(APIRequestFactory().get('/general/tarjeta/resumen-negocio/', {'periodo': 'mes'}))

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data['cartera'], cartera_servicio.resumen('cobrar'))
        self.assertEqual(respuesta.data['tesoreria'], cartera_servicio.resumen('pagar'))

    def test_las_tarjetas_exigen_su_permiso_y_no_el_del_modelo(self):
        """Miembro con suscripción y el permiso de la tarjeta (`GenSeguridadPermiso`)."""
        clases = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
        for viewset, permiso in (
            (CarTarjetaViewSet, {'resumen': ('cartera', 'T', 'resumen')}),
            (TesTarjetaViewSet, {'resumen': ('tesoreria', 'T', 'resumen')}),
            (GenTarjetaViewSet, {'resumen_negocio': ('general', 'T', 'resumen_negocio')}),
            (VenTarjetaViewSet, {'resumen': ('venta', 'T', 'resumen')}),
            (ComTarjetaViewSet, {'resumen': ('compra', 'T', 'resumen')}),
        ):
            with self.subTest(viewset=viewset.__name__):
                self.assertEqual(viewset.permission_classes, clases)
                self.assertEqual(viewset.permisos_seguridad, permiso)

    def test_la_respuesta_es_la_que_documenta_swagger(self):
        """Si el servicio cambia sus claves, el serializer de respuesta también."""
        self.assertEqual(set(self._resumen()), set(CarteraResumenSerializer().fields))


class VentaResumenTests(TenantTestCase):
    """
    `venta.resumen`: la venta neta del mes día a día o del año mes a mes. Se fija
    `hoy` para que el rango no dependa del día en que corre la prueba.
    """

    HOY = date(2026, 10, 14)

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test venta'
        tenant.celular = '+573000000000'
        tenant.correo = 'venta@test.com'

    def setUp(self):
        self.tipo_factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', venta=True, operacion=1,
            documento_clase=GenDocumentoClase.objects.create(id=100, nombre='Factura venta'),
        )
        self.tipo_nota_credito = GenDocumentoTipo.objects.create(
            id=2, nombre='NOTA CRÉDITO', venta=True, operacion=-1,
            documento_clase=GenDocumentoClase.objects.create(id=101, nombre='Nota crédito venta'),
        )
        self.tipo_compra = GenDocumentoTipo.objects.create(
            id=5, nombre='COMPRA', compra=True, operacion=1,
            documento_clase=GenDocumentoClase.objects.create(id=300, nombre='Compra'),
        )

    def _documento(self, fecha, total, tipo=None, **overrides):
        total = Decimal(total)
        datos = {
            'documento_tipo': tipo or self.tipo_factura,
            'fecha': fecha,
            'subtotal': total * Decimal('0.81'),
            'impuesto': total * Decimal('0.19'),
            'total': total,
            'estado_aprobado': True,
        }
        datos.update(overrides)
        return GenDocumento.objects.create(**datos)

    def test_mes_trae_todos_los_dias_y_la_nota_credito_resta(self):
        self._documento(date(2026, 10, 1), '100')
        self._documento(date(2026, 10, 1), '50')
        self._documento(date(2026, 10, 14), '200')
        self._documento(date(2026, 10, 14), '30', tipo=self.tipo_nota_credito)

        resumen = resumen_servicio.resumen('venta', 'mes', hoy=self.HOY)

        self.assertEqual((resumen['fecha_desde'], resumen['fecha_hasta']),
                         (date(2026, 10, 1), date(2026, 10, 31)))
        self.assertEqual(len(resumen['serie']), 31)
        por_fecha = {item['fecha']: item for item in resumen['serie']}
        self.assertEqual(por_fecha['2026-10-01']['total'], Decimal('150'))
        self.assertEqual(por_fecha['2026-10-01']['documentos'], 2)
        self.assertEqual(por_fecha['2026-10-14']['total'], Decimal('170'))
        self.assertEqual(por_fecha['2026-10-02'],
                         {'fecha': '2026-10-02', 'documentos': 0, 'subtotal': Decimal('0'),
                          'impuesto': Decimal('0'), 'total': Decimal('0')})
        self.assertEqual(resumen['totales']['total'], Decimal('320'))
        self.assertEqual(resumen['totales']['documentos'], 4)
        self.assertEqual(resumen['totales']['subtotal'] + resumen['totales']['impuesto'],
                         Decimal('320'))

    def test_anio_trae_los_doce_meses(self):
        self._documento(date(2026, 1, 20), '100')
        self._documento(date(2026, 10, 3), '200')
        self._documento(date(2026, 10, 14), '300')

        resumen = resumen_servicio.resumen('venta', 'anio', hoy=self.HOY)

        self.assertEqual((resumen['fecha_desde'], resumen['fecha_hasta']),
                         (date(2026, 1, 1), date(2026, 12, 31)))
        self.assertEqual([item['fecha'] for item in resumen['serie']],
                         [f'2026-{mes:02d}' for mes in range(1, 13)])
        totales = [item['total'] for item in resumen['serie']]
        self.assertEqual(totales[0], Decimal('100'))
        self.assertEqual(totales[9], Decimal('500'))
        self.assertEqual(sum(totales), Decimal('600'))

    def test_solo_cuentan_ventas_aprobadas_no_anuladas_y_del_periodo(self):
        self._documento(date(2026, 10, 5), '100')
        self._documento(date(2026, 10, 5), '100', estado_aprobado=False)
        self._documento(date(2026, 10, 5), '100', estado_anulado=True)
        self._documento(date(2026, 10, 5), '100', tipo=self.tipo_compra)
        self._documento(date(2026, 9, 30), '100')
        self._documento(date(2026, 11, 1), '100')

        resumen = resumen_servicio.resumen('venta', 'mes', hoy=self.HOY)

        self.assertEqual(resumen['totales']['total'], Decimal('100'))
        self.assertEqual(resumen['totales']['documentos'], 1)

    def test_la_vista_lee_el_periodo_de_la_url(self):
        vista = _tarjeta_sin_permisos(VenTarjetaViewSet).as_view({'get': 'resumen'})
        peticion = APIRequestFactory().get('/venta/tarjeta/resumen/', {'periodo': 'anio'})

        respuesta = vista(peticion)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data['periodo'], 'anio')
        self.assertEqual(len(respuesta.data['serie']), 12)

    def test_un_periodo_que_no_es_mes_ni_anio_se_rechaza(self):
        vista = _tarjeta_sin_permisos(VenTarjetaViewSet).as_view({'get': 'resumen'})
        for query in ({'periodo': 'semana'}, {}):
            with self.subTest(query=query):
                respuesta = vista(APIRequestFactory().get('/venta/tarjeta/resumen/', query))

                self.assertEqual(respuesta.status_code, 400)
                self.assertEqual(list(respuesta.data), ['detail'])

    # --- /compra/tarjeta/resumen/ ---

    def _tipos_nota_compra(self):
        nota_credito = GenDocumentoTipo.objects.create(
            id=6, nombre='NOTA CRÉDITO COMPRA', compra=True, operacion=-1,
            documento_clase=GenDocumentoClase.objects.create(id=301, nombre='Nota crédito compra'),
        )
        ajuste = GenDocumentoTipo.objects.create(
            id=7, nombre='NOTA AJUSTE', compra=True, operacion=-1,
            documento_clase=GenDocumentoClase.objects.create(id=304, nombre='Nota ajuste'),
        )
        return nota_credito, ajuste

    def test_compra_mes_por_dia_y_las_notas_restan(self):
        nota_credito, ajuste = self._tipos_nota_compra()
        self._documento(date(2026, 10, 3), '500', tipo=self.tipo_compra)
        self._documento(date(2026, 10, 3), '100', tipo=nota_credito)
        self._documento(date(2026, 10, 20), '300', tipo=self.tipo_compra)
        self._documento(date(2026, 10, 20), '50', tipo=ajuste)

        resumen = resumen_servicio.resumen('compra', 'mes', hoy=self.HOY)

        self.assertEqual(len(resumen['serie']), 31)
        por_fecha = {item['fecha']: item for item in resumen['serie']}
        self.assertEqual(por_fecha['2026-10-03']['total'], Decimal('400'))
        self.assertEqual(por_fecha['2026-10-03']['documentos'], 2)
        self.assertEqual(por_fecha['2026-10-20']['total'], Decimal('250'))
        self.assertEqual(resumen['totales']['total'], Decimal('650'))

    def test_compra_anio_por_mes(self):
        self._documento(date(2026, 2, 10), '100', tipo=self.tipo_compra)
        self._documento(date(2026, 10, 3), '200', tipo=self.tipo_compra)

        resumen = resumen_servicio.resumen('compra', 'anio', hoy=self.HOY)

        self.assertEqual([item['fecha'] for item in resumen['serie']],
                         [f'2026-{mes:02d}' for mes in range(1, 13)])
        totales = [item['total'] for item in resumen['serie']]
        self.assertEqual(totales[1], Decimal('100'))
        self.assertEqual(totales[9], Decimal('200'))
        self.assertEqual(sum(totales), Decimal('300'))

    def test_compra_solo_cuenta_compras_aprobadas_no_anuladas(self):
        self._documento(date(2026, 10, 5), '100', tipo=self.tipo_compra)
        self._documento(date(2026, 10, 5), '100', tipo=self.tipo_compra, estado_aprobado=False)
        self._documento(date(2026, 10, 5), '100', tipo=self.tipo_compra, estado_anulado=True)
        self._documento(date(2026, 10, 5), '100')

        resumen = resumen_servicio.resumen('compra', 'mes', hoy=self.HOY)

        self.assertEqual(resumen['totales']['total'], Decimal('100'))
        self.assertEqual(resumen['totales']['documentos'], 1)

    def test_compra_vista(self):
        vista = _tarjeta_sin_permisos(ComTarjetaViewSet).as_view({'get': 'resumen'})

        respuesta = vista(APIRequestFactory().get('/compra/tarjeta/resumen/', {'periodo': 'mes'}))
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data['periodo'], 'mes')

        for query in ({'periodo': 'semana'}, {}):
            with self.subTest(query=query):
                respuesta = vista(APIRequestFactory().get('/compra/tarjeta/resumen/', query))
                self.assertEqual(respuesta.status_code, 400)
                self.assertEqual(list(respuesta.data), ['detail'])

    # --- /general/tarjeta/resumen-negocio/ ---

    def test_resultado_usa_el_subtotal_neto_alineado_por_fecha(self):
        nota_credito, _ = self._tipos_nota_compra()
        self._documento(date(2026, 10, 1), '1000')  # subtotal 810
        self._documento(date(2026, 10, 1), '100', tipo=self.tipo_nota_credito)  # -81
        self._documento(date(2026, 10, 1), '500', tipo=self.tipo_compra)  # 405
        self._documento(date(2026, 10, 9), '200', tipo=self.tipo_compra)  # 162
        self._documento(date(2026, 10, 9), '100', tipo=nota_credito)  # -81

        resultado = resumen_servicio.resultado('mes', hoy=self.HOY)

        self.assertEqual(len(resultado['serie']), 31)
        por_fecha = {item['fecha']: item for item in resultado['serie']}
        self.assertEqual(por_fecha['2026-10-01'],
                         {'fecha': '2026-10-01', 'ingreso': Decimal('729'), 'egreso': Decimal('405')})
        self.assertEqual(por_fecha['2026-10-09'],
                         {'fecha': '2026-10-09', 'ingreso': Decimal('0'), 'egreso': Decimal('81')})
        self.assertEqual(resultado['totales'],
                         {'ingreso': Decimal('729'), 'egreso': Decimal('486'),
                          'diferencia': Decimal('243')})

    def test_resultado_anio(self):
        self._documento(date(2026, 3, 1), '100')
        self._documento(date(2026, 3, 1), '1000', tipo=self.tipo_compra)

        resultado = resumen_servicio.resultado('anio', hoy=self.HOY)

        self.assertEqual(len(resultado['serie']), 12)
        self.assertEqual(resultado['serie'][2]['fecha'], '2026-03')
        self.assertEqual(resultado['totales']['diferencia'], Decimal('-729'))

    def test_resultado_vista(self):
        vista = _tarjeta_sin_permisos(GenTarjetaViewSet).as_view({'get': 'resumen_negocio'})

        respuesta = vista(APIRequestFactory().get('/general/tarjeta/resumen-negocio/', {'periodo': 'anio'}))
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(len(respuesta.data['serie']), 12)
        self.assertEqual(set(respuesta.data['totales']), {'ingreso', 'egreso', 'diferencia'})

        for query in ({'periodo': 'semana'}, {}):
            with self.subTest(query=query):
                respuesta = vista(APIRequestFactory().get('/general/tarjeta/resumen-negocio/', query))
                self.assertEqual(respuesta.status_code, 400)
                self.assertEqual(list(respuesta.data), ['detail'])

    def test_las_respuestas_son_las_que_documenta_swagger(self):
        """Si el servicio cambia sus claves, el serializer de respuesta también."""
        def claves(serializer):
            return {
                nombre: set(getattr(campo, 'child', campo).fields) if hasattr(getattr(campo, 'child', campo), 'fields') else None
                for nombre, campo in serializer().fields.items()
            }

        def claves_dato(dato):
            return {
                nombre: set(valor[0] if isinstance(valor, list) else valor) if isinstance(valor, (dict, list)) else None
                for nombre, valor in dato.items()
            }

        for tipo in ('venta', 'compra'):
            with self.subTest(tipo=tipo):
                dato = resumen_servicio.resumen(tipo, 'mes', hoy=self.HOY)
                self.assertEqual(claves_dato(dato), claves(ResumenRespuestaSerializer))
        vista = _tarjeta_sin_permisos(GenTarjetaViewSet).as_view({'get': 'resumen_negocio'})
        dato = vista(APIRequestFactory().get('/general/tarjeta/resumen-negocio/', {'periodo': 'mes'})).data
        self.assertEqual(claves_dato(dato), claves(ResumenNegocioRespuestaSerializer))


class DocumentoListaTests(TenantTestCase):
    """
    `POST /general/documento/lista/`: banderas electrónicas de solo lectura y los
    filtros por nombre del tipo y por documento referenciado.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test lista documento'
        tenant.celular = '+573000000000'
        tenant.correo = 'lista@test.com'

    def setUp(self):
        self.factory = APIRequestFactory()
        self.tipo_factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA VENTA',
            documento_clase=GenDocumentoClase.objects.create(id=100, nombre='Factura venta'),
        )
        self.tipo_nota = GenDocumentoTipo.objects.create(
            id=2, nombre='NOTA CRÉDITO',
            documento_clase=GenDocumentoClase.objects.create(id=101, nombre='Nota crédito'),
        )

    def _documento(self, **overrides):
        datos = {'documento_tipo': self.tipo_factura, 'fecha': date(2026, 10, 1)}
        datos.update(overrides)
        return GenDocumento.objects.create(**datos)

    def _lista(self, filtros):
        vista = _DocumentoViewSinPermisos.as_view({'post': 'lista'})
        peticion = self.factory.post('/general/documento/lista/', {'filtros': filtros}, format='json')
        force_authenticate(peticion, user=SegUsuario(id=1))
        respuesta = vista(peticion)
        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        return respuesta.data['results']

    def _ids(self, filtros):
        return sorted(d['id'] for d in self._lista(filtros))

    def test_la_lista_expone_enviado_y_descartado(self):
        documento = self._documento(estado_electronico_enviado=True, estado_electronico_descartado=True)

        fila = self._lista([{'propiedad': 'id', 'operador': '=', 'valor': documento.id}])[0]

        self.assertIs(fila['estado_electronico_enviado'], True)
        self.assertIs(fila['estado_electronico_descartado'], True)

    def test_un_patch_no_cambia_enviado_ni_descartado(self):
        documento = self._documento()
        vista = _DocumentoViewSinPermisos.as_view({'patch': 'partial_update'})
        peticion = self.factory.patch(
            f'/general/documento/{documento.id}/',
            {'estado_electronico_enviado': True, 'estado_electronico_descartado': True},
            format='json',
        )
        force_authenticate(peticion, user=SegUsuario(id=1))

        respuesta = vista(peticion, pk=documento.id)

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        documento.refresh_from_db()
        self.assertFalse(documento.estado_electronico_enviado)
        self.assertFalse(documento.estado_electronico_descartado)

    def test_filtra_los_no_enviados(self):
        pendiente = self._documento()
        self._documento(estado_electronico_enviado=True)

        ids = self._ids([{'propiedad': 'estado_electronico_enviado', 'operador': '=', 'valor': False}])

        self.assertEqual(ids, [pendiente.id])

    def test_filtra_por_nombre_del_tipo_sin_distinguir_mayusculas(self):
        factura = self._documento()
        otra = self._documento()
        self._documento(documento_tipo=self.tipo_nota)

        ids = self._ids([{'propiedad': 'documento_tipo__nombre', 'operador': 'contiene', 'valor': 'factura'}])

        # Sin filas repetidas: el filtro sigue una FK, no una relación inversa.
        self.assertEqual(ids, sorted([factura.id, otra.id]))

    def test_el_filtro_por_nombre_del_tipo_sirve_al_imprimir(self):
        factura = self._documento()
        self._documento(documento_tipo=self.tipo_nota)
        vista = _DocumentoViewSinPermisos()
        vista.action = 'imprimir'
        peticion = mock.Mock(data={'filtros': [
            {'propiedad': 'documento_tipo__nombre', 'operador': 'contiene', 'valor': 'FACTURA'},
        ]})

        qs = vista._queryset_imprimir(peticion)

        self.assertEqual(list(qs.values_list('id', flat=True)), [factura.id])

    def test_filtra_por_documento_referencia(self):
        factura = self._documento()
        otra = self._documento()
        nota = self._documento(documento_tipo=self.tipo_nota, documento_referencia=factura)
        self._documento(documento_tipo=self.tipo_nota, documento_referencia=otra)

        ids = self._ids([{'propiedad': 'documento_referencia_id', 'operador': '=', 'valor': factura.id}])
        self.assertEqual(ids, [nota.id])

        ids = self._ids([{'propiedad': 'documento_referencia_id', 'operador': 'is_null', 'valor': True}])
        self.assertEqual(ids, sorted([factura.id, otra.id]))


class DocumentoExcelFormatoTests(TenantTestCase):
    """
    `POST /general/documento/excel/` con `formato_excel`: sin él sale el Excel
    estándar; con una clase que tiene perfil, sus columnas; con una sin perfil,
    el estándar; con algo que no es entero, 400.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test excel documento'
        tenant.celular = '+573000000000'
        tenant.correo = 'excel@test.com'

    def setUp(self):
        self.factory = APIRequestFactory()
        self.tipo = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA VENTA',
            documento_clase=GenDocumentoClase.objects.create(id=100, nombre='Factura venta'),
        )
        GenDocumento.objects.create(documento_tipo=self.tipo, fecha=date(2026, 10, 1), numero=7)

    def _excel(self, body):
        vista = _DocumentoViewSinPermisos.as_view({'post': 'excel'})
        peticion = self.factory.post('/general/documento/excel/', body, format='json')
        force_authenticate(peticion, user=SegUsuario(id=1))
        return vista(peticion)

    def _encabezados(self, body):
        from openpyxl import load_workbook

        respuesta = self._excel(body)
        self.assertEqual(respuesta.status_code, 200)
        ws = load_workbook(io.BytesIO(respuesta.content)).active
        # Arriba va el título del informe (una celda); los encabezados son la primera
        # fila con más de un valor.
        fila = next(f for f in ws.iter_rows(values_only=True) if sum(v is not None for v in f) > 1)
        return list(fila), respuesta

    def test_sin_formato_sale_el_estandar(self):
        from general.serializers.documento_exportar import GenDocumentoExportarSerializer

        encabezados, respuesta = self._encabezados({})

        self.assertEqual(encabezados, [e for _, e in GenDocumentoExportarSerializer.campos_excel])
        self.assertIn('documentos.xlsx', respuesta['Content-Disposition'])

    def test_con_formato_sale_el_perfil_de_la_clase(self):
        from general.serializers.documento_exportar import GenDocumentoVentaExportarSerializer

        encabezados, respuesta = self._encabezados({'formato_excel': 100})

        self.assertEqual(encabezados, [e for _, e in GenDocumentoVentaExportarSerializer.campos_excel])
        self.assertIn('documentos_venta.xlsx', respuesta['Content-Disposition'])

    def test_formato_como_texto_numerico_tambien_sirve(self):
        encabezados, _ = self._encabezados({'formato_excel': '601'})

        self.assertIn('Débito', encabezados)

    def test_clase_sin_perfil_sale_el_estandar(self):
        from general.serializers.documento_exportar import GenDocumentoExportarSerializer

        encabezados, _ = self._encabezados({'formato_excel': 703})

        self.assertEqual(encabezados, [e for _, e in GenDocumentoExportarSerializer.campos_excel])

    def test_formato_invalido_da_400(self):
        for valor in ('venta', True, [100]):
            with self.subTest(valor=valor):
                respuesta = self._excel({'formato_excel': valor})
                self.assertEqual(respuesta.status_code, 400)
                self.assertIn('detail', respuesta.data)

    def test_todos_los_perfiles_se_pueden_exportar(self):
        """Cada ruta de `campos_excel` y cada `select_related_excel` existen en el modelo."""
        from general.serializers.documento_exportar import EXPORTAR_POR_CLASE

        for clase in sorted(EXPORTAR_POR_CLASE):
            with self.subTest(clase=clase):
                encabezados, _ = self._encabezados({'formato_excel': clase})
                self.assertTrue(encabezados)


class SeleccionarReferenciaTests(TenantTestCase):
    """
    `seleccionar-referencia`: las facturas que puede referenciar una nota. Solo
    aprobadas y no anuladas, del contacto y la clase pedidos.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test referencia'
        tenant.celular = '+573000000000'
        tenant.correo = 'referencia@test.com'

    def setUp(self):
        self.tipo_factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA',
            documento_clase=GenDocumentoClase.objects.create(id=100, nombre='Factura venta'),
        )
        self.tipo_compra = GenDocumentoTipo.objects.create(
            id=5, nombre='COMPRA',
            documento_clase=GenDocumentoClase.objects.create(id=300, nombre='Compra'),
        )
        pais = GenPais.objects.create(id=250, nombre='Colombia', codigo='CO')
        estado = GenEstado.objects.create(id=1, nombre='Antioquia', codigo='05', pais=pais)
        ciudad = GenCiudad.objects.create(id=1, nombre='Medellín', codigo='05001', estado=estado)
        identificacion = GenIdentificacion.objects.create(id=6, nombre='NIT', codigo='31')
        tipo_persona = GenTipoPersona.objects.create(id=1, nombre='Natural')
        datos = {
            'ciudad': ciudad, 'identificacion': identificacion, 'tipo_persona': tipo_persona,
            'direccion': 'x', 'telefono': '1', 'correo': 'a@b.com',
        }
        self.cliente = GenContacto.objects.create(
            numero_identificacion='1', nombre_corto='Cliente', **datos,
        )
        self.otro = GenContacto.objects.create(
            numero_identificacion='2', nombre_corto='Otro', **datos,
        )
        self.resolucion = GenResolucion.objects.create(
            numero='18760000001', prefijo='FE', consecutivo_desde=1, consecutivo_hasta=1000,
            fecha_desde=date(2020, 1, 1), fecha_hasta=date(2030, 12, 31),
        )

    def _documento(self, numero, **overrides):
        datos = {
            'documento_tipo': self.tipo_factura,
            'contacto': self.cliente,
            'numero': numero,
            'fecha': date(2026, 10, 1),
            'total': Decimal('100'),
            'pendiente': Decimal('100'),
            'estado_aprobado': True,
        }
        datos.update(overrides)
        return GenDocumento.objects.create(**datos)

    def _get(self, params):
        vista = _DocumentoViewSinPermisos.as_view({'get': 'seleccionar_referencia'})
        return vista(APIRequestFactory().get('/general/documento/seleccionar-referencia/', params))

    def _numeros(self, **params):
        params = {'contacto_id': self.cliente.id, 'documento_clase_id': 100, **params}
        respuesta = self._get(params)
        self.assertEqual(respuesta.status_code, 200)
        return [d['numero'] for d in respuesta.data['results']]

    def test_solo_aprobadas_no_anuladas_del_contacto_y_la_clase(self):
        self._documento(1)
        self._documento(2, estado_aprobado=False)
        self._documento(3, estado_anulado=True)
        self._documento(4, contacto=self.otro)
        self._documento(5, documento_tipo=self.tipo_compra)

        self.assertEqual(self._numeros(), [1])

    def test_filtra_por_clase(self):
        self._documento(1)
        self._documento(5, documento_tipo=self.tipo_compra)

        self.assertEqual(self._numeros(documento_clase_id=300), [5])

    def test_ordena_de_la_mas_reciente_a_la_mas_antigua(self):
        self._documento(1, fecha=date(2026, 9, 1))
        self._documento(2, fecha=date(2026, 10, 1))
        self._documento(3, fecha=date(2026, 10, 1))

        self.assertEqual(self._numeros(), [3, 2, 1])

    def test_con_pendiente(self):
        self._documento(1)
        self._documento(2, pendiente=Decimal('0'))

        self.assertEqual(sorted(self._numeros()), [1, 2])
        self.assertEqual(self._numeros(con_pendiente='true'), [1])

    def test_electronico(self):
        self._documento(1, estado_electronico=True)
        self._documento(2)

        self.assertEqual(self._numeros(electronico='true'), [1])

    def test_search_por_numero_que_comienza(self):
        self._documento(12)
        self._documento(120)
        self._documento(312)

        self.assertEqual(self._numeros(search='12'), [120, 12])

    def test_trae_el_prefijo_de_la_resolucion(self):
        self._documento(1, resolucion=self.resolucion)

        respuesta = self._get({'contacto_id': self.cliente.id, 'documento_clase_id': 100})

        self.assertEqual(respuesta.data['results'][0]['resolucion_prefijo'], 'FE')

    def test_parametros_obligatorios(self):
        for params in ({'documento_clase_id': 100}, {'contacto_id': self.cliente.id},
                       {'contacto_id': 'x', 'documento_clase_id': 100}):
            respuesta = self._get(params)
            self.assertEqual(respuesta.status_code, 400)
            self.assertIn('detail', respuesta.data)

    def test_search_no_numerico_da_400(self):
        respuesta = self._get({
            'contacto_id': self.cliente.id, 'documento_clase_id': 100, 'search': 'abc',
        })

        self.assertEqual(respuesta.status_code, 400)


class CalcularRedondeoTests(TenantTestCase):
    """
    `GenDocumentoDetalle.calcular()` deja todo valor en dinero en centavos; el
    precio unitario y la cantidad conservan sus 6 decimales.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '+573000000000'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.documento = GenDocumento.objects.create(
            documento_tipo=GenDocumentoTipo.objects.create(id=1, nombre='FACTURA'),
            fecha=date(2026, 10, 6),
        )
        self.iva = GenImpuesto.objects.create(
            nombre='IVA', nombre_extendido='IVA 19%', porcentaje=Decimal('19'),
        )

    def _detalle(self, impuesto=None, **datos):
        detalle = GenDocumentoDetalle.objects.create(documento=self.documento, **datos)
        if impuesto:
            GenDocumentoImpuesto.objects.create(
                documento_detalle=detalle, impuesto=impuesto,
                porcentaje=impuesto.porcentaje, porcentaje_base=Decimal('100'),
            )
        detalle.calcular()
        detalle.save()
        detalle.refresh_from_db()
        return detalle

    def test_el_iva_queda_en_centavos(self):
        """11900.18 x 19% = 2261.0342: se guarda 2261.03 y el total cuadra con lo impreso."""
        detalle = self._detalle(
            self.iva, cantidad=Decimal('1'), precio=Decimal('11900.18'),
        )

        self.assertEqual(detalle.impuesto, Decimal('2261.03'))
        self.assertEqual(
            detalle.documentos_impuestos_documento_detalle_rel.get().total, Decimal('2261.03'),
        )
        self.assertEqual(detalle.total, Decimal('14161.21'))

    def test_subtotal_y_descuento_en_centavos_con_la_mitad_hacia_arriba(self):
        detalle = self._detalle(
            cantidad=Decimal('3'), precio=Decimal('10.041667'),
            porcentaje_descuento=Decimal('10'),
        )

        # 3 x 10.041667 = 30.125001 → 30.13; 10% de 30.13 = 3.013 → 3.01.
        self.assertEqual(detalle.subtotal, Decimal('30.13'))
        self.assertEqual(detalle.descuento, Decimal('3.01'))
        self.assertEqual(detalle.total, Decimal('27.12'))
        # El precio unitario no se toca.
        self.assertEqual(detalle.precio, Decimal('10.041667'))

    def test_el_total_del_documento_es_la_suma_de_las_lineas_redondeadas(self):
        for _ in range(3):
            self._detalle(self.iva, cantidad=Decimal('1'), precio=Decimal('11900.18'))

        self.documento.recalcular_totales()

        self.assertEqual(self.documento.impuesto, Decimal('6783.09'))
        self.assertEqual(self.documento.total, Decimal('42483.63'))

    def test_la_base_del_documento_no_incluye_lineas_sin_impuesto(self):
        gravada = self._detalle(self.iva, cantidad=Decimal('1'), precio=Decimal('150000'))
        exenta = self._detalle(cantidad=Decimal('1'), precio=Decimal('340000'))

        self.documento.recalcular_totales()

        self.assertEqual(gravada.base_impuesto, Decimal('150000'))
        self.assertEqual(exenta.base_impuesto, Decimal('0'))
        self.assertEqual(self.documento.base_impuesto, Decimal('150000'))
        self.assertEqual(self.documento.subtotal, Decimal('490000'))
        self.assertEqual(self.documento.total, Decimal('518500'))

    def test_la_base_es_la_mayor_de_los_impuestos_y_no_cuenta_retenciones(self):
        """AIU grava el 10% del valor; la retención, sobre el total, no es base de impuesto."""
        retencion = GenImpuesto.objects.create(
            nombre='RTF', nombre_extendido='RTF 4%', porcentaje=Decimal('4'), operacion=-1,
        )
        detalle = self._detalle(retencion, cantidad=Decimal('1'), precio=Decimal('1000'))
        self.assertEqual(detalle.base_impuesto, Decimal('0'))

        for porcentaje_base, esperada in ((Decimal('10'), Decimal('100')), (Decimal('100'), Decimal('1000'))):
            GenDocumentoImpuesto.objects.create(
                documento_detalle=detalle, impuesto=self.iva,
                porcentaje=self.iva.porcentaje, porcentaje_base=porcentaje_base,
            )
            detalle.calcular()
            self.assertEqual(detalle.base_impuesto, esperada)

    def test_la_linea_contable_redondea_el_precio_digitado(self):
        detalle = self._detalle(tipo_registro='C', precio=Decimal('100.555'))

        self.assertEqual(detalle.precio, Decimal('100.56'))
        self.assertEqual(detalle.total, Decimal('0'))


class EfectosAprobarTests(TenantTestCase):
    """
    Lo que aprobar deja escrito además del estado. Cada efecto tiene su contraparte
    en `desaprobar`: un ciclo aprobar/desaprobar tiene que dejar los saldos como
    estaban, o el documento arrastra cartera y unidades que ya no corresponden.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '+573000000000'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.clase_factura = GenDocumentoClase.objects.create(id=100, nombre='Factura venta')
        self.clase_nota = GenDocumentoClase.objects.create(id=101, nombre='Nota credito venta')
        self.clase_pedido = GenDocumentoClase.objects.create(id=106, nombre='Pedido cliente')
        self.tipo_factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', venta=True, documento_clase=self.clase_factura,
        )
        self.item = GenItem.objects.create(nombre='Item')

    def _documento(self, tipo=None, **overrides):
        return GenDocumento.objects.create(
            documento_tipo=tipo or self.tipo_factura, fecha=date(2026, 1, 15), **overrides,
        )

    def _detalle(self, documento, **overrides):
        datos = {'documento': documento, 'item': self.item, 'cantidad': Decimal('1'),
                 'precio': Decimal('100')}
        datos.update(overrides)
        detalle = GenDocumentoDetalle.objects.create(**datos)
        detalle.calcular()
        detalle.save()
        return detalle

    # ---- cartera ----

    def test_aprobar_deja_el_documento_con_saldo(self):
        documento = self._documento(total=Decimal('1000'), pago=Decimal('300'))
        self._detalle(documento)

        aprobado = documento_servicio.aprobar(documento.id)

        self.assertEqual(aprobado.pendiente, Decimal('700'))

    def test_desaprobar_le_quita_el_saldo(self):
        documento = self._documento(total=Decimal('1000'))
        self._detalle(documento)
        documento_servicio.aprobar(documento.id)

        desaprobado = documento_servicio.desaprobar(documento.id)

        self.assertEqual(desaprobado.pendiente, Decimal('0'))

    def test_una_clase_sin_cartera_no_queda_con_saldo(self):
        """Un pedido no se cobra: no tiene por qué aparecer en cartera."""
        tipo = GenDocumentoTipo.objects.create(
            id=26, nombre='PEDIDO CLIENTE', documento_clase=self.clase_pedido,
        )
        documento = self._documento(tipo=tipo, total=Decimal('1000'))
        self._detalle(documento)

        aprobado = documento_servicio.aprobar(documento.id)

        self.assertEqual(aprobado.pendiente, Decimal('0'))

    # ---- cuenta desde la forma de pago ----

    def test_una_compra_toma_la_cuenta_de_la_forma_de_pago(self):
        cuenta = ConCuenta.objects.create(codigo='110505', nombre='Caja', permite_movimiento=True)
        forma_pago = GenFormaPago.objects.create(nombre='Efectivo', cuenta=cuenta)
        tipo = GenDocumentoTipo.objects.create(
            id=5, nombre='COMPRA', compra=True,
            documento_clase=GenDocumentoClase.objects.create(id=300, nombre='Compra'),
        )
        documento = self._documento(tipo=tipo, forma_pago=forma_pago)
        self._detalle(documento)

        aprobado = documento_servicio.aprobar(documento.id)

        self.assertEqual(aprobado.cuenta_id, cuenta.id)

    # ---- cantidades afectadas ----

    def test_aprobar_mueve_las_cantidades_del_detalle_afectado(self):
        pedido = self._documento()
        afectado = self._detalle(pedido, cantidad=Decimal('10'), precio=Decimal('100'))
        afectado.cantidad_pendiente = Decimal('10')
        afectado.save(update_fields=['cantidad_pendiente'])

        documento = self._documento()
        self._detalle(documento, cantidad=Decimal('4'), precio=Decimal('0'),
                      documento_detalle_afectado=afectado)

        documento_servicio.aprobar(documento.id)

        afectado.refresh_from_db()
        self.assertEqual(afectado.cantidad_afectada, Decimal('4'))
        self.assertEqual(afectado.cantidad_pendiente, Decimal('6'))

    def test_desaprobar_devuelve_las_cantidades(self):
        pedido = self._documento()
        afectado = self._detalle(pedido, cantidad=Decimal('10'), precio=Decimal('100'))
        afectado.cantidad_pendiente = Decimal('10')
        afectado.save(update_fields=['cantidad_pendiente'])

        documento = self._documento()
        self._detalle(documento, cantidad=Decimal('4'), precio=Decimal('0'),
                      documento_detalle_afectado=afectado)
        documento_servicio.aprobar(documento.id)

        documento_servicio.desaprobar(documento.id)

        afectado.refresh_from_db()
        self.assertEqual(afectado.cantidad_afectada, Decimal('0'))
        self.assertEqual(afectado.cantidad_pendiente, Decimal('10'))

    # ---- nota crédito ----

    def _factura_aprobada(self, total):
        factura = self._documento(total=Decimal(total))
        self._detalle(factura)
        return documento_servicio.aprobar(factura.id)

    def _nota_credito(self, factura, total):
        tipo = GenDocumentoTipo.objects.create(
            id=2, nombre='NOTA CRÉDITO DE VENTA', documento_clase=self.clase_nota,
        )
        nota = self._documento(
            tipo=tipo, documento_referencia=factura, total=Decimal(total),
        )
        # Sin detalles no se aprueba; el total que cuenta acá es el del encabezado.
        self._detalle(nota)
        return nota

    def test_una_nota_credito_descarga_la_factura(self):
        factura = self._factura_aprobada('1000')
        nota = self._nota_credito(factura, '400')

        documento_servicio.aprobar(nota.id)

        factura.refresh_from_db()
        self.assertEqual(factura.afectado, Decimal('400'))
        self.assertEqual(factura.pendiente, Decimal('600'))

    def test_la_nota_credito_queda_sin_saldo_propio(self):
        """Su clase lleva cartera, pero lo que deja pendiente lo descarga ella misma."""
        factura = self._factura_aprobada('1000')
        nota = self._nota_credito(factura, '400')

        aprobada = documento_servicio.aprobar(nota.id)

        self.assertEqual(aprobada.afectado, Decimal('400'))
        self.assertEqual(aprobada.pendiente, Decimal('0'))

    def _documento_soporte_y_nota_ajuste(self, total_soporte, total_nota):
        tipo_soporte = GenDocumentoTipo.objects.create(
            id=11, nombre='DOCUMENTO SOPORTE', compra=True,
            documento_clase=GenDocumentoClase.objects.create(id=303, nombre='Documento soporte'),
        )
        tipo_ajuste = GenDocumentoTipo.objects.create(
            id=12, nombre='NOTA AJUSTE', compra=True,
            documento_clase=GenDocumentoClase.objects.create(id=304, nombre='Nota ajuste'),
        )
        soporte = self._documento(tipo=tipo_soporte, total=Decimal(total_soporte))
        self._detalle(soporte)
        soporte = documento_servicio.aprobar(soporte.id)
        nota = self._documento(
            tipo=tipo_ajuste, documento_referencia=soporte, total=Decimal(total_nota),
        )
        self._detalle(nota)
        return soporte, nota

    def test_una_nota_de_ajuste_descarga_el_documento_soporte(self):
        soporte, nota = self._documento_soporte_y_nota_ajuste('1000', '400')

        aprobada = documento_servicio.aprobar(nota.id)

        soporte.refresh_from_db()
        self.assertEqual((soporte.afectado, soporte.pendiente), (Decimal('400'), Decimal('600')))
        self.assertEqual((aprobada.afectado, aprobada.pendiente), (Decimal('400'), Decimal('0')))

    def test_una_nota_de_ajuste_no_devuelve_mas_del_total(self):
        _, nota = self._documento_soporte_y_nota_ajuste('1000', '1500')

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(nota.id)

        self.assertIn('ya tiene notas por 0.00 y esta es por 1,500.00', str(caso.exception))

    def test_desaprobar_la_nota_de_ajuste_devuelve_el_saldo_al_soporte(self):
        soporte, nota = self._documento_soporte_y_nota_ajuste('1000', '400')
        documento_servicio.aprobar(nota.id)

        documento_servicio.desaprobar(nota.id)

        soporte.refresh_from_db()
        self.assertEqual((soporte.afectado, soporte.pendiente), (Decimal('0'), Decimal('1000')))

    def test_anular_la_nota_de_ajuste_devuelve_el_saldo_al_soporte(self):
        soporte, nota = self._documento_soporte_y_nota_ajuste('1000', '400')
        documento_servicio.aprobar(nota.id)

        documento_servicio.anular(nota.id)

        soporte.refresh_from_db()
        self.assertEqual((soporte.afectado, soporte.pendiente), (Decimal('0'), Decimal('1000')))

    def test_una_nota_de_ajuste_no_afecta_una_factura(self):
        factura = self._factura_aprobada('1000')
        _, nota = self._documento_soporte_y_nota_ajuste('1000', '400')
        GenDocumento.objects.filter(pk=nota.pk).update(documento_referencia=factura)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(nota.id)

        self.assertIn('no puede afectar el documento referencia', str(caso.exception))

    def test_una_nota_credito_de_compra_no_afecta_un_documento_soporte(self):
        soporte, _ = self._documento_soporte_y_nota_ajuste('1000', '400')
        tipo_nota_compra = GenDocumentoTipo.objects.create(
            id=6, nombre='NOTA CREDITO COMPRA', compra=True,
            documento_clase=GenDocumentoClase.objects.create(id=301, nombre='Nota credito compra'),
        )
        nota = self._documento(
            tipo=tipo_nota_compra, documento_referencia=soporte, total=Decimal('400'),
        )
        self._detalle(nota)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(nota.id)

        self.assertIn('no puede afectar el documento referencia', str(caso.exception))

    def test_desaprobar_la_nota_devuelve_el_saldo_a_la_factura(self):
        factura = self._factura_aprobada('1000')
        nota = self._nota_credito(factura, '400')
        documento_servicio.aprobar(nota.id)

        documento_servicio.desaprobar(nota.id)

        factura.refresh_from_db()
        self.assertEqual(factura.afectado, Decimal('0'))
        self.assertEqual(factura.pendiente, Decimal('1000'))

    # ---- guardas de desaprobar ----

    def test_un_documento_anulado_no_se_desaprueba(self):
        documento = self._documento(total=Decimal('1000'))
        self._detalle(documento)
        documento_servicio.aprobar(documento.id)
        GenDocumento.objects.filter(pk=documento.pk).update(estado_anulado=True)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.desaprobar(documento.id)

        self.assertIn('anulado', str(caso.exception))

    def test_una_clase_que_no_admite_desaprobacion_se_rechaza(self):
        tipo = GenDocumentoTipo.objects.create(
            id=35, nombre='PEDIDO SERVICIO',
            documento_clase=GenDocumentoClase.objects.create(id=110, nombre='Pedido servicio'),
        )
        documento = self._documento(tipo=tipo)
        self._detalle(documento)
        documento_servicio.aprobar(documento.id)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.desaprobar(documento.id)

        self.assertIn('no permite desaprobación', str(caso.exception))
        documento.refresh_from_db()
        self.assertTrue(documento.estado_aprobado)

    def _pedido_aprobado(self):
        tipo = GenDocumentoTipo.objects.create(
            id=26, nombre='PEDIDO CLIENTE', venta=True, documento_clase=self.clase_pedido,
        )
        pedido = self._documento(tipo=tipo)
        detalle = self._detalle(pedido, cantidad=Decimal('10'), cantidad_pendiente=Decimal('10'))
        documento_servicio.aprobar(pedido.id)
        return pedido, detalle

    def test_un_pedido_cliente_se_desaprueba(self):
        pedido, _ = self._pedido_aprobado()
        pedido.refresh_from_db()
        numero = pedido.numero

        documento_servicio.desaprobar(pedido.id)

        pedido.refresh_from_db()
        self.assertFalse(pedido.estado_aprobado)
        self.assertEqual(pedido.numero, numero)

    def test_un_pedido_cliente_cruzado_no_se_desaprueba(self):
        """Primero se deshace la factura o la remisión que lo cruzó."""
        pedido, detalle = self._pedido_aprobado()
        factura = self._documento()
        self._detalle(factura, cantidad=Decimal('4'), documento_detalle_afectado=detalle)
        documento_servicio.aprobar(factura.id)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.desaprobar(pedido.id)
        self.assertIn(f'afectado por el documento {factura.id}', str(caso.exception))

        documento_servicio.desaprobar(factura.id)
        documento_servicio.desaprobar(pedido.id)
        pedido.refresh_from_db()
        self.assertFalse(pedido.estado_aprobado)

    def test_una_nota_credito_mayor_al_total_no_se_aprueba(self):
        """Las notas juntas no pueden superar el total del referenciado."""
        factura = self._factura_aprobada('1000')
        nota = self._nota_credito(factura, '1500')

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(nota.id)

        self.assertIn('ya tiene notas por 0.00 y esta es por 1,500.00', str(caso.exception))
        factura.refresh_from_db()
        self.assertEqual(factura.pendiente, Decimal('1000'))


class InventarioAprobarTests(TenantTestCase):
    """
    Aprobar mueve dos saldos en paralelo: `InvExistencia` por almacén y los
    acumulados del item. `cantidad_operada` ya trae el signo del movimiento.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '+573000000000'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.clase = GenDocumentoClase.objects.create(id=500, nombre='Entrada')
        self.tipo_entrada = GenDocumentoTipo.objects.create(
            id=9, nombre='ENTRADA ALMACEN', inventario=True, documento_clase=self.clase,
        )
        self.tipo_salida = GenDocumentoTipo.objects.create(
            id=10, nombre='SALIDA ALMACEN', inventario=True, documento_clase=self.clase,
        )
        self.almacen = InvAlmacen.objects.create(nombre='Principal')
        self.item = GenItem.objects.create(nombre='Item', negativo=False)

    def _documento(self, tipo):
        return GenDocumento.objects.create(documento_tipo=tipo, fecha=date(2026, 1, 15))

    def _detalle(self, documento, cantidad_operada, **overrides):
        datos = {
            'documento': documento, 'item': self.item, 'almacen': self.almacen,
            'cantidad': abs(Decimal(cantidad_operada)),
            'cantidad_operada': Decimal(cantidad_operada),
            'precio': Decimal('100'),
            'operacion_inventario': 1 if Decimal(cantidad_operada) > 0 else -1,
        }
        datos.update(overrides)
        return GenDocumentoDetalle.objects.create(**datos)

    def _saldo(self):
        return InvExistencia.objects.get(item=self.item, almacen=self.almacen)

    def test_una_entrada_crea_el_saldo(self):
        documento = self._documento(self.tipo_entrada)
        self._detalle(documento, '10')

        documento_servicio.aprobar(documento.id)

        saldo = self._saldo()
        self.assertEqual(saldo.existencia, Decimal('10'))
        self.assertEqual(saldo.disponible, Decimal('10'))
        self.item.refresh_from_db()
        self.assertEqual(self.item.existencia, Decimal('10'))

    def test_desaprobar_devuelve_el_saldo(self):
        documento = self._documento(self.tipo_entrada)
        self._detalle(documento, '10')
        documento_servicio.aprobar(documento.id)

        documento_servicio.desaprobar(documento.id)

        self.assertEqual(self._saldo().existencia, Decimal('0'))
        self.item.refresh_from_db()
        self.assertEqual(self.item.existencia, Decimal('0'))

    def test_una_salida_baja_el_saldo(self):
        entrada = self._documento(self.tipo_entrada)
        self._detalle(entrada, '10')
        documento_servicio.aprobar(entrada.id)

        salida = self._documento(self.tipo_salida)
        self._detalle(salida, '-4')
        documento_servicio.aprobar(salida.id)

        self.assertEqual(self._saldo().existencia, Decimal('6'))

    def test_no_se_saca_mas_de_lo_que_hay(self):
        entrada = self._documento(self.tipo_entrada)
        self._detalle(entrada, '10')
        documento_servicio.aprobar(entrada.id)

        salida = self._documento(self.tipo_salida)
        self._detalle(salida, '-15')

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(salida.id)

        self.assertIn('supera la cantidad existente', str(caso.exception))
        self.assertEqual(self._saldo().existencia, Decimal('10'))

    def test_un_item_sin_existencias_no_se_saca(self):
        salida = self._documento(self.tipo_salida)
        self._detalle(salida, '-1')

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(salida.id)

        self.assertIn('no tiene existencias', str(caso.exception))

    def _remision_aprobable(self, item):
        from general.servicios.documento_detalle import crear_detalle

        tipo = GenDocumentoTipo.objects.create(
            id=29, nombre='REMISION', operacion_remision=-1, documento_clase=self.clase,
        )
        documento = self._documento(tipo)
        detalle = crear_detalle(documento, {
            'tipo_registro': 'I', 'item': item, 'almacen': self.almacen,
            'cantidad': Decimal('1'), 'precio': Decimal('100'),
        })
        return documento, detalle

    def test_la_remision_de_un_servicio_se_aprueba_sin_mover_saldos(self):
        servicio = GenItem.objects.create(nombre='Instalación', servicio=True, inventario=False)
        documento, detalle = self._remision_aprobable(servicio)

        documento_servicio.aprobar(documento.id)
        self.assertEqual(detalle.operacion_remision, 0)
        self.assertFalse(InvExistencia.objects.filter(item=servicio).exists())

        documento_servicio.desaprobar(documento.id)
        servicio.refresh_from_db()
        self.assertEqual(servicio.disponible, Decimal('0'))

    def test_la_remision_de_un_producto_sin_existencias_no_se_aprueba(self):
        producto = GenItem.objects.create(nombre='Martillo', inventario=True)
        documento, _ = self._remision_aprobable(producto)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(documento.id)

        self.assertIn('no tiene existencias', str(caso.exception))

    def test_un_item_que_admite_negativos_se_salta_la_validacion(self):
        self.item.negativo = True
        self.item.save(update_fields=['negativo'])
        salida = self._documento(self.tipo_salida)
        self._detalle(salida, '-5')

        documento_servicio.aprobar(salida.id)

        self.assertEqual(self._saldo().existencia, Decimal('-5'))

    def test_varias_lineas_del_mismo_item_se_suman_para_validar(self):
        """Cada línea cabe por separado, pero juntas no."""
        entrada = self._documento(self.tipo_entrada)
        self._detalle(entrada, '10')
        documento_servicio.aprobar(entrada.id)

        salida = self._documento(self.tipo_salida)
        self._detalle(salida, '-6')
        self._detalle(salida, '-6')

        with self.assertRaises(ValidationError):
            documento_servicio.aprobar(salida.id)

    def test_la_entrada_promedia_el_costo(self):
        primera = self._documento(self.tipo_entrada)
        self._detalle(primera, '10', precio=Decimal('100'))
        documento_servicio.aprobar(primera.id)

        segunda = self._documento(self.tipo_entrada)
        self._detalle(segunda, '10', precio=Decimal('200'))
        documento_servicio.aprobar(segunda.id)

        self.item.refresh_from_db()
        # (10 x 100 + 10 x 200) / 20
        self.assertEqual(self.item.costo_promedio, Decimal('150'))
        self.assertEqual(self.item.costo_total, Decimal('3000'))

    def test_la_salida_congela_el_costo_en_el_detalle(self):
        entrada = self._documento(self.tipo_entrada)
        self._detalle(entrada, '10', precio=Decimal('100'))
        documento_servicio.aprobar(entrada.id)

        salida = self._documento(self.tipo_salida)
        detalle = self._detalle(salida, '-2')
        documento_servicio.aprobar(salida.id)

        detalle.refresh_from_db()
        self.assertEqual(detalle.costo, Decimal('100'))

    def test_desaprobar_no_recalcula_el_costo_promedio(self):
        """
        El promedio ponderado no tiene inversa si hubo movimientos en el medio, así
        que revertir devuelve las cantidades y deja el costo donde quedó. Es una
        limitación conocida: el costo se corrige con un ajuste, no desaprobando.
        """
        entrada = self._documento(self.tipo_entrada)
        self._detalle(entrada, '10', precio=Decimal('100'))
        documento_servicio.aprobar(entrada.id)

        documento_servicio.desaprobar(entrada.id)

        self.item.refresh_from_db()
        self.assertEqual(self.item.existencia, Decimal('0'))
        self.assertEqual(self.item.costo_promedio, Decimal('100'))

    def test_desaprobar_no_vuelve_a_congelar_el_costo_del_detalle(self):
        entrada = self._documento(self.tipo_entrada)
        self._detalle(entrada, '10', precio=Decimal('100'))
        documento_servicio.aprobar(entrada.id)
        salida = self._documento(self.tipo_salida)
        detalle = self._detalle(salida, '-2')
        documento_servicio.aprobar(salida.id)

        documento_servicio.desaprobar(salida.id)

        detalle.refresh_from_db()
        self.assertEqual(detalle.costo, Decimal('100'))

    def test_no_se_desaprueba_una_entrada_cuya_mercancia_ya_salio(self):
        """
        El riesgo al desaprobar es el opuesto al de aprobar: deshacer una entrada
        saca mercancía, y si ya se vendió el saldo queda en rojo.
        """
        entrada = self._documento(self.tipo_entrada)
        self._detalle(entrada, '10')
        documento_servicio.aprobar(entrada.id)
        salida = self._documento(self.tipo_salida)
        self._detalle(salida, '-8')
        documento_servicio.aprobar(salida.id)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.desaprobar(entrada.id)

        self.assertIn('supera la cantidad existente', str(caso.exception))
        self.assertEqual(self._saldo().existencia, Decimal('2'))
        entrada.refresh_from_db()
        self.assertTrue(entrada.estado_aprobado)

    def test_desaprobar_una_salida_siempre_cabe(self):
        """Revertir una salida devuelve mercancía: nunca puede dejar el saldo en rojo."""
        entrada = self._documento(self.tipo_entrada)
        self._detalle(entrada, '10')
        documento_servicio.aprobar(entrada.id)
        salida = self._documento(self.tipo_salida)
        self._detalle(salida, '-8')
        documento_servicio.aprobar(salida.id)

        documento_servicio.desaprobar(salida.id)

        self.assertEqual(self._saldo().existencia, Decimal('10'))

    def test_un_detalle_que_no_mueve_inventario_no_necesita_almacen(self):
        """Una factura de servicios no mueve saldos aunque tenga item."""
        documento = self._documento(self.tipo_entrada)
        self._detalle(documento, '10', almacen=None, operacion_inventario=0)

        documento_servicio.aprobar(documento.id)

        self.assertFalse(InvExistencia.objects.exists())

    def test_un_detalle_que_mueve_inventario_sin_almacen_no_se_aprueba(self):
        """Quedaría aprobado sin que la cantidad entrara ni saliera de ningún saldo."""
        documento = self._documento(self.tipo_entrada)
        detalle = self._detalle(documento, '10', almacen=None)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(documento.id)

        self.assertIn(
            f'Hay detalles que mueven inventario y no tienen almacén: {detalle.id}.',
            str(caso.exception),
        )
        documento.refresh_from_db()
        self.assertFalse(documento.estado_aprobado)
        self.assertFalse(InvExistencia.objects.exists())


class AnularTests(TenantTestCase):
    """
    Anular revierte lo mismo que `desaprobar` y además deja el documento en cero.
    Lo que se cuida es que no quede nada colgando: ni saldos en otros documentos,
    ni inventario, ni valores en el propio documento.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '+573000000000'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.tipo_factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', venta=True,
            documento_clase=GenDocumentoClase.objects.create(id=100, nombre='Factura venta'),
        )
        clase_inventario = GenDocumentoClase.objects.create(id=500, nombre='Entrada')
        self.tipo_entrada = GenDocumentoTipo.objects.create(
            id=9, nombre='ENTRADA ALMACEN', inventario=True, documento_clase=clase_inventario,
        )
        self.tipo_salida = GenDocumentoTipo.objects.create(
            id=10, nombre='SALIDA ALMACEN', inventario=True, documento_clase=clase_inventario,
        )
        self.almacen = InvAlmacen.objects.create(nombre='Principal')
        self.item = GenItem.objects.create(nombre='Item', negativo=False)

    def _documento(self, tipo=None, **overrides):
        return GenDocumento.objects.create(
            documento_tipo=tipo or self.tipo_factura, fecha=date(2026, 1, 15), **overrides,
        )

    def _detalle(self, documento, **overrides):
        datos = {'documento': documento, 'item': self.item, 'cantidad': Decimal('1'),
                 'precio': Decimal('100')}
        datos.update(overrides)
        detalle = GenDocumentoDetalle.objects.create(**datos)
        detalle.calcular()
        detalle.save()
        return detalle

    def _factura_aprobada(self, total='1000'):
        factura = self._documento(total=Decimal(total))
        self._detalle(factura)
        return documento_servicio.aprobar(factura.id)

    # ---- el propio documento ----

    def test_anular_deja_el_documento_en_cero(self):
        factura = self._documento(total=Decimal('1190'), subtotal=Decimal('1000'),
                                  impuesto=Decimal('190'))
        detalle = self._detalle(factura, cantidad=Decimal('10'), precio=Decimal('100'))
        impuesto = GenDocumentoImpuesto.objects.create(
            documento_detalle=detalle, porcentaje=Decimal('19'),
            impuesto=GenImpuesto.objects.create(
                nombre='IVA', nombre_extendido='IVA 19%', porcentaje=Decimal('19'),
            ),
        )
        detalle.calcular()
        detalle.save()
        impuesto.refresh_from_db()
        self.assertEqual(impuesto.total, Decimal('190'))
        documento_servicio.aprobar(factura.id)

        anulado = documento_servicio.anular(factura.id)

        anulado.refresh_from_db()
        self.assertTrue(anulado.estado_anulado)
        self.assertEqual(anulado.total, Decimal('0'))
        self.assertEqual(anulado.subtotal, Decimal('0'))
        self.assertEqual(anulado.impuesto, Decimal('0'))
        self.assertEqual(anulado.pendiente, Decimal('0'))
        detalle.refresh_from_db()
        self.assertEqual(detalle.cantidad, Decimal('0'))
        self.assertEqual(detalle.total, Decimal('0'))
        self.assertEqual(detalle.pendiente, Decimal('0'))
        impuesto.refresh_from_db()
        self.assertEqual(impuesto.base, Decimal('0'))
        self.assertEqual(impuesto.total, Decimal('0'))

    def test_anular_deja_en_cero_debito_credito_y_lo_de_nomina(self):
        """
        `debito`/`credito` los suma `recalcular_totales` de las líneas, y anular las
        pone en cero con `update()`, que no lo dispara: hay que ponerlos a mano
        (egreso 141 de demo). Igual las provisiones y bases de una nómina.
        """
        documento = self._documento(
            estado_aprobado=True, debito=Decimal('952548'), credito=Decimal('952548'),
            cantidad_total=Decimal('3'), base_prestacion_vacacion=Decimal('900000'),
            provision_cesantia=Decimal('85345'), provision_interes=Decimal('10241'),
            provision_prima=Decimal('85345'), provision_vacacion=Decimal('37530'),
        )

        documento_servicio.anular(documento.id)

        documento.refresh_from_db()
        for campo in (
            'debito', 'credito', 'cantidad_total', 'base_prestacion_vacacion',
            'provision_cesantia', 'provision_interes', 'provision_prima', 'provision_vacacion',
        ):
            with self.subTest(campo=campo):
                self.assertEqual(getattr(documento, campo), Decimal('0'))

    def test_anular_conserva_el_numero_y_el_aprobado(self):
        """El consecutivo ya se gastó: el documento sigue existiendo, sin valor."""
        factura = self._factura_aprobada()

        documento_servicio.anular(factura.id)

        anulado = GenDocumento.objects.get(pk=factura.pk)
        self.assertEqual(anulado.numero, factura.numero)
        self.assertTrue(anulado.estado_aprobado)

    # ---- guardas ----

    def test_un_documento_inexistente_no_se_encuentra(self):
        with self.assertRaises(NotFound):
            documento_servicio.anular(999999)

    def test_un_documento_sin_aprobar_no_se_anula(self):
        documento = self._documento()

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.anular(documento.id)

        self.assertIn('no está aprobado', str(caso.exception))

    def test_un_documento_no_se_anula_dos_veces(self):
        factura = self._factura_aprobada()
        documento_servicio.anular(factura.id)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.anular(factura.id)

        self.assertIn('ya está anulado', str(caso.exception))

    def test_un_documento_contabilizado_no_se_anula(self):
        """Sus movimientos seguirían en el mayor con el documento en cero."""
        factura = self._factura_aprobada()
        GenDocumento.objects.filter(pk=factura.pk).update(estado_contabilizado=True)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.anular(factura.id)

        self.assertIn('contabilizado', str(caso.exception))
        factura.refresh_from_db()
        self.assertFalse(factura.estado_anulado)
        self.assertEqual(factura.total, Decimal('1000'))

    def test_un_documento_enviado_electronicamente_no_se_anula(self):
        factura = self._factura_aprobada()
        GenDocumento.objects.filter(pk=factura.pk).update(estado_electronico_enviado=True)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.anular(factura.id)

        self.assertIn('enviado electrónicamente', str(caso.exception))

    # ---- afectaciones ----

    def _pago(self, factura, valor):
        tipo, _ = GenDocumentoTipo.objects.get_or_create(id=4, defaults={
            'nombre': 'PAGO',
            'documento_clase': GenDocumentoClase.objects.create(id=200, nombre='Pago'),
        })
        pago = self._documento(tipo=tipo)
        self._detalle(pago, precio=Decimal(valor), documento_afectado=factura)
        return pago

    def test_anular_un_pago_devuelve_el_saldo_a_la_factura(self):
        factura = self._factura_aprobada('1000')
        pago = self._pago(factura, '400')
        documento_servicio.aprobar(pago.id)

        documento_servicio.anular(pago.id)

        factura.refresh_from_db()
        self.assertEqual(factura.afectado, Decimal('0'))
        self.assertEqual(factura.pendiente, Decimal('1000'))

    def test_una_factura_con_un_pago_vigente_no_se_anula(self):
        factura = self._factura_aprobada('1000')
        pago = self._pago(factura, '400')
        documento_servicio.aprobar(pago.id)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.anular(factura.id)

        self.assertIn(f'afectado por el documento {pago.id}', str(caso.exception))
        factura.refresh_from_db()
        self.assertFalse(factura.estado_anulado)
        self.assertEqual(factura.pendiente, Decimal('600'))

    def test_una_factura_cuyo_pago_ya_se_anulo_si_se_anula(self):
        """El pago anulado ya devolvió lo que afectaba: no retiene a la factura."""
        factura = self._factura_aprobada('1000')
        pago = self._pago(factura, '400')
        documento_servicio.aprobar(pago.id)
        documento_servicio.anular(pago.id)

        anulada = documento_servicio.anular(factura.id)

        self.assertTrue(anulada.estado_anulado)

    def test_un_documento_con_detalles_afectados_no_se_anula(self):
        """El cruce puede ir contra un detalle y no contra el documento entero."""
        pedido = self._documento(total=Decimal('1000'))
        afectado = self._detalle(pedido, cantidad=Decimal('10'), precio=Decimal('100'))
        documento_servicio.aprobar(pedido.id)
        documento = self._documento()
        self._detalle(documento, cantidad=Decimal('4'), precio=Decimal('0'),
                      documento_detalle_afectado=afectado)
        documento_servicio.aprobar(documento.id)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.anular(pedido.id)

        self.assertIn(f'afectado por el documento {documento.id}', str(caso.exception))

    # ---- nota crédito ----

    def _nota_credito(self, factura, total):
        tipo = GenDocumentoTipo.objects.create(
            id=2, nombre='NOTA CRÉDITO DE VENTA',
            documento_clase=GenDocumentoClase.objects.create(id=101, nombre='Nota credito venta'),
        )
        nota = self._documento(tipo=tipo, documento_referencia=factura, total=Decimal(total))
        # Sin detalles no se aprueba; el total que cuenta acá es el del encabezado.
        self._detalle(nota)
        return nota

    def test_anular_la_nota_credito_devuelve_el_saldo_a_la_factura(self):
        """
        La nota queda con `afectado` propio al aprobarse; eso no es que otro
        documento la afecte y no puede impedir anularla.
        """
        factura = self._factura_aprobada('1000')
        nota = self._nota_credito(factura, '400')
        documento_servicio.aprobar(nota.id)

        anulada = documento_servicio.anular(nota.id)

        self.assertEqual(anulada.afectado, Decimal('0'))
        factura.refresh_from_db()
        self.assertEqual(factura.afectado, Decimal('0'))
        self.assertEqual(factura.pendiente, Decimal('1000'))

    def test_una_factura_con_nota_credito_vigente_no_se_anula(self):
        factura = self._factura_aprobada('1000')
        nota = self._nota_credito(factura, '400')
        documento_servicio.aprobar(nota.id)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.anular(factura.id)

        self.assertIn(f'afectado por el documento {nota.id}', str(caso.exception))

    # ---- inventario ----

    def _movimiento(self, tipo, cantidad_operada):
        cantidad = Decimal(cantidad_operada)
        documento = self._documento(tipo=tipo)
        self._detalle(
            documento, almacen=self.almacen, cantidad=abs(cantidad),
            cantidad_operada=cantidad, operacion_inventario=1 if cantidad > 0 else -1,
        )
        return documento

    def _saldo(self):
        return InvExistencia.objects.get(item=self.item, almacen=self.almacen)

    def test_anular_una_entrada_devuelve_el_saldo(self):
        entrada = self._movimiento(self.tipo_entrada, '10')
        documento_servicio.aprobar(entrada.id)

        documento_servicio.anular(entrada.id)

        self.assertEqual(self._saldo().existencia, Decimal('0'))
        self.assertEqual(self._saldo().disponible, Decimal('0'))
        self.item.refresh_from_db()
        self.assertEqual(self.item.existencia, Decimal('0'))
        detalle = entrada.documentos_detalles_documento_rel.get()
        self.assertEqual(detalle.cantidad_operada, Decimal('0'))
        self.assertEqual(detalle.operacion_inventario, 0)

    def test_no_se_anula_una_entrada_cuya_mercancia_ya_salio(self):
        entrada = self._movimiento(self.tipo_entrada, '10')
        documento_servicio.aprobar(entrada.id)
        salida = self._movimiento(self.tipo_salida, '-8')
        documento_servicio.aprobar(salida.id)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.anular(entrada.id)

        self.assertIn('supera la cantidad existente', str(caso.exception))
        self.assertEqual(self._saldo().existencia, Decimal('2'))
        entrada.refresh_from_db()
        self.assertFalse(entrada.estado_anulado)


class TipoRegistroContableCoherenteTests(SimpleTestCase):
    """
    Son dos mapas: `PERFIL_POR_TIPO` dice qué tipos usan el perfil contable y
    `TIPO_REGISTRO_POR_TIPO` con qué marca se guarda cada uno. Nada obliga a que
    coincidan, y si se separan el tipo que falte revienta con KeyError —un 500—
    en vez de un error de importación.

    La exigencia es en un solo sentido. `TIPO_REGISTRO_POR_TIPO` puede tener
    entradas de más —23 y 25 siguen ahí aunque hoy no estén habilitados en
    `PERFIL_POR_TIPO`— y eso no rompe nada: es lo que evita que habilitarlos
    mañana los guarde con la marca equivocada.
    """

    def test_todo_tipo_contable_tiene_tipo_registro(self):
        from general.serializers.documento_detalle_importar import (
            PERFIL_CONTABLE,
            PERFIL_POR_TIPO,
        )

        contables = {
            tipo for tipo, perfil in PERFIL_POR_TIPO.items() if perfil is PERFIL_CONTABLE
        }

        self.assertLessEqual(contables, set(PERFIL_CONTABLE.TIPO_REGISTRO_POR_TIPO))


class FechaContableTests(TenantTestCase):
    """
    `fecha_contable` decide el periodo al contabilizar, así que no puede quedar
    nula por descuido: se rellena con `fecha` cuando no la mandan. Es un default,
    no una sobrescritura — nómina y aportes la usan para apuntar a un periodo
    distinto del de `fecha`.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.documento_tipo = GenDocumentoTipo.objects.create(nombre='Factura')

    def _crear(self, **datos):
        serializador = GenDocumentoCrearSerializer(data={
            'documento_tipo': self.documento_tipo.pk,
            'fecha': '2026-03-10',
            **datos,
        })
        serializador.is_valid(raise_exception=True)
        return serializador.save()

    def test_al_crear_sin_fecha_contable_se_usa_la_fecha(self):
        documento = self._crear()

        self.assertEqual(documento.fecha_contable, date(2026, 3, 10))

    def test_al_crear_se_respeta_la_fecha_contable_enviada(self):
        documento = self._crear(fecha_contable='2026-01-31')

        self.assertEqual(documento.fecha_contable, date(2026, 1, 31))

    def test_al_cambiar_la_fecha_la_contable_la_sigue(self):
        """Mover la fecha de un asiento mueve también su periodo contable."""
        documento = self._crear()

        serializador = GenDocumentoSerializer(
            documento, data={'fecha': '2026-04-20'}, partial=True,
        )
        serializador.is_valid(raise_exception=True)
        documento = serializador.save()

        self.assertEqual(documento.fecha_contable, date(2026, 4, 20))

    def test_una_fecha_contable_separada_no_sigue_a_la_fecha(self):
        """Si alguien la fijó distinta, editar la fecha no se la vuelve a pegar."""
        documento = self._crear(fecha_contable='2026-01-31')

        serializador = GenDocumentoSerializer(
            documento, data={'fecha': '2026-04-20'}, partial=True,
        )
        serializador.is_valid(raise_exception=True)
        documento = serializador.save()

        self.assertEqual(documento.fecha_contable, date(2026, 1, 31))

    def test_un_patch_que_no_la_menciona_no_la_toca(self):
        """La fecha contable propia de un documento no se pierde al editar otra cosa."""
        documento = self._crear(fecha_contable='2026-01-31')

        serializador = GenDocumentoSerializer(
            documento, data={'comentario': 'ajuste'}, partial=True,
        )
        serializador.is_valid(raise_exception=True)
        documento = serializador.save()

        self.assertEqual(documento.fecha_contable, date(2026, 1, 31))

    def test_un_patch_la_completa_si_estaba_vacia(self):
        documento = GenDocumento.objects.create(
            documento_tipo=self.documento_tipo, fecha=date(2026, 3, 10),
        )

        serializador = GenDocumentoSerializer(
            documento, data={'comentario': 'ajuste'}, partial=True,
        )
        serializador.is_valid(raise_exception=True)
        documento = serializador.save()

        self.assertEqual(documento.fecha_contable, date(2026, 3, 10))

    def test_el_documento_generado_no_hereda_la_fecha_contable_del_origen(self):
        """
        `generar_recurrente` clona el origen: sin excluir `fecha_contable`, el documento de
        junio se quedaría con el periodo contable del contrato del que salió.
        """
        tipo_origen = GenDocumentoTipo.objects.create(
            id=documento_servicio.DOCUMENTO_TIPO_CONTRATO_SERVICIO, nombre='Contrato',
        )
        tipo_destino = GenDocumentoTipo.objects.create(id=900, nombre='Programación')
        origen = GenDocumento.objects.create(
            documento_tipo=tipo_origen,
            fecha=date(2026, 1, 1),
            fecha_contable=date(2025, 1, 1),
        )
        GenDocumentoDetalle.objects.create(
            documento=origen,
            fecha_desde=date(2026, 6, 1), fecha_hasta=date(2026, 6, 30),
            hora_desde=time(6, 0), hora_hasta=time(14, 0),
            lunes=True, martes=True, miercoles=True, jueves=True,
            viernes=True, sabado=True, domingo=True,
        )

        generados = documento_servicio.generar_recurrente(
            documento_ids=[origen.id],
            documento_tipo_destino_id=tipo_destino.id,
            anio=2026, mes=6, validar_fechas=True,
        )

        self.assertEqual(generados[0].fecha_contable, date(2026, 6, 30))
        self.assertEqual(generados[0].fecha_contable, generados[0].fecha)

    def _importar(self, **datos):
        serializador = GenDocumentoImportarSerializer()
        creados, errores = serializador.procesar_lote([(2, {
            'documento_tipo.id': self.documento_tipo.pk,
            'fecha': date(2026, 3, 10),
            **datos,
        })])
        self.assertEqual(errores, [])
        self.assertEqual(creados, 1)
        return GenDocumento.objects.latest('id')

    def test_al_importar_sin_fecha_contable_se_usa_la_fecha(self):
        documento = self._importar(fecha_contable='')

        self.assertEqual(documento.fecha_contable, date(2026, 3, 10))

    def test_al_importar_una_factura_de_venta_hereda_la_resolucion_del_tipo(self):
        resolucion = GenResolucion.objects.create(
            numero='111', consecutivo_desde=1, consecutivo_hasta=100,
            fecha_desde=date(2026, 1, 1), fecha_hasta=date(2026, 12, 31),
        )
        factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', resolucion=resolucion,
            documento_clase=GenDocumentoClase.objects.create(id=100, nombre='Factura venta'),
        )

        documento = self._importar(**{'documento_tipo.id': factura.pk})

        self.assertEqual(documento.resolucion, resolucion)

    def test_al_importar_un_documento_soporte_hereda_la_resolucion_del_tipo(self):
        resolucion = GenResolucion.objects.create(
            numero='111', consecutivo_desde=1, consecutivo_hasta=100,
            fecha_desde=date(2026, 1, 1), fecha_hasta=date(2026, 12, 31),
        )
        soporte = GenDocumentoTipo.objects.create(
            id=11, nombre='DOCUMENTO SOPORTE', resolucion=resolucion,
            documento_clase=GenDocumentoClase.objects.create(id=303, nombre='Documento soporte'),
        )

        documento = self._importar(**{'documento_tipo.id': soporte.pk})

        self.assertEqual(documento.resolucion, resolucion)

    def test_al_importar_otro_tipo_no_hereda_resolucion(self):
        resolucion = GenResolucion.objects.create(
            numero='111', consecutivo_desde=1, consecutivo_hasta=100,
            fecha_desde=date(2026, 1, 1), fecha_hasta=date(2026, 12, 31),
        )
        otro = GenDocumentoTipo.objects.create(id=2, nombre='NOTA', resolucion=resolucion)

        documento = self._importar(**{'documento_tipo.id': otro.pk})

        self.assertIsNone(documento.resolucion)

    def test_al_importar_se_respeta_la_fecha_contable_de_la_celda(self):
        documento = self._importar(fecha_contable=date(2026, 1, 31))

        self.assertEqual(documento.fecha_contable, date(2026, 1, 31))


# --------------------------------------------------------------- logotipo ----

def _imagen(ancho=900, alto=400, formato='PNG'):
    """Una imagen sintética con borde duro: la forma de un logo, no de una foto."""
    imagen = Image.new('RGB', (ancho, alto), (0, 90, 170))
    ImageDraw.Draw(imagen).rectangle(
        [ancho // 8, alto // 8, ancho // 2, alto - alto // 8], fill=(255, 255, 255),
    )
    buffer = io.BytesIO()
    imagen.save(buffer, format=formato)
    return buffer.getvalue()


def _subida(datos, content_type, nombre='logo.png'):
    return SimpleUploadedFile(nombre, datos, content_type=content_type)


class LogotipoServicioTests(SimpleTestCase):
    """
    `general.servicios.logotipo` es el único que escribe `gen_empresa_logotipo`,
    así que es el único lugar donde hay que garantizar qué queda guardado.

    No toca la base: `procesar` es una función pura sobre el archivo.
    """

    def _procesar(self, datos, content_type):
        return base64.b64decode(logotipo.procesar(_subida(datos, content_type)))

    def test_normaliza_a_png_de_400_px_sin_deformar(self):
        salida = Image.open(io.BytesIO(self._procesar(_imagen(900, 400), 'image/png')))

        self.assertEqual(salida.format, 'PNG')
        # 900x400 entra en 400x400 por el lado largo, conservando la proporción.
        self.assertEqual(salida.size, (400, 178))

    def test_un_jpeg_tambien_se_guarda_como_png(self):
        """
        Entran tres formatos y sale uno solo.

        Que la salida sea siempre PNG es lo que le permite a `EncabezadoEmpresa`
        dibujar el logo sin preguntarse qué subió el usuario.
        """
        salida = Image.open(
            io.BytesIO(self._procesar(_imagen(formato='JPEG'), 'image/jpeg'))
        )
        self.assertEqual(salida.format, 'PNG')

    def test_acepta_un_archivo_sin_content_type_declarado(self):
        """
        `application/octet-stream` es la ausencia del dato, no un formato.

        Lo mandan curl sin `;type=`, varios clientes HTTP y un `Blob` sin `type`.
        Rechazar un JPEG legítimo porque el cliente no supo nombrarlo no protege
        de nada: el contenido se verifica igual contra los bytes.
        """
        for content_type in ('application/octet-stream', ''):
            with self.subTest(content_type=content_type):
                salida = Image.open(io.BytesIO(self._procesar(_imagen(), content_type)))
                self.assertEqual(salida.format, 'PNG')

    def test_acepta_image_jpg_como_alias_de_image_jpeg(self):
        """`image/jpg` no es un tipo MIME válido, pero es el que manda Windows."""
        salida = Image.open(
            io.BytesIO(self._procesar(_imagen(formato='JPEG'), 'image/jpg'))
        )
        self.assertEqual(salida.format, 'PNG')

    def test_rechaza_un_archivo_que_miente_sobre_su_tipo(self):
        """El alias y el fallback no relajan esto: manda el contenido real."""
        with self.assertRaises(ValueError):
            logotipo.procesar(_subida(_imagen(formato='JPEG'), 'image/png'))

    def test_rechaza_lo_que_no_es_imagen_aunque_no_declare_tipo(self):
        with self.assertRaises(ValueError):
            logotipo.procesar(_subida(b'%PDF-1.4\n', 'application/octet-stream'))

    def test_rechaza_un_formato_no_permitido_nombrandolo(self):
        """
        El mensaje dice qué tipo llegó.

        Sin eso, quien sube un JPG lee «usa JPG» y no tiene con qué darse cuenta
        de qué está mal — que fue exactamente lo que pasó en producción.
        """
        with self.assertRaises(ValueError) as caso:
            logotipo.procesar(_subida(_imagen(formato='GIF'), 'image/gif', 'l.gif'))

        self.assertIn('image/gif', str(caso.exception))

    def test_un_base64_corrupto_se_lee_como_ausencia(self):
        """Un logo ilegible no puede impedir que salga un documento."""
        self.assertIsNone(
            logotipo.bytes_logotipo(GenConfiguracion(gen_empresa_logotipo='no es base64!!'))
        )
        self.assertIsNone(logotipo.bytes_logotipo(GenConfiguracion()))
        self.assertIsNone(logotipo.bytes_logotipo(None))


class LogotipoEndpointTests(TenantTestCase):
    """Los tres endpoints del logotipo, que son los que consume la pantalla."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '+573000000000'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.factory = APIRequestFactory()

    def _llamar(self, metodo, accion, **kwargs):
        vista = _ConfiguracionViewSinPermisos.as_view({metodo: accion.replace('-', '_')})
        peticion = getattr(self.factory, metodo)(
            f'/general/configuracion/{accion}/', **kwargs
        )
        force_authenticate(peticion, user=SegUsuario(id=1))
        return vista(peticion)

    def _cargar(self, datos=None, content_type='image/png'):
        return self._llamar(
            'post', 'cargar-logotipo',
            data={'logotipo': _subida(datos or _imagen(), content_type)},
            format='multipart',
        )

    def test_cargar_guarda_el_logotipo_y_lo_devuelve(self):
        respuesta = self._cargar()

        self.assertEqual(respuesta.status_code, 200)
        # La respuesta trae el logo ya convertido: el front refresca sin una
        # segunda llamada. Y solo eso, no la configuración entera.
        self.assertEqual(set(respuesta.data), {'logotipo'})
        self.assertTrue(respuesta.data['logotipo'])
        self.assertEqual(
            GenConfiguracion.objects.get(id=1).gen_empresa_logotipo,
            respuesta.data['logotipo'],
        )

    def test_cargar_sin_archivo_devuelve_400(self):
        respuesta = self._llamar('post', 'cargar-logotipo', data={}, format='multipart')

        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('logotipo', respuesta.data)

    def test_cargar_un_archivo_invalido_devuelve_400_y_no_toca_lo_guardado(self):
        self._cargar()
        anterior = GenConfiguracion.objects.get(id=1).gen_empresa_logotipo

        respuesta = self._cargar(b'no soy una imagen', 'image/png')

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(GenConfiguracion.objects.get(id=1).gen_empresa_logotipo, anterior)

    def test_cargar_reemplaza_al_anterior(self):
        primero = self._cargar(_imagen(900, 400)).data['logotipo']
        segundo = self._cargar(_imagen(400, 900)).data['logotipo']

        self.assertNotEqual(primero, segundo)
        self.assertEqual(GenConfiguracion.objects.get(id=1).gen_empresa_logotipo, segundo)

    def test_leer_el_logotipo_cuando_no_hay_devuelve_null(self):
        respuesta = self._llamar('get', 'logotipo')

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data, {'logotipo': None})

    def test_leer_el_logotipo_devuelve_lo_guardado(self):
        guardado = self._cargar().data['logotipo']

        respuesta = self._llamar('get', 'logotipo')

        self.assertEqual(respuesta.data, {'logotipo': guardado})

    def test_quitar_deja_el_campo_en_null_y_es_idempotente(self):
        self._cargar()

        primera = self._llamar('delete', 'quitar-logotipo')
        segunda = self._llamar('delete', 'quitar-logotipo')

        self.assertEqual(primera.status_code, 200)
        self.assertEqual(primera.data, {'logotipo': None})
        # Un botón que se toca dos veces no debería fallar la segunda.
        self.assertEqual(segunda.status_code, 200)
        self.assertEqual(segunda.data, {'logotipo': None})
        self.assertIsNone(GenConfiguracion.objects.get(id=1).gen_empresa_logotipo)

    def test_la_configuracion_no_arrastra_el_logotipo(self):
        """
        El logotipo pesa decenas de KB y la configuración la leen pantallas que
        solo quieren el UVT. Si volviera al serializer, toda lectura pagaría eso
        sin que nadie lo note: llegó a ser el 98,6 % del payload.
        """
        self._cargar()

        self.assertNotIn('gen_empresa_logotipo', GenConfiguracionSerializer().fields)

        respuesta = self._llamar(
            'get', 'campos', data={'campos': 'gen_uvt,gen_empresa_razon_social'},
        )
        self.assertEqual(set(respuesta.data), {'gen_uvt', 'gen_empresa_razon_social'})

    def test_se_puede_pedir_el_logotipo_por_campos_si_se_nombra(self):
        """La restricción es que haya que pedirlo, no que esté prohibido."""
        guardado = self._cargar().data['logotipo']

        respuesta = self._llamar('get', 'campos', data={'campos': 'gen_empresa_logotipo'})

        self.assertEqual(respuesta.data, {'gen_empresa_logotipo': guardado})


# -------------------------------------------------------------- encabezado ----

class DatosEmpresaTests(TenantTestCase):
    """
    `datos_empresa` normaliza la configuración para cualquier salida —PDF, Excel
    o XML—, así que su contrato son las claves y no el dibujo.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '+573000000000'
        tenant.correo = 'test@test.com'

    CLAVES = {'razon_social', 'nombre_corto', 'nit', 'direccion',
              'telefono', 'correo', 'ciudad'}

    def _ciudad(self):
        pais, _ = GenPais.objects.get_or_create(id=250, nombre='Colombia', codigo='CO')
        estado, _ = GenEstado.objects.get_or_create(
            id=1, nombre='Antioquia', codigo='05', pais=pais,
        )
        ciudad, _ = GenCiudad.objects.get_or_create(
            id=1, nombre='Medellín', codigo='05001', estado=estado,
        )
        return ciudad

    def test_sin_configuracion_devuelve_las_mismas_claves_vacias(self):
        """
        Un tenant a medio crear no puede romper una impresión.

        Devolver siempre las mismas claves es lo que le permite a quien imprime
        no preguntar si hay configuración.
        """
        datos = datos_empresa(None)

        self.assertEqual(set(datos), self.CLAVES)
        self.assertEqual(set(datos.values()), {''})

    def test_una_configuracion_vacia_tampoco_devuelve_none(self):
        datos = datos_empresa(GenConfiguracion.objects.create(id=1))

        self.assertEqual(set(datos), self.CLAVES)
        self.assertEqual(set(datos.values()), {''})

    def test_el_nit_lleva_el_digito_de_verificacion(self):
        configuracion = GenConfiguracion.objects.create(
            id=1, gen_empresa_numero_identificacion='901192048',
            gen_empresa_digito_verificacion='1',
        )

        self.assertEqual(datos_empresa(configuracion)['nit'], '901192048-1')

    def test_sin_digito_el_nit_es_solo_el_numero(self):
        configuracion = GenConfiguracion.objects.create(
            id=1, gen_empresa_numero_identificacion='901192048',
        )

        self.assertEqual(datos_empresa(configuracion)['nit'], '901192048')

    def test_la_ciudad_incluye_el_departamento_en_mayusculas(self):
        """Es el texto que va en la declaración del certificado de retención."""
        configuracion = GenConfiguracion.objects.create(
            id=1, gen_empresa_ciudad=self._ciudad(),
        )

        self.assertEqual(
            datos_empresa(configuracion)['ciudad'], 'MEDELLÍN - ANTIOQUIA',
        )


class HeredarResolucionTests(TenantTestCase):
    """
    La factura de venta y el documento soporte se numeran contra la resolución de
    su tipo, no contra la que mande el front. Los demás tipos no se tocan.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        datos = {'consecutivo_desde': 1, 'consecutivo_hasta': 100,
                 'fecha_desde': date(2026, 1, 1), 'fecha_hasta': date(2026, 12, 31)}
        self.del_tipo = GenResolucion.objects.create(numero='111', **datos)
        self.otra = GenResolucion.objects.create(numero='222', **datos)
        self.factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', resolucion=self.del_tipo,
            documento_clase=GenDocumentoClase.objects.create(id=100, nombre='Factura venta'),
        )
        self.soporte = GenDocumentoTipo.objects.create(
            id=11, nombre='DOCUMENTO SOPORTE', resolucion=self.del_tipo,
            documento_clase=GenDocumentoClase.objects.create(id=303, nombre='Documento soporte'),
        )
        self.otro_tipo = GenDocumentoTipo.objects.create(id=2, nombre='NOTA', resolucion=self.del_tipo)

    def _crear(self, tipo, **datos):
        serializador = GenDocumentoCrearSerializer(data={
            'documento_tipo': tipo.pk, 'fecha': '2026-03-10', **datos,
        })
        serializador.is_valid(raise_exception=True)
        return serializador.save()

    def _editar(self, documento, **datos):
        serializador = GenDocumentoSerializer(documento, data=datos, partial=True)
        serializador.is_valid(raise_exception=True)
        return serializador.save()

    def test_la_factura_hereda_la_resolucion_del_tipo(self):
        documento = self._crear(self.factura)
        self.assertEqual(documento.resolucion, self.del_tipo)

    def test_la_resolucion_que_manda_el_front_se_descarta(self):
        documento = self._crear(self.factura, resolucion=self.otra.pk)
        self.assertEqual(documento.resolucion, self.del_tipo)

    def test_al_editar_la_factura_vuelve_a_la_del_tipo(self):
        documento = self._crear(self.factura)
        documento = self._editar(documento, resolucion=self.otra.pk)
        self.assertEqual(documento.resolucion, self.del_tipo)

    def test_al_editar_toma_la_resolucion_actual_del_tipo(self):
        documento = self._crear(self.factura)
        GenDocumentoTipo.objects.filter(pk=1).update(resolucion=self.otra)
        documento.refresh_from_db()

        documento = self._editar(documento, comentario='x')

        self.assertEqual(documento.resolucion, self.otra)

    def test_un_tipo_sin_resolucion_deja_la_factura_sin_resolucion(self):
        GenDocumentoTipo.objects.filter(pk=1).update(resolucion=None)
        self.factura.refresh_from_db()
        documento = self._crear(self.factura, resolucion=self.otra.pk)
        self.assertIsNone(documento.resolucion)

    def test_el_documento_soporte_hereda_la_resolucion_del_tipo(self):
        documento = self._crear(self.soporte)
        self.assertEqual(documento.resolucion, self.del_tipo)

    def test_en_el_documento_soporte_la_que_manda_el_front_se_descarta(self):
        documento = self._crear(self.soporte, resolucion=self.otra.pk)
        self.assertEqual(documento.resolucion, self.del_tipo)

    def test_otro_tipo_conserva_la_que_manden(self):
        documento = self._crear(self.otro_tipo, resolucion=self.otra.pk)
        self.assertEqual(documento.resolucion, self.otra)

    def test_otro_tipo_sin_resolucion_no_la_hereda(self):
        documento = self._crear(self.otro_tipo)
        self.assertIsNone(documento.resolucion)


class EncabezadoEmpresaTests(TenantTestCase):
    """
    El encabezado es común a todos los formatos impresos, así que lo que se fija
    acá es su invariante: sale siempre y mide siempre lo mismo.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '+573000000000'
        tenant.correo = 'test@test.com'

    def _configuracion(self, **campos):
        return GenConfiguracion.objects.create(id=1, **campos)

    def _alto(self, encabezado):
        """El alto real del bloque de logo y datos, ya distribuido."""
        tabla = encabezado.construir()[-1]
        return tabla.wrap(ANCHO_CONTENIDO, 10_000)[1]

    def test_sale_completo_aunque_no_haya_ningun_dato(self):
        """
        Las etiquetas se imprimen igual con el valor en blanco.

        Si las líneas sin dato desaparecieran, el cuerpo del formato arrancaría a
        distinta altura en cada tenant según qué tan llena esté su configuración.
        """
        encabezado = EncabezadoEmpresa(self._configuracion(), titulo='UN FORMATO')
        textos = [
            elemento.text for elemento in encabezado._datos()
        ]

        self.assertEqual(len(textos), 5)  # razón social + NIT, DIRECCIÓN, TEL, CORREO
        for etiqueta in ('NIT:', 'DIRECCIÓN:', 'TEL:', 'CORREO:'):
            self.assertTrue(
                any(texto.startswith(etiqueta) for texto in textos),
                f'falta la línea {etiqueta}',
            )

    def test_el_bloque_mide_igual_con_datos_y_sin_datos(self):
        vacia = EncabezadoEmpresa(self._configuracion(), titulo='X')
        llena = EncabezadoEmpresa(
            GenConfiguracion(
                id=1, gen_empresa_razon_social='SEMANTICA DIGITAL SAS',
                gen_empresa_numero_identificacion='901192048',
                gen_empresa_digito_verificacion='1',
                gen_empresa_direccion='CL 9 SUR # 50 FF 165',
                gen_empresa_telefono='3044769718',
            ),
            titulo='X',
        )

        self.assertEqual(self._alto(vacia), self._alto(llena))

    def test_la_barra_del_titulo_cruza_el_ancho_util(self):
        """
        Regresión: el ancho lo fija la página, no cada formato.

        Cuando cada uno elegía el suyo, la tabla del certificado terminó midiendo
        17,40 cm dentro de un marco de 17,19.
        """
        elementos = EncabezadoEmpresa(self._configuracion(), titulo='UN FORMATO').construir()
        # [0] es la marca de origen; la barra del título va después.
        barra = elementos[1]

        # La barra es sangría + banda: juntas llegan al borde derecho del marco.
        self.assertEqual(sum(barra._argW), ANCHO_CONTENIDO)
        self.assertEqual(barra._argW[0], LADO_LOGO + SEPARACION_LOGO)

    def test_el_logotipo_se_escala_sin_deformarse(self):
        configuracion = self._configuracion()
        configuracion.gen_empresa_logotipo = logotipo.procesar(
            _subida(_imagen(900, 400), 'image/png')
        )

        imagen = EncabezadoEmpresa(configuracion, titulo='X')._logotipo()[0]

        self.assertAlmostEqual(imagen.drawWidth / imagen.drawHeight, 900 / 400, places=2)
        self.assertLessEqual(imagen.drawWidth, LADO_LOGO)
        self.assertLessEqual(imagen.drawHeight, LADO_LOGO)

    def test_el_bloque_mide_igual_con_logotipo_y_sin_el(self):
        """
        El espacio del logo se reserva siempre.

        Sin esto el encabezado cambiaría de alto según la forma del logo de cada
        tenant, que es el mismo problema de las líneas vacías.
        """
        sin_logo = self._configuracion()
        alto_sin = self._alto(EncabezadoEmpresa(sin_logo, titulo='X'))

        for ancho, alto in ((900, 400), (400, 900), (600, 600)):
            with self.subTest(logo=f'{ancho}x{alto}'):
                configuracion = GenConfiguracion(
                    id=1,
                    gen_empresa_logotipo=logotipo.procesar(
                        _subida(_imagen(ancho, alto), 'image/png')
                    ),
                )
                self.assertEqual(
                    self._alto(EncabezadoEmpresa(configuracion, titulo='X')), alto_sin,
                )

    def test_un_logotipo_ilegible_se_dibuja_como_espacio_en_blanco(self):
        configuracion = self._configuracion()
        configuracion.gen_empresa_logotipo = 'bytes rotos!!'

        celda = EncabezadoEmpresa(configuracion, titulo='X')._logotipo()

        self.assertIsInstance(celda, Spacer)

    def test_no_consulta_la_configuracion_si_ya_se_la_pasaron(self):
        """
        El logotipo viaja en la misma lectura que el NIT y la dirección.

        Ese es el argumento entero para guardarlo en la fila: una impresión, una
        query. Si el encabezado fuera a buscarlo por su cuenta, se perdería.
        """
        configuracion = self._configuracion()

        with CaptureQueriesContext(connection) as consultas:
            EncabezadoEmpresa(configuracion, titulo='X').construir()

        self.assertEqual(len(consultas), 0)


class EmitirTests(TenantTestCase):
    """
    Emitir: arma el payload de cada documento según su clase y lo crea en rededoc.
    Cada documento va por su cuenta: el que no se puede armar, o el que rededoc
    rechaza, queda con sus motivos registrados y no detiene a los demás. Rededoc se
    reemplaza: acá no se sale a la red.
    """

    def setUp(self):
        self.tipo = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', venta=True, codigo=1,
            documento_clase=GenDocumentoClase.objects.create(id=100, nombre='Factura venta'),
        )
        GenParametro.objects.create(id=1, gen_asistente_electronico_venta=False, gen_rededoc_emisor=77)
        pais = GenPais.objects.create(id=250, nombre='Colombia', codigo='CO')
        estado = GenEstado.objects.create(id=1, nombre='Antioquia', codigo='05', pais=pais)
        self.ciudad = GenCiudad.objects.create(
            id=1, nombre='Medellín', codigo='05001', codigo_postal='050001', estado=estado,
        )
        self.contacto = GenContacto.objects.create(
            numero_identificacion='70143086', nombre_corto='Mario Estrada',
            nombre1='Mario', apellido1='Estrada',
            identificacion=GenIdentificacion.objects.create(id=3, nombre='Cédula', codigo='13'),
            tipo_persona=GenTipoPersona.objects.create(id=2, nombre='Natural'),
            ciudad=self.ciudad, direccion='Calle 84', telefono='3205015059',
            correo='general@x.com', correo_facturacion_electronica='facturas@x.com',
        )
        self.resolucion = GenResolucion.objects.create(
            prefijo='SETP', numero='18760000001', consecutivo_desde=990000000,
            consecutivo_hasta=995000000, fecha_desde=date(2020, 1, 1), fecha_hasta=date(2030, 12, 31),
        )
        self.item = GenItem.objects.create(nombre='Servicio de prueba', codigo='PRB001')
        self.iva = GenImpuesto.objects.create(
            nombre='IVA 19%', nombre_extendido='IVA 19%', porcentaje=Decimal('19'), operacion=1,
        )
        self.retencion = GenImpuesto.objects.create(
            nombre='RteFte 4%', nombre_extendido='RteFte 4%', porcentaje=Decimal('4'), operacion=-1,
        )
        self.factory = APIRequestFactory()

    def _documento(self, detalles=True, **overrides):
        datos = {
            'documento_tipo': self.tipo, 'fecha': date(2026, 1, 15), 'estado_aprobado': True,
            'contacto': self.contacto, 'resolucion': self.resolucion, 'numero': 990000011,
        }
        datos.update(overrides)
        documento = GenDocumento.objects.create(**datos)
        if detalles:
            detalle = GenDocumentoDetalle.objects.create(
                documento=documento, item=self.item, cantidad=Decimal('2'),
                precio=Decimal('500'), porcentaje_descuento=Decimal('10'),
            )
            for impuesto in (self.iva, self.retencion):
                GenDocumentoImpuesto.objects.create(
                    documento_detalle=detalle, impuesto=impuesto, porcentaje=impuesto.porcentaje,
                )
            detalle.calcular()
            detalle.save()
        return documento

    def _cliente(self, *respuestas):
        cliente = mock.Mock()
        cliente.crear_documento.side_effect = list(respuestas) or [
            {'error': False, 'status': 201, 'datos': {'id': '0b8f3c2e-5d7a-4e1b-9c6f-2a4d8e7b1f90'}},
        ]
        return cliente

    def _llamar(self, datos, cliente=None):
        cliente = cliente or self._cliente()
        vista = _DocumentoViewSinPermisos.as_view({'post': 'emitir'})
        peticion = self.factory.post('/general/documento/emitir/', datos, format='json')
        force_authenticate(peticion, user=SegUsuario(id=1))
        with mock.patch.object(factura_electronica, 'Rededoc', return_value=cliente):
            return vista(peticion)

    # ---- envío ----

    def test_crea_el_documento_en_rededoc_y_lo_marca_enviado(self):
        documento = self._documento()
        cliente = self._cliente()

        respuesta = self._llamar({'ids': [documento.id]}, cliente)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data, {'emitidos': [documento.id], 'con_error': []})
        cliente.crear_documento.assert_called_once()
        documento.refresh_from_db()
        self.assertTrue(documento.estado_electronico_enviado)
        self.assertEqual(documento.electronico_id, uuid_lib.UUID('0b8f3c2e-5d7a-4e1b-9c6f-2a4d8e7b1f90'))

    def test_payload_de_la_factura_de_venta(self):
        documento = self._documento()
        cliente = self._cliente()

        self._llamar({'ids': [documento.id]}, cliente)

        payload = cliente.crear_documento.call_args.args[0]
        self.assertEqual(payload, {
            'emisor': 77,
            'ambiente': 2,
            'referencia_externa': str(documento.id),
            'documento_tipo': 1,
            'prefijo': 'SETP',
            'numero_resolucion': '18760000001',
            'consecutivo': 990000011,
            'fecha_emision': '2026-01-15',
            'fecha_vencimiento': None,
            'forma_pago': '1',
            'medio_pago': '1',
            'moneda': 35,
            'adquiriente': {
                'tipo_identificacion': 13,
                'numero_identificacion': '70143086',
                'razon_social': 'Mario Estrada',
                'primer_nombre': 'Mario',
                'segundo_nombre': '',
                'primer_apellido': 'Estrada',
                'segundo_apellido': '',
                'tipo_organizacion': '2',
                'responsabilidades': [],
                'pais': 250,
                'departamento': 1,
                'municipio': 1,
                'direccion': 'Calle 84',
                'telefono': '3205015059',
                'correo': 'facturas@x.com',
                'codigo_postal': '050001',
            },
            'detalles': [{
                'codigo_producto': 'PRB001',
                'numero_linea': 1,
                'descripcion': 'Servicio de prueba',
                'unidad_medida': 70,
                'cantidad': '2.00',
                'descuento': '100.00',
                'valor_unitario': '500.00',
                'valor_total': '900.00',
                # La retención no viaja: rededoc la rechaza en la factura.
                'impuestos': [
                    {'tributo': '01', 'base_gravable': '900.00', 'tarifa': '19.00', 'valor': '171.00'},
                ],
            }],
        })

    def test_a_credito_manda_forma_de_pago_y_vencimiento(self):
        documento = self._documento(
            plazo_pago=GenPlazoPago.objects.create(id=1, nombre='30 días', dias=30),
            fecha_vence=date(2026, 2, 14),
        )
        cliente = self._cliente()

        self._llamar({'ids': [documento.id]}, cliente)

        payload = cliente.crear_documento.call_args.args[0]
        self.assertEqual(payload['forma_pago'], '2')
        self.assertEqual(payload['fecha_vencimiento'], '2026-02-14')

    def test_el_ambiente_sale_de_la_configuracion(self):
        documento = self._documento()
        cliente = self._cliente()

        with override_settings(REDEDOC_AMBIENTE=1):
            self._llamar({'ids': [documento.id]}, cliente)

        self.assertEqual(cliente.crear_documento.call_args.args[0]['ambiente'], 1)

    def test_si_rededoc_rechaza_uno_los_demas_se_emiten_y_el_rechazo_queda_registrado(self):
        uno = self._documento()
        dos = self._documento(numero=990000012)
        tres = self._documento(numero=990000013)
        cliente = self._cliente(
            {'error': False, 'status': 201, 'datos': {'id': str(uuid_lib.uuid4())}},
            {'error': True, 'status': 400, 'datos': {
                'prefijo': ['No coincide.'],
                'detalles': [{}, {'impuestos': [{'tributo': ['No existe.']}]}],
                'detail': 'Revise el documento.',
            }},
            {'error': False, 'status': 201, 'datos': {'id': str(uuid_lib.uuid4())}},
        )

        respuesta = self._llamar({'ids': [uno.id, dos.id, tres.id]}, cliente)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data, {'emitidos': [uno.id, tres.id], 'con_error': [dos.id]})
        for documento in (uno, dos, tres):
            documento.refresh_from_db()
        self.assertTrue(uno.estado_electronico_enviado)
        self.assertTrue(tres.estado_electronico_enviado)
        self.assertFalse(dos.estado_electronico_enviado)
        self.assertTrue(dos.estado_electronico_error)
        self.assertFalse(uno.estado_electronico_error)
        # El cuerpo de rededoc se aplana con el camino hasta cada campo.
        self.assertEqual(self._errores(dos), [
            ('emision', 'prefijo: No coincide.'),
            ('emision', 'detalles[1].impuestos[0].tributo: No existe.'),
            ('emision', 'Revise el documento.'),
        ])

    def test_un_rechazo_sin_mensajes_deja_uno_generico(self):
        documento = self._documento()
        cliente = self._cliente({'error': True, 'status': 400, 'datos': {}})

        self._llamar({'ids': [documento.id]}, cliente)

        self.assertEqual(self._errores(documento), [
            ('emision', 'El servicio de facturación electrónica rechazó el documento.'),
        ])

    def test_rededoc_caido_responde_502_y_no_marca_el_documento(self):
        uno = self._documento()
        dos = self._documento(numero=990000012)
        cliente = self._cliente(
            {'error': False, 'status': 201, 'datos': {'id': str(uuid_lib.uuid4())}},
            {'error': True, 'status': 0, 'datos': {'mensaje': 'timeout'}},
        )

        respuesta = self._llamar({'ids': [uno.id, dos.id]}, cliente)

        self.assertEqual(respuesta.status_code, 502)
        self.assertEqual(respuesta.data, {
            'detail': 'El servicio de facturación electrónica no respondió.',
            'emitidos': [uno.id], 'con_error': [], 'error': {'mensaje': 'timeout'},
        })
        # Que rededoc no responda no es un error del documento: no tiene nada que corregir.
        dos.refresh_from_db()
        self.assertFalse(dos.estado_electronico_error)
        self.assertEqual(self._errores(dos), [])

    def test_un_id_repetido_se_emite_una_sola_vez(self):
        documento = self._documento()
        cliente = self._cliente()

        respuesta = self._llamar({'ids': [documento.id, documento.id]}, cliente)

        self.assertEqual(respuesta.data, {'emitidos': [documento.id], 'con_error': []})
        cliente.crear_documento.assert_called_once()

    def test_un_documento_ya_enviado_se_salta_sin_marcarlo(self):
        documento = self._documento(estado_electronico_enviado=True)
        cliente = self._cliente()

        respuesta = self._llamar({'ids': [documento.id]}, cliente)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data, {'emitidos': [], 'con_error': []})
        cliente.crear_documento.assert_not_called()
        documento.refresh_from_db()
        self.assertFalse(documento.estado_electronico_error)

    # ---- errores del lote: cortan sin enviar nada ----

    def _no_envia(self, datos, esperado_status, esperado_texto):
        cliente = self._cliente()
        respuesta = self._llamar(datos, cliente)
        self.assertEqual(respuesta.status_code, esperado_status)
        # El estándar del proyecto: un solo `detail` con el mensaje, no una lista.
        self.assertEqual(list(respuesta.data), ['detail'])
        self.assertIn(esperado_texto, respuesta.data['detail'])
        cliente.crear_documento.assert_not_called()

    def test_sin_ids_responde_400(self):
        self.assertEqual(self._llamar({'ids': []}).status_code, 400)
        self.assertEqual(self._llamar({}).status_code, 400)

    def test_con_el_asistente_sin_terminar_no_se_emite(self):
        GenParametro.objects.filter(id=1).update(gen_asistente_electronico_venta=True)
        documento = self._documento()
        self._no_envia({'ids': [documento.id]}, 400, 'no ha terminado el asistente')
        # No es un error del documento: no se le marca nada.
        documento.refresh_from_db()
        self.assertFalse(documento.estado_electronico_error)

    def test_sin_emisor_no_se_emite(self):
        GenParametro.objects.filter(id=1).update(gen_rededoc_emisor=None)
        self._no_envia({'ids': [self._documento().id]}, 400, 'no tiene emisor')

    def test_el_asistente_se_valida_antes_que_los_documentos(self):
        GenParametro.objects.filter(id=1).delete()
        self._no_envia({'ids': [999999]}, 400, 'no ha terminado el asistente')

    def test_un_documento_inexistente_responde_404_sin_enviar_los_demas(self):
        self._no_envia({'ids': [self._documento().id, 999999]}, 404, '999999')

    # ---- errores del documento: quedan registrados y no detienen a los demás ----

    def _errores(self, documento):
        return list(
            GenDocumentoElectronicoError.objects.filter(documento=documento)
            .order_by('id').values_list('fase', 'mensaje')
        )

    def _con_error(self, documento, esperado_texto):
        cliente = self._cliente()
        respuesta = self._llamar({'ids': [documento.id]}, cliente)
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data, {'emitidos': [], 'con_error': [documento.id]})
        cliente.crear_documento.assert_not_called()
        documento.refresh_from_db()
        self.assertTrue(documento.estado_electronico_error)
        self.assertFalse(documento.estado_electronico_enviado)
        errores = self._errores(documento)
        self.assertEqual({fase for fase, _ in errores}, {'validacion'})
        self.assertTrue(
            any(esperado_texto in mensaje for _, mensaje in errores),
            f'«{esperado_texto}» no está en {errores}',
        )

    def test_un_documento_sin_aprobar_no_se_emite(self):
        self._con_error(self._documento(estado_aprobado=False), 'debe estar aprobado')

    def test_un_tipo_sin_armador_no_se_emite(self):
        otro = GenDocumentoTipo.objects.create(
            id=5, nombre='COMPRA', documento_clase=GenDocumentoClase.objects.create(id=300, nombre='Compra'),
        )
        self._con_error(self._documento(documento_tipo=otro), 'todavía no se emite')

    def test_un_tipo_sin_codigo_no_se_emite(self):
        GenDocumentoTipo.objects.filter(pk=self.tipo.pk).update(codigo=None)
        self._con_error(self._documento(), 'no tiene código')

    def test_sin_resolucion_no_se_emite(self):
        self._con_error(self._documento(resolucion=None), 'no tiene resolución')

    # ---- documento equivalente P.O.S. ----

    def _documento_pos(self, caja=True, **overrides):
        """Factura POS electrónica (tipo 24, clase 105) con su caja."""
        from venta.models import VenCaja

        tipo = GenDocumentoTipo.objects.create(
            id=24, nombre='FACTURA POS ELECTRONICO', venta=True, electronico=True, pos=True,
            codigo=7, documento_clase=GenDocumentoClase.objects.create(id=105, nombre='Factura POS'),
        )
        # `caja` es True (una completa), False (sin caja) o la caja.
        if caja is True:
            caja = VenCaja.objects.create(
                nombre='Principal', placa='CAJA-01', ubicacion='Piso 1', tipo='Caja principal',
                sede=GenSede.objects.create(nombre='Principal'),
            )
        if caja:
            overrides['caja'] = caja
        return self._documento(documento_tipo=tipo, **overrides)

    def test_payload_del_documento_pos(self):
        """La forma de la factura de venta, con su tipo de rededoc y el bloque `pos`."""
        documento = self._documento_pos()
        cliente = self._cliente()

        respuesta = self._llamar({'ids': [documento.id]}, cliente)

        self.assertEqual(respuesta.data, {'emitidos': [documento.id], 'con_error': []})
        payload = cliente.crear_documento.call_args.args[0]
        self.assertEqual(payload['documento_tipo'], 7)
        self.assertEqual(payload['consecutivo'], 990000011)
        self.assertEqual(payload['adquiriente']['numero_identificacion'], '70143086')
        self.assertEqual(payload['pos'], {
            'caja_placa': 'CAJA-01',
            'caja_ubicacion': 'Piso 1',
            'caja_tipo': 'Caja principal',
            'cajero': 'Cajero general',
            'codigo_venta': 'SETP990000011',
            'comprador_puntos': 0,
        })
        # Sin retenciones, igual que la factura de venta.
        self.assertEqual(
            [i['tributo'] for i in payload['detalles'][0]['impuestos']], ['01'],
        )

    def test_la_factura_de_venta_no_lleva_bloque_pos(self):
        """rededoc rechaza el bloque `pos` en cualquier tipo que no sea el P.O.S."""
        documento = self._documento()
        cliente = self._cliente()

        self._llamar({'ids': [documento.id]}, cliente)

        self.assertNotIn('pos', cliente.crear_documento.call_args.args[0])

    def test_un_pos_sin_caja_no_se_emite(self):
        self._con_error(self._documento_pos(caja=False), 'no tiene caja.')

    def test_un_pos_con_la_caja_incompleta_dice_que_le_falta(self):
        from venta.models import VenCaja

        caja = VenCaja.objects.create(
            nombre='Norte', placa='CAJA-02', sede=GenSede.objects.create(nombre='Norte'),
        )

        self._con_error(
            self._documento_pos(caja=caja),
            'ubicación en la caja Norte, tipo en la caja Norte',
        )

    def test_los_errores_del_pos_salen_junto_a_los_de_la_factura(self):
        """Quien corrige tiene que ver de una vez todo lo que le falta."""
        documento = self._documento_pos(caja=False, resolucion=None)

        self._con_error(documento, 'no tiene resolución')
        mensajes = [mensaje for _, mensaje in self._errores(documento)]
        self.assertTrue(any('no tiene caja' in m for m in mensajes), mensajes)

    def test_sin_numero_no_se_emite(self):
        self._con_error(self._documento(numero=None), 'no tiene número')

    def test_sin_contacto_no_se_emite(self):
        self._con_error(self._documento(contacto=None), 'no tiene cliente')

    def test_a_credito_sin_vencimiento_no_se_emite(self):
        documento = self._documento(
            plazo_pago=GenPlazoPago.objects.create(id=1, nombre='30 días', dias=30),
        )
        self._con_error(documento, 'no tiene fecha de vencimiento')

    def test_sin_codigo_postal_no_se_emite(self):
        GenCiudad.objects.filter(pk=self.ciudad.pk).update(codigo_postal=None)
        self._con_error(self._documento(), 'no tiene código postal')

    def test_sin_fecha_no_se_emite(self):
        self._con_error(self._documento(fecha=None), 'no tiene fecha')

    def test_numero_por_debajo_del_rango_no_se_emite(self):
        self._con_error(self._documento(numero=989999999), 'fuera del rango')

    def test_numero_por_encima_del_rango_no_se_emite(self):
        self._con_error(self._documento(numero=995000001), 'fuera del rango')

    def test_los_extremos_del_rango_y_la_vigencia_se_emiten(self):
        desde = self._documento(numero=990000000, fecha=date(2020, 1, 1))
        hasta = self._documento(numero=995000000, fecha=date(2030, 12, 31))
        cliente = self._cliente(
            {'error': False, 'status': 201, 'datos': {'id': str(uuid_lib.uuid4())}},
            {'error': False, 'status': 201, 'datos': {'id': str(uuid_lib.uuid4())}},
        )

        respuesta = self._llamar({'ids': [desde.id, hasta.id]}, cliente)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data, {'emitidos': [desde.id, hasta.id], 'con_error': []})

    def test_fecha_antes_de_la_vigencia_no_se_emite(self):
        self._con_error(self._documento(fecha=date(2019, 12, 31)), 'fuera de la vigencia')

    def test_fecha_despues_de_la_vigencia_no_se_emite(self):
        self._con_error(self._documento(fecha=date(2031, 1, 1)), 'fuera de la vigencia')

    def test_sin_detalles_no_se_emite(self):
        self._con_error(self._documento(detalles=False), 'no tiene detalles')

    def test_registra_todo_lo_que_le_falta_al_documento_y_no_solo_lo_primero(self):
        GenCiudad.objects.filter(pk=self.ciudad.pk).update(codigo_postal=None)
        documento = self._documento(estado_aprobado=False, resolucion=None, fecha=None, detalles=False)

        self._llamar({'ids': [documento.id]})

        mensajes = ' | '.join(mensaje for _, mensaje in self._errores(documento))
        for texto in ('debe estar aprobado', 'no tiene fecha', 'no tiene resolución',
                      'no tiene código postal', 'no tiene detalles'):
            self.assertIn(texto, mensajes)
        self.assertEqual(len(self._errores(documento)), 5)

    def test_un_documento_invalido_no_impide_enviar_los_validos(self):
        valido = self._documento()
        invalido = self._documento(resolucion=None, numero=990000012)
        cliente = self._cliente()

        respuesta = self._llamar({'ids': [invalido.id, valido.id]}, cliente)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data, {'emitidos': [valido.id], 'con_error': [invalido.id]})
        cliente.crear_documento.assert_called_once()

    def test_cada_intento_reemplaza_los_errores_del_anterior(self):
        documento = self._documento(resolucion=None, fecha=None)
        self._llamar({'ids': [documento.id]})
        self.assertEqual(len(self._errores(documento)), 2)

        GenDocumento.objects.filter(pk=documento.pk).update(fecha=date(2026, 1, 15))
        self._llamar({'ids': [documento.id]})

        errores = self._errores(documento)
        self.assertEqual(len(errores), 1)
        self.assertIn('no tiene resolución', errores[0][1])

    def test_un_rechazo_de_rededoc_reemplaza_los_errores_de_validacion(self):
        documento = self._documento(resolucion=None)
        self._llamar({'ids': [documento.id]})
        GenDocumento.objects.filter(pk=documento.pk).update(resolucion=self.resolucion)

        self._llamar({'ids': [documento.id]}, self._cliente(
            {'error': True, 'status': 400, 'datos': {'detail': 'Consecutivo repetido.'}},
        ))

        self.assertEqual(self._errores(documento), [('emision', 'Consecutivo repetido.')])

    def test_emitir_bien_borra_los_errores_y_apaga_la_bandera(self):
        documento = self._documento(resolucion=None)
        self._llamar({'ids': [documento.id]})
        GenDocumento.objects.filter(pk=documento.pk).update(resolucion=self.resolucion)

        respuesta = self._llamar({'ids': [documento.id]})

        self.assertEqual(respuesta.data, {'emitidos': [documento.id], 'con_error': []})
        documento.refresh_from_db()
        self.assertTrue(documento.estado_electronico_enviado)
        self.assertFalse(documento.estado_electronico_error)
        self.assertEqual(self._errores(documento), [])

    def test_el_documento_expone_la_bandera_y_no_deja_escribirla(self):
        documento = self._documento(resolucion=None)
        self._llamar({'ids': [documento.id]})
        documento.refresh_from_db()

        self.assertIs(GenDocumentoSerializer(documento).data['estado_electronico_error'], True)
        serializer = GenDocumentoSerializer(
            documento, data={'estado_electronico_error': False}, partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn('estado_electronico_error', serializer.validated_data)
        self.assertIn('estado_electronico_error', GenDocumentoSerializer.campos_filtrables)

    # ---- lista de errores ----

    def _lista_errores(self, cuerpo):
        vista = _DocumentoElectronicoErrorViewSinPermisos.as_view({'post': 'lista'})
        peticion = self.factory.post(
            '/general/documento-electronico-error/lista/', cuerpo, format='json',
        )
        force_authenticate(peticion, user=SegUsuario(id=1))
        return vista(peticion)

    def test_la_lista_de_errores_se_filtra_por_documento(self):
        uno = self._documento(resolucion=None)
        dos = self._documento(fecha=None, numero=990000012)
        self._llamar({'ids': [uno.id, dos.id]})

        respuesta = self._lista_errores({
            'filtros': [{'propiedad': 'documento_id', 'operador': '=', 'valor': uno.id}],
        })

        self.assertEqual(respuesta.status_code, 200)
        resultados = respuesta.data['results']
        self.assertEqual(len(resultados), 1)
        self.assertEqual(
            sorted(resultados[0]), ['documento', 'fase', 'fecha', 'id', 'mensaje'],
        )
        self.assertEqual(resultados[0]['documento'], uno.id)
        self.assertEqual(resultados[0]['fase'], 'validacion')
        self.assertIn('no tiene resolución', resultados[0]['mensaje'])

    def test_la_lista_de_errores_es_solo_lectura(self):
        acciones = {
            nombre for nombre in ('list', 'retrieve', 'create', 'update', 'partial_update', 'destroy')
            if hasattr(GenDocumentoElectronicoErrorViewSet, nombre)
        }
        # Como todo detalle (tipo `D`) se puede traer por id, y nada más.
        self.assertEqual(acciones, {'retrieve'})

    def test_un_error_se_puede_traer_por_id(self):
        documento = self._documento(resolucion=None)
        self._llamar({'ids': [documento.id]})
        error = GenDocumentoElectronicoError.objects.get(documento=documento)
        vista = _DocumentoElectronicoErrorViewSinPermisos.as_view({'get': 'retrieve'})
        peticion = self.factory.get(f'/general/documento-electronico-error/{error.id}/')
        force_authenticate(peticion, user=SegUsuario(id=1))

        respuesta = vista(peticion, pk=error.id)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data['id'], error.id)
        self.assertEqual(respuesta.data['documento'], documento.id)

    def test_borrar_el_documento_se_lleva_sus_errores(self):
        documento = self._documento(resolucion=None, detalles=False)
        self._llamar({'ids': [documento.id]})
        self.assertTrue(self._errores(documento))

        documento.delete()

        self.assertFalse(GenDocumentoElectronicoError.objects.exists())

    # ---- documento soporte ----

    def _documento_soporte(self, tipo_retencion='RTF', **overrides):
        tipo = GenDocumentoTipo.objects.create(
            id=11, nombre='DOCUMENTO SOPORTE', compra=True, codigo=4,
            documento_clase=GenDocumentoClase.objects.create(id=303, nombre='Documento soporte'),
        )
        if tipo_retencion:
            self.retencion.impuesto_tipo = GenImpuestoTipo.objects.create(
                id=1, codigo=tipo_retencion, nombre=tipo_retencion,
            )
            self.retencion.save()
        return self._documento(documento_tipo=tipo, **overrides)

    def test_el_documento_soporte_viaja_con_su_codigo_el_vendedor_y_las_retenciones(self):
        documento = self._documento_soporte()
        cliente = self._cliente()

        respuesta = self._llamar({'ids': [documento.id]}, cliente)

        self.assertEqual(respuesta.data, {'emitidos': [documento.id], 'con_error': []})
        payload = cliente.crear_documento.call_args.args[0]
        self.assertEqual(payload['documento_tipo'], 4)
        self.assertEqual(payload['prefijo'], 'SETP')
        self.assertEqual(payload['consecutivo'], 990000011)
        # El vendedor va en `adquiriente`: rededoc los cruza al armar el XML.
        self.assertEqual(payload['adquiriente']['numero_identificacion'], '70143086')
        impuestos = sorted(payload['detalles'][0]['impuestos'], key=lambda i: i['tributo'])
        self.assertEqual(impuestos, [
            {'tributo': '01', 'base_gravable': '900.00', 'tarifa': '19.00', 'valor': '171.00'},
            {'tributo': '06', 'base_gravable': '900.00', 'tarifa': '4.00', 'valor': '36.00'},
        ])

    def test_la_retencion_de_iva_viaja_con_su_tributo(self):
        documento = self._documento_soporte(tipo_retencion='RTI')
        cliente = self._cliente()

        self._llamar({'ids': [documento.id]}, cliente)

        impuestos = cliente.crear_documento.call_args.args[0]['detalles'][0]['impuestos']
        self.assertEqual(sorted(i['tributo'] for i in impuestos), ['01', '05'])

    def test_una_retencion_de_otro_tipo_no_se_emite(self):
        self._con_error(self._documento_soporte(tipo_retencion='RIC'), 'no es de fuente ni de IVA')

    def test_una_retencion_sin_tipo_no_se_emite(self):
        """Acá no hay valor por defecto: saldría informada a la DIAN como otra."""
        self._con_error(self._documento_soporte(tipo_retencion=None), 'no es de fuente ni de IVA')

    def test_los_errores_del_soporte_hablan_del_proveedor(self):
        self._con_error(self._documento_soporte(contacto=None), 'no tiene proveedor')

    # ---- nota crédito ----

    def _nota_credito(self, factura_enviada=True, concepto=True, **overrides):
        clase = GenDocumentoClase.objects.create(id=101, nombre='Nota crédito venta')
        tipo = GenDocumentoTipo.objects.create(
            id=2, nombre='NOTA CRÉDITO DE VENTA', venta=True, codigo=2, documento_clase=clase,
        )
        self.factura = self._documento(
            detalles=False, numero=990000050, estado_electronico_enviado=factura_enviada,
            electronico_id=uuid_lib.UUID('11111111-2222-3333-4444-555555555555') if factura_enviada else None,
        )
        datos = {
            'documento_tipo': tipo, 'resolucion': None, 'numero': 7,
            'documento_referencia': self.factura,
        }
        if concepto:
            datos['documento_concepto_correccion'] = GenDocumentoConceptoCorreccion.objects.create(
                id=2, codigo='2', nombre='Anulación de factura electrónica', documento_clase=clase,
            )
        datos.update(overrides)
        return self._documento(**datos)

    def test_payload_de_la_nota_credito(self):
        nota = self._nota_credito()
        cliente = self._cliente(*[
            {'error': False, 'status': 201, 'datos': {'id': str(uuid_lib.uuid4())}} for _ in range(2)
        ])

        respuesta = self._llamar({'ids': [nota.id]}, cliente)

        self.assertEqual(respuesta.data, {'emitidos': [nota.id], 'con_error': []})
        payload = cliente.crear_documento.call_args.args[0]
        factura = self._documento(numero=990000099)
        self._llamar({'ids': [factura.id]}, cliente)
        de_factura = cliente.crear_documento.call_args.args[0]
        # Lo que cambia frente a la factura; el adquiriente y los detalles son los mismos.
        self.assertEqual({k: v for k, v in payload.items() if k not in ('adquiriente', 'detalles')}, {
            'emisor': 77,
            'ambiente': 2,
            'referencia_externa': str(nota.id),
            'documento_tipo': 2,
            'prefijo': 'NC',
            # La nota no se numera contra una resolución.
            'numero_resolucion': '',
            'consecutivo': 7,
            'fecha_emision': '2026-01-15',
            'fecha_vencimiento': None,
            'forma_pago': '1',
            'medio_pago': '1',
            'moneda': 35,
            # El id de la factura en rededoc, no el de torio.
            'documento_referencia': '11111111-2222-3333-4444-555555555555',
            'documento_referencia_externo': None,
            'concepto_correccion': '2',
        })
        self.assertEqual(payload['adquiriente'], de_factura['adquiriente'])
        self.assertEqual(payload['detalles'], de_factura['detalles'])
        # Como en la factura, la retención no viaja.
        self.assertEqual([i['tributo'] for i in payload['detalles'][0]['impuestos']], ['01'])

    def test_la_nota_credito_nunca_lleva_vencimiento(self):
        """Rededoc rechaza una nota con fecha de vencimiento, aunque sea a crédito."""
        nota = self._nota_credito(
            plazo_pago=GenPlazoPago.objects.create(id=1, nombre='30 días', dias=30),
            fecha_vence=date(2026, 2, 14),
        )
        cliente = self._cliente()

        self._llamar({'ids': [nota.id]}, cliente)

        payload = cliente.crear_documento.call_args.args[0]
        self.assertIsNone(payload['fecha_vencimiento'])
        self.assertEqual(payload['forma_pago'], '2')

    def test_la_anulacion_sin_factura_no_se_emite(self):
        self._con_error(
            self._nota_credito(documento_referencia=None), 'es una anulación y no tiene la factura que anula',
        )

    def test_la_nota_credito_que_no_anula_sale_sin_factura(self):
        """Rededoc la emite «sin referencia a facturas» (CustomizationID 22)."""
        nota = self._nota_credito(documento_referencia=None)
        GenDocumento.objects.filter(pk=nota.pk).update(
            documento_concepto_correccion=GenDocumentoConceptoCorreccion.objects.create(
                id=3, codigo='3', nombre='Rebaja', documento_clase_id=101,
            ),
        )
        cliente = self._cliente()

        respuesta = self._llamar({'ids': [nota.id]}, cliente)

        self.assertEqual(respuesta.data, {'emitidos': [nota.id], 'con_error': []})
        payload = cliente.crear_documento.call_args.args[0]
        self.assertIsNone(payload['documento_referencia'])
        self.assertEqual(payload['concepto_correccion'], '3')

    def test_la_anulacion_de_una_factura_sin_enviar_no_se_emite(self):
        nota = self._nota_credito(factura_enviada=False)
        self._con_error(nota, 'El documento 990000050 que anula la nota')
        self._con_error(nota, 'no ha sido enviado electrónicamente')

    def test_la_anulacion_de_una_factura_externa_la_describe(self):
        """Emitida desde otro sistema: va con lo que la DIAN conoce, número, CUFE y fecha."""
        nota = self._nota_credito(factura_enviada=False)
        GenDocumento.objects.filter(pk=self.factura.pk).update(cue='ab' * 48, fecha=date(2026, 1, 9))
        cliente = self._cliente()

        respuesta = self._llamar({'ids': [nota.id]}, cliente)

        self.assertEqual(respuesta.data, {'emitidos': [nota.id], 'con_error': []})
        payload = cliente.crear_documento.call_args.args[0]
        self.assertIsNone(payload['documento_referencia'])
        self.assertEqual(payload['documento_referencia_externo'], {
            'numero': 'SETP990000050', 'cufe_cude': 'ab' * 48, 'fecha': '2026-01-09',
        })

    def test_la_nota_credito_de_una_factura_sin_cufe_sale_sin_referencia(self):
        """Sin id de rededoc ni CUFE no hay cómo decir qué factura es."""
        nota = self._nota_credito(factura_enviada=False)
        GenDocumento.objects.filter(pk=nota.pk).update(
            documento_concepto_correccion=GenDocumentoConceptoCorreccion.objects.create(
                id=3, codigo='3', nombre='Rebaja', documento_clase_id=101,
            ),
        )
        cliente = self._cliente()

        respuesta = self._llamar({'ids': [nota.id]}, cliente)

        self.assertEqual(respuesta.data, {'emitidos': [nota.id], 'con_error': []})
        payload = cliente.crear_documento.call_args.args[0]
        self.assertIsNone(payload['documento_referencia'])
        self.assertIsNone(payload['documento_referencia_externo'])

    def test_la_nota_credito_sin_concepto_no_se_emite(self):
        self._con_error(self._nota_credito(concepto=False), 'no tiene concepto de corrección')

    def test_la_nota_credito_registra_todo_lo_que_le_falta(self):
        nota = self._nota_credito(
            concepto=False, documento_referencia=None, numero=None, detalles=False,
        )

        self._llamar({'ids': [nota.id]})

        mensajes = ' | '.join(mensaje for _, mensaje in self._errores(nota))
        for texto in ('no tiene número', 'no tiene concepto de corrección', 'no tiene detalles'):
            self.assertIn(texto, mensajes)
        # Sin concepto no se sabe si es una anulación: la falta de factura no se reporta.
        self.assertEqual(len(self._errores(nota)), 3)

    # ---- nota débito ----

    def _nota_debito(self, referencia=True, concepto=True, **overrides):
        clase = GenDocumentoClase.objects.create(id=102, nombre='Nota débito venta')
        tipo = GenDocumentoTipo.objects.create(
            id=3, nombre='NOTA DÉBITO DE VENTA', venta=True, codigo=3, documento_clase=clase,
        )
        datos = {'documento_tipo': tipo, 'resolucion': None, 'numero': 8, 'documento_referencia': None}
        if referencia:
            datos['documento_referencia'] = self._documento(
                detalles=False, numero=990000060, estado_electronico_enviado=True,
                electronico_id=uuid_lib.UUID('66666666-2222-3333-4444-555555555555'),
            )
        if concepto:
            # El «2» de la nota débito es «Gastos por cobrar», no una anulación.
            datos['documento_concepto_correccion'] = GenDocumentoConceptoCorreccion.objects.create(
                id=7, codigo='2', nombre='Gastos por cobrar', documento_clase=clase,
            )
        datos.update(overrides)
        return self._documento(**datos)

    def test_payload_de_la_nota_debito(self):
        nota = self._nota_debito()
        cliente = self._cliente()

        respuesta = self._llamar({'ids': [nota.id]}, cliente)

        self.assertEqual(respuesta.data, {'emitidos': [nota.id], 'con_error': []})
        payload = cliente.crear_documento.call_args.args[0]
        self.assertEqual(payload['documento_tipo'], 3)
        self.assertEqual(payload['prefijo'], 'ND')
        self.assertEqual(payload['numero_resolucion'], '')
        self.assertEqual(payload['consecutivo'], 8)
        self.assertIsNone(payload['fecha_vencimiento'])
        self.assertEqual(payload['documento_referencia'], '66666666-2222-3333-4444-555555555555')
        self.assertEqual(payload['concepto_correccion'], '2')
        self.assertEqual([i['tributo'] for i in payload['detalles'][0]['impuestos']], ['01'])

    def test_la_nota_debito_sale_sin_factura_aunque_su_concepto_sea_2(self):
        nota = self._nota_debito(referencia=False)
        cliente = self._cliente()

        respuesta = self._llamar({'ids': [nota.id]}, cliente)

        self.assertEqual(respuesta.data, {'emitidos': [nota.id], 'con_error': []})
        self.assertIsNone(cliente.crear_documento.call_args.args[0]['documento_referencia'])

    def test_la_nota_debito_sin_concepto_no_se_emite(self):
        self._con_error(self._nota_debito(concepto=False), 'no tiene concepto de corrección')

    def test_la_nota_debito_de_una_factura_sin_enviar_sale_sin_referencia(self):
        factura = self._documento(detalles=False, numero=990000070)
        nota = self._nota_debito(referencia=False, documento_referencia=factura)
        cliente = self._cliente()

        respuesta = self._llamar({'ids': [nota.id]}, cliente)

        self.assertEqual(respuesta.data, {'emitidos': [nota.id], 'con_error': []})
        self.assertIsNone(cliente.crear_documento.call_args.args[0]['documento_referencia'])

    # ---- nota de ajuste ----

    CUDS = 'ab' * 48

    def _nota_ajuste(self, enviado=True, cue=None, fecha_validacion=None, validado=True):
        """
        La nota de ajuste y su documento soporte. `enviado` dice si el soporte salió
        por torio (tiene `electronico_id`); si no, se emitió desde itrio y solo se
        conocen su `cue` y su `fecha_validacion`.
        """
        self.soporte = self._documento_soporte(
            detalles=False, estado_electronico=validado, cue=cue,
            fecha_validacion=fecha_validacion,
            electronico_id=uuid_lib.UUID('11111111-2222-3333-4444-555555555555') if enviado else None,
        )
        clase = GenDocumentoClase.objects.create(id=304, nombre='Nota de ajuste')
        tipo = GenDocumentoTipo.objects.create(
            id=12, nombre='NOTA DE AJUSTE', compra=True, codigo=13, documento_clase=clase,
        )
        return self._documento(
            documento_tipo=tipo, resolucion=None, numero=5, documento_referencia=self.soporte,
            documento_concepto_correccion=GenDocumentoConceptoCorreccion.objects.create(
                id=14, codigo='5', nombre='Otros', documento_clase=clase,
            ),
        )

    def _payload_ajuste(self, nota):
        cliente = self._cliente()
        respuesta = self._llamar({'ids': [nota.id]}, cliente)
        self.assertEqual(respuesta.data, {'emitidos': [nota.id], 'con_error': []})
        return cliente.crear_documento.call_args.args[0]

    def test_la_nota_de_ajuste_de_un_soporte_enviado_lleva_su_id(self):
        payload = self._payload_ajuste(self._nota_ajuste())

        self.assertEqual(payload['documento_referencia'], '11111111-2222-3333-4444-555555555555')
        self.assertIsNone(payload['documento_referencia_externo'])
        self.assertEqual(payload['prefijo'], 'DSAJ')
        self.assertEqual(payload['concepto_correccion'], '5')

    def test_la_nota_de_ajuste_de_un_soporte_de_itrio_lo_describe(self):
        """Sin id en rededoc, va con lo que la DIAN conoce: número, CUDS y fecha de emisión."""
        # 03:00 UTC es todavía el día anterior en Bogotá.
        nota = self._nota_ajuste(
            enviado=False, cue=self.CUDS,
            fecha_validacion=datetime(2026, 1, 10, 3, 0, tzinfo=dt_timezone.utc),
        )

        payload = self._payload_ajuste(nota)

        self.assertIsNone(payload['documento_referencia'])
        self.assertEqual(payload['documento_referencia_externo'], {
            'numero': 'SETP990000011', 'cufe_cude': self.CUDS, 'fecha': '2026-01-09',
        })

    def test_sin_fecha_de_validacion_va_la_fecha_del_soporte(self):
        payload = self._payload_ajuste(self._nota_ajuste(enviado=False, cue=self.CUDS))

        self.assertEqual(payload['documento_referencia_externo']['fecha'], '2026-01-15')

    def test_la_nota_de_ajuste_de_un_soporte_sin_id_ni_cuds_no_se_emite(self):
        self._con_error(self._nota_ajuste(enviado=False), 'no ha sido enviado electrónicamente')

    def test_la_nota_de_ajuste_de_un_soporte_sin_validar_no_se_emite(self):
        self._con_error(
            self._nota_ajuste(enviado=False, cue=self.CUDS, validado=False),
            'todavía no está validado por la DIAN',
        )

    def test_la_factura_sigue_sin_llevar_retenciones(self):
        documento = self._documento()
        cliente = self._cliente()

        self._llamar({'ids': [documento.id]}, cliente)

        impuestos = cliente.crear_documento.call_args.args[0]['detalles'][0]['impuestos']
        self.assertEqual([i['tributo'] for i in impuestos], ['01'])



class FormatoCuentaCobroTests(TenantTestCase):
    """
    La cuenta de cobro (tipo 17) es la factura sin lo electrónico: lleva la empresa,
    el cliente, los detalles y los totales, pero no CUFE, QR ni resolución, y al pie
    las firmas de quien la elabora y de quien la acepta.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.tipo = GenDocumentoTipo.objects.create(
            id=17, nombre='CUENTA COBRO', venta=True,
            documento_clase=GenDocumentoClase.objects.create(id=104, nombre='Cuenta cobro'),
        )
        pais = GenPais.objects.create(id=250, nombre='Colombia', codigo='CO')
        estado = GenEstado.objects.create(id=1, nombre='Antioquia', codigo='05', pais=pais)
        ciudad = GenCiudad.objects.create(id=1, nombre='Medellín', codigo='05001', estado=estado)
        self.contacto = GenContacto.objects.create(
            numero_identificacion='901998045', digito_verificacion='1',
            nombre_corto='ESTRATEGIA & DIGITAL SAS',
            identificacion=GenIdentificacion.objects.create(id=6, nombre='NIT', abreviatura='NIT'),
            tipo_persona=GenTipoPersona.objects.create(id=1, nombre='Jurídica'),
            ciudad=ciudad, direccion='CR 51 9 30', telefono='3044769718', correo='general@x.com',
        )
        self.item = GenItem.objects.create(nombre='ASESORÍA CONTABLE', codigo='SRV01')

    def _cuenta_cobro(self):
        documento = GenDocumento.objects.create(
            documento_tipo=self.tipo, fecha=date(2026, 10, 9), fecha_vence=date(2026, 10, 9),
            numero=45, contacto=self.contacto,
            total=Decimal('150000'), subtotal=Decimal('150000'),
        )
        GenDocumentoDetalle.objects.create(
            documento=documento, item=self.item, cantidad=Decimal('1'),
            precio=Decimal('150000'), total=Decimal('150000'),
        )
        return documento

    def _textos(self, documento):
        textos = []

        def recorrer(elemento):
            if isinstance(elemento, (list, tuple)):
                for item in elemento:
                    recorrer(item)
            elif hasattr(elemento, 'getPlainText'):
                textos.append(elemento.getPlainText())
            elif hasattr(elemento, '_cellvalues'):
                recorrer(elemento._cellvalues)
            elif isinstance(elemento, str):
                textos.append(elemento)

        recorrer(FormatoDocumentoCuentaCobro(documento).construir())
        return ' '.join(textos)

    def test_la_cuenta_de_cobro_usa_su_formato(self):
        documento = self._cuenta_cobro()
        self.assertIs(documento_imprimir._clase_formato(documento), FormatoDocumentoCuentaCobro)

    def test_genera_el_pdf(self):
        contenido, nombre = documento_imprimir.imprimir(
            GenDocumento.objects.filter(pk=self._cuenta_cobro().pk),
        )
        self.assertTrue(contenido.startswith(b'%PDF'))
        self.assertEqual(nombre, 'cuenta_cobro45.pdf')

    def test_lleva_lo_comercial_y_las_firmas(self):
        texto = self._textos(self._cuenta_cobro())

        self.assertIn('CUENTA COBRO', texto)
        self.assertIn('DATOS DE LA CUENTA DE COBRO', texto)
        self.assertNotIn('DATOS DE LA FACTURA', texto)
        self.assertIn('NIT 901998045-1', texto)
        self.assertIn('SRV01', texto)
        self.assertIn('150,000.00', texto)
        self.assertIn('CIENTO CINCUENTA MIL', texto.upper())
        self.assertIn('ELABORADO POR', texto)
        self.assertIn('ACEPTADA, FIRMADA Y/O SELLO Y FECHA', texto)

    def test_no_lleva_nada_de_la_factura_electronica(self):
        texto = self._textos(self._cuenta_cobro())

        for ausente in ('CUFE', 'RESOLUCIÓN DIAN', 'SIN VALIDAR', 'REPRESENTACIÓN GRÁFICA', 'RedDoc ERP'):
            self.assertNotIn(ausente, texto)


class FormatoDocumentoSoporteTests(TenantTestCase):
    """
    El documento soporte (tipo 11) es la hoja de la factura vista desde la compra: el
    contacto es el vendedor, el código de la DIAN es el CUDS y no lleva el texto
    libre de la factura de venta.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.tipo = GenDocumentoTipo.objects.create(
            id=11, nombre='DOCUMENTO SOPORTE', compra=True,
            documento_clase=GenDocumentoClase.objects.create(id=303, nombre='Documento soporte'),
        )
        pais = GenPais.objects.create(id=250, nombre='Colombia', codigo='CO')
        estado = GenEstado.objects.create(id=1, nombre='Antioquia', codigo='05', pais=pais)
        ciudad = GenCiudad.objects.create(id=1, nombre='Medellín', codigo='05001', estado=estado)
        self.contacto = GenContacto.objects.create(
            numero_identificacion='71234567', nombre_corto='PEDRO PÉREZ & HIJOS',
            identificacion=GenIdentificacion.objects.create(id=3, nombre='Cédula', abreviatura='CC'),
            tipo_persona=GenTipoPersona.objects.create(id=2, nombre='Natural'),
            ciudad=ciudad, direccion='CR 51 9 30', telefono='3044769718', correo='pedro@x.com',
        )
        self.resolucion = GenResolucion.objects.create(
            prefijo='DS', numero='18764109390870', consecutivo_desde=1, consecutivo_hasta=1000,
            fecha_desde=date(2025, 5, 5), fecha_hasta=date(2027, 5, 5),
        )
        self.item = GenItem.objects.create(nombre='TRANSPORTE DE CARGA', codigo='SRV02')

    def _documento_soporte(self, **overrides):
        datos = {
            'documento_tipo': self.tipo, 'fecha': date(2026, 10, 13), 'fecha_vence': date(2026, 10, 13),
            'numero': 87, 'contacto': self.contacto, 'resolucion': self.resolucion,
            'total': Decimal('250000'), 'subtotal': Decimal('250000'),
        }
        datos.update(overrides)
        documento = GenDocumento.objects.create(**datos)
        GenDocumentoDetalle.objects.create(
            documento=documento, item=self.item, cantidad=Decimal('1'),
            precio=Decimal('250000'), total=Decimal('250000'),
        )
        return documento

    def _textos(self, documento):
        textos = []

        def recorrer(elemento):
            if isinstance(elemento, (list, tuple)):
                for item in elemento:
                    recorrer(item)
            elif hasattr(elemento, 'getPlainText'):
                textos.append(elemento.getPlainText())
            elif hasattr(elemento, '_cellvalues'):
                recorrer(elemento._cellvalues)
            elif isinstance(elemento, str):
                textos.append(elemento)

        recorrer(FormatoDocumentoSoporte(documento).construir())
        return ' '.join(textos)

    def test_el_documento_soporte_usa_su_formato(self):
        documento = self._documento_soporte()
        self.assertIs(documento_imprimir._clase_formato(documento), FormatoDocumentoSoporte)

    def test_genera_el_pdf(self):
        contenido, nombre = documento_imprimir.imprimir(
            GenDocumento.objects.filter(pk=self._documento_soporte().pk),
        )
        self.assertTrue(contenido.startswith(b'%PDF'))
        self.assertEqual(nombre, 'documento_soporte87.pdf')

    def test_lleva_al_vendedor_el_numero_con_prefijo_y_la_resolucion(self):
        texto = self._textos(self._documento_soporte())

        self.assertIn('DOCUMENTO SOPORTE', texto)
        self.assertIn('DS87', texto)
        self.assertIn('DATOS DEL DOCUMENTO SOPORTE', texto)
        self.assertIn('VENDEDOR', texto)
        self.assertIn('PROVEEDOR:', texto)
        self.assertIn('PEDRO PÉREZ & HIJOS', texto)
        self.assertIn('CC 71234567', texto)
        self.assertIn('SRV02', texto)
        self.assertIn('250,000.00', texto)
        self.assertIn('DOSCIENTOS CINCUENTA MIL', texto.upper())
        self.assertIn('18764109390870', texto)
        self.assertIn('rango del 1 al 1000', texto)
        self.assertIn('NO OBLIGADOS A FACTURAR', texto)
        self.assertIn('RedDoc ERP', texto)

    def test_no_se_presenta_como_factura_de_venta(self):
        texto = self._textos(self._documento_soporte(cue='abc123'))

        for ausente in ('ADQUIRIENTE', 'CLIENTE', 'DATOS DE LA FACTURA', 'CUFE', 'FACTURA ELECTRÓNICA DE VENTA'):
            self.assertNotIn(ausente, texto)
        self.assertIn('CUDS', texto)
        self.assertIn('abc123', texto)

    def test_sin_validar_avisa_que_falta_el_cuds(self):
        documento = self._documento_soporte()

        self.assertIn('todavía no tiene CUDS', self._textos(documento))
        contenido = FormatoDocumentoSoporte._contenido_qr_sin_validar(documento, None)
        self.assertTrue(contenido.startswith('DOCUMENTO SOPORTE SIN VALIDAR ANTE LA DIAN'))

    def test_no_lleva_el_texto_libre_de_la_factura_de_venta(self):
        GenConfiguracion.objects.update_or_create(id=1, defaults={
            'ven_factura_informacion_superior': 'Somos responsables de IVA',
            'ven_factura_informacion_inferior': 'Consignar en Bancolombia ahorros 123',
        })
        texto = self._textos(self._documento_soporte())

        self.assertNotIn('Somos responsables de IVA', texto)
        self.assertNotIn('Consignar en Bancolombia', texto)


class FormatoFacturaTests(TenantTestCase):
    """
    La factura de venta (tipo 1) sale con su propio formato. Se revisa el contenido
    de los flowables y no el PDF: el PDF comprimido no se puede leer, y lo que
    importa es qué datos llegan a la hoja.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.tipo = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA ELECTRÓNICA DE VENTA', venta=True,
            documento_clase=GenDocumentoClase.objects.create(id=100, nombre='Factura venta'),
        )
        pais = GenPais.objects.create(id=250, nombre='Colombia', codigo='CO')
        estado = GenEstado.objects.create(id=1, nombre='Antioquia', codigo='05', pais=pais)
        ciudad = GenCiudad.objects.create(id=1, nombre='Medellín', codigo='05001', estado=estado)
        self.contacto = GenContacto.objects.create(
            numero_identificacion='901998045', digito_verificacion='1',
            nombre_corto='ESTRATEGIA & DIGITAL SAS',
            identificacion=GenIdentificacion.objects.create(id=6, nombre='NIT', abreviatura='NIT'),
            tipo_persona=GenTipoPersona.objects.create(id=1, nombre='Jurídica'),
            ciudad=ciudad, direccion='CR 51 9 30', telefono='3044769718',
            correo='general@x.com', correo_facturacion_electronica='facturas@x.com',
        )
        self.resolucion = GenResolucion.objects.create(
            prefijo='FE', numero='18764109390869', consecutivo_desde=2552, consecutivo_hasta=4000,
            fecha_desde=date(2025, 5, 5), fecha_hasta=date(2027, 5, 5),
        )
        self.item = GenItem.objects.create(nombre='FIRMA DIGITAL', codigo='42359505')

    def _factura(self, **overrides):
        datos = {
            'documento_tipo': self.tipo, 'fecha': date(2026, 9, 17), 'fecha_vence': date(2026, 9, 17),
            'numero': 2813, 'contacto': self.contacto, 'resolucion': self.resolucion,
            'total': Decimal('60000'), 'subtotal': Decimal('60000'),
        }
        datos.update(overrides)
        documento = GenDocumento.objects.create(**datos)
        GenDocumentoDetalle.objects.create(
            documento=documento, item=self.item, cantidad=Decimal('1'),
            precio=Decimal('60000'), total=Decimal('60000'),
        )
        return documento

    def _textos(self, documento):
        """Todo el texto de la hoja, en una sola cadena."""
        textos = []

        def recorrer(elemento):
            if isinstance(elemento, (list, tuple)):
                for item in elemento:
                    recorrer(item)
            elif hasattr(elemento, 'getPlainText'):
                textos.append(elemento.getPlainText())
            elif hasattr(elemento, '_cellvalues'):
                recorrer(elemento._cellvalues)
            elif isinstance(elemento, str):
                textos.append(elemento)

        recorrer(FormatoDocumentoFactura(documento).construir())
        return ' '.join(textos)

    def test_la_descripcion_lleva_la_referencia_del_item(self):
        self.item.referencia = 'XYZ-01'
        self.item.save()

        self.assertIn('FIRMA DIGITAL Ref: XYZ-01', self._textos(self._factura()))

    def test_sin_referencia_no_sale_ref(self):
        self.assertNotIn('Ref:', self._textos(self._factura()))

    def test_la_factura_de_venta_usa_su_formato(self):
        documento = self._factura()
        self.assertIs(documento_imprimir._clase_formato(documento), FormatoDocumentoFactura)

    def test_otro_tipo_sigue_con_el_generico(self):
        otro = GenDocumentoTipo.objects.create(id=2, nombre='NOTA')
        documento = self._factura(documento_tipo=otro)
        self.assertIsNot(documento_imprimir._clase_formato(documento), FormatoDocumentoFactura)

    def test_genera_el_pdf(self):
        contenido, nombre = documento_imprimir.imprimir(GenDocumento.objects.filter(pk=self._factura().pk))
        self.assertTrue(contenido.startswith(b'%PDF'))
        self.assertEqual(nombre, 'factura_electronica_de_venta2813.pdf')

    def test_lleva_numero_con_prefijo_adquiriente_y_resolucion(self):
        texto = self._textos(self._factura())

        self.assertIn('FE2813', texto)
        self.assertIn('NIT 901998045-1', texto)
        self.assertIn('facturas@x.com', texto)
        self.assertIn('42359505', texto)
        self.assertIn('18764109390869', texto)
        self.assertIn('rango del 2552 al 4000', texto)
        self.assertIn('RedDoc ERP', texto)
        self.assertIn('SEMÁNTICA DIGITAL S.A.S. — NIT 901192048-4', texto)
        self.assertIn('Software propio', texto)
        self.assertNotIn('PROVEEDOR TECNOLÓGICO', texto)
        self.assertIn('SESENTA MIL', texto.upper())

    def test_el_encabezado_propio_lleva_la_empresa_el_titulo_y_el_numero(self):
        GenConfiguracion.objects.update_or_create(id=1, defaults={
            'gen_empresa_razon_social': 'Semantica Digital SAS',
            'gen_empresa_numero_identificacion': '901192048', 'gen_empresa_digito_verificacion': '4',
            'gen_empresa_direccion': 'CL 9 SUR # 50 FF 165', 'gen_empresa_telefono': '3044769718',
            'gen_empresa_tipo_persona_id': 1, 'gen_empresa_ciudad_id': 1,
        })
        texto = self._textos(self._factura())

        self.assertIn('SEMANTICA DIGITAL SAS', texto)
        self.assertIn('NIT: 901192048-4 - PERSONA JURÍDICA', texto)
        # Solo la ciudad, sin el departamento.
        self.assertIn('DIRECCIÓN: CL 9 SUR # 50 FF 165 - MEDELLÍN', texto)
        self.assertNotIn('MEDELLÍN - ', texto)
        self.assertIn('TEL: 3044769718', texto)
        self.assertIn('FACTURA ELECTRÓNICA DE VENTA', texto)
        # La fecha va una sola vez, en los datos de la factura, no repetida en el encabezado.
        self.assertNotIn('Fecha de emisión', texto)
        self.assertIn('FECHA EMISIÓN', texto)

    def test_la_informacion_superior_sale_con_sus_saltos_de_linea_y_escapada(self):
        GenConfiguracion.objects.update_or_create(id=1, defaults={
            'ven_factura_informacion_superior': 'Responsables de IVA & ICA\r\nNo somos grandes contribuyentes',
        })
        parrafos = self._parrafos_informacion(self._factura())

        self.assertEqual(len(parrafos), 1)
        self.assertEqual(
            parrafos[0].text, 'Responsables de IVA &amp; ICA<br/>No somos grandes contribuyentes',
        )
        # Va en el bloque de la empresa, no suelta entre el encabezado y las partes.
        formato = FormatoDocumentoFactura(self._factura())
        self.assertFalse([e for e in formato.construir() if isinstance(e, Paragraph)])

    def test_sin_informacion_superior_no_sale_ningun_parrafo_suelto(self):
        for valor in (None, '', '   '):
            with self.subTest(valor=valor):
                GenConfiguracion.objects.update_or_create(id=1, defaults={'ven_factura_informacion_superior': valor})

                self.assertEqual(self._parrafos_informacion(self._factura()), [])

    def test_la_informacion_inferior_va_bajo_informacion_de_pago(self):
        GenConfiguracion.objects.update_or_create(id=1, defaults={
            'ven_factura_informacion_inferior': 'Consignar en Bancolombia ahorros 123 & Davivienda\r\nNequi 3001234567',
        })
        documento = self._factura()

        parrafos = self._parrafos_informacion(documento, estilo='factura_informacion_pago')
        self.assertEqual(len(parrafos), 1)
        self.assertEqual(parrafos[0].text, 'Consignar en Bancolombia ahorros 123 &amp; Davivienda<br/>Nequi 3001234567')
        # Justo después del título, en el bloque de las notas.
        notas = FormatoDocumentoFactura(documento)._notas(
            documento, GenConfiguracion.objects.get(id=1), FormatoDocumentoFactura._estilos(),
        )
        textos = [e.text for e in notas if isinstance(e, Paragraph)]
        self.assertTrue(textos[-2].startswith('<b>INFORMACIÓN DE PAGO:</b>'))
        self.assertEqual(textos[-1], parrafos[0].text)

    def test_sin_informacion_inferior_las_notas_terminan_en_el_titulo(self):
        for valor in (None, '', '  '):
            with self.subTest(valor=valor):
                GenConfiguracion.objects.update_or_create(id=1, defaults={'ven_factura_informacion_inferior': valor})

                self.assertEqual(self._parrafos_informacion(self._factura(), estilo='factura_informacion_pago'), [])

    def _parrafos_informacion(self, documento, estilo='factura_informacion'):
        """Los párrafos con el estilo dado, estén donde estén en la hoja."""
        encontrados = []

        def recorrer(elemento):
            if isinstance(elemento, (list, tuple)):
                for item in elemento:
                    recorrer(item)
            elif isinstance(elemento, Paragraph):
                if elemento.style.name == estilo:
                    encontrados.append(elemento)
            elif hasattr(elemento, '_cellvalues'):
                recorrer(elemento._cellvalues)

        recorrer(FormatoDocumentoFactura(documento).construir())
        return encontrados

    def test_los_totales_traen_un_renglon_por_impuesto_con_su_nombre(self):
        documento = self._factura()
        iva = GenImpuesto.objects.create(nombre='IVA 19%', nombre_extendido='IVA', porcentaje=19, operacion=1)
        iva_5 = GenImpuesto.objects.create(nombre='IVA 5%', nombre_extendido='IVA', porcentaje=5, operacion=1)
        retencion = GenImpuesto.objects.create(
            nombre='RTEFTE 4%', nombre_extendido='Retención', porcentaje=4, operacion=-1,
        )
        primera = documento.documentos_detalles_documento_rel.get()
        segunda = GenDocumentoDetalle.objects.create(
            documento=documento, item=self.item, cantidad=Decimal('1'), precio=Decimal('40000'),
        )
        # El mismo IVA en dos líneas se suma en un renglón; dos IVA distintos son dos renglones.
        for detalle, impuesto, total in (
            (primera, iva, '11400'), (segunda, iva, '7600'), (segunda, iva_5, '2000'), (primera, retencion, '2400'),
        ):
            GenDocumentoImpuesto.objects.create(documento_detalle=detalle, impuesto=impuesto, total=Decimal(total))

        formato = FormatoDocumentoFactura(documento)
        self.assertEqual(formato._impuestos_por_nombre(documento), [
            ('IVA 19%', Decimal('19000')), ('IVA 5%', Decimal('2000')), ('RTEFTE 4%', Decimal('2400')),
        ])
        texto = self._textos(documento)
        self.assertIn('IVA 19%', texto)
        self.assertIn('19,000.00', texto)
        self.assertIn('RTEFTE 4%', texto)
        self.assertIn('2,400.00', texto)
        self.assertNotIn('Retenciones', texto)

    def test_sin_impuestos_los_totales_no_inventan_renglones(self):
        documento = self._factura()

        self.assertEqual(FormatoDocumentoFactura(documento)._impuestos_por_nombre(documento), [])
        texto = self._textos(documento)
        self.assertIn('Subtotal', texto)
        self.assertNotIn('Impuestos', texto)

    def _contenido_qr(self, documento):
        dibujo = FormatoDocumentoFactura._qr(documento, GenConfiguracion.objects.first())
        return dibujo.contents[0].value

    def test_sin_validar_el_qr_lleva_los_datos_de_la_factura_y_no_la_consulta_dian(self):
        GenConfiguracion.objects.update_or_create(id=1, defaults={
            'gen_empresa_numero_identificacion': '901192048', 'gen_empresa_digito_verificacion': '4',
        })
        contenido = self._contenido_qr(self._factura())

        self.assertEqual(contenido.splitlines(), [
            'FACTURA SIN VALIDAR ANTE LA DIAN',
            'NumFac: FE2813',
            'FecFac: 2026-09-17',
            'NitFac: 901192048-4',
            'DocAdq: 901998045',
            'ValFac: 60000.00',
            'ValIva: 0.00',
            'ValTolFac: 60000.00',
        ])
        self.assertNotIn('catalogo-vpfe', contenido)
        self.assertNotIn('CUFE', contenido)

    def test_el_qr_sin_validar_aguanta_una_factura_a_medio_llenar(self):
        contenido = self._contenido_qr(self._factura(contacto=None, resolucion=None, numero=None))

        self.assertIn('NumFac: \n', contenido)
        self.assertIn('DocAdq: \n', contenido)
        self.assertTrue(contenido.startswith('FACTURA SIN VALIDAR ANTE LA DIAN'))

    def test_validada_el_qr_es_el_de_rededoc_o_la_consulta_por_cufe(self):
        con_cufe = self._factura(cue='abc123')
        self.assertEqual(self._contenido_qr(con_cufe), URL_CONSULTA_DIAN.format(cufe='abc123'))

        con_qr = self._factura(cue='abc123', qr='https://rededoc.co/qr/abc123')
        self.assertEqual(self._contenido_qr(con_qr), 'https://rededoc.co/qr/abc123')

    def test_la_factura_no_lleva_firmas(self):
        texto = self._textos(self._factura())

        self.assertNotIn('ELABORADO POR', texto)
        self.assertNotIn('ACEPTADA, FIRMADA', texto)

    def test_sin_configuracion_de_empresa_se_imprime_igual(self):
        GenConfiguracion.objects.all().delete()
        contenido, _ = documento_imprimir.imprimir(GenDocumento.objects.filter(pk=self._factura().pk))
        self.assertTrue(contenido.startswith(b'%PDF'))

    def test_un_ampersand_en_los_datos_no_rompe_la_hoja(self):
        """`Paragraph` interpreta marcado: sin escapar, «&» rompe la construcción."""
        texto = self._textos(self._factura())
        self.assertIn('ESTRATEGIA & DIGITAL SAS', texto)

    def test_validada_lleva_cufe_y_fecha_de_validacion(self):
        documento = self._factura(
            cue='7c6f490a8c42bdff', fecha_validacion=timezone.make_aware(datetime(2026, 9, 17, 14, 16, 53)),
        )
        texto = self._textos(documento)

        self.assertIn('7c6f490a8c42bdff', texto)
        self.assertIn('2026-09-17 14:16:53', texto)
        self.assertNotIn('SIN VALIDAR', texto)
        contenido, _ = documento_imprimir.imprimir(GenDocumento.objects.filter(pk=documento.pk))
        self.assertTrue(contenido.startswith(b'%PDF'))

    def test_sin_cufe_avisa_que_no_esta_validada(self):
        texto = self._textos(self._factura())
        self.assertIn('SIN VALIDAR ANTE LA DIAN', texto)

    def test_una_factura_a_medio_llenar_se_imprime_igual(self):
        """Sin cliente, sin resolución y sin número: sirve para revisarla antes de aprobar."""
        documento = self._factura(contacto=None, resolucion=None, numero=None)
        texto = self._textos(documento)

        # Sin número el recuadro queda en blanco, no con un texto de relleno.
        self.assertNotIn('SIN NUMERAR', texto)
        self.assertNotIn('None', texto)
        contenido, _ = documento_imprimir.imprimir(GenDocumento.objects.filter(pk=documento.pk))
        self.assertTrue(contenido.startswith(b'%PDF'))

    # ---- número de página ----

    def _numeros_de_pagina(self, documentos):
        """Los «(página, total)» que se dibujaron, en orden, sin leer el PDF."""
        dibujados = []

        class Capturador(documento_imprimir.CanvasNumerado):
            def numero_pagina(self, pagina, total):
                dibujados.append((pagina, total))
                super().numero_pagina(pagina, total)

        with mock.patch.object(documento_imprimir, 'CanvasNumerado', Capturador):
            documento_imprimir.imprimir(GenDocumento.objects.filter(pk__in=[d.pk for d in documentos]).order_by('pk'))
        return dibujados

    def _factura_larga(self, **overrides):
        documento = self._factura(**overrides)
        for _ in range(60):
            GenDocumentoDetalle.objects.create(
                documento=documento, item=self.item, cantidad=Decimal('1'),
                precio=Decimal('1000'), total=Decimal('1000'),
            )
        return documento

    def test_una_factura_de_una_hoja_dice_1_de_1(self):
        self.assertEqual(self._numeros_de_pagina([self._factura()]), [(1, 1)])

    def test_una_factura_larga_numera_todas_sus_hojas(self):
        numeros = self._numeros_de_pagina([self._factura_larga()])

        total = len(numeros)
        self.assertGreater(total, 1)
        self.assertEqual(numeros, [(pagina, total) for pagina in range(1, total + 1)])

    def test_cada_factura_de_un_lote_cuenta_sus_propias_hojas(self):
        larga = self._factura_larga()
        corta = self._factura(numero=2814)

        numeros = self._numeros_de_pagina([larga, corta])

        paginas_larga = numeros[0][1]
        self.assertEqual(numeros[:paginas_larga], [(p, paginas_larga) for p in range(1, paginas_larga + 1)])
        self.assertEqual(numeros[paginas_larga:], [(1, 1)])

    def test_un_documento_que_no_numera_no_suma_hojas_a_la_factura(self):
        """El documento sin numerar que va después de una factura no cuenta como hoja suya."""
        # Un tipo sin formato propio, que cae en el genérico (no numera). No sirve
        # cualquier id bajo: el 2 era uno así hasta que pasó a ser la nota crédito,
        # que hereda de la factura y sí numera.
        otro = GenDocumentoTipo.objects.create(id=999, nombre='OTRO')
        factura = self._factura()
        sin_numerar = self._factura(documento_tipo=otro)
        self.assertIs(documento_imprimir._clase_formato(sin_numerar), FormatoDocumentoGenerico)

        self.assertEqual(self._numeros_de_pagina([factura, sin_numerar]), [(1, 1)])


def _contacto_facturacion(correo_facturacion='facturas@x.com'):
    """Un cliente con lo mínimo para notificarle, y con el correo de facturación dado."""
    pais = GenPais.objects.create(id=250, nombre='Colombia', codigo='CO')
    estado = GenEstado.objects.create(id=1, nombre='Antioquia', codigo='05', pais=pais)
    return GenContacto.objects.create(
        numero_identificacion='901998045', nombre_corto='CLIENTE SAS',
        identificacion=GenIdentificacion.objects.create(id=6, nombre='NIT', abreviatura='NIT'),
        tipo_persona=GenTipoPersona.objects.create(id=1, nombre='Jurídica'),
        ciudad=GenCiudad.objects.create(id=1, nombre='Medellín', codigo='05001', estado=estado),
        direccion='CR 51 9 30', telefono='3044769718', correo='general@x.com',
        correo_facturacion_electronica=correo_facturacion,
    )


class FormatoPosTests(TenantTestCase):
    """
    Tiquete POS (tipo 27) y POS electrónico (tipo 24): rollo de 80 mm con el alto
    del tiquete, montos sin decimales y, en el electrónico, lo de la DIAN al final.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        clase = GenDocumentoClase.objects.create(id=100, nombre='Factura venta')
        self.tipo_pos = GenDocumentoTipo.objects.create(
            id=27, nombre='FACTURA POS', venta=True, documento_clase=clase,
        )
        self.tipo_pos_electronico = GenDocumentoTipo.objects.create(
            id=24, nombre='FACTURA POS ELECTRÓNICA', venta=True, documento_clase=clase,
        )
        self.tipo_factura = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', venta=True, documento_clase=clase,
        )
        pais = GenPais.objects.create(id=250, nombre='Colombia', codigo='CO')
        estado = GenEstado.objects.create(id=1, nombre='Antioquia', codigo='05', pais=pais)
        ciudad = GenCiudad.objects.create(id=1, nombre='Medellín', codigo='05001', estado=estado)
        self.contacto = GenContacto.objects.create(
            numero_identificacion='1036000000', nombre_corto='JUAN PÉREZ',
            identificacion=GenIdentificacion.objects.create(id=3, nombre='CC', abreviatura='CC'),
            tipo_persona=GenTipoPersona.objects.create(id=2, nombre='Natural'),
            ciudad=ciudad, direccion='CL 10 20 30', telefono='3001234567', correo='j@x.com',
        )
        self.resolucion = GenResolucion.objects.create(
            prefijo='FEPS', numero='18764000000001', consecutivo_desde=1, consecutivo_hasta=5000,
            fecha_desde=date(2025, 1, 1), fecha_hasta=date(2027, 1, 1),
        )
        self.item = GenItem.objects.create(nombre='CAFÉ', codigo='C01')
        self.iva = GenImpuesto.objects.create(
            nombre='IVA 19%', nombre_extendido='IVA 19% ventas', porcentaje=19, operacion=1,
        )

    def _pos(self, tipo=None, impuesto=True, **overrides):
        datos = {
            'documento_tipo': tipo or self.tipo_pos, 'fecha': date(2026, 10, 16), 'numero': 1284,
            'contacto': self.contacto, 'resolucion': self.resolucion,
            'subtotal': Decimal('10000'), 'impuesto': Decimal('1900'), 'total': Decimal('11900'),
        }
        datos.update(overrides)
        documento = GenDocumento.objects.create(**datos)
        detalle = GenDocumentoDetalle.objects.create(
            documento=documento, item=self.item, cantidad=Decimal('1.000000'),
            precio=Decimal('10000'), subtotal=Decimal('10000'), total=Decimal('11900'),
        )
        if impuesto:
            GenDocumentoImpuesto.objects.create(
                documento_detalle=detalle, impuesto=self.iva, base=Decimal('10000'), total=Decimal('1900'),
            )
        return documento

    @staticmethod
    def _textos(formato):
        textos = []

        def recorrer(elemento):
            if isinstance(elemento, (list, tuple)):
                for item in elemento:
                    recorrer(item)
            elif hasattr(elemento, 'getPlainText'):
                textos.append(elemento.getPlainText())
            elif hasattr(elemento, '_cellvalues'):
                recorrer(elemento._cellvalues)

        recorrer(formato.construir())
        return textos

    def _texto(self, documento, clase=FormatoDocumentoPos):
        return ' | '.join(self._textos(clase(documento)))

    @staticmethod
    def _paginas(contenido):
        """El tamaño (ancho, alto) de cada página, leído del `MediaBox` del PDF."""
        return [
            (float(ancho), float(alto))
            for ancho, alto in re.findall(rb'/MediaBox \[ 0 0 ([\d.]+) ([\d.]+) \]', contenido)
        ]

    def test_cada_tipo_usa_su_formato(self):
        self.assertIs(documento_imprimir._clase_formato(self._pos()), FormatoDocumentoPos)
        self.assertIs(
            documento_imprimir._clase_formato(self._pos(tipo=self.tipo_pos_electronico)),
            FormatoDocumentoPosElectronico,
        )

    def test_una_sola_pagina_de_80_mm_con_el_alto_medido(self):
        contenido, _ = documento_imprimir.imprimir(GenDocumento.objects.filter(pk=self._pos().pk))

        paginas = self._paginas(contenido)
        self.assertEqual(len(paginas), 1)
        ancho, alto = paginas[0]
        self.assertAlmostEqual(ancho, 226.77, places=1)
        # Ni la hoja carta ni un rollo infinito: lo que mide el tiquete.
        self.assertLess(alto, 792)
        self.assertGreater(alto, 200)

    def test_un_tiquete_largo_sigue_en_una_hoja(self):
        documento = self._pos()
        for _ in range(60):
            GenDocumentoDetalle.objects.create(
                documento=documento, item=self.item, cantidad=Decimal('1'), subtotal=Decimal('100'),
            )

        contenido, _ = documento_imprimir.imprimir(GenDocumento.objects.filter(pk=documento.pk))

        paginas = self._paginas(contenido)
        self.assertEqual(len(paginas), 1)
        self.assertGreater(paginas[0][1], 792)

    def test_un_lote_mixto_lleva_un_tamano_por_pagina(self):
        pos = self._pos()
        factura = self._pos(tipo=self.tipo_factura, numero=99)

        contenido, _ = documento_imprimir.imprimir(
            GenDocumento.objects.filter(pk__in=[pos.pk, factura.pk]).order_by('documento_tipo_id'),
        )

        paginas = self._paginas(contenido)
        self.assertEqual(len(paginas), 2)
        anchos = sorted(round(ancho, 1) for ancho, _ in paginas)
        self.assertEqual(anchos, [226.8, 612.0])

    def test_montos_sin_decimales_cantidad_sin_ceros_y_numero_con_prefijo(self):
        texto = self._texto(self._pos())

        self.assertIn('PRE CUENTA N° FEPS1284', texto)
        self.assertIn('11,900', texto)
        self.assertNotIn('11,900.00', texto)
        self.assertIn('1 x 10,000', texto)
        self.assertNotIn('1.000000', texto)

    def test_el_titulo_lleva_el_tipo_y_sin_numero_lo_dice(self):
        textos = self._textos(FormatoDocumentoPos(self._pos(numero=None)))

        self.assertIn('PRE CUENTA N° SIN NÚMERO', textos)
        # Va después de la empresa y antes de los datos de la venta.
        self.assertLess(textos.index('PRE CUENTA N° SIN NÚMERO'), textos.index('Fecha:'))

    def test_el_pos_lleva_el_aviso_de_pre_cuenta_bajo_el_titulo_y_el_electronico_no(self):
        textos = self._textos(FormatoDocumentoPos(self._pos()))

        aviso = FormatoDocumentoPos.AVISO
        self.assertEqual(textos[textos.index('PRE CUENTA N° FEPS1284') + 1], aviso)
        electronico = self._textos(FormatoDocumentoPosElectronico(self._pos(tipo=self.tipo_pos_electronico)))
        self.assertNotIn(aviso, electronico)
        self.assertIn('FACTURA POS ELECTRÓNICA N° FEPS1284', electronico)

    def test_cada_item_es_su_descripcion_y_debajo_cantidad_por_precio_con_el_valor(self):
        textos = self._textos(FormatoDocumentoPos(self._pos()))

        descripcion = textos.index('CAFÉ (IVA 19%)')
        self.assertEqual(textos[descripcion + 1:descripcion + 3], ['1 x 10,000', '10,000'])

    def test_los_datos_van_en_dos_columnas_y_los_vacios_no_salen(self):
        self.contacto.telefono = ''
        self.contacto.save()

        textos = self._textos(FormatoDocumentoPos(self._pos()))

        self.assertEqual(textos[textos.index('Cliente:') + 1], 'JUAN PÉREZ')
        self.assertNotIn('Teléfono:', textos)
        self.assertNotIn('Soporte:', textos)

    def test_el_soporte_va_despues_del_nit_y_no_sale_el_medio_de_pago(self):
        texto = self._texto(self._pos(soporte='OC-4512'))

        self.assertIn('Nit/C.C: | 1036000000 | Soporte: | OC-4512 | Dirección:', texto)
        self.assertNotIn('Medio de pago', texto)

    def test_los_impuestos_van_entre_parentesis_y_con_su_bloque_de_bases(self):
        texto = self._texto(self._pos())

        self.assertIn('CAFÉ (IVA 19%)', texto)
        self.assertIn('Vr base', texto)
        self.assertIn('IVA 19% ventas', texto)

    def test_sin_impuestos_no_sale_el_bloque_de_bases(self):
        texto = self._texto(self._pos(impuesto=False))

        self.assertIn('CAFÉ |', texto)
        self.assertNotIn('(IVA', texto)
        self.assertNotIn('Vr base', texto)

    def test_el_descuento_solo_sale_si_lo_hay(self):
        self.assertNotIn('Descuento', self._texto(self._pos()))

        texto = self._texto(self._pos(descuento=Decimal('500')))
        self.assertIn('Subtotal: | 10,000 | Descuento: | -500 | Impuestos: | 1,900', texto)

    def test_el_total_va_al_final_y_la_retencion_solo_si_la_hay(self):
        self.assertNotIn('Retención', self._texto(self._pos()))

        texto = self._texto(self._pos(impuesto_retencion=Decimal('250'), total=Decimal('11650')))
        self.assertIn('Impuestos: | 1,900 | Retención: | -250 | TOTAL: | 11,650', texto)

    def test_las_observaciones_solo_salen_si_hay_comentario(self):
        self.assertNotIn('Observaciones', self._texto(self._pos()))

        texto = self._texto(self._pos(comentario='Entregar antes de las 6\nFrágil & caro'))
        # El texto plano del párrafo no trae el `<br/>` del salto de línea.
        self.assertIn('TOTAL: | 11,900 | Observaciones | Entregar antes de las 6Frágil & caro', texto)

    def test_informacion_superior_e_inferior_impresas(self):
        GenConfiguracion.objects.update_or_create(id=1, defaults={
            'ven_pos_informacion_superior': 'Régimen común & IVA',
            'ven_pos_informacion_inferior': 'Gracias por su compra',
        })

        textos = self._textos(FormatoDocumentoPos(self._pos()))

        self.assertIn('Régimen común & IVA', textos)
        self.assertIn('Gracias por su compra', textos)
        # Arriba, antes de los datos de la venta; abajo, después de los totales.
        self.assertLess(textos.index('Régimen común & IVA'), textos.index('PRE CUENTA N° FEPS1284'))
        self.assertGreater(textos.index('Gracias por su compra'), textos.index('Vr base'))

    def test_la_configuracion_expone_la_informacion_del_pos(self):
        from general.serializers.configuracion import GenConfiguracionSerializer

        campos = GenConfiguracionSerializer().fields
        self.assertIn('ven_pos_informacion_superior', campos)
        self.assertIn('ven_pos_informacion_inferior', campos)

    def test_el_pos_no_electronico_no_lleva_nada_de_la_dian(self):
        texto = self._texto(self._pos(cue='a' * 96))

        for ausente in ('CUFE', 'Resolución', 'SIN VALIDAR', 'Fecha validación'):
            self.assertNotIn(ausente, texto)

    def test_el_pos_electronico_lleva_resolucion_cufe_partido_fecha_y_qr(self):
        cufe = 'a' * 48 + 'b' * 48
        documento = self._pos(
            tipo=self.tipo_pos_electronico, cue=cufe,
            fecha_validacion=timezone.make_aware(datetime(2026, 10, 16, 15, 30)),
        )

        with mock.patch.object(documento_pos, 'dibujo_qr', wraps=documento_pos.dibujo_qr) as qr:
            elementos = FormatoDocumentoPosElectronico(documento).construir()
        texto = ' | '.join(self._textos(FormatoDocumentoPosElectronico(documento)))

        self.assertIn('Resolución: 18764000000001', texto)
        self.assertIn('Prefijo: FEPS del 1 al 5000', texto)
        self.assertIn('Fecha validación DIAN: 2026-10-16 15:30:00', texto)
        self.assertNotIn('SIN VALIDAR', texto)
        # 96 caracteres sin espacios: partido a mano en dos renglones de 48.
        cufe_parrafo = next(
            e for e in elementos if isinstance(e, Paragraph) and e.style.name == 'pos_cufe'
        )
        self.assertEqual(cufe_parrafo.text, f'CUFE:<br/>{"a" * 48}<br/>{"b" * 48}')
        configuracion = GenConfiguracion.objects.filter(id=1).first()
        qr.assert_called_once()
        self.assertEqual(
            qr.call_args.args[0], FormatoDocumentoFactura.contenido_qr(documento, configuracion),
        )

    def test_el_pos_electronico_sin_cufe_lleva_el_aviso(self):
        texto = self._texto(self._pos(tipo=self.tipo_pos_electronico), FormatoDocumentoPosElectronico)

        self.assertIn('DOCUMENTO SIN VALIDAR ANTE LA DIAN', texto)
        self.assertNotIn('CUFE:', texto)
        self.assertNotIn('Fecha validación', texto)

    def test_el_pos_electronico_genera_el_pdf(self):
        documento = self._pos(tipo=self.tipo_pos_electronico, cue='c' * 96)

        contenido, nombre = documento_imprimir.imprimir(GenDocumento.objects.filter(pk=documento.pk))

        self.assertTrue(contenido.startswith(b'%PDF'))
        self.assertEqual(len(self._paginas(contenido)), 1)
        self.assertEqual(nombre, 'factura_pos_electronica1284.pdf')


class NotificarTests(TenantTestCase):
    """
    Notificar: solo lo que la DIAN validó, con la representación gráfica que arma
    torio. Rededoc se reemplaza: acá no se sale a la red.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.tipo = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA ELECTRÓNICA DE VENTA', venta=True,
            documento_clase=GenDocumentoClase.objects.create(id=100, nombre='Factura venta'),
        )
        GenParametro.objects.create(id=1, gen_asistente_electronico_venta=False, gen_rededoc_emisor=77)
        self.contacto = _contacto_facturacion()
        self.factory = APIRequestFactory()

    def _documento(self, **overrides):
        datos = {
            'documento_tipo': self.tipo, 'fecha': date(2026, 9, 17), 'numero': 2813,
            'estado_aprobado': True, 'estado_electronico_enviado': True, 'estado_electronico': True,
            'cue': 'cufe-de-prueba', 'electronico_id': uuid_lib.uuid4(), 'contacto': self.contacto,
        }
        datos.update(overrides)
        return GenDocumento.objects.create(**datos)

    def _cliente(self, *respuestas):
        cliente = mock.Mock()
        cliente.notificar_documento.side_effect = list(respuestas) or [
            {'error': False, 'status': 200, 'datos': {'enviado': True}},
        ]
        return cliente

    def _llamar(self, datos, cliente=None):
        cliente = cliente or self._cliente()
        vista = _DocumentoViewSinPermisos.as_view({'post': 'notificar'})
        peticion = self.factory.post('/general/documento/notificar/', datos, format='json')
        force_authenticate(peticion, user=SegUsuario(id=1))
        with mock.patch.object(factura_electronica, 'Rededoc', return_value=cliente):
            return vista(peticion)

    def test_notifica_con_la_representacion_grafica_y_lo_marca(self):
        documento = self._documento()
        cliente = self._cliente()

        respuesta = self._llamar({'ids': [documento.id]}, cliente)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data, {'notificados': [documento.id]})
        documento_id, pdf, nombre, correo = cliente.notificar_documento.call_args.args
        self.assertEqual(documento_id, documento.electronico_id)
        self.assertTrue(pdf.startswith(b'%PDF'))
        self.assertEqual(nombre, 'factura_electronica_de_venta2813.pdf')
        self.assertEqual(correo, self.contacto.correo_facturacion_electronica)
        documento.refresh_from_db()
        self.assertTrue(documento.estado_electronico_notificado)

    def test_manda_el_correo_de_facturacion_sin_espacios(self):
        self.contacto.correo_facturacion_electronica = '  facturas@cliente.com '
        self.contacto.save(update_fields=['correo_facturacion_electronica'])
        cliente = self._cliente()

        self._llamar({'ids': [self._documento().id]}, cliente)

        self.assertEqual(cliente.notificar_documento.call_args.args[3], 'facturas@cliente.com')

    def test_uno_ya_notificado_se_puede_reenviar(self):
        documento = self._documento(estado_electronico_notificado=True)
        self.assertEqual(self._llamar({'ids': [documento.id]}).status_code, 200)

    def test_si_rededoc_rechaza_uno_los_anteriores_quedan_notificados(self):
        uno = self._documento()
        dos = self._documento(numero=2814)
        cliente = self._cliente(
            {'error': False, 'status': 200, 'datos': {}},
            {'error': True, 'status': 400, 'datos': {'detail': 'El adquiriente no tiene correo.'}},
        )

        respuesta = self._llamar({'ids': [uno.id, dos.id]}, cliente)

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(respuesta.data['notificados'], [uno.id])
        self.assertEqual(respuesta.data['documento'], dos.id)
        self.assertEqual(respuesta.data['error'], {'detail': 'El adquiriente no tiene correo.'})
        self.assertIn('no pudo notificar', respuesta.data['detail'])
        dos.refresh_from_db()
        self.assertFalse(dos.estado_electronico_notificado)

    def test_rededoc_caido_responde_502(self):
        documento = self._documento()
        cliente = self._cliente({'error': True, 'status': 0, 'datos': {'mensaje': 'timeout'}})
        self.assertEqual(self._llamar({'ids': [documento.id]}, cliente).status_code, 502)

    # ---- validaciones: cortan el lote sin enviar nada ----

    def _no_envia(self, datos, esperado_status, esperado_texto):
        cliente = self._cliente()
        respuesta = self._llamar(datos, cliente)
        self.assertEqual(respuesta.status_code, esperado_status)
        self.assertIn(esperado_texto, respuesta.data['detail'])
        cliente.notificar_documento.assert_not_called()

    def test_sin_ids_responde_400(self):
        self.assertEqual(self._llamar({'ids': []}).status_code, 400)

    def test_con_el_asistente_sin_terminar_no_notifica(self):
        GenParametro.objects.filter(id=1).update(gen_asistente_electronico_venta=True)
        self._no_envia({'ids': [self._documento().id]}, 400, 'no ha terminado el asistente')

    def test_un_documento_inexistente_responde_404(self):
        self._no_envia({'ids': [self._documento().id, 999999]}, 404, '999999')

    def test_uno_sin_validar_no_se_notifica(self):
        """La DIAN no lo aceptó: entregarlo haría creer al cliente que tiene una factura válida."""
        documento = self._documento(estado_electronico=False, cue=None)
        self._no_envia({'ids': [documento.id]}, 400, 'no ha sido validado')

    def test_sin_estado_electronico_no_se_notifica_aunque_tenga_cufe(self):
        """Lo que decide es `estado_electronico`: un CUFE solo no prueba que la DIAN lo aceptó."""
        documento = self._documento(estado_electronico=False, cue='cufe-de-prueba')
        self._no_envia({'ids': [documento.id]}, 400, 'no ha sido validado')

    def test_sin_correo_de_facturacion_se_notifica_al_correo_general(self):
        GenContacto.objects.filter(pk=self.contacto.pk).update(correo_facturacion_electronica='  ')
        cliente = self._cliente()

        respuesta = self._llamar({'ids': [self._documento().id]}, cliente)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(cliente.notificar_documento.call_args.args[3], 'general@x.com')

    def test_sin_ningun_correo_no_se_notifica(self):
        GenContacto.objects.filter(pk=self.contacto.pk).update(correo_facturacion_electronica=None, correo='')
        self._no_envia({'ids': [self._documento().id]}, 400, 'no tiene correo')

    def test_sin_cliente_no_se_notifica(self):
        self._no_envia({'ids': [self._documento(contacto=None).id]}, 400, 'no tiene correo')

    def test_uno_sin_validar_no_deja_notificar_los_validados(self):
        valido = self._documento()
        sin_validar = self._documento(numero=2814, estado_electronico=False, cue=None)
        self._no_envia({'ids': [valido.id, sin_validar.id]}, 400, 'no ha sido validado')


class ElectronicoLogTests(TenantTestCase):
    """
    El registro de envíos de un documento notificado, que se le pide a zinc por
    el id del documento en rededoc. Zinc se reemplaza: acá no se sale a la red.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.tipo = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', documento_clase=GenDocumentoClase.objects.create(id=100, nombre='FV'),
        )
        self.contacto = _contacto_facturacion()
        self.factory = APIRequestFactory()
        self.log = [{'correo': 'facturas@x.com', 'estado': 'entregado'}]

    def _documento(self, **overrides):
        datos = {
            'documento_tipo': self.tipo, 'fecha': date(2026, 9, 17), 'estado_aprobado': True,
            'estado_electronico_notificado': True, 'electronico_id': uuid_lib.uuid4(),
            'contacto': self.contacto,
        }
        datos.update(overrides)
        return GenDocumento.objects.create(**datos)

    def _zinc(self, status=200, datos=None):
        zinc = mock.Mock(spec=Zinc)
        zinc.log_envio.return_value = {
            'error': status != 200, 'status': status,
            'datos': {'log': self.log} if datos is None else datos,
        }
        return zinc

    def _llamar(self, datos, zinc=None):
        vista = _DocumentoViewSinPermisos.as_view({'post': 'electronico_log'})
        peticion = self.factory.post('/general/documento/electronico-log/', datos, format='json')
        force_authenticate(peticion, user=SegUsuario(id=1))
        with mock.patch.object(factura_electronica, 'Zinc', return_value=zinc or self._zinc()):
            return vista(peticion)

    def test_pide_el_log_por_el_id_electronico_y_lo_devuelve(self):
        documento = self._documento()
        zinc = self._zinc()

        respuesta = self._llamar({'id': documento.id}, zinc)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data, {'log': self.log})
        zinc.log_envio.assert_called_once_with(str(documento.electronico_id))

    def test_sin_log_en_la_respuesta_devuelve_la_lista_vacia(self):
        respuesta = self._llamar({'id': self._documento().id}, self._zinc(datos={}))

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data, {'log': []})

    def test_exige_el_id(self):
        zinc = self._zinc()

        respuesta = self._llamar({}, zinc)

        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('detail', respuesta.data)
        zinc.log_envio.assert_not_called()

    def test_un_documento_que_no_existe_es_404(self):
        zinc = self._zinc()

        respuesta = self._llamar({'id': 999999}, zinc)

        self.assertEqual(respuesta.status_code, 404)
        zinc.log_envio.assert_not_called()

    def test_sin_notificar_o_sin_id_electronico_es_400_y_no_llama_a_zinc(self):
        casos = {
            'nunca ha sido notificado': {'estado_electronico_notificado': False},
            'no tiene id electrónico': {'electronico_id': None},
        }
        for mensaje, overrides in casos.items():
            with self.subTest(mensaje=mensaje):
                zinc = self._zinc()

                respuesta = self._llamar({'id': self._documento(**overrides).id}, zinc)

                self.assertEqual(respuesta.status_code, 400)
                self.assertIn(mensaje, respuesta.data['detail'])
                zinc.log_envio.assert_not_called()

    def test_si_zinc_no_responde_es_502(self):
        respuesta = self._llamar({'id': self._documento().id}, self._zinc(status=500, datos={}))

        self.assertEqual(respuesta.status_code, 502)
        self.assertIn('detail', respuesta.data)


class ZincLogEnvioTests(SimpleTestCase):
    """El cliente de zinc para el registro de envíos. No sale a la red."""

    def test_manda_la_aplicacion_y_el_id_del_documento(self):
        respuesta = mock.Mock(status_code=200)
        respuesta.json.return_value = {'log': [{'estado': 'entregado'}]}
        with mock.patch('utilidades.zinc.httpx.post', return_value=respuesta) as peticion:
            resultado = Zinc().log_envio('0b8f3c2e-5d7a-4e1b-9c6f-2a4d8e7b1f90')

        self.assertEqual(peticion.call_args.args[0], settings.ZINC_URL + '/api/externo/log_envio')
        self.assertEqual(peticion.call_args.kwargs['json'], {
            'aplicacion': 'nobelio',
            'codigoDocumentoUUID': '0b8f3c2e-5d7a-4e1b-9c6f-2a4d8e7b1f90',
        })
        self.assertEqual(resultado, {'error': False, 'status': 200, 'datos': {'log': [{'estado': 'entregado'}]}})

    def test_si_zinc_no_responde_200_es_error(self):
        with mock.patch('utilidades.zinc.httpx.post', side_effect=httpx.ConnectError('caído')):
            resultado = Zinc().log_envio('0b8f3c2e-5d7a-4e1b-9c6f-2a4d8e7b1f90')

        self.assertTrue(resultado['error'])
        self.assertEqual(resultado['status'], 500)


class NotificarDocumentoTareaTests(TenantTestCase):
    """
    La tarea de Celery que notifica un documento recién validado. Corre con
    `apply`, en el mismo proceso: acá no hay RabbitMQ.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        tipo = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', documento_clase=GenDocumentoClase.objects.create(id=100, nombre='FV'),
        )
        self.contacto = _contacto_facturacion()
        self.documento = GenDocumento.objects.create(
            documento_tipo=tipo, fecha=date(2026, 9, 17), estado_aprobado=True,
            estado_electronico=True, cue='cufe', electronico_id=uuid_lib.uuid4(),
            contacto=self.contacto,
        )

    def _correr(self):
        return tareas.notificar_documento.apply(args=[self.tenant.schema_name, self.documento.id])

    def test_va_por_su_propia_cola(self):
        from torioapp.celery import app

        ruta = app.amqp.router.route({}, tareas.notificar_documento.name)
        self.assertEqual(ruta['queue'].name, 'notificar_documento')

    def test_notifica_el_documento(self):
        with mock.patch.object(factura_electronica, 'notificar') as notificar:
            self._correr()
        notificar.assert_called_once_with([self.documento.id])

    def test_sin_correo_de_facturacion_notifica_con_el_general(self):
        GenContacto.objects.filter(pk=self.contacto.pk).update(correo_facturacion_electronica=None)
        with mock.patch.object(factura_electronica, 'notificar') as notificar:
            self._correr()
        notificar.assert_called_once_with([self.documento.id])

    def test_sin_ningun_correo_no_notifica_ni_es_error(self):
        """Queda pendiente, a la vista en la pantalla de pendientes; no se reintenta."""
        GenContacto.objects.filter(pk=self.contacto.pk).update(correo_facturacion_electronica=None, correo='')
        with mock.patch.object(factura_electronica, 'notificar') as notificar, \
                mock.patch.object(tareas.notificar_documento, 'retry') as reintentar:
            resultado = self._correr()

        self.assertEqual(resultado.state, 'SUCCESS')
        notificar.assert_not_called()
        reintentar.assert_not_called()
        self.documento.refresh_from_db()
        self.assertFalse(self.documento.estado_electronico_notificado)

    def test_uno_ya_notificado_no_se_vuelve_a_notificar(self):
        """La tarea puede correr dos veces; la segunda no le manda otro correo al cliente."""
        GenDocumento.objects.filter(pk=self.documento.pk).update(estado_electronico_notificado=True)
        with mock.patch.object(factura_electronica, 'notificar') as notificar:
            self._correr()
        notificar.assert_not_called()

    def test_un_documento_que_no_existe_no_falla(self):
        with mock.patch.object(factura_electronica, 'notificar') as notificar:
            resultado = tareas.notificar_documento.apply(args=[self.tenant.schema_name, 999999])
        self.assertEqual(resultado.state, 'SUCCESS')
        notificar.assert_not_called()

    def test_si_rededoc_no_responde_reintenta_con_espera(self):
        error = factura_electronica.ErrorFacturaElectronica('caído', status=502)
        with mock.patch.object(factura_electronica, 'notificar', side_effect=error), \
                mock.patch.object(tareas.notificar_documento, 'retry', side_effect=Retry()) as reintentar:
            resultado = self._correr()

        self.assertEqual(resultado.state, 'RETRY')
        reintentar.assert_called_once()
        self.assertEqual(reintentar.call_args.kwargs['countdown'], tareas.ESPERA_BASE_REINTENTO)

    def test_si_rededoc_rechaza_el_documento_no_reintenta(self):
        """Un 4xx —un adquiriente sin correo— no se arregla reintentando."""
        error = factura_electronica.ErrorFacturaElectronica('sin correo', status=400)
        with mock.patch.object(factura_electronica, 'notificar', side_effect=error), \
                mock.patch.object(tareas.notificar_documento, 'retry') as reintentar:
            resultado = self._correr()

        self.assertEqual(resultado.state, 'SUCCESS')
        reintentar.assert_not_called()

    def test_una_validacion_de_torio_no_reintenta(self):
        with mock.patch.object(factura_electronica, 'notificar', side_effect=ValidationError('no procede')), \
                mock.patch.object(tareas.notificar_documento, 'retry') as reintentar:
            resultado = self._correr()

        self.assertEqual(resultado.state, 'SUCCESS')
        reintentar.assert_not_called()



class FiltroNotificadoTests(TenantTestCase):
    """Lo que necesita la pantalla de pendientes por notificar: filtrar y ver los estados electrónicos."""

    def setUp(self):
        self.tipo = GenDocumentoTipo.objects.create(id=1, nombre='FACTURA')

    def _filtrar(self, filtros):
        from utilidades.filtros import aplicar_filtros

        return list(aplicar_filtros(
            GenDocumento.objects.all(), filtros, GenDocumentoSerializer.campos_filtrables,
        ))

    def test_pendientes_por_notificar_son_los_validados_sin_notificar(self):
        notificado = GenDocumento.objects.create(
            documento_tipo=self.tipo, estado_electronico=True, estado_electronico_notificado=True,
        )
        sin_validar = GenDocumento.objects.create(documento_tipo=self.tipo)
        pendiente = GenDocumento.objects.create(documento_tipo=self.tipo, estado_electronico=True)

        filtrados = self._filtrar([
            {'propiedad': 'estado_electronico', 'operador': '=', 'valor': True},
            {'propiedad': 'estado_electronico_notificado', 'operador': '=', 'valor': False},
        ])

        self.assertEqual(filtrados, [pendiente])
        self.assertNotIn(notificado, filtrados)
        self.assertNotIn(sin_validar, filtrados)

    def test_filtra_por_descartado(self):
        descartado = GenDocumento.objects.create(
            documento_tipo=self.tipo, estado_electronico_descartado=True,
        )
        GenDocumento.objects.create(documento_tipo=self.tipo)

        filtrados = self._filtrar([
            {'propiedad': 'estado_electronico_descartado', 'operador': '=', 'valor': True},
        ])

        self.assertEqual(filtrados, [descartado])

    def test_filtra_por_tipos_que_se_emiten_electronicamente(self):
        electronico = GenDocumentoTipo.objects.create(id=11, nombre='DOCUMENTO SOPORTE', electronico=True)
        emitible = GenDocumento.objects.create(documento_tipo=electronico)
        GenDocumento.objects.create(documento_tipo=self.tipo)

        filtrados = self._filtrar([
            {'propiedad': 'documento_tipo__electronico', 'operador': '=', 'valor': True},
        ])

        self.assertEqual(filtrados, [emitible])

    def test_filtra_por_los_que_quedaron_con_error_al_emitir(self):
        con_error = GenDocumento.objects.create(documento_tipo=self.tipo, estado_electronico_error=True)
        GenDocumento.objects.create(documento_tipo=self.tipo)

        filtrados = self._filtrar([
            {'propiedad': 'estado_electronico_error', 'operador': '=', 'valor': True},
        ])

        self.assertEqual(filtrados, [con_error])

    def test_la_respuesta_trae_el_numero_y_el_prefijo_de_la_resolucion(self):
        resolucion = GenResolucion.objects.create(
            prefijo='SETP', numero='18760000001', consecutivo_desde=1, consecutivo_hasta=10,
            fecha_desde=date(2020, 1, 1), fecha_hasta=date(2030, 12, 31),
        )
        con = GenDocumento.objects.create(documento_tipo=self.tipo, resolucion=resolucion)
        sin = GenDocumento.objects.create(documento_tipo=self.tipo)

        datos = GenDocumentoSerializer(con).data
        self.assertEqual(datos['resolucion_numero'], '18760000001')
        self.assertEqual(datos['resolucion_prefijo'], 'SETP')
        datos = GenDocumentoSerializer(sin).data
        self.assertIsNone(datos['resolucion_numero'])
        self.assertIsNone(datos['resolucion_prefijo'])
        # La lista los trae sin una consulta por fila.
        self.assertIn('resolucion', GenDocumentoSerializer.select_related_lista)

    def test_la_respuesta_trae_los_estados_electronicos(self):
        documento = GenDocumento.objects.create(
            documento_tipo=self.tipo, estado_electronico=True, estado_electronico_notificado=False,
        )
        datos = GenDocumentoSerializer(documento).data

        self.assertIs(datos['estado_electronico'], True)
        self.assertIs(datos['estado_electronico_notificado'], False)

    def test_la_respuesta_trae_el_numero_del_documento_referencia(self):
        factura = GenDocumento.objects.create(documento_tipo=self.tipo, numero=2813)
        nota = GenDocumento.objects.create(documento_tipo=self.tipo, documento_referencia=factura)
        sin_numero = GenDocumento.objects.create(
            documento_tipo=self.tipo,
            documento_referencia=GenDocumento.objects.create(documento_tipo=self.tipo),
        )

        datos = GenDocumentoSerializer(nota).data
        self.assertEqual(datos['documento_referencia'], factura.id)
        self.assertEqual(datos['documento_referencia_numero'], 2813)
        # Sin referencia, o con una que todavía no tiene número, sale nulo.
        self.assertIsNone(GenDocumentoSerializer(factura).data['documento_referencia_numero'])
        self.assertIsNone(GenDocumentoSerializer(sin_numero).data['documento_referencia_numero'])
        # La lista lo trae sin una consulta por fila.
        self.assertIn('documento_referencia', GenDocumentoSerializer.select_related_lista)

    def test_la_respuesta_trae_el_cue_y_no_deja_escribirlo(self):
        documento = GenDocumento.objects.create(documento_tipo=self.tipo, cue='abc123')
        sin_validar = GenDocumento.objects.create(documento_tipo=self.tipo)

        self.assertEqual(GenDocumentoSerializer(documento).data['cue'], 'abc123')
        self.assertIsNone(GenDocumentoSerializer(sin_validar).data['cue'])
        serializador = GenDocumentoSerializer(documento, data={'cue': 'otro'}, partial=True)
        serializador.is_valid(raise_exception=True)
        serializador.save()
        documento.refresh_from_db()
        self.assertEqual(documento.cue, 'abc123')

    def test_los_estados_electronicos_no_se_escriben_desde_el_front(self):
        documento = GenDocumento.objects.create(documento_tipo=self.tipo)
        serializador = GenDocumentoSerializer(
            documento, data={'estado_electronico': True, 'estado_electronico_notificado': True},
            partial=True,
        )
        serializador.is_valid(raise_exception=True)
        serializador.save()

        documento.refresh_from_db()
        self.assertFalse(documento.estado_electronico)
        self.assertFalse(documento.estado_electronico_notificado)


class _CorregirAprobadoBase(TenantTestCase):
    """Lo común de las dos correcciones que se le pueden hacer a un documento aprobado."""

    accion = None

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.tipo = GenDocumentoTipo.objects.create(
            id=1, nombre='FACTURA', venta=True, consecutivo=50,
            documento_clase=GenDocumentoClase.objects.create(id=100, nombre='Factura venta'),
        )
        self.resolucion = GenResolucion.objects.create(
            prefijo='FE', numero='18760000001', consecutivo_desde=100, consecutivo_hasta=200,
            fecha_desde=date(2026, 1, 1), fecha_hasta=date(2030, 12, 31), venta=True,
        )
        self.factory = APIRequestFactory()

    def _documento(self, **overrides):
        datos = {
            'documento_tipo': self.tipo, 'resolucion': self.resolucion, 'numero': 110,
            'fecha': date(2026, 6, 10), 'fecha_contable': date(2026, 6, 10),
            'fecha_vence': date(2026, 6, 10), 'estado_aprobado': True,
        }
        datos.update(overrides)
        return GenDocumento.objects.create(**datos)

    def _llamar(self, cuerpo):
        vista = _DocumentoViewSinPermisos.as_view({'post': self.accion})
        peticion = self.factory.post('/general/documento/x/', cuerpo, format='json')
        force_authenticate(peticion, user=SegUsuario(id=1))
        return vista(peticion)

    def _rechaza(self, cuerpo, texto, status=400):
        respuesta = self._llamar(cuerpo)
        self.assertEqual(respuesta.status_code, status, respuesta.data)
        self.assertIn(texto, respuesta.data['detail'])
        return respuesta


class ActualizarElectronicoTests(_CorregirAprobadoBase):
    """
    El número, la resolución, la fecha y el vencimiento se pueden corregir con el
    documento aprobado, hasta que se envía a la DIAN.
    """

    accion = 'actualizar_electronico'

    def test_corrige_el_numero_de_un_documento_aprobado_sin_mover_el_consecutivo_del_tipo(self):
        documento = self._documento()

        respuesta = self._llamar({'id': documento.id, 'numero': 150})

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data['numero'], 150)
        documento.refresh_from_db()
        self.assertEqual(documento.numero, 150)
        self.assertTrue(documento.estado_aprobado)
        self.tipo.refresh_from_db()
        self.assertEqual(self.tipo.consecutivo, 50)

    def test_solo_cambia_lo_que_se_envia(self):
        documento = self._documento(comentario='original')

        self._llamar({'id': documento.id, 'fecha_vence': '2026-07-10', 'comentario': 'otro', 'total': 5})

        documento.refresh_from_db()
        self.assertEqual(documento.fecha_vence, date(2026, 7, 10))
        self.assertEqual(documento.numero, 110)
        self.assertEqual(documento.fecha, date(2026, 6, 10))
        self.assertEqual(documento.resolucion_id, self.resolucion.id)
        self.assertEqual(documento.comentario, 'original')
        self.assertEqual(documento.total, 0)

    def test_la_fecha_contable_sigue_a_la_fecha_si_venian_iguales(self):
        documento = self._documento()

        respuesta = self._llamar({'id': documento.id, 'fecha': '2026-06-12', 'fecha_vence': '2026-06-12'})

        self.assertEqual(respuesta.status_code, 200)
        documento.refresh_from_db()
        self.assertEqual(documento.fecha, date(2026, 6, 12))
        self.assertEqual(documento.fecha_contable, date(2026, 6, 12))

    def test_la_fecha_contable_separada_a_proposito_no_se_toca(self):
        documento = self._documento(fecha_contable=date(2026, 5, 31))

        self._llamar({'id': documento.id, 'fecha': '2026-06-09'})

        documento.refresh_from_db()
        self.assertEqual(documento.fecha, date(2026, 6, 9))
        self.assertEqual(documento.fecha_contable, date(2026, 5, 31))

    def test_en_la_factura_se_puede_elegir_otra_resolucion(self):
        """Por el PATCH la factura toma siempre la de su tipo; acá se corrige la equivocada."""
        otra = GenResolucion.objects.create(
            prefijo='FV', numero='18760000002', consecutivo_desde=1, consecutivo_hasta=500,
            fecha_desde=date(2026, 1, 1), fecha_hasta=date(2030, 12, 31), venta=True,
        )
        GenDocumentoTipo.objects.filter(pk=self.tipo.pk).update(resolucion=self.resolucion)
        documento = self._documento()

        respuesta = self._llamar({'id': documento.id, 'resolucion': otra.id})

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data['resolucion'], otra.id)
        self.assertEqual(respuesta.data['resolucion_prefijo'], 'FV')
        documento.refresh_from_db()
        self.assertEqual(documento.resolucion_id, otra.id)

    def test_el_numero_tiene_que_caer_en_el_rango_de_la_resolucion_que_quede(self):
        documento = self._documento()
        otra = GenResolucion.objects.create(
            prefijo='FV', numero='18760000002', consecutivo_desde=1, consecutivo_hasta=50,
            fecha_desde=date(2026, 1, 1), fecha_hasta=date(2030, 12, 31),
        )

        self._rechaza({'id': documento.id, 'numero': 201}, 'no corresponde con la resolución')
        self._rechaza({'id': documento.id, 'numero': 99}, 'no corresponde con la resolución')
        # El número que tenía no cabe en la resolución nueva.
        self._rechaza({'id': documento.id, 'resolucion': otra.id}, 'no corresponde con la resolución')
        self.assertEqual(self._llamar({'id': documento.id, 'numero': 100}).status_code, 200)
        self.assertEqual(self._llamar({'id': documento.id, 'numero': 200}).status_code, 200)
        self.assertEqual(
            self._llamar({'id': documento.id, 'resolucion': otra.id, 'numero': 7}).status_code, 200,
        )

    def test_la_fecha_de_la_factura_tiene_que_estar_en_la_vigencia(self):
        documento = self._documento()

        self._rechaza({'id': documento.id, 'fecha': '2025-12-31'}, 'fuera de la vigencia')
        self._rechaza(
            {'id': documento.id, 'fecha': '2031-01-01', 'fecha_vence': '2031-01-01'},
            'fuera de la vigencia',
        )

    def test_no_se_pasa_a_una_resolucion_vencida(self):
        vencida = GenResolucion.objects.create(
            prefijo='VE', numero='18760000003', consecutivo_desde=1, consecutivo_hasta=500,
            fecha_desde=date(2020, 1, 1), fecha_hasta=date(2021, 1, 1),
        )
        documento = self._documento()

        self._rechaza({'id': documento.id, 'resolucion': vencida.id}, 'vencida')

    def test_el_numero_no_se_puede_repetir_en_el_mismo_tipo_y_resolucion(self):
        self._documento(numero=120)
        documento = self._documento()

        self._rechaza({'id': documento.id, 'numero': 120}, 'Ya existe otro documento')
        # Dejarle el número que ya tiene no es repetirlo.
        self.assertEqual(self._llamar({'id': documento.id, 'numero': 110}).status_code, 200)

    def test_el_mismo_numero_en_otra_resolucion_es_otro_documento(self):
        otra = GenResolucion.objects.create(
            prefijo='FV', numero='18760000002', consecutivo_desde=100, consecutivo_hasta=200,
            fecha_desde=date(2026, 1, 1), fecha_hasta=date(2030, 12, 31),
        )
        self._documento(numero=120, resolucion=otra)
        documento = self._documento()

        self.assertEqual(self._llamar({'id': documento.id, 'numero': 120}).status_code, 200)
        # Y al pasarse a la otra resolución, ahí sí choca.
        self._rechaza({'id': documento.id, 'resolucion': otra.id}, 'Ya existe otro documento')

    def test_un_tipo_sin_resolucion_no_valida_rango_pero_si_el_numero_repetido(self):
        asiento = GenDocumentoTipo.objects.create(id=13, nombre='ASIENTO')
        GenDocumento.objects.create(documento_tipo=asiento, numero=5, estado_aprobado=True)
        documento = GenDocumento.objects.create(
            documento_tipo=asiento, numero=6, fecha=date(2026, 6, 10), estado_aprobado=True,
        )

        self.assertEqual(self._llamar({'id': documento.id, 'numero': 999999}).status_code, 200)
        self._rechaza({'id': documento.id, 'numero': 5}, 'Ya existe otro documento')

    def test_el_vencimiento_no_puede_ser_anterior_a_la_fecha(self):
        documento = self._documento()

        self._rechaza({'id': documento.id, 'fecha_vence': '2026-06-09'}, 'no puede ser anterior')
        # Mover solo la fecha también puede dejar atrás el vencimiento.
        self._rechaza({'id': documento.id, 'fecha': '2026-06-11'}, 'no puede ser anterior')

    def test_un_rechazo_no_cambia_nada(self):
        documento = self._documento()

        self._rechaza(
            {'id': documento.id, 'numero': 150, 'fecha': '2026-06-05', 'fecha_vence': '2026-06-01'},
            'no puede ser anterior',
        )

        documento.refresh_from_db()
        self.assertEqual(documento.numero, 110)
        self.assertEqual(documento.fecha, date(2026, 6, 10))
        self.assertEqual(documento.fecha_contable, date(2026, 6, 10))
        self.assertEqual(documento.fecha_vence, date(2026, 6, 10))

    def test_no_se_corrige_despues_de_enviado_anulado_o_contabilizado(self):
        casos = {
            'ya fue enviado electrónicamente': {'estado_electronico_enviado': True},
            'está anulado': {'estado_anulado': True},
            'está contabilizado': {'estado_contabilizado': True},
        }
        for numero, (texto, estado) in enumerate(casos.items(), start=130):
            with self.subTest(estado=estado):
                documento = self._documento(numero=numero, **estado)

                self._rechaza({'id': documento.id, 'numero': 199}, texto)

                documento.refresh_from_db()
                self.assertEqual(documento.numero, numero)

    def test_de_un_anulado_corrige_la_fecha_y_la_contable_la_sigue(self):
        """Aunque vinieran separadas, y sin mirar la vigencia de la resolución."""
        documento = self._documento(
            estado_anulado=True, fecha=date(1906, 12, 12), fecha_contable=date(1906, 11, 30),
            fecha_vence=date(1906, 12, 12),
        )

        respuesta = self._llamar({'id': documento.id, 'fecha': '2031-03-05'})

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        documento.refresh_from_db()
        self.assertEqual(documento.fecha, date(2031, 3, 5))
        self.assertEqual(documento.fecha_contable, date(2031, 3, 5))
        self.assertEqual(documento.fecha_vence, date(1906, 12, 12))
        self.assertEqual(documento.numero, 110)

    def test_de_un_anulado_solo_se_corrige_la_fecha(self):
        documento = self._documento(estado_anulado=True)
        for cuerpo in (
            {'numero': 120},
            {'fecha_vence': '2026-07-01'},
            {'fecha': '2026-06-20', 'numero': 120},
        ):
            with self.subTest(cuerpo=cuerpo):
                self._rechaza({'id': documento.id, **cuerpo}, 'solo se corrige su fecha')

        documento.refresh_from_db()
        self.assertEqual(documento.fecha, date(2026, 6, 10))
        self.assertEqual(documento.numero, 110)

    def test_un_anulado_contabilizado_no_se_corrige(self):
        documento = self._documento(estado_anulado=True, estado_contabilizado=True)

        self._rechaza({'id': documento.id, 'fecha': '2026-06-20'}, 'está contabilizado')

        documento.refresh_from_db()
        self.assertEqual(documento.fecha, date(2026, 6, 10))

    def test_tambien_sirve_para_un_documento_sin_aprobar(self):
        documento = self._documento(estado_aprobado=False, numero=None)

        respuesta = self._llamar({'id': documento.id, 'fecha': '2026-06-08'})

        self.assertEqual(respuesta.status_code, 200)
        documento.refresh_from_db()
        self.assertEqual(documento.fecha, date(2026, 6, 8))
        self.assertIsNone(documento.numero)

    def test_hay_que_enviar_al_menos_un_campo(self):
        documento = self._documento()

        self._rechaza({'id': documento.id}, 'Debe enviar numero, resolucion, fecha, fecha_vence o documento_concepto_correccion')
        self._rechaza({'id': documento.id, 'comentario': 'x'}, 'Debe enviar')

    def test_valida_la_forma_de_la_peticion(self):
        documento = self._documento()
        for cuerpo in (
            {'numero': 120},
            {'id': documento.id, 'numero': 0},
            {'id': documento.id, 'numero': None},
            {'id': documento.id, 'resolucion': 999999},
            {'id': documento.id, 'resolucion': None},
            {'id': documento.id, 'fecha': '10/06/2026'},
            {'id': documento.id, 'fecha_vence': None},
        ):
            with self.subTest(cuerpo=cuerpo):
                respuesta = self._llamar(cuerpo)

                self.assertEqual(respuesta.status_code, 400)
                self.assertIn('detail', respuesta.data)

    def test_un_documento_que_no_existe_es_404(self):
        self._rechaza({'id': 999999, 'numero': 120}, 'Documento no encontrado', status=404)

    def test_el_patch_sigue_rechazando_un_documento_aprobado_o_enviado(self):
        for estado in ({}, {'estado_electronico_enviado': True}, {'estado_aprobado': False, 'estado_electronico_enviado': True}):
            with self.subTest(estado=estado):
                documento = self._documento(numero=None, **estado)
                vista = _DocumentoViewSinPermisos.as_view({'patch': 'partial_update'})
                for cuerpo in ({'numero': 150}, {'fecha': '2026-06-12'}, {'resolucion': None}):
                    peticion = self.factory.patch(
                        f'/general/documento/{documento.id}/', cuerpo, format='json',
                    )
                    force_authenticate(peticion, user=SegUsuario(id=1))

                    respuesta = vista(peticion, pk=documento.id)

                    self.assertEqual(respuesta.status_code, 400)
                    self.assertEqual(respuesta.data, {'detail': 'El documento no es modificable.'})

    def _nota_credito(self, **overrides):
        clase = GenDocumentoClase.objects.create(id=101, nombre='Nota crédito venta')
        tipo = GenDocumentoTipo.objects.create(id=2, nombre='NOTA CRÉDITO', documento_clase=clase)
        anulacion = GenDocumentoConceptoCorreccion.objects.create(
            id=2, codigo='2', nombre='Anulación de factura electrónica', documento_clase=clase,
        )
        rebaja = GenDocumentoConceptoCorreccion.objects.create(
            id=3, codigo='3', nombre='Rebaja o descuento parcial o total', documento_clase=clase,
        )
        datos = {'documento_tipo': tipo, 'resolucion': None, 'documento_concepto_correccion': anulacion}
        datos.update(overrides)
        return self._documento(**datos), rebaja

    def test_corrige_el_concepto_de_correccion_de_una_nota_aprobada(self):
        documento, rebaja = self._nota_credito()

        respuesta = self._llamar({'id': documento.id, 'documento_concepto_correccion': rebaja.id})

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data['documento_concepto_correccion'], rebaja.id)
        self.assertEqual(
            respuesta.data['documento_concepto_correccion_nombre'], 'Rebaja o descuento parcial o total',
        )
        documento.refresh_from_db()
        self.assertEqual(documento.documento_concepto_correccion_id, rebaja.id)

    def test_el_concepto_tiene_que_ser_de_la_clase_del_documento(self):
        _, rebaja = self._nota_credito()
        factura = self._documento()

        self._rechaza(
            {'id': factura.id, 'documento_concepto_correccion': rebaja.id}, 'no corresponde',
        )

    def test_la_nota_credito_no_puede_quedar_sin_concepto(self):
        documento, _ = self._nota_credito()

        self._rechaza(
            {'id': documento.id, 'documento_concepto_correccion': None}, 'debe indicar el concepto',
        )
        documento.refresh_from_db()
        self.assertEqual(documento.documento_concepto_correccion_id, 2)

    def test_en_los_demas_documentos_null_quita_el_concepto(self):
        clase_debito = GenDocumentoClase.objects.create(id=102, nombre='Nota débito venta')
        gastos = GenDocumentoConceptoCorreccion.objects.create(
            id=7, codigo='2', nombre='Gastos por cobrar', documento_clase=clase_debito,
        )
        tipo_debito = GenDocumentoTipo.objects.create(id=3, nombre='NOTA DÉBITO', documento_clase=clase_debito)
        documento = self._documento(
            documento_tipo=tipo_debito, resolucion=None, documento_concepto_correccion=gastos,
        )

        respuesta = self._llamar({'id': documento.id, 'documento_concepto_correccion': None})

        self.assertEqual(respuesta.status_code, 200)
        documento.refresh_from_db()
        self.assertIsNone(documento.documento_concepto_correccion_id)


class ActualizarContabilidadTests(_CorregirAprobadoBase):
    """
    La sede y el centro de costo de las líneas son lo que `contabilizar` copia a los
    movimientos: se corrigen aprobado y enviado, pero no contabilizado.
    """

    accion = 'actualizar_contabilidad'

    def setUp(self):
        super().setUp()
        self.centro = ConCentroCosto.objects.create(nombre='Administración')
        self.otro_centro = ConCentroCosto.objects.create(nombre='Operaciones')
        self.sede = GenSede.objects.create(nombre='Principal')
        self.otra_sede = GenSede.objects.create(nombre='Norte')

    def _con_detalles(self, **overrides):
        documento = self._documento(sede=self.sede, **overrides)
        detalles = [
            GenDocumentoDetalle.objects.create(
                documento=documento, tipo_registro='C', centro_costo=self.centro,
            )
            for _ in range(2)
        ]
        return documento, detalles

    def test_cambia_la_sede_y_el_centro_de_costo_de_las_lineas_enviadas(self):
        documento, (uno, dos) = self._con_detalles()

        respuesta = self._llamar({
            'id': documento.id, 'sede': self.otra_sede.id,
            'detalles': [{'id': uno.id, 'centro_costo': self.otro_centro.id}],
        })

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data['id'], documento.id)
        self.assertEqual(respuesta.data['sede'], self.otra_sede.id)
        documento.refresh_from_db()
        uno.refresh_from_db()
        dos.refresh_from_db()
        self.assertEqual(documento.sede_id, self.otra_sede.id)
        self.assertEqual(uno.centro_costo_id, self.otro_centro.id)
        # La línea que no se envió queda como estaba.
        self.assertEqual(dos.centro_costo_id, self.centro.id)
        self.assertTrue(documento.estado_aprobado)

    def test_se_puede_enviar_solo_la_sede_o_solo_los_detalles(self):
        documento, (uno, _) = self._con_detalles()

        self.assertEqual(self._llamar({'id': documento.id, 'sede': self.otra_sede.id}).status_code, 200)
        uno.refresh_from_db()
        self.assertEqual(uno.centro_costo_id, self.centro.id)

        respuesta = self._llamar({
            'id': documento.id, 'detalles': [{'id': uno.id, 'centro_costo': self.otro_centro.id}],
        })
        self.assertEqual(respuesta.status_code, 200)
        documento.refresh_from_db()
        uno.refresh_from_db()
        self.assertEqual(documento.sede_id, self.otra_sede.id)
        self.assertEqual(uno.centro_costo_id, self.otro_centro.id)

    def test_null_quita_la_sede_y_el_centro_de_costo(self):
        documento, (uno, _) = self._con_detalles()

        respuesta = self._llamar({
            'id': documento.id, 'sede': None, 'detalles': [{'id': uno.id, 'centro_costo': None}],
        })

        self.assertEqual(respuesta.status_code, 200)
        documento.refresh_from_db()
        uno.refresh_from_db()
        self.assertIsNone(documento.sede_id)
        self.assertIsNone(uno.centro_costo_id)

    def test_se_corrige_un_documento_ya_enviado_a_la_dian(self):
        """Ninguno de los dos datos viaja a la DIAN."""
        documento, _ = self._con_detalles(estado_electronico_enviado=True, estado_electronico=True)

        respuesta = self._llamar({'id': documento.id, 'sede': self.otra_sede.id})

        self.assertEqual(respuesta.status_code, 200)

    def test_tambien_sirve_para_un_documento_sin_aprobar(self):
        documento, _ = self._con_detalles(estado_aprobado=False)

        self.assertEqual(self._llamar({'id': documento.id, 'sede': None}).status_code, 200)

    def test_no_se_corrige_contabilizado_ni_anulado(self):
        casos = {
            'está contabilizado': {'estado_contabilizado': True},
            'está anulado': {'estado_anulado': True},
        }
        for numero, (texto, estado) in enumerate(casos.items(), start=130):
            with self.subTest(estado=estado):
                documento, (uno, _) = self._con_detalles(numero=numero, **estado)

                self._rechaza({
                    'id': documento.id, 'sede': self.otra_sede.id,
                    'detalles': [{'id': uno.id, 'centro_costo': None}],
                }, texto)

                documento.refresh_from_db()
                uno.refresh_from_db()
                self.assertEqual(documento.sede_id, self.sede.id)
                self.assertEqual(uno.centro_costo_id, self.centro.id)

    def test_un_detalle_de_otro_documento_corta_todo_y_dice_cual(self):
        documento, (uno, _) = self._con_detalles()
        _, (ajeno, _) = self._con_detalles(numero=111)

        respuesta = self._llamar({
            'id': documento.id, 'sede': self.otra_sede.id,
            'detalles': [
                {'id': uno.id, 'centro_costo': self.otro_centro.id},
                {'id': ajeno.id, 'centro_costo': self.otro_centro.id},
                {'id': 999999, 'centro_costo': None},
            ],
        })

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(respuesta.data, {
            'detail': 'Hay detalles que no pertenecen al documento.',
            'errores': [
                {'indice': 1, 'id': ajeno.id, 'mensaje': 'El detalle no pertenece al documento.'},
                {'indice': 2, 'id': 999999, 'mensaje': 'El detalle no pertenece al documento.'},
            ],
        })
        documento.refresh_from_db()
        uno.refresh_from_db()
        ajeno.refresh_from_db()
        self.assertEqual(documento.sede_id, self.sede.id)
        self.assertEqual(uno.centro_costo_id, self.centro.id)
        self.assertEqual(ajeno.centro_costo_id, self.centro.id)

    def test_hay_que_enviar_sede_o_detalles(self):
        documento, _ = self._con_detalles()

        self._rechaza({'id': documento.id}, 'Debe enviar sede o detalles')
        self._rechaza({'id': documento.id, 'detalles': []}, 'Debe enviar sede o detalles')

    def test_valida_la_forma_de_la_peticion(self):
        documento, (uno, _) = self._con_detalles()
        for cuerpo in (
            {'sede': self.otra_sede.id},
            {'id': documento.id, 'sede': 999999},
            {'id': documento.id, 'detalles': [{'id': uno.id}]},
            {'id': documento.id, 'detalles': [{'centro_costo': self.centro.id}]},
            {'id': documento.id, 'detalles': [{'id': uno.id, 'centro_costo': 999999}]},
        ):
            with self.subTest(cuerpo=cuerpo):
                respuesta = self._llamar(cuerpo)

                self.assertEqual(respuesta.status_code, 400)
                self.assertIn('detail', respuesta.data)

    def test_un_documento_que_no_existe_es_404(self):
        self._rechaza({'id': 999999, 'sede': None}, 'Documento no encontrado', status=404)

    # --- Contacto y base de las líneas de cuenta ---

    def _contacto(self, numero_identificacion):
        pais, _ = GenPais.objects.get_or_create(id=250, nombre='Colombia', codigo='CO')
        estado, _ = GenEstado.objects.get_or_create(id=1, nombre='Antioquia', codigo='05', pais=pais)
        ciudad, _ = GenCiudad.objects.get_or_create(id=1, nombre='Medellín', codigo='05001', estado=estado)
        identificacion, _ = GenIdentificacion.objects.get_or_create(
            id=6, nombre='Número de identificación tributaria', codigo='31',
        )
        tipo_persona, _ = GenTipoPersona.objects.get_or_create(id=1, nombre='Jurídica')
        return GenContacto.objects.create(
            numero_identificacion=numero_identificacion, nombre_corto='Contacto',
            ciudad=ciudad, identificacion=identificacion, tipo_persona=tipo_persona,
            direccion='calle 1', telefono='1', correo='t@t.com',
        )

    def _lineas_de_cuenta(self):
        """Una línea con cuenta que exige contacto y base, y otra con una que no exige nada."""
        self.contacto = self._contacto('111')
        self.otro_contacto = self._contacto('222')
        exige = ConCuenta.objects.create(
            codigo='236540', nombre='Retención', exige_contacto=True, exige_base=True,
        )
        simple = ConCuenta.objects.create(codigo='110505', nombre='Caja')
        documento = self._documento(sede=self.sede)
        con_exigencias = GenDocumentoDetalle.objects.create(
            documento=documento, tipo_registro='C', cuenta=exige,
            contacto=self.contacto, base=Decimal('1000'),
        )
        sin_exigencias = GenDocumentoDetalle.objects.create(
            documento=documento, tipo_registro='C', cuenta=simple,
        )
        return documento, con_exigencias, sin_exigencias

    def test_cambia_el_contacto_y_la_base_de_una_linea_que_los_exige(self):
        documento, linea, _ = self._lineas_de_cuenta()

        respuesta = self._llamar({
            'id': documento.id,
            'detalles': [{'id': linea.id, 'contacto': self.otro_contacto.id, 'base': '2500.50'}],
        })

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        linea.refresh_from_db()
        self.assertEqual(linea.contacto_id, self.otro_contacto.id)
        self.assertEqual(linea.base, Decimal('2500.50'))

    def test_solo_cambia_lo_que_viene_en_el_detalle(self):
        documento, linea, _ = self._lineas_de_cuenta()
        linea.centro_costo = self.centro
        linea.save()

        respuesta = self._llamar({
            'id': documento.id, 'detalles': [{'id': linea.id, 'base': '3000'}],
        })

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        linea.refresh_from_db()
        self.assertEqual(linea.base, Decimal('3000'))
        self.assertEqual(linea.contacto_id, self.contacto.id)
        self.assertEqual(linea.centro_costo_id, self.centro.id)

    def test_lo_que_la_cuenta_exige_no_puede_quedar_vacio(self):
        documento, linea, _ = self._lineas_de_cuenta()

        respuesta = self._llamar({
            'id': documento.id, 'detalles': [{'id': linea.id, 'contacto': None, 'base': '0'}],
        })

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(respuesta.data, {
            'detail': 'Hay detalles que no se pueden corregir.',
            'errores': [
                {'indice': 0, 'id': linea.id, 'mensaje': 'La cuenta 236540 exige contacto.'},
                {'indice': 0, 'id': linea.id, 'mensaje': 'La cuenta 236540 exige base.'},
            ],
        })
        linea.refresh_from_db()
        self.assertEqual(linea.contacto_id, self.contacto.id)
        self.assertEqual(linea.base, Decimal('1000'))

    def test_lo_que_la_cuenta_no_exige_no_se_acepta(self):
        documento, linea, simple = self._lineas_de_cuenta()

        respuesta = self._llamar({
            'id': documento.id, 'sede': self.otra_sede.id,
            'detalles': [
                {'id': linea.id, 'base': '5000'},
                {'id': simple.id, 'contacto': self.contacto.id, 'base': '100'},
            ],
        })

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(respuesta.data['errores'], [
            {'indice': 1, 'id': simple.id, 'mensaje': 'La cuenta 110505 no exige contacto.'},
            {'indice': 1, 'id': simple.id, 'mensaje': 'La cuenta 110505 no exige base.'},
        ])
        # Corta todo: ni la sede ni la línea válida cambian.
        documento.refresh_from_db()
        linea.refresh_from_db()
        self.assertEqual(documento.sede_id, self.sede.id)
        self.assertEqual(linea.base, Decimal('1000'))

    def test_quitar_lo_que_la_cuenta_no_exige_si_se_puede(self):
        documento, _, simple = self._lineas_de_cuenta()

        respuesta = self._llamar({
            'id': documento.id, 'detalles': [{'id': simple.id, 'contacto': None, 'base': '0'}],
        })

        self.assertEqual(respuesta.status_code, 200, respuesta.data)

    def test_contacto_y_base_solo_en_una_linea_de_cuenta(self):
        documento, (item, _) = self._con_detalles()
        item.tipo_registro = 'I'
        item.save()

        respuesta = self._llamar({
            'id': documento.id, 'detalles': [{'id': item.id, 'base': '100'}],
        })

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(respuesta.data['errores'], [
            {'indice': 0, 'id': item.id,
             'mensaje': 'El contacto y la base solo se corrigen en una línea de cuenta o de nómina.'},
        ])

    def test_un_detalle_sin_nada_que_corregir_es_400(self):
        documento, (uno, _) = self._con_detalles()

        respuesta = self._llamar({'id': documento.id, 'detalles': [{'id': uno.id}]})

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(respuesta.data['errores'], [
            {'indice': 0, 'id': uno.id, 'mensaje': 'El detalle no trae nada que corregir.'},
        ])


class ElectronicoXmlTests(TenantTestCase):
    """
    El XML firmado de un documento emitido, que se le pide a rededoc por su id del
    documento. Rededoc se reemplaza: acá no se sale a la red.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.tipo = GenDocumentoTipo.objects.create(id=1, nombre='FACTURA')
        self.resolucion = GenResolucion.objects.create(
            prefijo='SETP', numero='18760000001', consecutivo_desde=1, consecutivo_hasta=5000,
            fecha_desde=date(2020, 1, 1), fecha_hasta=date(2030, 12, 31),
        )
        self.factory = APIRequestFactory()
        self.xml = b'<?xml version="1.0" encoding="UTF-8"?><Invoice/>'

    def _documento(self, **overrides):
        datos = {
            'documento_tipo': self.tipo, 'numero': 2813, 'resolucion': self.resolucion,
            'estado_aprobado': True, 'estado_electronico_enviado': True,
            'electronico_id': uuid_lib.uuid4(),
        }
        datos.update(overrides)
        return GenDocumento.objects.create(**datos)

    def _cliente(self, status=200, datos=None):
        cliente = mock.Mock(spec=rededoc_servicio.Rededoc)
        cliente.descargar_xml.return_value = {
            'error': status != 200, 'status': status,
            'datos': self.xml if datos is None else datos,
        }
        return cliente

    def _llamar(self, cuerpo, cliente=None):
        vista = _DocumentoViewSinPermisos.as_view({'post': 'electronico_xml'})
        peticion = self.factory.post('/general/documento/electronico-xml/', cuerpo, format='json')
        force_authenticate(peticion, user=SegUsuario(id=1))
        with mock.patch.object(factura_electronica, 'Rededoc', return_value=cliente or self._cliente()):
            return vista(peticion)

    def test_descarga_el_xml_por_el_id_electronico(self):
        documento = self._documento()
        cliente = self._cliente()

        respuesta = self._llamar({'id': documento.id}, cliente)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.content, self.xml)
        self.assertEqual(respuesta['Content-Type'], 'application/xml')
        self.assertEqual(respuesta['Content-Disposition'], 'attachment; filename="SETP2813.xml"')
        # A rededoc va su id del documento, no el de torio.
        cliente.descargar_xml.assert_called_once_with(documento.electronico_id)

    def test_sin_resolucion_o_sin_prefijo_el_nombre_es_el_numero(self):
        sin_prefijo = GenResolucion.objects.create(
            prefijo=None, numero='18760000002', consecutivo_desde=1, consecutivo_hasta=5000,
            fecha_desde=date(2020, 1, 1), fecha_hasta=date(2030, 12, 31),
        )
        for resolucion in (None, sin_prefijo):
            with self.subTest(resolucion=resolucion):
                respuesta = self._llamar({'id': self._documento(resolucion=resolucion).id})

                self.assertEqual(respuesta['Content-Disposition'], 'attachment; filename="2813.xml"')

    def test_sin_id_electronico_es_400_y_no_llama_a_rededoc(self):
        documento = self._documento(electronico_id=None, estado_electronico_enviado=False)
        cliente = self._cliente()

        respuesta = self._llamar({'id': documento.id}, cliente)

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(
            respuesta.data, {'detail': f'El documento {documento.id} no ha sido enviado electrónicamente.'},
        )
        cliente.descargar_xml.assert_not_called()

    def test_el_rechazo_de_rededoc_sube_tal_cual(self):
        cliente = self._cliente(status=400, datos={'detail': 'El documento aún no está firmado.'})

        respuesta = self._llamar({'id': self._documento().id}, cliente)

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(respuesta.data, {'detail': 'El documento aún no está firmado.'})

    def test_si_rededoc_no_responde_es_502(self):
        for status in (0, 500):
            with self.subTest(status=status):
                cliente = self._cliente(status=status, datos={'mensaje': 'timeout'})

                respuesta = self._llamar({'id': self._documento().id}, cliente)

                self.assertEqual(respuesta.status_code, 502)
                self.assertIn('detail', respuesta.data)

    def test_exige_el_id(self):
        cliente = self._cliente()

        respuesta = self._llamar({}, cliente)

        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('detail', respuesta.data)
        cliente.descargar_xml.assert_not_called()

    def test_un_documento_que_no_existe_es_404(self):
        cliente = self._cliente()

        respuesta = self._llamar({'id': 999999}, cliente)

        self.assertEqual(respuesta.status_code, 404)
        cliente.descargar_xml.assert_not_called()


class _ConceptoCorreccionViewSinPermisos(GenDocumentoConceptoCorreccionViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class DocumentoConceptoCorreccionTests(TenantTestCase):
    """
    El concepto de corrección de las notas: un catálogo con una lista por clase de
    nota, que el documento guarda y solo acepta si es de su clase.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.clase_nota_credito = GenDocumentoClase.objects.create(id=101, nombre='Nota crédito venta')
        self.clase_nota_debito = GenDocumentoClase.objects.create(id=102, nombre='Nota débito venta')
        self.tipo_nota_credito = GenDocumentoTipo.objects.create(
            id=2, nombre='NOTA CRÉDITO DE VENTA', documento_clase=self.clase_nota_credito,
        )
        self.tipo_sin_clase = GenDocumentoTipo.objects.create(id=13, nombre='ASIENTO')
        self.anulacion = GenDocumentoConceptoCorreccion.objects.create(
            id=2, codigo='2', nombre='Anulación de factura electrónica',
            documento_clase=self.clase_nota_credito,
        )
        self.rebaja = GenDocumentoConceptoCorreccion.objects.create(
            id=3, codigo='3', nombre='Rebaja o descuento parcial o total',
            documento_clase=self.clase_nota_credito,
        )
        self.gastos = GenDocumentoConceptoCorreccion.objects.create(
            id=7, codigo='2', nombre='Gastos por cobrar', documento_clase=self.clase_nota_debito,
        )
        self.factory = APIRequestFactory()

    # ---- catálogo ----

    def test_el_catalogo_trae_una_lista_por_clase_con_los_codigos_de_la_dian(self):
        ruta = settings.BASE_DIR / 'general' / 'catalogos' / '22_documento_concepto_correccion.json'
        catalogo = json.loads(ruta.read_text(encoding='utf-8'))

        self.assertEqual(catalogo['model'], 'general.GenDocumentoConceptoCorreccion')
        por_clase = {}
        for fila in catalogo['data']:
            por_clase.setdefault(fila['documento_clase_id'], []).append(fila['codigo'])
        self.assertEqual(por_clase, {
            101: ['1', '2', '3', '4', '5'],  # nota crédito de venta
            102: ['1', '2', '3', '4'],       # nota débito de venta
            304: ['1', '2', '3', '4', '5'],  # nota de ajuste
            111: ['1', '2', '3', '4', '5'],  # nota de ajuste POS
        })
        ids = [fila['id'] for fila in catalogo['data']]
        self.assertEqual(len(ids), len(set(ids)))

    # ---- seleccionar ----

    def _seleccionar(self, query):
        vista = _ConceptoCorreccionViewSinPermisos.as_view({'get': 'seleccionar'})
        peticion = self.factory.get('/general/documento-concepto-correccion/seleccionar/', query)
        force_authenticate(peticion, user=SegUsuario(id=1))
        return vista(peticion)

    def test_seleccionar_filtra_por_clase_y_busca_por_nombre_o_codigo(self):
        casos = (
            ({}, [2, 3, 7]),
            ({'documento_clase_id': '101'}, [2, 3]),
            ({'documento_clase_id': '102'}, [7]),
            ({'documento_clase_id': '999'}, []),
            ({'search': 'rebaja'}, [3]),
            ({'search': '2'}, [2, 7]),
            ({'documento_clase_id': '101', 'search': '2'}, [2]),
        )
        for query, esperado in casos:
            with self.subTest(query=query):
                respuesta = self._seleccionar(query)

                self.assertEqual(respuesta.status_code, 200)
                self.assertEqual([fila['id'] for fila in respuesta.data['results']], esperado)

    def test_seleccionar_devuelve_id_nombre_y_codigo(self):
        respuesta = self._seleccionar({'documento_clase_id': '102'})

        self.assertEqual(
            respuesta.data['results'], [{'id': 7, 'nombre': 'Gastos por cobrar', 'codigo': '2'}],
        )

    def test_seleccionar_rechaza_una_clase_que_no_es_numero(self):
        respuesta = self._seleccionar({'documento_clase_id': 'abc'})

        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(list(respuesta.data), ['detail'])

    # ---- en el documento ----

    def _validar(self, datos, instancia=None):
        return GenDocumentoSerializer(instancia, data=datos, partial=instancia is not None)

    def test_el_documento_guarda_el_concepto_y_lo_expone_con_su_nombre(self):
        serializer = self._validar({
            'documento_tipo': self.tipo_nota_credito.id, 'fecha': '2026-01-15',
            'documento_concepto_correccion': self.anulacion.id,
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)
        documento = serializer.save()

        datos = GenDocumentoSerializer(documento).data
        self.assertEqual(datos['documento_concepto_correccion'], self.anulacion.id)
        self.assertEqual(
            datos['documento_concepto_correccion_nombre'], 'Anulación de factura electrónica',
        )
        self.assertIn('documento_concepto_correccion', GenDocumentoSerializer.select_related_lista)

    def test_un_documento_sin_concepto_lo_expone_en_nulo(self):
        documento = GenDocumento.objects.create(documento_tipo=self.tipo_nota_credito)

        datos = GenDocumentoSerializer(documento).data

        self.assertIsNone(datos['documento_concepto_correccion'])
        self.assertIsNone(datos['documento_concepto_correccion_nombre'])

    def test_no_se_acepta_un_concepto_de_otra_clase(self):
        """Los códigos se repiten entre listas: el 2 de la nota débito no anula nada."""
        for tipo in (self.tipo_nota_credito, self.tipo_sin_clase):
            with self.subTest(tipo=tipo.nombre):
                serializer = self._validar({
                    'documento_tipo': tipo.id, 'fecha': '2026-01-15',
                    'documento_concepto_correccion': self.gastos.id,
                })

                self.assertFalse(serializer.is_valid())
                self.assertEqual(list(serializer.errors), ['documento_concepto_correccion'])

    def test_al_editar_se_valida_contra_el_tipo_que_ya_tiene_el_documento(self):
        documento = GenDocumento.objects.create(documento_tipo=self.tipo_nota_credito)

        self.assertFalse(
            self._validar({'documento_concepto_correccion': self.gastos.id}, documento).is_valid(),
        )
        serializer = self._validar({'documento_concepto_correccion': self.rebaja.id}, documento)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.save().documento_concepto_correccion_id, self.rebaja.id)

    def test_la_nota_credito_exige_el_concepto_al_crearla(self):
        for datos in ({}, {'documento_concepto_correccion': None}):
            with self.subTest(datos=datos):
                serializer = self._validar({
                    'documento_tipo': self.tipo_nota_credito.id, 'fecha': '2026-01-15', **datos,
                })

                self.assertFalse(serializer.is_valid())
                self.assertEqual(serializer.errors, {
                    'documento_concepto_correccion':
                        ['La nota crédito debe indicar el concepto de corrección.'],
                })

    def test_a_la_nota_credito_no_se_le_puede_quitar_el_concepto(self):
        documento = GenDocumento.objects.create(
            documento_tipo=self.tipo_nota_credito, documento_concepto_correccion=self.anulacion,
        )

        serializer = self._validar({'documento_concepto_correccion': None}, documento)

        self.assertFalse(serializer.is_valid())
        self.assertEqual(list(serializer.errors), ['documento_concepto_correccion'])

    def test_una_nota_credito_guardada_sin_concepto_lo_exige_al_editarla(self):
        """Las que ya existían sin concepto: cualquier edición pide ponérselo."""
        documento = GenDocumento.objects.create(documento_tipo=self.tipo_nota_credito)

        self.assertFalse(self._validar({'comentario': 'otro'}, documento).is_valid())
        serializer = self._validar(
            {'comentario': 'otro', 'documento_concepto_correccion': self.rebaja.id}, documento,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_los_demas_documentos_no_llevan_concepto(self):
        serializer = self._validar({'documento_tipo': self.tipo_sin_clase.id, 'fecha': '2026-01-15'})

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertIsNone(serializer.save().documento_concepto_correccion_id)

    def test_editar_otro_campo_no_tropieza_con_el_concepto_que_ya_tenia(self):
        documento = GenDocumento.objects.create(
            documento_tipo=self.tipo_nota_credito, documento_concepto_correccion=self.anulacion,
        )

        serializer = self._validar({'comentario': 'otro'}, documento)

        self.assertTrue(serializer.is_valid(), serializer.errors)


# --------------------------------------------------------------- imágenes ----

class _ImagenViewSinPermisos(GenImagenViewSet):
    """Acá se prueba el comportamiento de las imágenes, no la membresía."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _ItemViewSinPermisos(GenItemViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class ImagenTests(TenantTestCase):
    """
    `/general/imagen/`: imágenes de cualquier registro, con una principal.

    B2 se mockea. Lo que importa es qué queda en la base y qué se le pide al
    bucket: una fila sin objetos es una imagen rota en cada lista, y unos
    objetos sin fila quedan públicos para siempre sin que nadie sepa que existen.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        # Como decorador de la clase no aplica: `TenantTestCase.setUpClass` no
        # pasa por el de Django, que es quien lo activa.
        ajustes = override_settings(B2_BUCKET_PUBLICO='publico', B2_CDN_URL_PUBLICO='https://cdn.test/')
        ajustes.enable()
        self.addCleanup(ajustes.disable)
        self.modelo = GenModelo.objects.create(
            id=99004, app='general', clase='GenItem',
            nombre='Item', tabla='gen_item', tipo=GenModelo.Tipo.ADMINISTRADOR,
        )
        self.item = GenItem.objects.create(nombre='Tornillo')

    def _vista(self, acciones, **kwargs):
        return _ImagenViewSinPermisos.as_view(acciones, **kwargs)

    def _subir(self, datos=None, content_type='image/png', objeto_id=None, modelo=None):
        peticion = APIRequestFactory().post(
            '/general/imagen/',
            {
                'imagen': _subida(datos if datos is not None else _imagen(), content_type, 'foto.png'),
                'modelo': modelo or self.modelo.pk,
                'objeto_id': objeto_id or self.item.pk,
            },
            format='multipart',
        )
        force_authenticate(peticion, user=SegUsuario(id=1))
        with mock.patch.object(backblaze, 'subir') as subir:
            respuesta = self._vista({'post': 'create'})(peticion)
        return respuesta, subir

    def _accion(self, metodo, accion, pk):
        peticion = getattr(APIRequestFactory(), metodo)(f'/general/imagen/{pk}/')
        force_authenticate(peticion, user=SegUsuario(id=1))
        with mock.patch.object(backblaze, 'eliminar') as eliminar:
            respuesta = self._vista({metodo: accion})(peticion, pk=pk)
        return respuesta, eliminar

    def _principales(self):
        return list(GenImagen.objects.filter(principal=True).values_list('pk', flat=True))

    def test_sube_original_y_miniatura_al_bucket_publico(self):
        respuesta, subir = self._subir()
        self.assertEqual(respuesta.status_code, 201)

        imagen_uuid = respuesta.data['uuid']
        prefijo = f'{connection.tenant.pk}/imagenes/{imagen_uuid}'
        self.assertEqual(
            [llamada.args[:2] for llamada in subir.call_args_list],
            [('publico', f'{prefijo}/original.webp'), ('publico', f'{prefijo}/thumb.webp')],
        )
        for llamada in subir.call_args_list:
            self.assertEqual(Image.open(io.BytesIO(llamada.args[2])).format, 'WEBP')
            self.assertEqual(llamada.args[3], 'image/webp')

        self.assertEqual(respuesta.data['url'], f'https://cdn.test/{prefijo}/original.webp')
        self.assertEqual(respuesta.data['url_miniatura'], f'https://cdn.test/{prefijo}/thumb.webp')

    def test_la_primera_imagen_queda_principal_y_las_siguientes_no(self):
        primera, _ = self._subir()
        segunda, _ = self._subir()
        self.assertTrue(primera.data['principal'])
        self.assertFalse(segunda.data['principal'])
        self.assertEqual(self._principales(), [primera.data['id']])

    def test_marcar_principal_deja_una_sola(self):
        self._subir()  # la primera queda principal; se marca la segunda
        segunda, _ = self._subir()

        respuesta, _ = self._accion('post', 'principal', segunda.data['id'])

        self.assertEqual(respuesta.status_code, 200)
        self.assertTrue(respuesta.data['principal'])
        self.assertEqual(self._principales(), [segunda.data['id']])

    def test_la_base_no_admite_dos_principales_en_un_registro(self):
        self._subir()
        with self.assertRaises(IntegrityError), transaction.atomic():
            GenImagen.objects.create(modelo=self.modelo, objeto_id=str(self.item.pk), principal=True)

    def test_eliminar_la_principal_promueve_la_mas_reciente(self):
        primera, _ = self._subir()
        self._subir()
        tercera, _ = self._subir()

        respuesta, eliminar = self._accion('delete', 'destroy', primera.data['id'])

        self.assertEqual(respuesta.status_code, 204)
        prefijo = f'{connection.tenant.pk}/imagenes/{primera.data["uuid"]}'
        self.assertEqual(
            [llamada.args for llamada in eliminar.call_args_list],
            [('publico', f'{prefijo}/original.webp'), ('publico', f'{prefijo}/thumb.webp')],
        )
        self.assertFalse(GenImagen.objects.filter(pk=primera.data['id']).exists())
        self.assertEqual(self._principales(), [tercera.data['id']])

    def test_si_b2_falla_al_eliminar_la_fila_se_conserva(self):
        primera, _ = self._subir()
        with (
            mock.patch.object(backblaze, 'eliminar', side_effect=backblaze.ErrorDeAlmacenamiento()),
            self.assertRaises(backblaze.ErrorDeAlmacenamiento),
        ):
            imagen_servicio.eliminar_imagen(GenImagen.objects.get(pk=primera.data['id']))
        self.assertTrue(GenImagen.objects.filter(pk=primera.data['id']).exists())

    def test_tope_de_imagenes_por_registro(self):
        with mock.patch.object(imagen_servicio, 'MAX_IMAGENES_POR_REGISTRO', 2):
            self._subir()
            self._subir()
            respuesta, subir = self._subir()
        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('máximo', respuesta.data['detail'])
        subir.assert_not_called()
        self.assertEqual(GenImagen.objects.count(), 2)

    def test_entradas_invalidas_dan_400_sin_tocar_b2(self):
        casos = {
            'no es imagen': {'datos': b'no soy una imagen'},
            'pdf disfrazado': {'datos': b'%PDF-1.4 contenido'},
            'gif': {'datos': _imagen(formato='GIF'), 'content_type': 'image/gif'},
            'registro inexistente': {'objeto_id': 999999},
            'modelo inexistente': {'modelo': 999999},
        }
        for nombre, kwargs in casos.items():
            with self.subTest(nombre):
                respuesta, subir = self._subir(**kwargs)
                self.assertEqual(respuesta.status_code, 400)
                self.assertIsInstance(respuesta.data['detail'], str)
                subir.assert_not_called()
        self.assertFalse(GenImagen.objects.exists())

    def test_si_falla_la_miniatura_no_queda_nada(self):
        """Ni fila ni original huérfano: el original ya subido se borra."""
        peticion = APIRequestFactory().post(
            '/general/imagen/',
            {'imagen': _subida(_imagen(), 'image/png'), 'modelo': self.modelo.pk, 'objeto_id': self.item.pk},
            format='multipart',
        )
        force_authenticate(peticion, user=SegUsuario(id=1))
        fallo = [None, backblaze.ErrorDeAlmacenamiento()]
        with mock.patch.object(backblaze, 'subir', side_effect=fallo), \
             mock.patch.object(backblaze, 'eliminar') as eliminar:
            respuesta = self._vista({'post': 'create'})(peticion)

        self.assertEqual(respuesta.status_code, 502)
        self.assertFalse(GenImagen.objects.exists())
        self.assertEqual(
            [llamada.args[1].rsplit('/', 1)[1] for llamada in eliminar.call_args_list],
            ['original.webp', 'thumb.webp'],
        )

    def test_listar_filtra_por_registro_con_la_principal_primero(self):
        otro = GenItem.objects.create(nombre='Tuerca')
        primera, _ = self._subir()
        segunda, _ = self._subir()
        self._subir(objeto_id=otro.pk)

        peticion = APIRequestFactory().get(
            '/general/imagen/', {'modelo': self.modelo.pk, 'objeto_id': self.item.pk},
        )
        force_authenticate(peticion, user=SegUsuario(id=1))
        respuesta = self._vista({'get': 'list'})(peticion)

        self.assertEqual(
            [fila['id'] for fila in respuesta.data['results']],
            [primera.data['id'], segunda.data['id']],
        )

    def _listar_items(self):
        peticion = APIRequestFactory().get('/general/item/')
        force_authenticate(peticion, user=SegUsuario(id=1))
        return _ItemViewSinPermisos.as_view({'get': 'list'})(peticion)

    def test_el_item_expone_su_imagen_principal(self):
        sin_imagen = GenItem.objects.create(nombre='Arandela')
        self._subir()
        segunda, _ = self._subir()
        self._accion('post', 'principal', segunda.data['id'])

        filas = {fila['id']: fila for fila in self._listar_items().data['results']}

        prefijo = f'https://cdn.test/{connection.tenant.pk}/imagenes/{segunda.data["uuid"]}'
        self.assertEqual(filas[self.item.pk]['imagen_principal_url'], f'{prefijo}/original.webp')
        self.assertEqual(filas[self.item.pk]['imagen_principal_url_miniatura'], f'{prefijo}/thumb.webp')
        self.assertIsNone(filas[sin_imagen.pk]['imagen_principal_url'])
        self.assertIsNone(filas[sin_imagen.pk]['imagen_principal_url_miniatura'])

    def test_la_imagen_de_otro_modelo_con_el_mismo_id_no_se_mezcla(self):
        modelo_contacto = GenModelo.objects.create(
            id=99001, app='general', clase='GenContacto',
            nombre='Contacto', tabla='gen_contacto', tipo=GenModelo.Tipo.ADMINISTRADOR,
        )
        GenImagen.objects.create(modelo=modelo_contacto, objeto_id=str(self.item.pk), principal=True)

        fila = self._listar_items().data['results'][0]
        self.assertIsNone(fila['imagen_principal_url'])

    def test_la_lista_de_items_no_consulta_por_fila(self):
        self._subir()
        with CaptureQueriesContext(connection) as con_uno:
            self._listar_items()

        for nombre in ('Tuerca', 'Arandela', 'Perno'):
            item = GenItem.objects.create(nombre=nombre)
            self._subir(objeto_id=item.pk)
        with CaptureQueriesContext(connection) as con_cuatro:
            respuesta = self._listar_items()

        self.assertEqual(len(respuesta.data['results']), 4)
        self.assertEqual(len(con_cuatro), len(con_uno))

    def test_eliminar_el_item_elimina_sus_imagenes(self):
        otro = GenItem.objects.create(nombre='Tuerca')
        self._subir()
        self._subir()
        ajena, _ = self._subir(objeto_id=otro.pk)

        peticion = APIRequestFactory().delete(f'/general/item/{self.item.pk}/')
        force_authenticate(peticion, user=SegUsuario(id=1))
        with mock.patch.object(backblaze, 'eliminar') as eliminar:
            respuesta = _ItemViewSinPermisos.as_view({'delete': 'destroy'})(peticion, pk=self.item.pk)

        self.assertEqual(respuesta.status_code, 204)
        self.assertEqual(eliminar.call_count, 4)
        self.assertEqual(list(GenImagen.objects.values_list('pk', flat=True)), [ajena.data['id']])


class _ImpuestoViewSinPermisos(GenImpuestoViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class ImpuestoTests(TenantTestCase):
    """
    `GenImpuesto` es catálogo: se lista y se lee, y de él solo se escribe la
    cuenta contable.
    """

    def setUp(self):
        self.factory = APIRequestFactory()
        self.cuenta = ConCuenta.objects.create(codigo='240805', nombre='IVA generado', permite_movimiento=True)
        self.iva = GenImpuesto.objects.create(
            nombre='IVA', nombre_extendido='IVA 19%', porcentaje=Decimal('19'), cuenta=self.cuenta,
        )
        self.retencion = GenImpuesto.objects.create(
            nombre='RTEFTE', nombre_extendido='Retención 2.5%', porcentaje=Decimal('2.5'), venta=False,
        )

    def _vista(self, acciones, metodo, url, datos=None, **kwargs):
        vista = _ImpuestoViewSinPermisos.as_view(acciones)
        peticion = getattr(self.factory, metodo)(url, datos, format='json' if metodo != 'get' else None)
        force_authenticate(peticion, user=SegUsuario(id=1))
        return vista(peticion, **kwargs)

    def _fila(self, filas, impuesto):
        return next(fila for fila in filas if fila['id'] == impuesto.id)

    def test_lista_trae_la_cuenta_con_codigo_y_nombre(self):
        respuesta = self._vista({'get': 'list'}, 'get', '/general/impuesto/', {'search': 'IVA'})

        self.assertEqual(respuesta.status_code, 200)
        filas = respuesta.data['results'] if isinstance(respuesta.data, dict) else respuesta.data
        fila = self._fila(filas, self.iva)
        self.assertEqual(
            (fila['cuenta'], fila['cuenta_codigo'], fila['cuenta_nombre']),
            (self.cuenta.id, '240805', 'IVA generado'),
        )
        self.assertNotIn(self.retencion.id, [f['id'] for f in filas])

    def test_lista_con_filtros_dinamicos_por_cuenta(self):
        respuesta = self._vista(
            {'post': 'lista'}, 'post', '/general/impuesto/lista/',
            {'filtros': [{'propiedad': 'cuenta_id', 'operador': '=', 'valor': self.cuenta.id}]},
        )

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual([fila['id'] for fila in respuesta.data['results']], [self.iva.id])

    def test_detalle_sin_cuenta_trae_sus_nombres_en_null(self):
        respuesta = self._vista(
            {'get': 'retrieve'}, 'get', f'/general/impuesto/{self.retencion.id}/', pk=self.retencion.id,
        )

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(
            (respuesta.data['cuenta'], respuesta.data['cuenta_codigo'], respuesta.data['cuenta_nombre']),
            (None, None, None),
        )

    def test_actualizar_solo_escribe_la_cuenta(self):
        otra = ConCuenta.objects.create(codigo='240810', nombre='IVA descontable', permite_movimiento=True)

        respuesta = self._vista(
            {'patch': 'partial_update'}, 'patch', f'/general/impuesto/{self.iva.id}/',
            {'cuenta': otra.id, 'nombre': 'OTRO', 'porcentaje': '5', 'venta': False},
            pk=self.iva.id,
        )

        self.assertEqual(respuesta.status_code, 200)
        self.iva.refresh_from_db()
        self.assertEqual(self.iva.cuenta_id, otra.id)
        self.assertEqual((self.iva.nombre, self.iva.porcentaje, self.iva.venta), ('IVA', Decimal('19'), True))

    def test_actualizar_con_null_quita_la_cuenta(self):
        respuesta = self._vista(
            {'patch': 'partial_update'}, 'patch', f'/general/impuesto/{self.iva.id}/', {'cuenta': None},
            pk=self.iva.id,
        )

        self.assertEqual(respuesta.status_code, 200)
        self.iva.refresh_from_db()
        self.assertIsNone(self.iva.cuenta_id)

    def test_actualizar_con_una_cuenta_que_no_existe_es_400(self):
        respuesta = self._vista(
            {'patch': 'partial_update'}, 'patch', f'/general/impuesto/{self.iva.id}/', {'cuenta': 999999},
            pk=self.iva.id,
        )

        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('detail', respuesta.data)
        self.iva.refresh_from_db()
        self.assertEqual(self.iva.cuenta_id, self.cuenta.id)

    def test_no_se_crean_ni_se_borran_por_la_api(self):
        self.assertFalse(hasattr(_ImpuestoViewSinPermisos, 'create'))
        self.assertFalse(hasattr(_ImpuestoViewSinPermisos, 'destroy'))

    def test_seleccionar_trae_la_cuenta_con_codigo_y_nombre(self):
        respuesta = self._vista({'get': 'seleccionar'}, 'get', '/general/impuesto/seleccionar/', {'search': 'IVA'})

        self.assertEqual(respuesta.status_code, 200)
        fila = self._fila(respuesta.data['results'], self.iva)
        self.assertEqual(
            (fila['cuenta'], fila['cuenta_codigo'], fila['cuenta_nombre']),
            (self.cuenta.id, '240805', 'IVA generado'),
        )
