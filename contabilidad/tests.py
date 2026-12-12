from datetime import date
from decimal import Decimal
from io import BytesIO

from django_tenants.test.cases import TenantTestCase
from openpyxl import load_workbook
from reportlab.platypus import PageBreak, Table
from rest_framework import permissions
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from contabilidad.formatos import FormatoCertificadoRetencion
from contabilidad.models import (
    ConActivo,
    ConActivoGrupo,
    ConCentroCosto,
    ConComprobante,
    ConCuenta,
    ConCuentaClase,
    ConCuentaCuenta,
    ConCuentaGrupo,
    ConInconsistenciaTipo,
    ConMetodoDepreciacion,
    ConMovimiento,
    ConPeriodo,
)
from contabilidad.serializers import ConActivoImportarSerializer, ConActivoSerializer
from contabilidad.servicios import balance, depreciacion
from contabilidad.servicios import tarjeta as tarjeta_servicio
from contabilidad.servicios import movimiento as movimiento_servicio
from contabilidad.servicios.movimiento import analizar_inconsistencias
from contabilidad.views.comprobante import ConComprobanteViewSet
from contabilidad.views.cuenta import ConCuentaViewSet
from contabilidad.views.inconsistencia import ConInconsistenciaViewSet
from contabilidad.views.periodo import ConPeriodoViewSet
from contabilidad.views.movimiento_informe_base import ConMovimientoInformeBaseViewSet
from contabilidad.views.movimiento_informe_resultado import ConMovimientoInformeResultadoViewSet
from contabilidad.views.movimiento_informe_situacion import ConMovimientoInformeSituacionViewSet
from contabilidad.views.tarjeta import ConTarjetaViewSet, PendienteContabilizarRespuestaSerializer
from general.models import (
    GenCiudad,
    GenConfiguracion,
    GenContacto,
    GenCuentaBanco,
    GenCuentaBancoTipo,
    GenDocumento,
    GenDocumentoClase,
    GenDocumentoDetalle,
    GenDocumentoPago,
    GenDocumentoTipo,
    GenEstado,
    GenIdentificacion,
    GenItem,
    GenPais,
    GenSede,
    GenTipoPersona,
)
from general.serializers import GenDocumentoDetalleSerializer
from general.servicios import contabilizar
from general.servicios import documento as documento_servicio
from general.views.documento import GenDocumentoViewSet
from seguridad.models import SegUsuario
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente
from utilidades.filtros import aplicar_filtros
from utilidades.formatos.pagina import ANCHO_CONTENIDO


class _CuentaViewSinPermisos(ConCuentaViewSet):
    """Variante de la vista sin auth/permiso/throttle para probar el action aislado."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class TrasladarCuentaTests(TenantTestCase):
    """
    El traslado reasigna a la cuenta destino los movimientos y los detalles de
    documento de la cuenta origen, y no toca los de ninguna otra cuenta.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.factory = APIRequestFactory()

        self.origen = self._crear_cuenta('1105')
        self.destino = self._crear_cuenta('1110')
        self.ajena = self._crear_cuenta('1120')

        self.comprobante = ConComprobante.objects.create(id=1, nombre='Comprobante')
        self.periodo = ConPeriodo.objects.create(anio=2026, mes=1)
        self.documento = GenDocumento.objects.create(
            documento_tipo=GenDocumentoTipo.objects.create(nombre='Factura'),
            fecha=date(2026, 1, 1),
        )

    def _crear_cuenta(self, codigo, permite_movimiento=True):
        return ConCuenta.objects.create(
            codigo=codigo, nombre=f'Cuenta {codigo}', permite_movimiento=permite_movimiento,
        )

    def _crear_movimiento(self, cuenta):
        return ConMovimiento.objects.create(
            fecha=date(2026, 1, 15),
            naturaleza='D',
            comprobante=self.comprobante,
            periodo=self.periodo,
            cuenta=cuenta,
        )

    def _crear_detalle(self, cuenta):
        return GenDocumentoDetalle.objects.create(documento=self.documento, cuenta=cuenta)

    def _post(self, **payload):
        view = _CuentaViewSinPermisos.as_view({'post': 'trasladar'})
        return view(self.factory.post('/cuenta/trasladar/', payload, format='json'))

    def test_traslada_movimientos_y_detalles(self):
        self._crear_movimiento(self.origen)
        self._crear_movimiento(self.origen)
        self._crear_detalle(self.origen)

        response = self._post(cuenta_origen=self.origen.id, cuenta_destino=self.destino.id)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'movimientos': 2, 'documentos_detalles': 1})
        self.assertEqual(ConMovimiento.objects.filter(cuenta=self.origen).count(), 0)
        self.assertEqual(ConMovimiento.objects.filter(cuenta=self.destino).count(), 2)
        self.assertEqual(GenDocumentoDetalle.objects.filter(cuenta=self.origen).count(), 0)
        self.assertEqual(GenDocumentoDetalle.objects.filter(cuenta=self.destino).count(), 1)

    def test_no_toca_registros_de_otras_cuentas(self):
        self._crear_movimiento(self.origen)
        movimiento_ajeno = self._crear_movimiento(self.ajena)
        detalle_ajeno = self._crear_detalle(self.ajena)

        response = self._post(cuenta_origen=self.origen.id, cuenta_destino=self.destino.id)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['movimientos'], 1)
        movimiento_ajeno.refresh_from_db()
        detalle_ajeno.refresh_from_db()
        self.assertEqual(movimiento_ajeno.cuenta_id, self.ajena.id)
        self.assertEqual(detalle_ajeno.cuenta_id, self.ajena.id)

    def test_traslada_sin_registros(self):
        response = self._post(cuenta_origen=self.origen.id, cuenta_destino=self.destino.id)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'movimientos': 0, 'documentos_detalles': 0})

    def test_rechaza_cuentas_iguales(self):
        movimiento = self._crear_movimiento(self.origen)

        response = self._post(cuenta_origen=self.origen.id, cuenta_destino=self.origen.id)

        self.assertEqual(response.status_code, 400)
        self.assertIn('detail', response.data)
        movimiento.refresh_from_db()
        self.assertEqual(movimiento.cuenta_id, self.origen.id)

    def test_rechaza_destino_que_no_permite_movimiento(self):
        destino = self._crear_cuenta('1115', permite_movimiento=False)
        movimiento = self._crear_movimiento(self.origen)

        response = self._post(cuenta_origen=self.origen.id, cuenta_destino=destino.id)

        self.assertEqual(response.status_code, 400)
        self.assertIn('detail', response.data)
        movimiento.refresh_from_db()
        self.assertEqual(movimiento.cuenta_id, self.origen.id)

    def test_permite_origen_que_no_permite_movimiento(self):
        # Una cuenta ya inhabilitada con histórico es justo lo que se quiere trasladar.
        origen = self._crear_cuenta('1125', permite_movimiento=False)
        self._crear_movimiento(origen)

        response = self._post(cuenta_origen=origen.id, cuenta_destino=self.destino.id)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['movimientos'], 1)

    def test_rechaza_cuenta_inexistente(self):
        response = self._post(cuenta_origen=self.origen.id, cuenta_destino=99999)

        self.assertEqual(response.status_code, 400)
        self.assertIn('cuenta_destino', response.data)

    def test_rechaza_parametros_faltantes(self):
        response = self._post(cuenta_origen=self.origen.id)

        self.assertEqual(response.status_code, 400)
        self.assertIn('cuenta_destino', response.data)


class SeleccionarCuentaTests(TenantTestCase):
    """
    El selector de cuentas se acota por query params: `permite_movimiento`,
    `nombre__icontains`, `codigo__startswith` y `ordering` (lista blanca).
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        ConCuenta.objects.create(codigo='1105', nombre='CAJA', permite_movimiento=True)
        ConCuenta.objects.create(codigo='1110', nombre='BANCOS', permite_movimiento=True)
        ConCuenta.objects.create(codigo='11', nombre='DISPONIBLE')
        ConCuenta.objects.create(codigo='2205', nombre='PROVEEDORES', permite_movimiento=True)

    def _get(self, params=None):
        request = APIRequestFactory().get('/contabilidad/cuenta/seleccionar/', params or {})
        return _CuentaViewSinPermisos.as_view({'get': 'seleccionar'})(request)

    def _seleccionar(self, params=None):
        response = self._get(params)
        self.assertEqual(response.status_code, 200)
        return [c['codigo'] for c in response.data['results']]

    def test_sin_parametros_ordena_por_codigo(self):
        self.assertEqual(self._seleccionar(), ['11', '1105', '1110', '2205'])

    def test_filtra_por_permite_movimiento(self):
        self.assertEqual(self._seleccionar({'permite_movimiento': 'True'}), ['1105', '1110', '2205'])
        self.assertEqual(self._seleccionar({'permite_movimiento': 'false'}), ['11'])

    def test_filtra_por_nombre_contiene(self):
        self.assertEqual(self._seleccionar({'nombre__icontains': 'ca'}), ['1105'])

    def test_filtra_por_codigo_comienza_con(self):
        self.assertEqual(self._seleccionar({'codigo__startswith': '11'}), ['11', '1105', '1110'])

    def test_combina_filtros(self):
        params = {'permite_movimiento': 'True', 'codigo__startswith': '11', 'ordering': '-codigo'}
        self.assertEqual(self._seleccionar(params), ['1110', '1105'])

    def test_ordena_por_nombre(self):
        self.assertEqual(
            self._seleccionar({'ordering': 'nombre'}), ['1110', '1105', '11', '2205'],
        )

    def test_el_search_no_recupera_uno_excluido(self):
        params = {'permite_movimiento': 'True', 'search': 'DISPONIBLE'}
        self.assertEqual(self._seleccionar(params), [])

    def test_ordering_no_permitido_da_400(self):
        response = self._get({'ordering': 'permite_movimiento'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('detail', response.data)


class _ComprobanteViewSinPermisos(ConComprobanteViewSet):
    """Variante de la vista sin auth/permiso/throttle para probar el action aislado."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class SeleccionarComprobanteTests(TenantTestCase):
    """
    De los 24 comprobantes del catálogo solo AJUSTE CONTABLE admite asiento manual,
    así que el selector del front necesita poder acotarse: sin el filtro le ofrece
    al usuario 23 comprobantes que no puede usar.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.ajuste = ConComprobante.objects.create(
            id=10, nombre='AJUSTE CONTABLE', codigo='AJU', permite_asiento=True,
        )
        self.venta = ConComprobante.objects.create(id=4, nombre='VENTA', codigo='VEN')

    def _seleccionar(self, params=None):
        request = APIRequestFactory().get('/contabilidad/comprobante/seleccionar/', params or {})
        response = _ComprobanteViewSinPermisos.as_view({'get': 'seleccionar'})(request)
        self.assertEqual(response.status_code, 200)
        return [c['id'] for c in response.data['results']]

    def test_sin_el_parametro_los_lista_todos(self):
        self.assertEqual(sorted(self._seleccionar()), [4, 10])

    def test_filtra_los_que_permiten_asiento(self):
        self.assertEqual(self._seleccionar({'permite_asiento': 'true'}), [10])

    def test_filtra_los_que_no_permiten_asiento(self):
        self.assertEqual(self._seleccionar({'permite_asiento': 'false'}), [4])

    def test_el_search_no_recupera_uno_excluido(self):
        """
        El `search` arma un OR sobre el queryset; si el filtro se aplicara después,
        buscar 'VEN' devolvería VENTA aunque no permita asiento.
        """
        self.assertEqual(self._seleccionar({'permite_asiento': 'true', 'search': 'VEN'}), [])


def _sin_permisos(viewset):
    """Variante de la vista sin auth/permiso/throttle para probar los actions aislados."""
    return type(f'{viewset.__name__}SinPermisos', (viewset,), {
        'authentication_classes': [],
        'permission_classes': [permissions.AllowAny],
        'throttle_classes': [],
    })


# Dónde se sirve cada informe desde que se repartió `movimiento-informe-especial`
# (2026-11-09): el estado de resultados y el de situación financiera tienen su vista,
# con `informe` base o formal; los demás van por `movimiento-informe-base`.
_VISTAS_INFORME = {
    'estado_resultados': (ConMovimientoInformeResultadoViewSet, 'movimiento-informe-resultado', 'base'),
    'estado_resultados_formal': (ConMovimientoInformeResultadoViewSet, 'movimiento-informe-resultado', 'formal'),
    'estado_situacion_financiera': (ConMovimientoInformeSituacionViewSet, 'movimiento-informe-situacion', 'base'),
}


class _InformeBase(TenantTestCase):
    """
    Montaje común de los informes de contabilidad: dos cuentas del plan con su
    clase, su grupo y su cuenta, un comprobante y dos periodos.

    Las pruebas van por la API y no por el servicio, porque lo que hay que fijar
    es el contrato que ve el front: el mismo `POST /lista/` cambia de informe con
    un parámetro.
    """

    informe = None

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.comprobante = ConComprobante.objects.create(id=1, nombre='Comprobante')
        self.periodo = ConPeriodo.objects.create(anio=2026, mes=1)
        self.anterior = ConPeriodo.objects.create(anio=2025, mes=12)
        self.clase = ConCuentaClase.objects.create(id=1, nombre='Activo')
        self.grupo = ConCuentaGrupo.objects.create(id=11, nombre='Disponible')
        self.grupo_caja = ConCuentaCuenta.objects.create(id=1105, nombre='Caja')
        self.grupo_banco = ConCuentaCuenta.objects.create(id=1110, nombre='Bancos')
        self.caja = self._cuenta('11050505', self.grupo_caja)
        self.banco = self._cuenta('11100505', self.grupo_banco)
        self.centro = ConCentroCosto.objects.create(nombre='Norte', codigo='N')

    def _cuenta(self, codigo, cuenta_cuenta, exige_base=False, cuenta_clase=None,
                cuenta_grupo=None):
        return ConCuenta.objects.create(
            codigo=codigo, nombre=f'Cuenta {codigo}', permite_movimiento=True,
            exige_base=exige_base,
            cuenta_clase=cuenta_clase or self.clase,
            cuenta_grupo=cuenta_grupo or self.grupo,
            cuenta_cuenta=cuenta_cuenta,
        )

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
            numero_identificacion=numero_identificacion,
            nombre_corto=f'Contacto {numero_identificacion}',
            ciudad=ciudad, identificacion=identificacion, tipo_persona=tipo_persona,
            direccion='calle 1', telefono='1', correo='t@t.com',
        )

    def _movimiento(self, cuenta, fecha, debito=0, credito=0, centro_costo=None, contacto=None,
                    base=0, detalle=None, cierre=False):
        return ConMovimiento.objects.create(
            fecha=fecha,
            cierre=cierre,
            debito=Decimal(debito),
            credito=Decimal(credito),
            base=Decimal(base),
            detalle=detalle,
            naturaleza='D' if debito else 'C',
            comprobante=self.comprobante,
            periodo=self.anterior if fecha.year == 2025 else self.periodo,
            cuenta=cuenta,
            centro_costo=centro_costo,
            contacto=contacto,
        )

    def _post(self, accion, **payload):
        viewset, ruta, clave = _VISTAS_INFORME.get(
            self.informe, (ConMovimientoInformeBaseViewSet, 'movimiento-informe-base', self.informe),
        )
        payload.setdefault('informe', clave)
        payload.setdefault('fecha_desde', '2026-01-01')
        payload.setdefault('fecha_hasta', '2026-01-31')
        request = APIRequestFactory().post(f'/contabilidad/{ruta}/{accion}/', payload, format='json')
        return _sin_permisos(viewset).as_view({'post': accion})(request)

    def _lista(self, **payload):
        response = self._post('lista', **payload)
        self.assertEqual(response.status_code, 200)
        # Los estados (resultado y situación) no paginan: responden la lista directa.
        return response.data['results'] if isinstance(response.data, dict) else response.data

    def _auxiliares(self, **payload):
        return [fila for fila in self._lista(**payload) if fila['tipo'] == 'AUXILIAR']

    def _jerarquia(self, **payload):
        """Las filas del balance, sin el detalle que agregan los auxiliares."""
        return [
            fila for fila in self._lista(**payload)
            if fila['tipo'] not in ('TERCERO', 'MOVIMIENTO')
        ]

    def _totales(self, **payload):
        response = self._post('totales', **payload)
        self.assertEqual(response.status_code, 200)
        return {clave: Decimal(valor) for clave, valor in response.data.items()}

    def _fila(self, filas, codigo):
        return next(fila for fila in filas if fila['codigo'] == codigo)


class BalancePruebaTests(_InformeBase):
    """
    El balance recorre el plan de cuentas y le pega el movimiento de un rango:
    lo anterior al corte llega neteado como saldo anterior y lo que cae dentro
    como débito y crédito del periodo. Ningún saldo está guardado —todo sale de
    sumar `con_movimiento`—, así que estas pruebas son la única red que detecta
    un corte mal puesto o un subtotal que no cuadra con sus hojas.
    """

    informe = 'balance_prueba'
    archivo_excel = 'balance_prueba.xlsx'
    titulo_excel = 'Balance de prueba'
    encabezados_excel = [
        'Tipo', 'Cuenta', 'Nombre de cuenta',
        'Saldo anterior ($)', 'Debitos ($)', 'Creditos ($)', 'Saldo actual ($)',
    ]

    def test_lo_anterior_al_rango_llega_como_saldo_anterior(self):
        self._movimiento(self.caja, date(2025, 12, 31), debito=100)
        self._movimiento(self.caja, date(2026, 1, 15), debito=40)

        fila = self._fila(self._auxiliares(), '11050505')

        self.assertEqual(Decimal(fila['saldo_anterior']), Decimal(100))
        self.assertEqual(Decimal(fila['debito']), Decimal(40))
        self.assertEqual(Decimal(fila['credito']), Decimal(0))
        self.assertEqual(Decimal(fila['saldo_final']), Decimal(140))

    def test_la_cuenta_sin_movimiento_en_el_rango_aparece_con_su_saldo(self):
        """
        Es la mitad del balance que se pierde si el saldo anterior se calcula
        sobre las cuentas que movieron en el rango: la cuenta quieta también
        tiene saldo y tiene que sumar al cuadre.
        """
        self._movimiento(self.banco, date(2025, 6, 30), debito=70)

        fila = self._fila(self._auxiliares(), '11100505')

        self.assertEqual(Decimal(fila['saldo_anterior']), Decimal(70))
        self.assertEqual(Decimal(fila['debito']), Decimal(0))
        self.assertEqual(Decimal(fila['saldo_final']), Decimal(70))

    def test_la_cuenta_que_nunca_movio_sale_en_ceros(self):
        """
        El recorrido lo manda el plan de cuentas, no los movimientos: el informe
        se lee contra el plan completo, y una cuenta sin un solo movimiento en su
        historia también es una fila del balance.
        """
        self._movimiento(self.caja, date(2026, 1, 10), debito=25)

        fila = self._fila(self._auxiliares(), '11100505')

        self.assertEqual(Decimal(fila['saldo_anterior']), Decimal(0))
        self.assertEqual(Decimal(fila['debito']), Decimal(0))
        self.assertEqual(Decimal(fila['saldo_final']), Decimal(0))

    def test_lo_posterior_al_rango_no_entra(self):
        self._movimiento(self.caja, date(2026, 1, 10), debito=30)
        self._movimiento(self.caja, date(2026, 2, 5), debito=999)

        fila = self._fila(self._auxiliares(), '11050505')

        self.assertEqual(Decimal(fila['debito']), Decimal(30))
        self.assertEqual(Decimal(fila['saldo_final']), Decimal(30))

    def test_el_saldo_neto_acreedor_sale_negativo(self):
        """
        El saldo va con signo en una sola columna, no partido en débito y
        crédito: es lo que deja sumar los subtotales sin volver a interpretarlo.
        """
        self._movimiento(self.caja, date(2025, 12, 1), credito=80)
        self._movimiento(self.caja, date(2026, 1, 20), credito=20)

        fila = self._fila(self._auxiliares(), '11050505')

        self.assertEqual(Decimal(fila['saldo_anterior']), Decimal(-80))
        self.assertEqual(Decimal(fila['credito']), Decimal(20))
        self.assertEqual(Decimal(fila['saldo_final']), Decimal(-100))

    def test_una_fila_por_cuenta(self):
        """
        `ConMovimiento.Meta.ordering` es `['-id']`, y sobre un queryset agrupado
        Django mete el campo de ordenamiento en el GROUP BY: sin vaciarlo en el
        servicio, la cuenta llegaría partida en tres agregados.
        """
        for dia in (5, 10, 15):
            self._movimiento(self.caja, date(2026, 1, dia), debito=10)

        filas = [f for f in self._auxiliares() if f['codigo'] == '11050505']

        self.assertEqual(len(filas), 1)
        self.assertEqual(Decimal(filas[0]['debito']), Decimal(30))

    def test_cada_auxiliar_viene_precedido_por_su_jerarquia(self):
        self._movimiento(self.caja, date(2026, 1, 5), debito=10)

        filas = self._jerarquia()

        self.assertEqual(
            [(fila['tipo'], fila['codigo']) for fila in filas],
            [
                ('CLASE', '1'),
                ('GRUPO', '11'),
                ('CUENTA', '1105'),
                ('AUXILIAR', '11050505'),
                ('CUENTA', '1110'),
                ('AUXILIAR', '11100505'),
            ],
        )

    def test_el_subtotal_suma_sus_hojas(self):
        self._movimiento(self.caja, date(2025, 12, 1), debito=100)
        self._movimiento(self.caja, date(2026, 1, 5), debito=30)
        self._movimiento(self.banco, date(2026, 1, 5), credito=12)

        filas = self._jerarquia()
        clase = self._fila(filas, '1')
        grupo = self._fila(filas, '11')

        self.assertEqual(Decimal(clase['saldo_anterior']), Decimal(100))
        self.assertEqual(Decimal(clase['debito']), Decimal(30))
        self.assertEqual(Decimal(clase['credito']), Decimal(12))
        self.assertEqual(Decimal(clase['saldo_final']), Decimal(118))
        self.assertEqual(clase['cuenta_id'], None)
        self.assertEqual(
            [Decimal(grupo[columna]) for columna in ('saldo_anterior', 'debito', 'credito')],
            [Decimal(100), Decimal(30), Decimal(12)],
        )

    def test_el_subtotal_de_cuenta_no_arrastra_al_de_la_cuenta_siguiente(self):
        """
        Los subtotales se emiten por cambio de nivel sobre las hojas ordenadas.
        Si el acumulado no se llevara por cuenta sino corrido, el subtotal de
        `1110` traería adentro lo de `1105`.
        """
        self._movimiento(self.caja, date(2026, 1, 5), debito=40)
        self._movimiento(self.banco, date(2026, 1, 5), debito=7)

        filas = self._jerarquia()

        self.assertEqual(Decimal(self._fila(filas, '1105')['debito']), Decimal(40))
        self.assertEqual(Decimal(self._fila(filas, '1110')['debito']), Decimal(7))

    def test_los_totales_cuadran(self):
        self._movimiento(self.caja, date(2025, 12, 31), debito=200)
        self._movimiento(self.banco, date(2025, 12, 31), credito=200)
        self._movimiento(self.caja, date(2026, 1, 15), debito=50)
        self._movimiento(self.banco, date(2026, 1, 15), credito=50)

        totales = self._totales()

        self.assertEqual(totales['saldo_anterior'], Decimal(0))
        self.assertEqual(totales['saldo_final'], Decimal(0))
        self.assertEqual(totales['debito'], totales['credito'])
        self.assertEqual(totales['debito'], Decimal(50))

    def test_los_totales_no_cuentan_los_subtotales(self):
        """
        Cada importe está en su hoja y otra vez en las tres filas de subtotal que
        cuelgan de ella. Sumar el informe entero lo contaría cuatro veces.
        """
        self._movimiento(self.caja, date(2026, 1, 15), debito=50)

        self.assertEqual(self._totales()['debito'], Decimal(50))

    def test_el_asiento_de_cierre_no_es_movimiento_del_periodo(self):
        """
        El cierre cancela las cuentas de resultado contra el ejercicio. Si contara
        como movimiento del rango, la columna de débito de diciembre traería el
        resultado del año entero además de lo que se movió en el mes.
        """
        self._movimiento(self.caja, date(2026, 1, 10), debito=25)
        self._movimiento(self.caja, date(2026, 1, 31), credito=25, cierre=True)

        fila = self._fila(self._auxiliares(), '11050505')

        self.assertEqual(Decimal(fila['debito']), Decimal(25))
        self.assertEqual(Decimal(fila['credito']), Decimal(0))

    def test_el_asiento_de_cierre_anterior_si_cuenta_en_el_saldo(self):
        """
        La otra mitad de la regla: el saldo con el que la cuenta llega al rango es
        el que quedó *después* del cierre. Excluirlo de las dos mitades dejaría el
        saldo anterior con el resultado del año anterior sin cancelar.
        """
        self._movimiento(self.caja, date(2025, 12, 1), debito=100)
        self._movimiento(self.caja, date(2025, 12, 31), credito=40, cierre=True)

        fila = self._fila(self._auxiliares(), '11050505')

        self.assertEqual(Decimal(fila['saldo_anterior']), Decimal(60))

    def test_el_filtro_acota_tambien_el_saldo_anterior(self):
        """
        Los filtros se aplican antes de agrupar. Si se aplicaran después, el
        movimiento sin centro de costo saldría del rango pero seguiría contando
        en el saldo anterior, y el balance filtrado no cuadraría.
        """
        self._movimiento(self.caja, date(2025, 12, 1), debito=100, centro_costo=self.centro)
        self._movimiento(self.caja, date(2025, 12, 1), debito=500)
        self._movimiento(self.caja, date(2026, 1, 15), debito=10, centro_costo=self.centro)

        filas = self._lista(filtros=[
            {'propiedad': 'centro_costo_id', 'operador': '=', 'valor': self.centro.id},
        ])
        fila = self._fila(filas, '11050505')

        self.assertEqual(Decimal(fila['saldo_anterior']), Decimal(100))
        self.assertEqual(Decimal(fila['debito']), Decimal(10))

    def test_las_cuentas_salen_por_codigo(self):
        self._movimiento(self.banco, date(2026, 1, 5), debito=10)
        self._movimiento(self.caja, date(2026, 1, 5), debito=10)

        self.assertEqual(
            [fila['codigo'] for fila in self._auxiliares()], ['11050505', '11100505'],
        )

    def test_con_solo_con_saldo_se_omite_la_cuenta_en_ceros(self):
        """
        La cuenta movió alguna vez, se canceló y no volvió a moverse: llega al
        rango con saldo cero y sin movimiento, así que es una fila de puros ceros
        que solo estorba en el balance.
        """
        self._movimiento(self.banco, date(2025, 3, 1), debito=90)
        self._movimiento(self.banco, date(2025, 4, 1), credito=90)
        self._movimiento(self.caja, date(2026, 1, 10), debito=25)

        codigos = [fila['codigo'] for fila in self._auxiliares(solo_con_saldo=True)]

        self.assertEqual(codigos, ['11050505'])

    def test_el_subtotal_sin_hojas_no_se_emite(self):
        """Podadas sus cuentas, el subtotal de la cuenta contable no tiene qué decir."""
        self._movimiento(self.caja, date(2026, 1, 10), debito=25)

        codigos = [fila['codigo'] for fila in self._jerarquia(solo_con_saldo=True)]

        self.assertEqual(codigos, ['1', '11', '1105', '11050505'])

    def test_la_cuenta_que_movio_en_el_rango_y_quedo_en_cero_si_sale(self):
        """
        Netea cero pero movió dentro del rango: el débito y el crédito del periodo
        son parte del balance aunque el saldo final quede en cero.
        """
        self._movimiento(self.banco, date(2026, 1, 5), debito=60)
        self._movimiento(self.banco, date(2026, 1, 20), credito=60)

        fila = self._fila(self._auxiliares(solo_con_saldo=True), '11100505')

        self.assertEqual(Decimal(fila['debito']), Decimal(60))
        self.assertEqual(Decimal(fila['credito']), Decimal(60))
        self.assertEqual(Decimal(fila['saldo_final']), Decimal(0))

    def test_omitir_ceros_no_cambia_los_totales(self):
        """Una fila en ceros aporta cero a las cuatro columnas, con o sin la bandera."""
        self._movimiento(self.banco, date(2025, 3, 1), debito=90)
        self._movimiento(self.banco, date(2025, 4, 1), credito=90)
        self._movimiento(self.caja, date(2026, 1, 10), debito=25)

        self.assertEqual(self._totales(), self._totales(solo_con_saldo=True))

    def test_no_acepta_ordenamientos(self):
        self._movimiento(self.caja, date(2026, 1, 5), debito=10)

        response = self._post('lista', ordenamientos=['-cuenta__codigo'])

        self.assertEqual(response.status_code, 400)
        self.assertIn('ordenamientos', response.data)

    def test_exige_el_rango(self):
        response = self._post('lista', fecha_desde=None)

        self.assertEqual(response.status_code, 400)
        self.assertIn('fecha_desde', response.data)

    def test_rechaza_un_rango_invertido(self):
        response = self._post('lista', fecha_desde='2026-02-01', fecha_hasta='2026-01-01')

        self.assertEqual(response.status_code, 400)
        self.assertIn('fecha_desde', response.data)

    def test_rechaza_un_informe_que_no_existe(self):
        response = self._post('lista', informe='inventado')

        self.assertEqual(response.status_code, 400)
        self.assertIn('informe', response.data)

    def test_el_excel_trae_el_encabezado_y_las_filas_del_informe(self):
        GenConfiguracion.objects.update_or_create(
            id=1, defaults={'gen_empresa_razon_social': 'Semantica Digital S.A.S'},
        )
        self._movimiento(self.caja, date(2026, 1, 5), debito=10)

        response = self._post('excel')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        self.assertIn(self.archivo_excel, response['Content-Disposition'])

        hoja = load_workbook(BytesIO(response.content)).active
        self.assertEqual(hoja['A1'].value, self.titulo_excel)
        self.assertEqual(hoja['A2'].value, 'Semantica Digital S.A.S')
        self.assertEqual(hoja['A4'].value, 'Fecha desde: 2026-01-01')
        self.assertEqual(hoja['A5'].value, 'Fecha hasta: 2026-01-31')
        self.assertEqual([celda.value for celda in hoja[7]], self.encabezados_excel)
        self.assertEqual([celda.value for celda in hoja[8]][:3], ['CLASE', '1', 'Activo'])
        self.assertEqual(hoja.cell(row=11, column=1).value, 'AUXILIAR')


class BalancePruebaContactoTests(BalancePruebaTests):
    """
    El balance por contacto es el mismo informe con las cuentas abiertas por
    tercero, así que hereda entera la batería del balance: el auxiliar tiene que
    seguir siendo el total de la cuenta y los subtotales tienen que seguir
    saliendo de los auxiliares, esté o no el detalle debajo. Lo que se agrega acá
    es lo que el detalle trae de nuevo.
    """

    informe = 'balance_prueba_contacto'
    archivo_excel = 'balance_prueba_contacto.xlsx'
    titulo_excel = 'Balance de prueba por contacto'
    encabezados_excel = [
        'Tipo', 'Cuenta', 'Nombre Cuenta', 'Identificación', 'Contacto',
        'Saldo anterior ($)', 'Debitos ($)', 'Creditos ($)', 'Saldo actual ($)',
    ]

    def setUp(self):
        super().setUp()
        self.uno = self._contacto('900000001')
        self.dos = self._contacto('900000002')

    def _terceros(self, filas, codigo):
        return [
            fila for fila in filas
            if fila['tipo'] == 'TERCERO' and fila['codigo'] == codigo
        ]

    def test_el_detalle_cuelga_del_auxiliar_ordenado_por_contacto(self):
        self._movimiento(self.caja, date(2026, 1, 5), debito=30, contacto=self.dos)
        self._movimiento(self.caja, date(2026, 1, 6), debito=10, contacto=self.uno)

        filas = [fila for fila in self._lista() if fila['tipo'] != 'MOVIMIENTO']
        posicion = [fila['tipo'] for fila in filas].index('AUXILIAR')

        self.assertEqual(
            [(fila['tipo'], fila['identificacion']) for fila in filas[posicion:posicion + 3]],
            [('AUXILIAR', None), ('TERCERO', '900000001'), ('TERCERO', '900000002')],
        )

    def test_el_detalle_suma_su_auxiliar(self):
        self._movimiento(self.caja, date(2025, 12, 1), debito=100, contacto=self.uno)
        self._movimiento(self.caja, date(2026, 1, 5), debito=30, contacto=self.uno)
        self._movimiento(self.caja, date(2026, 1, 5), credito=12, contacto=self.dos)

        filas = self._lista()
        auxiliar = self._fila(self._auxiliares(), '11050505')
        terceros = self._terceros(filas, '11050505')

        self.assertEqual(
            [Decimal(auxiliar[columna]) for columna in ('saldo_anterior', 'debito', 'credito')],
            [Decimal(100), Decimal(30), Decimal(12)],
        )
        for columna in ('saldo_anterior', 'debito', 'credito', 'saldo_final'):
            self.assertEqual(
                sum(Decimal(tercero[columna]) for tercero in terceros),
                Decimal(auxiliar[columna]),
                columna,
            )

    def test_el_tercero_que_no_movio_en_el_rango_sale_con_su_saldo(self):
        """
        El detalle se lee contra los contactos que movieron la cuenta alguna vez,
        no contra los del rango: si no, el saldo anterior de la cuenta quedaría
        repartido entre menos terceros de los que lo formaron.
        """
        self._movimiento(self.caja, date(2025, 12, 1), debito=100, contacto=self.uno)
        self._movimiento(self.caja, date(2026, 1, 5), debito=30, contacto=self.dos)

        tercero = self._fila(self._terceros(self._lista(), '11050505'), '11050505')

        self.assertEqual(tercero['identificacion'], '900000001')
        self.assertEqual(Decimal(tercero['saldo_anterior']), Decimal(100))
        self.assertEqual(Decimal(tercero['debito']), Decimal(0))
        self.assertEqual(Decimal(tercero['saldo_final']), Decimal(100))

    def test_el_movimiento_sin_contacto_entra_al_auxiliar_pero_no_al_detalle(self):
        """
        Que una cuenta mezcle movimientos con y sin tercero es un error de datos.
        Cuando pasa, el auxiliar sigue siendo el total de la cuenta —el informe no
        pierde plata— y el detalle solo muestra lo que tiene tercero.
        """
        self._movimiento(self.caja, date(2026, 1, 5), debito=30, contacto=self.uno)
        self._movimiento(self.caja, date(2026, 1, 6), debito=70)

        filas = self._lista()
        auxiliar = self._fila(self._auxiliares(), '11050505')
        terceros = self._terceros(filas, '11050505')

        self.assertEqual(Decimal(auxiliar['debito']), Decimal(100))
        self.assertEqual([Decimal(t['debito']) for t in terceros], [Decimal(30)])

    def test_el_detalle_no_entra_en_los_subtotales_ni_en_los_totales(self):
        """
        Cada importe está en su tercero, en su auxiliar y en las tres filas de
        subtotal. Contarlos todos multiplicaría el balance por cinco.
        """
        self._movimiento(self.caja, date(2026, 1, 5), debito=50, contacto=self.uno)

        self.assertEqual(Decimal(self._fila(self._lista(), '1')['debito']), Decimal(50))
        self.assertEqual(self._totales()['debito'], Decimal(50))

    def test_las_columnas_de_contacto_van_vacias_fuera_del_detalle(self):
        self._movimiento(self.caja, date(2026, 1, 5), debito=50, contacto=self.uno)

        for fila in self._lista():
            if fila['tipo'] in ('TERCERO', 'MOVIMIENTO'):
                continue
            self.assertEqual(
                (fila['contacto_id'], fila['identificacion'], fila['contacto']),
                (None, None, None),
                fila['codigo'],
            )

    def test_con_solo_con_saldo_se_poda_el_tercero_en_ceros(self):
        self._movimiento(self.caja, date(2025, 3, 1), debito=90, contacto=self.uno)
        self._movimiento(self.caja, date(2025, 4, 1), credito=90, contacto=self.uno)
        self._movimiento(self.caja, date(2026, 1, 5), debito=50, contacto=self.dos)

        terceros = self._terceros(self._lista(solo_con_saldo=True), '11050505')

        self.assertEqual([t['identificacion'] for t in terceros], ['900000002'])

    def test_el_excel_trae_la_fila_del_tercero(self):
        self._movimiento(self.caja, date(2026, 1, 5), debito=10, contacto=self.uno)

        response = self._post('excel')
        hoja = load_workbook(BytesIO(response.content)).active

        debito = self.encabezados_excel.index('Debitos ($)') + 1

        self.assertEqual(
            [celda.value for celda in hoja[12]][:5],
            ['TERCERO', '11050505', 'Cuenta 11050505', '900000001', 'Contacto 900000001'],
        )
        self.assertEqual(hoja.cell(row=12, column=debito).value, 10)

class _AuxiliarMixin:
    """Helpers comunes a los tres auxiliares."""

    def _movimientos(self, filas, codigo=None):
        return [
            fila for fila in filas
            if fila['tipo'] == 'MOVIMIENTO' and (codigo is None or fila['codigo'] == codigo)
        ]

    def test_el_movimiento_no_lleva_saldo(self):
        """
        Un movimiento no tiene saldo, tiene débito o crédito. Si trajera el neto
        del asiento —o peor, un acumulado corrido— dejaría de cuadrar con el
        auxiliar de arriba.
        """
        self._movimiento(self.caja, date(2026, 1, 5), debito=30, contacto=self.contacto)

        fila = self._movimientos(self._lista())[0]

        self.assertEqual(Decimal(fila['saldo_anterior']), Decimal(0))
        self.assertEqual(Decimal(fila['saldo_final']), Decimal(0))
        self.assertEqual(Decimal(fila['debito']), Decimal(30))

    def test_el_movimiento_anterior_al_rango_no_baja_al_detalle(self):
        """
        El saldo anterior es un acumulado, no una lista: entra al auxiliar y al
        tercero, nunca al detalle. Si bajara, el auxiliar mostraría movimientos
        que no explican su columna de débito.
        """
        self._movimiento(self.caja, date(2025, 12, 1), debito=100, contacto=self.contacto)
        self._movimiento(self.caja, date(2026, 1, 5), debito=30, contacto=self.contacto)

        filas = self._lista()

        auxiliar = self._fila(self._auxiliares(), '11050505')

        self.assertEqual(Decimal(auxiliar['saldo_anterior']), Decimal(100))
        self.assertEqual(
            [Decimal(fila['debito']) for fila in self._movimientos(filas, '11050505')],
            [Decimal(30)],
        )

    def test_los_movimientos_salen_por_fecha_y_numero(self):
        """
        Cronológico y, dentro del día, por número de asiento. El importe hace de
        etiqueta porque el número solo lo expone `auxiliar_general`.
        """
        asientos = (
            (date(2026, 1, 20), 1, 3),
            (date(2026, 1, 5), 9, 2),
            (date(2026, 1, 5), 2, 1),
        )
        for fecha, numero, debito in asientos:
            movimiento = self._movimiento(self.caja, fecha, debito=debito, contacto=self.contacto)
            ConMovimiento.objects.filter(id=movimiento.id).update(numero=numero)

        filas = self._movimientos(self._lista(), '11050505')

        self.assertEqual(
            [Decimal(fila['debito']) for fila in filas], [Decimal(1), Decimal(2), Decimal(3)],
        )

    def test_el_asiento_de_cierre_no_baja_al_detalle(self):
        """
        El detalle explica las columnas de débito y crédito del auxiliar, y el
        cierre no está en ellas: si bajara, el auxiliar no cuadraría con su lista.
        """
        self._movimiento(self.caja, date(2026, 1, 10), debito=25, contacto=self.contacto)
        self._movimiento(self.caja, date(2026, 1, 31), credito=25, cierre=True,
                         contacto=self.contacto)

        filas = self._movimientos(self._lista(), '11050505')

        self.assertEqual([Decimal(fila['debito']) for fila in filas], [Decimal(25)])

    def test_el_detalle_no_entra_en_los_totales(self):
        self._movimiento(self.caja, date(2026, 1, 5), debito=50, contacto=self.contacto)

        self.assertEqual(self._totales()['debito'], Decimal(50))
        self.assertEqual(Decimal(self._fila(self._jerarquia(), '1')['debito']), Decimal(50))


class AuxiliarCuentaTests(_AuxiliarMixin, BalancePruebaTests):
    """
    El auxiliar por cuenta es el balance con los asientos del rango debajo de
    cada auxiliar, así que hereda entera la batería del balance: agregarle el
    detalle no puede haber movido un solo importe de la mitad de arriba.
    """

    informe = 'auxiliar_cuenta'
    archivo_excel = 'auxiliar_cuenta.xlsx'
    titulo_excel = 'Auxiliar cuenta'

    def setUp(self):
        super().setUp()
        self.contacto = None

    def test_el_movimiento_cuelga_de_su_auxiliar(self):
        self._movimiento(self.caja, date(2026, 1, 5), debito=30)
        self._movimiento(self.banco, date(2026, 1, 6), credito=7)

        filas = self._lista()

        self.assertEqual(
            [(fila['tipo'], fila['codigo']) for fila in filas],
            [
                ('CLASE', '1'),
                ('GRUPO', '11'),
                ('CUENTA', '1105'),
                ('AUXILIAR', '11050505'),
                ('MOVIMIENTO', '11050505'),
                ('CUENTA', '1110'),
                ('AUXILIAR', '11100505'),
                ('MOVIMIENTO', '11100505'),
            ],
        )

    def test_el_movimiento_fuera_del_rango_no_baja_al_detalle(self):
        self._movimiento(self.caja, date(2026, 1, 10), debito=30)
        self._movimiento(self.caja, date(2026, 2, 5), debito=999)

        self.assertEqual(
            [Decimal(fila['debito']) for fila in self._movimientos(self._lista())],
            [Decimal(30)],
        )

    def test_el_movimiento_sin_contacto_baja_igual(self):
        """El informe es por cuenta: que el asiento no tenga tercero no lo excluye."""
        self._movimiento(self.caja, date(2026, 1, 5), debito=30)

        self.assertEqual(len(self._movimientos(self._lista())), 1)


class AuxiliarContactoTests(_AuxiliarMixin, BalancePruebaContactoTests):
    """El auxiliar por contacto: cada tercero seguido de sus propios asientos."""

    informe = 'auxiliar_contacto'
    archivo_excel = 'auxiliar_contacto.xlsx'
    titulo_excel = 'Auxiliar por contacto'

    def setUp(self):
        super().setUp()
        self.contacto = self.uno

    def test_cada_movimiento_va_bajo_su_tercero(self):
        self._movimiento(self.caja, date(2026, 1, 5), debito=30, contacto=self.dos)
        self._movimiento(self.caja, date(2026, 1, 6), debito=10, contacto=self.uno)

        filas = self._lista()
        posicion = [fila['tipo'] for fila in filas].index('AUXILIAR')

        self.assertEqual(
            [(fila['tipo'], fila['identificacion']) for fila in filas[posicion:posicion + 5]],
            [
                ('AUXILIAR', None),
                ('TERCERO', '900000001'),
                ('MOVIMIENTO', '900000001'),
                ('TERCERO', '900000002'),
                ('MOVIMIENTO', '900000002'),
            ],
        )

    def test_el_movimiento_sin_contacto_no_baja_al_detalle(self):
        """
        No cuelga de ningún tercero, y este informe es por tercero. El importe no
        se pierde: sigue dentro del total del auxiliar.
        """
        self._movimiento(self.caja, date(2026, 1, 5), debito=30, contacto=self.uno)
        self._movimiento(self.caja, date(2026, 1, 6), debito=70)

        filas = self._lista()
        auxiliar = self._fila(self._auxiliares(), '11050505')

        self.assertEqual(Decimal(auxiliar['debito']), Decimal(100))
        self.assertEqual(
            [Decimal(fila['debito']) for fila in self._movimientos(filas, '11050505')],
            [Decimal(30)],
        )


class AuxiliarGeneralTests(_AuxiliarMixin, BalancePruebaContactoTests):
    """El auxiliar general: los terceros de la cuenta y después todos sus asientos."""

    informe = 'auxiliar_general'
    archivo_excel = 'auxiliar_general.xlsx'
    titulo_excel = 'Auxiliar general'
    encabezados_excel = [
        'Tipo', 'Cuenta', 'Nombre Cuenta', 'Identificación', 'Contacto',
        'Comprobante', 'Numero', 'Fecha',
        'Saldo anterior ($)', 'Debitos ($)', 'Creditos ($)', 'Saldo actual ($)',
    ]

    def setUp(self):
        super().setUp()
        self.contacto = self.uno

    def test_los_movimientos_van_despues_de_todos_los_terceros(self):
        self._movimiento(self.caja, date(2026, 1, 5), debito=30, contacto=self.dos)
        self._movimiento(self.caja, date(2026, 1, 6), debito=10, contacto=self.uno)

        filas = self._lista()
        posicion = [fila['tipo'] for fila in filas].index('AUXILIAR')

        self.assertEqual(
            [(fila['tipo'], fila['identificacion']) for fila in filas[posicion:posicion + 5]],
            [
                ('AUXILIAR', None),
                ('TERCERO', '900000001'),
                ('TERCERO', '900000002'),
                ('MOVIMIENTO', '900000002'),
                ('MOVIMIENTO', '900000001'),
            ],
        )

    def test_el_movimiento_trae_su_asiento(self):
        movimiento = self._movimiento(self.caja, date(2026, 1, 5), debito=30, contacto=self.uno)
        ConMovimiento.objects.filter(id=movimiento.id).update(numero=77)

        fila = self._movimientos(self._lista())[0]

        self.assertEqual(fila['comprobante'], 'Comprobante')
        self.assertEqual(fila['numero'], 77)
        self.assertEqual(fila['fecha'], '2026-01-05')
        self.assertEqual(fila['movimiento_id'], movimiento.id)

    def test_el_movimiento_sin_contacto_baja_igual(self):
        """A diferencia del auxiliar por contacto, acá el detalle es de la cuenta entera."""
        self._movimiento(self.caja, date(2026, 1, 5), debito=30, contacto=self.uno)
        self._movimiento(self.caja, date(2026, 1, 6), debito=70)

        filas = self._movimientos(self._lista(), '11050505')

        self.assertEqual([fila['identificacion'] for fila in filas], ['900000001', None])


    # ------------------------------------------------------------- filtros ----

    def test_filtra_por_numero(self):
        """El auxiliar general identifica cada asiento, así que se puede acotar a uno."""
        uno = self._movimiento(self.caja, date(2026, 1, 5), debito=30, contacto=self.uno)
        dos = self._movimiento(self.caja, date(2026, 1, 6), debito=70, contacto=self.uno)
        ConMovimiento.objects.filter(id=uno.id).update(numero=77)
        ConMovimiento.objects.filter(id=dos.id).update(numero=88)

        filas = self._lista(filtros=[
            {'propiedad': 'numero', 'operador': '=', 'valor': 77},
        ])

        self.assertEqual([f['numero'] for f in self._movimientos(filas)], [77])
        self.assertEqual(Decimal(self._fila(self._auxiliares(filtros=[
            {'propiedad': 'numero', 'operador': '=', 'valor': 77},
        ]), '11050505')['debito']), Decimal(30))

    def test_filtra_por_contacto(self):
        self._movimiento(self.caja, date(2026, 1, 5), debito=30, contacto=self.uno)
        self._movimiento(self.caja, date(2026, 1, 6), debito=70, contacto=self.dos)

        filas = self._lista(filtros=[
            {'propiedad': 'contacto_id', 'operador': '=', 'valor': self.uno.id},
        ])

        self.assertEqual(
            [f['identificacion'] for f in self._movimientos(filas)], ['900000001'],
        )
        self.assertEqual(Decimal(self._fila(self._auxiliares(filtros=[
            {'propiedad': 'contacto_id', 'operador': '=', 'valor': self.uno.id},
        ]), '11050505')['debito']), Decimal(30))

    def test_filtra_por_comprobante(self):
        otro = ConComprobante.objects.create(id=2, nombre='Otro comprobante')
        uno = self._movimiento(self.caja, date(2026, 1, 5), debito=30, contacto=self.uno)
        dos = self._movimiento(self.caja, date(2026, 1, 6), debito=70, contacto=self.uno)
        ConMovimiento.objects.filter(id=dos.id).update(comprobante=otro)

        filas = self._lista(filtros=[
            {'propiedad': 'comprobante_id', 'operador': '=', 'valor': otro.id},
        ])
        movimientos = self._movimientos(filas)

        self.assertEqual([f['comprobante'] for f in movimientos], ['Otro comprobante'])
        self.assertEqual([f['movimiento_id'] for f in movimientos], [dos.id])
        self.assertNotIn(uno.id, [f['movimiento_id'] for f in movimientos])

class _InformePlanoMixin:
    """
    Lo común a los cuatro informes planos: no recorren el plan de cuentas sino lo
    que pasó en el rango, así que no tienen jerarquía ni subtotales que probar.
    """

    def test_el_excel_trae_el_encabezado_y_las_columnas_del_informe(self):
        GenConfiguracion.objects.update_or_create(
            id=1, defaults={'gen_empresa_razon_social': 'Semantica Digital S.A.S'},
        )
        self._poblar()

        response = self._post('excel')

        self.assertEqual(response.status_code, 200)
        self.assertIn(self.archivo_excel, response['Content-Disposition'])

        hoja = load_workbook(BytesIO(response.content)).active
        self.assertEqual(hoja['A1'].value, self.titulo_excel)
        self.assertEqual(hoja['A2'].value, 'Semantica Digital S.A.S')
        self.assertEqual(hoja['A4'].value, 'Fecha desde: 2026-01-01')
        self.assertEqual([celda.value for celda in hoja[7]], self.encabezados_excel)

    def test_no_hay_jerarquia_que_armar(self):
        """
        Un informe plano no tiene subtotales: si los tuviera, `totales/` los
        contaría dos veces, porque suma todas sus filas sin descontar nada.
        """
        self._poblar()

        tipos = {fila['tipo'] for fila in self._lista()}

        self.assertNotIn('CLASE', tipos)
        self.assertNotIn('AUXILIAR', tipos)


class BasesTests(_InformePlanoMixin, _InformeBase):
    """
    El informe de bases lista los asientos de las cuentas que exigen base. Lo que
    decide qué entra es la cuenta, no el importe: es la única forma de ver que a
    un asiento le falta la base.
    """

    informe = 'bases'
    archivo_excel = 'bases.xlsx'
    titulo_excel = 'Informe de bases'
    encabezados_excel = [
        'Cuenta', 'Nombre Cuenta', 'Identificación', 'Contacto', 'Comprobante',
        'Numero', 'Fecha', 'Detalle', 'Debitos ($)', 'Creditos ($)', 'Base ($)',
    ]

    def setUp(self):
        super().setUp()
        self.retencion = self._cuenta('13551505', self.grupo_caja, exige_base=True)
        self.uno = self._contacto('900000001')

    def _poblar(self):
        self._movimiento(
            self.retencion, date(2026, 1, 5), debito=40, base=1000,
            contacto=self.uno, detalle='IMPUESTO',
        )

    def test_solo_entran_las_cuentas_que_exigen_base(self):
        self._poblar()
        self._movimiento(self.caja, date(2026, 1, 5), debito=99, base=5000)

        self.assertEqual([fila['codigo'] for fila in self._lista()], ['13551505'])

    def test_el_asiento_sin_base_sale_en_cero(self):
        """
        Es el punto del informe: la cuenta exige base y el asiento no la trae, así
        que tiene que verse. Filtrar por `base != 0` lo escondería.
        """
        self._movimiento(self.retencion, date(2026, 1, 5), debito=40, contacto=self.uno)

        fila = self._lista()[0]

        self.assertEqual(Decimal(fila['base']), Decimal(0))
        self.assertEqual(Decimal(fila['debito']), Decimal(40))

    def test_la_fila_trae_el_asiento_completo(self):
        self._poblar()

        fila = self._lista()[0]

        self.assertEqual(fila['nombre'], 'Cuenta 13551505')
        self.assertEqual(fila['identificacion'], '900000001')
        self.assertEqual(fila['comprobante'], 'Comprobante')
        self.assertEqual(fila['fecha'], '2026-01-05')
        self.assertEqual(fila['detalle'], 'IMPUESTO')
        self.assertEqual(Decimal(fila['base']), Decimal(1000))

    def test_lo_de_fuera_del_rango_no_entra(self):
        self._poblar()
        self._movimiento(self.retencion, date(2026, 2, 5), debito=99, base=9999)

        self.assertEqual([Decimal(f['base']) for f in self._lista()], [Decimal(1000)])

    def test_las_filas_salen_por_cuenta_fecha_y_numero(self):
        otra = self._cuenta('13551510', self.grupo_caja, exige_base=True)
        asientos = (
            (otra, date(2026, 1, 5), 1, 4),
            (self.retencion, date(2026, 1, 20), 1, 3),
            (self.retencion, date(2026, 1, 5), 9, 2),
            (self.retencion, date(2026, 1, 5), 2, 1),
        )
        for cuenta, fecha, numero, base in asientos:
            movimiento = self._movimiento(cuenta, fecha, debito=1, base=base)
            ConMovimiento.objects.filter(id=movimiento.id).update(numero=numero)

        self.assertEqual(
            [Decimal(fila['base']) for fila in self._lista()],
            [Decimal(1), Decimal(2), Decimal(3), Decimal(4)],
        )

    def test_el_asiento_de_cierre_entra_igual(self):
        """
        Los informes planos no son un corte del periodo sino la lista de lo que
        pasó, así que acá el cierre no se descuenta.
        """
        self._poblar()
        self._movimiento(self.retencion, date(2026, 1, 31), credito=40, base=1000, cierre=True)

        self.assertEqual(len(self._lista()), 2)

    def test_los_totales_suman_las_tres_columnas(self):
        self._poblar()
        self._movimiento(self.retencion, date(2026, 1, 6), credito=15, base=500)

        totales = self._totales()

        self.assertEqual(totales['debito'], Decimal(40))
        self.assertEqual(totales['credito'], Decimal(15))
        self.assertEqual(totales['base'], Decimal(1500))


class CertificadoRetencionTests(_InformePlanoMixin, _InformeBase):
    """
    El certificado agrupa por cuenta y tercero lo retenido y la base que lo
    causó. No filtra por cuenta: quien lo emite acota con los filtros del
    informe, igual que hacía itrio con su rango de códigos.
    """

    informe = 'certificado_retencion'
    archivo_excel = 'certificado_retencion.xlsx'
    titulo_excel = 'Certificado retenciones'
    encabezados_excel = [
        'Identificación', 'Contacto', 'Cuenta', 'Nombre cuenta',
        'Monto del pago sujeto a retención ($)', 'Retenido y consignado ($)',
    ]

    def setUp(self):
        super().setUp()
        self.uno = self._contacto('900000001')
        self.dos = self._contacto('900000002')

    def _poblar(self):
        self._movimiento(self.caja, date(2026, 1, 5), debito=40, base=1000, contacto=self.uno)

    def test_agrupa_por_cuenta_y_tercero(self):
        self._movimiento(self.caja, date(2026, 1, 5), debito=40, base=1000, contacto=self.uno)
        self._movimiento(self.caja, date(2026, 1, 6), debito=20, base=500, contacto=self.uno)
        self._movimiento(self.caja, date(2026, 1, 6), debito=8, base=200, contacto=self.dos)

        filas = self._lista()

        self.assertEqual([fila['identificacion'] for fila in filas], ['900000001', '900000002'])
        self.assertEqual(Decimal(filas[0]['retenido']), Decimal(60))
        self.assertEqual(Decimal(filas[0]['base_retenido']), Decimal(1500))

    def test_el_credito_resta_su_base(self):
        """
        La base siempre es positiva: lo que dice si suma o resta es el signo del
        movimiento. Un reverso de retención tiene que descontar su base, no
        sumarla.
        """
        self._movimiento(self.caja, date(2026, 1, 5), debito=40, base=1000, contacto=self.uno)
        self._movimiento(self.caja, date(2026, 1, 6), credito=12, base=300, contacto=self.uno)

        fila = self._lista()[0]

        self.assertEqual(Decimal(fila['retenido']), Decimal(28))
        self.assertEqual(Decimal(fila['base_retenido']), Decimal(700))

    def test_los_totales_suman_lo_retenido(self):
        self._movimiento(self.caja, date(2026, 1, 5), debito=40, base=1000, contacto=self.uno)
        self._movimiento(self.caja, date(2026, 1, 6), debito=8, base=200, contacto=self.dos)

        totales = self._totales()

        self.assertEqual(totales['retenido'], Decimal(48))
        self.assertEqual(totales['base_retenido'], Decimal(1200))


class EstadoResultadosTests(_InformePlanoMixin, _InformeBase):
    """
    El estado de resultados es el movimiento del periodo de las cuentas de
    resultado, con el saldo invertido para que el ingreso se lea positivo.
    """

    informe = 'estado_resultados'
    archivo_excel = 'estado_resultados.xlsx'
    titulo_excel = 'Estado de resultados'
    encabezados_excel = ['Clase', 'Grupo', 'Codigo cuenta', 'Nombre cuenta', 'Saldo ($)']

    def setUp(self):
        super().setUp()
        self.clase_ingreso = ConCuentaClase.objects.create(id=4, nombre='Ingresos')
        self.grupo_ingreso = ConCuentaGrupo.objects.create(id=41, nombre='Operacionales')
        self.cuenta_ingreso = ConCuentaCuenta.objects.create(id=4135, nombre='Comercio')
        self.venta = self._cuenta(
            '41350505', self.cuenta_ingreso,
            cuenta_clase=self.clase_ingreso, cuenta_grupo=self.grupo_ingreso,
        )

    def _poblar(self):
        self._movimiento(self.venta, date(2026, 1, 5), credito=100)

    def test_el_ingreso_se_lee_positivo(self):
        """
        El saldo va `crédito − débito`, al revés que en el balance. Las dos cosas
        son correctas: son convenciones de presentación distintas del mismo neto.
        """
        self._poblar()

        fila = self._lista()[0]

        self.assertEqual(Decimal(fila['saldo']), Decimal(100))
        self.assertEqual(fila['clase'], 'Ingresos')
        self.assertEqual(fila['grupo'], 'Operacionales')

    def test_las_cuentas_de_balance_no_entran(self):
        self._poblar()
        self._movimiento(self.caja, date(2026, 1, 5), debito=100)

        self.assertEqual([fila['codigo'] for fila in self._lista()], ['41350505'])

    def test_la_cuenta_que_no_movio_no_es_una_linea(self):
        """
        A diferencia del balance, este informe no se lee contra el plan: una
        cuenta de resultado sin movimiento en el periodo no tiene nada que decir.
        """
        otra = self._cuenta(
            '41350510', self.cuenta_ingreso,
            cuenta_clase=self.clase_ingreso, cuenta_grupo=self.grupo_ingreso,
        )
        self._poblar()

        self.assertNotIn(otra.codigo, [fila['codigo'] for fila in self._lista()])

    def test_no_arrastra_saldo_anterior(self):
        """El resultado es del periodo, no acumulado desde el principio."""
        self._movimiento(self.venta, date(2025, 12, 1), credito=900)
        self._poblar()

        self.assertEqual(Decimal(self._lista()[0]['saldo']), Decimal(100))

    def test_el_asiento_de_cierre_no_cancela_el_resultado(self):
        """
        El cierre lleva la cuenta de resultado a cero contra el ejercicio. Si
        entrara, un rango que lo incluya mostraría el resultado del año en cero.
        """
        self._poblar()
        self._movimiento(self.venta, date(2026, 1, 31), debito=100, cierre=True)

        self.assertEqual(Decimal(self._lista()[0]['saldo']), Decimal(100))


class EstadoSituacionFinancieraTests(_InformePlanoMixin, _InformeBase):
    """
    Es la consulta del estado de resultados sin el piso de clase, tal como sale
    de itrio: trae todas las cuentas que movieron, también las de resultado.
    """

    informe = 'estado_situacion_financiera'
    archivo_excel = 'estado_situacion_financiera.xlsx'
    titulo_excel = 'Estado situacion financiera'
    encabezados_excel = ['Clase', 'Grupo', 'Codigo cuenta', 'Nombre cuenta', 'Saldo ($)']

    def setUp(self):
        super().setUp()
        self.clase_ingreso = ConCuentaClase.objects.create(id=4, nombre='Ingresos')
        self.grupo_ingreso = ConCuentaGrupo.objects.create(id=41, nombre='Operacionales')
        self.cuenta_ingreso = ConCuentaCuenta.objects.create(id=4135, nombre='Comercio')
        self.venta = self._cuenta(
            '41350505', self.cuenta_ingreso,
            cuenta_clase=self.clase_ingreso, cuenta_grupo=self.grupo_ingreso,
        )

    def _poblar(self):
        self._movimiento(self.caja, date(2026, 1, 5), debito=100)

    def test_trae_las_cuentas_de_balance_y_tambien_las_de_resultado(self):
        self._poblar()
        self._movimiento(self.venta, date(2026, 1, 5), credito=100)

        self.assertEqual(
            [fila['codigo'] for fila in self._lista()], ['11050505', '41350505'],
        )

    def test_el_activo_se_lee_negativo(self):
        """
        Consecuencia de compartir la fórmula con el estado de resultados: el
        signo está pensado para ingresos y gastos, no para las cuentas de
        balance. Sale así en itrio y así se replica.
        """
        self._poblar()

        self.assertEqual(Decimal(self._lista()[0]['saldo']), Decimal(-100))



class EstadoResultadosFormalTests(_InformeBase):
    """
    El estado de resultados formal es solo Excel: secciones con sus cuentas de 4
    dígitos y su total, las utilidades entre secciones y el mismo rango un año
    antes. Sus rubros son los de la tarjeta, así que la utilidad neta coincide.
    """

    informe = 'estado_resultados_formal'

    def setUp(self):
        super().setUp()
        clases = {i: ConCuentaClase.objects.create(id=i, nombre=f'Clase {i}') for i in (4, 5)}
        grupos = {i: ConCuentaGrupo.objects.create(id=i, nombre=f'Grupo {i}') for i in (41, 42, 51, 52, 53)}
        nombres = {4135: 'Comercio', 4210: 'Financieros', 5105: 'Gastos de personal',
                   5205: 'Gastos de personal ventas', 5305: 'Financieros gasto'}
        for codigo, nombre in nombres.items():
            ConCuentaCuenta.objects.create(id=codigo, nombre=nombre)

        def cuenta(codigo):
            return self._cuenta(
                codigo, ConCuentaCuenta.objects.get(id=int(codigo[:4])),
                cuenta_clase=clases[int(codigo[0])], cuenta_grupo=grupos[int(codigo[:2])],
            )

        self.venta = cuenta('41350505')
        self.interes = cuenta('42100505')
        self.sueldo_admin = cuenta('51050605')
        self.sueldo_ventas = cuenta('52050605')
        self.gasto_bancario = cuenta('53050505')

    def _poblar(self):
        # Enero de 2026: ventas 1.000 con una devolución de 100.
        self._movimiento(self.venta, date(2026, 1, 5), credito=1000)
        self._movimiento(self.venta, date(2026, 1, 6), debito=100)
        self._movimiento(self.sueldo_admin, date(2026, 1, 10), debito=300)
        self._movimiento(self.sueldo_ventas, date(2026, 1, 10), debito=200)
        self._movimiento(self.interes, date(2026, 1, 15), credito=50)
        self._movimiento(self.gasto_bancario, date(2026, 1, 15), debito=30)
        # Enero de 2025, el comparativo: solo ventas.
        self._movimiento(self.venta, date(2025, 1, 5), credito=500)

    def _estado(self, **payload):
        """`{concepto: (actual, anterior, variación, %)}` de la hoja, y la hoja."""
        response = self._post('excel', **payload)
        self.assertEqual(response.status_code, 200)
        self.assertIn('estado_resultados_formal.xlsx', response['Content-Disposition'])
        hoja = load_workbook(BytesIO(response.content)).active
        filas = {
            fila[1].strip(): tuple(fila[2:6])
            for fila in hoja.iter_rows(min_row=8, values_only=True) if fila[1]
        }
        return filas, hoja

    def test_secciones_utilidades_y_comparativo(self):
        self._poblar()

        filas, hoja = self._estado()

        self.assertEqual(hoja['A1'].value, 'Estado de resultados')
        self.assertEqual(
            [celda.value for celda in hoja[7]],
            ['Código', 'Concepto', '2026-01-01 a 2026-01-31 ($)', '2025-01-01 a 2025-01-31 ($)',
             'Variación ($)', 'Variación (%)'],
        )
        # La devolución resta dentro de los ingresos; el detalle va a 4 dígitos.
        self.assertEqual(filas['Comercio'][:3], (900, 500, 400))
        self.assertEqual(filas['Comercio'][3], 0.8)
        self.assertEqual(filas['UTILIDAD BRUTA'][:2], (900, 500))
        # 900 − 300 de administración − 200 de ventas.
        self.assertEqual(filas['UTILIDAD OPERACIONAL'][:2], (400, 500))
        # + 50 de intereses − 30 de gastos bancarios.
        self.assertEqual(filas['UTILIDAD ANTES DE IMPUESTOS'][:2], (420, 500))
        self.assertEqual(filas['UTILIDAD NETA DEL PERIODO'][:3], (420, 500, -80))
        # Las secciones sin movimiento salen con su total en cero.
        self.assertEqual(filas['Total costo de ventas'][:2], (0, 0))
        # Sin año anterior no hay porcentaje.
        self.assertIsNone(filas['Gastos de personal'][3])

    def test_la_utilidad_neta_coincide_con_la_tarjeta(self):
        self._poblar()

        filas, _ = self._estado()
        tarjeta = tarjeta_servicio.estado_resultados(date(2026, 1, 1), date(2026, 1, 31))

        self.assertEqual(filas['UTILIDAD NETA DEL PERIODO'][0], tarjeta['tarjetas']['nos_quedo'])
        self.assertEqual(filas['UTILIDAD NETA DEL PERIODO'][1], tarjeta['comparativo']['nos_quedo'])

    def test_los_filtros_acotan_los_dos_periodos(self):
        self._movimiento(self.venta, date(2026, 1, 5), credito=1000, centro_costo=self.centro)
        self._movimiento(self.venta, date(2026, 1, 5), credito=7)
        self._movimiento(self.venta, date(2025, 1, 5), credito=500, centro_costo=self.centro)
        self._movimiento(self.venta, date(2025, 1, 5), credito=9)

        filas, _ = self._estado(filtros=[
            {'propiedad': 'centro_costo_id', 'operador': '=', 'valor': self.centro.id},
        ])

        self.assertEqual(filas['Comercio'][:2], (1000, 500))

    def test_sin_cierre_y_con_cuentas_sin_clase(self):
        """
        El cierre cancela el resultado contra el ejercicio y no entra. Una cuenta
        creada a mano sin clase ni grupo se ubica por su código, como en la tarjeta.
        """
        self._movimiento(self.venta, date(2026, 1, 5), credito=1000)
        self._movimiento(self.venta, date(2026, 1, 31), debito=1000, cierre=True)
        sin_clase = ConCuenta.objects.create(
            codigo='41350510', nombre='Sin clase', permite_movimiento=True,
        )
        self._movimiento(sin_clase, date(2026, 1, 5), credito=5)

        filas, _ = self._estado()

        self.assertEqual(filas['Comercio'][0], 1005)

    def test_la_lista_trae_las_mismas_filas_del_excel(self):
        """Desde que tiene su vista, el formal también se lee por `lista`: encabezado y filas."""
        respuesta = self._post('lista')

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertEqual(set(respuesta.data), {'encabezado', 'filas'})
        filas = {fila['nombre']: fila for fila in respuesta.data['filas']}
        self.assertIn('Utilidad neta del periodo', filas)


class _TarjetaViewSinPermisos(ConTarjetaViewSet):
    """Variante de la vista sin auth/permiso/throttle para probar el action aislado."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]


class TarjetaEstadoResultadosTests(_InformeBase):
    """
    El estado de resultados de la tarjeta: los rubros del PUC sumados en la base,
    sin asientos de cierre, y las filas de la cascada que tienen que cuadrar.
    """

    def setUp(self):
        super().setUp()
        clases = {
            id_: ConCuentaClase.objects.create(id=id_, nombre=f'Clase {id_}') for id_ in (4, 5, 6)
        }
        self.cuentas = {}
        for grupo_id in (41, 42, 51, 53, 54, 61):
            grupo = ConCuentaGrupo.objects.create(id=grupo_id, nombre=f'Grupo {grupo_id}')
            cuenta_cuenta = ConCuentaCuenta.objects.create(id=grupo_id * 100 + 5, nombre=f'Cuenta {grupo_id}')
            self.cuentas[grupo_id] = self._cuenta(
                f'{grupo_id}050505', cuenta_cuenta,
                cuenta_clase=clases[grupo_id // 10], cuenta_grupo=grupo,
            )

    def _ingreso(self, grupo_id, valor, fecha=date(2026, 1, 10), cierre=False):
        return self._movimiento(self.cuentas[grupo_id], fecha, credito=valor, cierre=cierre)

    def _gasto(self, grupo_id, valor, fecha=date(2026, 1, 10), cierre=False):
        return self._movimiento(self.cuentas[grupo_id], fecha, debito=valor, cierre=cierre)

    def _poblar(self):
        self._ingreso(41, 1000)
        self._gasto(61, 400)
        self._gasto(51, 200)
        self._ingreso(42, 50)
        self._gasto(53, 30)
        self._gasto(54, 100)

    def _get(self, params=None, esperado=200):
        params = {'fecha_desde': '2026-01-01', 'fecha_hasta': '2026-01-31'} if params is None else params
        request = APIRequestFactory().get('/contabilidad/tarjeta/estado-resultados/', params)
        response = _TarjetaViewSinPermisos.as_view({'get': 'estado_resultados'})(request)
        self.assertEqual(response.status_code, esperado)
        return response.data

    def _cascada(self, datos):
        return {fila['clave']: fila for fila in datos['cascada']}

    def test_la_cascada_cuadra(self):
        """Las filas de entrada y salida suman la ganancia; los subtotales no se suman."""
        self._poblar()
        datos = self._get()
        cascada = self._cascada(datos)

        movimientos = sum(
            fila['valor'] for fila in datos['cascada'] if fila['tipo'] in ('entrada', 'salida')
        )
        self.assertEqual(movimientos, cascada['utilidad_neta']['valor'])
        self.assertEqual(cascada['utilidad_neta']['valor'], Decimal(320))
        self.assertEqual(cascada['utilidad_bruta']['valor'], Decimal(600))
        self.assertEqual(cascada['utilidad_operacional']['valor'], Decimal(400))
        self.assertEqual(cascada['costo_ventas']['valor'], Decimal(-400))
        self.assertEqual(cascada['otros_netos']['valor'], Decimal(20))
        self.assertEqual(cascada['otros_netos']['tipo'], 'entrada')
        self.assertEqual(
            datos['tarjetas'],
            {
                'vendimos': Decimal(1050), 'gastamos': Decimal(730),
                'nos_quedo': Decimal(320), 'margen_neto': Decimal('32.00'),
            },
        )

    def test_el_asiento_de_cierre_no_altera_el_resultado(self):
        self._poblar()
        antes = self._get()
        # El cierre cancela las cuentas de resultado: si entrara, todo quedaría en cero.
        self._gasto(41, 1000, fecha=date(2026, 1, 31), cierre=True)
        self._ingreso(61, 400, fecha=date(2026, 1, 31), cierre=True)

        self.assertEqual(self._get(), antes)

    def test_sin_ventas_el_margen_es_nulo(self):
        self._gasto(51, 200)
        datos = self._get()

        self.assertIsNone(datos['tarjetas']['margen_neto'])
        self.assertEqual(datos['tarjetas']['nos_quedo'], Decimal(-200))

    def test_otros_netos_negativo_es_salida(self):
        self._ingreso(42, 100)
        self._gasto(53, 300)
        fila = self._cascada(self._get())['otros_netos']

        self.assertEqual(fila['valor'], Decimal(-200))
        self.assertEqual(fila['tipo'], 'salida')

    def test_rango_sin_movimientos_todo_en_cero(self):
        self._poblar()
        datos = self._get({'fecha_desde': '2026-03-01', 'fecha_hasta': '2026-03-31'})

        self.assertTrue(all(fila['valor'] == 0 for fila in datos['cascada']))
        self.assertEqual(
            datos['tarjetas'],
            {'vendimos': 0, 'gastamos': 0, 'nos_quedo': 0, 'margen_neto': None},
        )
        self.assertEqual(
            {clave: datos['comparativo'][clave] for clave in ('vendimos', 'gastamos', 'nos_quedo')},
            {'vendimos': 0, 'gastamos': 0, 'nos_quedo': 0},
        )

    def test_el_comparativo_es_el_mismo_rango_del_anio_anterior(self):
        self._ingreso(41, 1000)
        self._ingreso(41, 700, fecha=date(2025, 1, 10))
        comparativo = self._get()['comparativo']

        self.assertEqual(comparativo['fecha_desde'], date(2025, 1, 1))
        self.assertEqual(comparativo['fecha_hasta'], date(2025, 1, 31))
        self.assertEqual(comparativo['vendimos'], Decimal(700))

    def test_sin_fechas_va_del_primero_de_enero_a_hoy(self):
        datos = tarjeta_servicio.estado_resultados(hoy=date(2026, 5, 20))

        self.assertEqual(datos['fecha_desde'], date(2026, 1, 1))
        self.assertEqual(datos['fecha_hasta'], date(2026, 5, 20))

    def test_cuenta_sin_grupo_se_resuelve_por_el_codigo(self):
        """El CRUD de cuentas no llena los FK del PUC: el código los suple."""
        cuenta = ConCuenta.objects.create(codigo='41359505', nombre='Sin grupo', permite_movimiento=True)
        self._movimiento(cuenta, date(2026, 1, 10), credito=500)

        self.assertEqual(self._get()['tarjetas']['vendimos'], Decimal(500))

    def test_rango_invertido_es_400(self):
        datos = self._get({'fecha_desde': '2026-02-01', 'fecha_hasta': '2026-01-01'}, esperado=400)
        self.assertIn('detail', datos)


class TarjetaPendienteContabilizarTests(TenantTestCase):
    """
    Cuántos documentos faltan por contabilizar: sin `periodo_id`, los de toda la
    vida; con él, los de ese mes por `fecha_contable`.
    """

    def setUp(self):
        super().setUp()
        self.tipo = GenDocumentoTipo.objects.create(pk=911, nombre='FACTURA', contabilidad=True)
        self.tipo_sin_contabilidad = GenDocumentoTipo.objects.create(pk=912, nombre='PEDIDO')

    def _documento(self, documento_tipo=None, **extra):
        datos = {
            'documento_tipo': documento_tipo or self.tipo,
            'fecha': date(2026, 10, 5),
            'fecha_contable': date(2026, 10, 5),
            'estado_aprobado': True,
        }
        datos.update(extra)
        return GenDocumento.objects.create(**datos)

    def _llamar(self, params=None):
        request = APIRequestFactory().get('/contabilidad/tarjeta/pendiente-contabilizar/', params or {})
        return _TarjetaViewSinPermisos.as_view({'get': 'pendiente_contabilizar'})(request)

    def _get(self, params=None):
        response = self._llamar(params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_sin_periodo_cuenta_los_pendientes_de_cualquier_fecha(self):
        self._documento()
        self._documento(fecha_contable=date(2019, 3, 1))
        self._documento(fecha_contable=date(2027, 1, 1))
        # Sin `fecha_contable` no se puede contabilizar, pero sigue pendiente.
        self._documento(fecha_contable=None)
        self._documento(estado_aprobado=False)
        self._documento(estado_anulado=True)
        self._documento(estado_contabilizado=True)
        self._documento(documento_tipo=self.tipo_sin_contabilidad)

        self.assertEqual(self._get(), {'periodo_id': None, 'cantidad': 4})

    def test_con_periodo_cuenta_solo_los_de_ese_mes(self):
        self._documento(fecha_contable=date(2026, 10, 1))
        self._documento(fecha_contable=date(2026, 10, 31))
        self._documento(fecha_contable=date(2026, 9, 30))
        self._documento(fecha_contable=date(2026, 11, 1))
        self._documento(fecha_contable=date(2025, 10, 15))  # mismo mes, otro año
        self._documento(fecha_contable=None)
        self._documento(fecha_contable=date(2026, 10, 15), estado_contabilizado=True)

        self.assertEqual(self._get({'periodo_id': 202610}), {'periodo_id': 202610, 'cantidad': 2})

    def test_diciembre_termina_el_31(self):
        self._documento(fecha_contable=date(2026, 12, 31))
        self._documento(fecha_contable=date(2027, 1, 1))

        self.assertEqual(self._get({'periodo_id': 202612}), {'periodo_id': 202612, 'cantidad': 1})

    def test_periodo_invalido_da_400(self):
        # El 13 es el de ajustes y cierre: no corresponde a ninguna fecha.
        for periodo in ('202613', '202600', '99', 'abc'):
            with self.subTest(periodo=periodo):
                response = self._llamar({'periodo_id': periodo})

                self.assertEqual(response.status_code, 400)
                self.assertIn('detail', response.data)

    def test_la_respuesta_es_la_que_documenta_swagger(self):
        campos = set(PendienteContabilizarRespuestaSerializer().fields)

        self.assertEqual(set(tarjeta_servicio.pendiente_contabilizar()), campos)
        self.assertEqual(set(tarjeta_servicio.pendiente_contabilizar(202610)), campos)


class _ContabilizarBase(TenantTestCase):
    """Montaje común de las pruebas de contabilización: plan de cuentas y tipos."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.comprobante = ConComprobante.objects.create(id=1, nombre='Comprobante')
        self.periodo = ConPeriodo.objects.create(anio=2026, mes=1)

        self.cuenta_cobrar = ConCuenta.objects.create(
            codigo='1305', nombre='Clientes', permite_movimiento=True,
        )
        self.cuenta_venta = ConCuenta.objects.create(
            codigo='4135', nombre='Ingresos', permite_movimiento=True,
        )
        self.cuenta_pagar = ConCuenta.objects.create(
            codigo='2205', nombre='Proveedores', permite_movimiento=True,
        )
        self.cuenta_gasto = ConCuenta.objects.create(
            codigo='5135', nombre='Gastos', permite_movimiento=True,
        )

        # Ids propios y fuera del rango que el servicio reserva (PAGO, EGRESO,
        # ASIENTO, NOMINA, PRIMA, SEGURIDAD SOCIAL, CIERRE): con ids
        # autogenerados una prueba caería sobre uno de ellos y tomaría su rama.
        self.factura_tipo = self._crear_tipo(901, 'FACTURA', operacion=1, venta=True, cobrar=True)
        self.nota_credito_tipo = self._crear_tipo(902, 'NOTA CREDITO', operacion=-1, venta=True, cobrar=True)
        self.compra_tipo = self._crear_tipo(903, 'COMPRA', operacion=1, compra=True, pagar=True)

    def _crear_tipo(self, pk, nombre, operacion, venta=False, compra=False, cobrar=False, pagar=False):
        return GenDocumentoTipo.objects.create(
            pk=pk,
            nombre=nombre,
            operacion=operacion,
            venta=venta,
            compra=compra,
            cobrar=cobrar,
            pagar=pagar,
            comprobante=self.comprobante,
            cuenta_cobrar=self.cuenta_cobrar,
            cuenta_pagar=self.cuenta_pagar,
        )

    def _crear_documento(self, documento_tipo, total='100', **extra):
        datos = {
            'documento_tipo': documento_tipo,
            'fecha': date(2026, 1, 15),
            'fecha_contable': date(2026, 1, 15),
            'numero': 1,
            'total': Decimal(total),
            'estado_aprobado': True,
        }
        datos.update(extra)
        return GenDocumento.objects.create(**datos)

    def _crear_detalle_item(self, documento, item, subtotal='100'):
        return GenDocumentoDetalle.objects.create(
            documento=documento, item=item, tipo_registro='I',
            cantidad=1, precio=Decimal(subtotal), subtotal=Decimal(subtotal),
            # Al ingreso o al costo va el neto de la línea, que es `total_bruto`.
            total_bruto=Decimal(subtotal), total=Decimal(subtotal),
        )

    def _crear_item(self):
        return GenItem.objects.create(
            nombre='Item', cuenta_venta=self.cuenta_venta, cuenta_compra=self.cuenta_gasto,
        )

    def _crear_contacto(self):
        """El tenant de pruebas no carga catálogos: la cadena ciudad -> estado -> país va acá."""
        pais, _ = GenPais.objects.get_or_create(id=250, nombre='Colombia', codigo='CO')
        estado, _ = GenEstado.objects.get_or_create(id=1, nombre='Antioquia', codigo='05', pais=pais)
        ciudad, _ = GenCiudad.objects.get_or_create(id=1, nombre='Medellín', codigo='05001', estado=estado)
        identificacion, _ = GenIdentificacion.objects.get_or_create(id=6, nombre='NIT', codigo='31')
        tipo_persona, _ = GenTipoPersona.objects.get_or_create(id=1, nombre='Jurídica')
        return GenContacto.objects.create(
            numero_identificacion='900', nombre_corto='Contacto',
            ciudad=ciudad, identificacion=identificacion, tipo_persona=tipo_persona,
            direccion='calle 1', telefono='1', correo='t@t.com',
        )

    def _exigir(self, cuenta, **exigencias):
        for campo, valor in exigencias.items():
            setattr(cuenta, campo, valor)
        cuenta.save(update_fields=list(exigencias))

    def _movimientos(self, documento):
        return list(ConMovimiento.objects.filter(documento=documento).order_by('id'))


class ContabilizarTests(_ContabilizarBase):
    """
    Contabilizar deriva el asiento del documento: la naturaleza sale del signo de
    `GenDocumentoTipo.operacion` y no de listas de ids, el lote es atómico y el
    periodo se valida antes de escribir nada.
    """

    # ------------------------------------------------------------- asiento ----

    def test_una_factura_debita_el_cliente_y_acredita_el_ingreso(self):
        documento = self._crear_documento(self.factura_tipo)
        self._crear_detalle_item(documento, self._crear_item())

        contabilizar.contabilizar([documento.pk])

        movimientos = self._movimientos(documento)
        por_cuenta = {m.cuenta_id: m for m in movimientos}
        self.assertEqual(por_cuenta[self.cuenta_cobrar.pk].naturaleza, 'D')
        self.assertEqual(por_cuenta[self.cuenta_cobrar.pk].debito, Decimal('100'))
        self.assertEqual(por_cuenta[self.cuenta_venta.pk].naturaleza, 'C')
        self.assertEqual(por_cuenta[self.cuenta_venta.pk].credito, Decimal('100'))

    def test_el_asiento_cuadra(self):
        documento = self._crear_documento(self.factura_tipo)
        self._crear_detalle_item(documento, self._crear_item())

        contabilizar.contabilizar([documento.pk])

        movimientos = self._movimientos(documento)
        self.assertEqual(
            sum(m.debito for m in movimientos), sum(m.credito for m in movimientos),
        )

    def test_la_nota_credito_invierte_la_naturaleza(self):
        """Mismo asiento que la factura pero al revés, por `operacion = -1`."""
        documento = self._crear_documento(self.nota_credito_tipo)
        self._crear_detalle_item(documento, self._crear_item())

        contabilizar.contabilizar([documento.pk])

        por_cuenta = {m.cuenta_id: m for m in self._movimientos(documento)}
        self.assertEqual(por_cuenta[self.cuenta_cobrar.pk].naturaleza, 'C')
        self.assertEqual(por_cuenta[self.cuenta_venta.pk].naturaleza, 'D')

    def test_una_compra_acredita_el_proveedor_y_debita_el_gasto(self):
        documento = self._crear_documento(self.compra_tipo)
        self._crear_detalle_item(documento, self._crear_item())

        contabilizar.contabilizar([documento.pk])

        por_cuenta = {m.cuenta_id: m for m in self._movimientos(documento)}
        self.assertEqual(por_cuenta[self.cuenta_pagar.pk].naturaleza, 'C')
        self.assertEqual(por_cuenta[self.cuenta_gasto.pk].naturaleza, 'D')

    def test_el_pago_registrado_reduce_lo_que_queda_en_cartera(self):
        cuenta_banco_contable = ConCuenta.objects.create(
            codigo='1110', nombre='Banco', permite_movimiento=True,
        )
        cuenta_banco = GenCuentaBanco.objects.create(
            nombre='Banco', cuenta=cuenta_banco_contable,
            cuenta_banco_tipo=GenCuentaBancoTipo.objects.create(nombre='Ahorros'),
        )
        documento = self._crear_documento(self.factura_tipo)
        self._crear_detalle_item(documento, self._crear_item())
        GenDocumentoPago.objects.create(
            documento=documento, cuenta_banco=cuenta_banco, pago=Decimal('40'),
        )

        contabilizar.contabilizar([documento.pk])

        por_cuenta = {m.cuenta_id: m for m in self._movimientos(documento)}
        self.assertEqual(por_cuenta[cuenta_banco_contable.pk].debito, Decimal('40'))
        self.assertEqual(por_cuenta[self.cuenta_cobrar.pk].debito, Decimal('60'))

    def test_el_pago_anulado_no_genera_movimiento(self):
        cuenta_banco_contable = ConCuenta.objects.create(
            codigo='1110', nombre='Banco', permite_movimiento=True,
        )
        cuenta_banco = GenCuentaBanco.objects.create(
            nombre='Banco', cuenta=cuenta_banco_contable,
            cuenta_banco_tipo=GenCuentaBancoTipo.objects.create(nombre='Ahorros'),
        )
        documento = self._crear_documento(self.factura_tipo)
        self._crear_detalle_item(documento, self._crear_item())
        GenDocumentoPago.objects.create(
            documento=documento, cuenta_banco=cuenta_banco, pago=Decimal('40'),
            estado_anulado=True,
        )

        contabilizar.contabilizar([documento.pk])

        por_cuenta = {m.cuenta_id: m for m in self._movimientos(documento)}
        self.assertNotIn(cuenta_banco_contable.pk, por_cuenta)
        self.assertEqual(por_cuenta[self.cuenta_cobrar.pk].debito, Decimal('100'))

    def test_el_centro_de_costo_solo_se_guarda_si_la_cuenta_lo_exige(self):
        centro_costo = ConCentroCosto.objects.create(nombre='Centro')
        self.cuenta_venta.exige_centro_costo = True
        self.cuenta_venta.save(update_fields=['exige_centro_costo'])
        sede = GenSede.objects.create(nombre='Sede', centro_costo=centro_costo)
        documento = self._crear_documento(self.factura_tipo, sede=sede)
        self._crear_detalle_item(documento, self._crear_item())

        contabilizar.contabilizar([documento.pk])

        por_cuenta = {m.cuenta_id: m for m in self._movimientos(documento)}
        self.assertEqual(por_cuenta[self.cuenta_venta.pk].centro_costo_id, centro_costo.pk)
        self.assertIsNone(por_cuenta[self.cuenta_cobrar.pk].centro_costo_id)

    def test_el_movimiento_guarda_cuando_se_contabilizo(self):
        """
        `bulk_create` no dispara los signals de `gen_log`, así que la marca de
        creación tiene que estar en la propia fila.
        """
        documento = self._crear_documento(self.factura_tipo)
        self._crear_detalle_item(documento, self._crear_item())

        contabilizar.contabilizar([documento.pk])

        for movimiento in self._movimientos(documento):
            self.assertIsNotNone(movimiento.fecha_creacion)
            # Fuera de un request no hay usuario en contexto.
            self.assertIsNone(movimiento.usuario)

    # ---------------------------------------------------------- validación ----

    def test_rechaza_un_documento_sin_aprobar(self):
        documento = self._crear_documento(self.factura_tipo, estado_aprobado=False)

        with self.assertRaises(ValidationError):
            contabilizar.contabilizar([documento.pk])

    def test_rechaza_un_documento_ya_contabilizado(self):
        documento = self._crear_documento(self.factura_tipo, estado_contabilizado=True)

        with self.assertRaises(ValidationError):
            contabilizar.contabilizar([documento.pk])

    def test_rechaza_un_periodo_bloqueado(self):
        self.periodo.estado_bloqueado = True
        self.periodo.save(update_fields=['estado_bloqueado'])
        documento = self._crear_documento(self.factura_tipo)

        with self.assertRaises(ValidationError):
            contabilizar.contabilizar([documento.pk])

    def test_rechaza_un_periodo_que_no_existe(self):
        documento = self._crear_documento(
            self.factura_tipo, fecha_contable=date(2030, 6, 1),
        )

        with self.assertRaises(ValidationError):
            contabilizar.contabilizar([documento.pk])

    def test_una_fecha_contable_vacia_da_error_de_validacion(self):
        """Sin fecha no hay periodo: tiene que decirlo, no fallar al derivarlo."""
        documento = self._crear_documento(self.factura_tipo, fecha_contable=None)

        with self.assertRaises(ValidationError):
            contabilizar.contabilizar([documento.pk])

    def test_rechaza_un_tipo_sin_comprobante(self):
        self.factura_tipo.comprobante = None
        self.factura_tipo.save(update_fields=['comprobante'])
        documento = self._crear_documento(self.factura_tipo)

        with self.assertRaises(ValidationError):
            contabilizar.contabilizar([documento.pk])

    def test_rechaza_un_tipo_con_operacion_en_cero(self):
        """En cero la naturaleza saldría acreditada para todo, sin que nadie lo note."""
        self.factura_tipo.operacion = 0
        self.factura_tipo.save(update_fields=['operacion'])
        documento = self._crear_documento(self.factura_tipo)

        with self.assertRaises(ValidationError):
            contabilizar.contabilizar([documento.pk])

    # --------------------------------------------- exigencias de la cuenta ----

    def test_rechaza_la_cuenta_que_exige_centro_de_costo_y_no_lo_recibe(self):
        """
        Las tres exigencias se respetan en los dos sentidos, igual que las revisa
        `analizar_inconsistencias`: sin el dato el asiento no se escribe a medias.
        """
        self._exigir(self.cuenta_venta, exige_centro_costo=True)
        documento = self._crear_documento(self.factura_tipo)
        self._crear_detalle_item(documento, self._crear_item())

        with self.assertRaises(ValidationError):
            contabilizar.contabilizar([documento.pk])

    def test_rechaza_la_cuenta_que_exige_contacto_y_no_lo_recibe(self):
        self._exigir(self.cuenta_venta, exige_contacto=True)
        documento = self._crear_documento(self.factura_tipo)
        self._crear_detalle_item(documento, self._crear_item())

        with self.assertRaises(ValidationError):
            contabilizar.contabilizar([documento.pk])

    def test_rechaza_la_cuenta_que_exige_base_y_no_la_recibe(self):
        self._exigir(self.cuenta_venta, exige_base=True)
        documento = self._crear_documento(self.factura_tipo)
        self._crear_detalle_item(documento, self._crear_item())

        with self.assertRaises(ValidationError):
            contabilizar.contabilizar([documento.pk])

    def test_no_guarda_el_contacto_en_la_cuenta_que_no_lo_exige(self):
        """El documento trae contacto, pero la cuenta que no lo exige no lo lleva."""
        documento = self._crear_documento(self.factura_tipo, contacto=self._crear_contacto())
        self._crear_detalle_item(documento, self._crear_item())

        contabilizar.contabilizar([documento.pk])

        self.assertEqual(
            {m.contacto_id for m in self._movimientos(documento)}, {None},
        )

    def test_guarda_el_contacto_solo_en_la_cuenta_que_lo_exige(self):
        contacto = self._crear_contacto()
        self._exigir(self.cuenta_cobrar, exige_contacto=True)
        documento = self._crear_documento(self.factura_tipo, contacto=contacto)
        self._crear_detalle_item(documento, self._crear_item())

        contabilizar.contabilizar([documento.pk])

        por_cuenta = {m.cuenta_id: m for m in self._movimientos(documento)}
        self.assertEqual(por_cuenta[self.cuenta_cobrar.pk].contacto_id, contacto.pk)
        self.assertIsNone(por_cuenta[self.cuenta_venta.pk].contacto_id)

    def test_el_asiento_generado_no_tiene_inconsistencias(self):
        """
        Lo que produce `contabilizar` tiene que pasar la revisión que bloquea el
        periodo; si no, el asiento nacería marcado y el periodo no cerraría nunca.
        """
        self._exigir(self.cuenta_cobrar, exige_contacto=True)
        documento = self._crear_documento(self.factura_tipo, contacto=self._crear_contacto())
        self._crear_detalle_item(documento, self._crear_item())

        contabilizar.contabilizar([documento.pk])

        self.assertEqual(analizar_inconsistencias(self.periodo), [])

    # ------------------------------------------------------------- el lote ----

    def test_si_un_documento_del_lote_falla_no_queda_ninguno_contabilizado(self):
        bueno = self._crear_documento(self.factura_tipo)
        self._crear_detalle_item(bueno, self._crear_item())
        malo = self._crear_documento(self.factura_tipo, estado_aprobado=False)

        with self.assertRaises(ValidationError):
            contabilizar.contabilizar([bueno.pk, malo.pk])

        bueno.refresh_from_db()
        self.assertFalse(bueno.estado_contabilizado)
        self.assertEqual(ConMovimiento.objects.filter(documento=bueno).count(), 0)

    def test_el_error_dice_que_documento_fallo(self):
        """«El periodo contable 202602 no existe.» solo no dice de cuál documento es."""
        bueno = self._crear_documento(self.factura_tipo)
        self._crear_detalle_item(bueno, self._crear_item())
        malo = self._crear_documento(
            self.factura_tipo, numero=1024,
            fecha=date(2026, 2, 15), fecha_contable=date(2026, 2, 15),
        )

        with self.assertRaises(ValidationError) as caso:
            contabilizar.contabilizar([bueno.pk, malo.pk])

        self.assertEqual(
            caso.exception.detail['detail'],
            f'Documento {malo.pk} (FACTURA 1024) no se pudo contabilizar.',
        )
        self.assertEqual(caso.exception.detail['errores'], [{
            'documento_id': malo.pk,
            'mensaje': 'El periodo contable 202602 no existe.',
        }])

    def test_un_documento_inexistente_sigue_siendo_404(self):
        with self.assertRaises(NotFound) as caso:
            contabilizar.contabilizar([999999])

        self.assertEqual(
            caso.exception.detail['detail'], 'Documento 999999 no se pudo contabilizar.',
        )
        self.assertEqual(caso.exception.detail['errores'][0]['mensaje'], 'No existe.')
        self.assertEqual(caso.exception.detail['errores'][0]['documento_id'], 999999)

    def test_descontabilizar_tambien_dice_que_documento_fallo(self):
        documento = self._crear_documento(self.factura_tipo)

        with self.assertRaises(ValidationError) as caso:
            contabilizar.descontabilizar([documento.pk])

        self.assertEqual(
            caso.exception.detail['detail'],
            f'Documento {documento.pk} (FACTURA 1) no se pudo descontabilizar.',
        )
        self.assertEqual(
            caso.exception.detail['errores'][0]['mensaje'], 'No está contabilizado.',
        )

    def test_un_documento_anulado_se_marca_sin_generar_movimientos(self):
        documento = self._crear_documento(self.factura_tipo, estado_anulado=True)
        self._crear_detalle_item(documento, self._crear_item())

        contabilizar.contabilizar([documento.pk])

        documento.refresh_from_db()
        self.assertTrue(documento.estado_contabilizado)
        self.assertEqual(self._movimientos(documento), [])


class ContabilizarAlAprobarTests(_ContabilizarBase):
    """
    Con `gen_contabilizar_automaticamente`, aprobar un documento de un tipo con
    contabilidad lo contabiliza en el mismo momento. Si contabilizar falla, el
    documento queda aprobado igual y sin contabilizar.
    """

    def setUp(self):
        super().setUp()
        self.factura_tipo.contabilidad = True
        self.factura_tipo.save(update_fields=['contabilidad'])
        self._configurar(True)

    def _configurar(self, activo):
        GenConfiguracion.objects.update_or_create(
            pk=1, defaults={'gen_contabilizar_automaticamente': activo},
        )

    def _por_aprobar(self, documento_tipo=None, **extra):
        documento = self._crear_documento(
            documento_tipo or self.factura_tipo, estado_aprobado=False, **extra,
        )
        self._crear_detalle_item(documento, self._crear_item())
        return documento

    def test_aprobar_contabiliza(self):
        documento = self._por_aprobar()

        aprobado = documento_servicio.aprobar(documento.pk)

        # La respuesta de aprobar ya lo dice, sin volver a leer la fila.
        self.assertTrue(aprobado.estado_contabilizado)
        documento.refresh_from_db()
        self.assertTrue(documento.estado_aprobado)
        self.assertTrue(documento.estado_contabilizado)
        self.assertNotEqual(self._movimientos(documento), [])

    def test_sin_el_check_no_contabiliza(self):
        self._configurar(False)
        documento = self._por_aprobar()

        documento_servicio.aprobar(documento.pk)

        documento.refresh_from_db()
        self.assertTrue(documento.estado_aprobado)
        self.assertFalse(documento.estado_contabilizado)
        self.assertEqual(self._movimientos(documento), [])

    def test_un_tipo_sin_contabilidad_no_se_contabiliza(self):
        """Una cotización o un pedido no tienen asiento: aprobarlos no debe fallar."""
        documento = self._por_aprobar(self.compra_tipo)

        documento_servicio.aprobar(documento.pk)

        documento.refresh_from_db()
        self.assertTrue(documento.estado_aprobado)
        self.assertFalse(documento.estado_contabilizado)

    def test_si_contabilizar_falla_queda_aprobado_sin_contabilizar(self):
        # Febrero no tiene periodo creado: contabilizar falla.
        documento = self._por_aprobar(
            fecha=date(2026, 2, 15), fecha_contable=date(2026, 2, 15),
        )

        with self.assertLogs('general.servicios.documento', level='WARNING'):
            aprobado = documento_servicio.aprobar(documento.pk)

        self.assertFalse(aprobado.estado_contabilizado)
        documento.refresh_from_db()
        self.assertTrue(documento.estado_aprobado)
        self.assertFalse(documento.estado_contabilizado)
        self.assertEqual(self._movimientos(documento), [])


class ComprobanteDelAsientoTests(_ContabilizarBase):
    """
    El comprobante sale del tipo del documento, menos en el asiento: ese lo
    escoge el usuario documento por documento y sin él no se contabiliza.
    """

    def setUp(self):
        super().setUp()
        self.ajuste = ConComprobante.objects.create(
            id=10, nombre='AJUSTE CONTABLE', codigo='AJU', permite_asiento=True,
        )
        # El ASIENTO es el único tipo contable sin comprobante propio, tal como
        # queda con el catálogo `general/catalogos/11_documento_tipo.json`.
        self.asiento_tipo = GenDocumentoTipo.objects.create(
            pk=contabilizar.DOCUMENTO_TIPO_ASIENTO, nombre='ASIENTO', operacion=1,
        )

    def _crear_asiento(self, **extra):
        documento = GenDocumento.objects.create(
            documento_tipo=self.asiento_tipo, fecha=date(2026, 1, 15),
            fecha_contable=date(2026, 1, 15), numero=1, estado_aprobado=True, **extra,
        )
        # Partida doble: el asiento tiene que cuadrar para contabilizarse.
        GenDocumentoDetalle.objects.create(
            documento=documento, tipo_registro='C', cuenta=self.cuenta_venta,
            naturaleza='D', precio=Decimal('50'),
        )
        GenDocumentoDetalle.objects.create(
            documento=documento, tipo_registro='C', cuenta=self.cuenta_pagar,
            naturaleza='C', precio=Decimal('50'),
        )
        return documento

    def test_el_asiento_se_contabiliza_con_el_comprobante_del_documento(self):
        documento = self._crear_asiento(comprobante=self.ajuste)

        contabilizar.contabilizar([documento.pk])

        movimientos = ConMovimiento.objects.filter(documento=documento)
        self.assertEqual(movimientos.count(), 2)
        for movimiento in movimientos:
            self.assertEqual(movimiento.comprobante_id, self.ajuste.pk)

    def test_un_asiento_sin_comprobante_no_se_contabiliza(self):
        documento = self._crear_asiento()

        with self.assertRaises(ValidationError) as contexto:
            contabilizar.contabilizar([documento.pk])

        self.assertIn('comprobante', str(contexto.exception))
        self.assertEqual(ConMovimiento.objects.filter(documento=documento).count(), 0)

    def test_el_comprobante_del_tipo_no_le_sirve_al_asiento(self):
        """Aunque el tipo ASIENTO llegue a tener uno, el del documento es el que manda."""
        self.asiento_tipo.comprobante = self.comprobante
        self.asiento_tipo.save(update_fields=['comprobante'])
        documento = self._crear_asiento(comprobante=self.ajuste)

        contabilizar.contabilizar([documento.pk])

        movimiento = ConMovimiento.objects.filter(documento=documento).first()
        self.assertEqual(movimiento.comprobante_id, self.ajuste.pk)

    def test_en_los_demas_tipos_sigue_mandando_el_comprobante_del_tipo(self):
        """La factura no escoge comprobante: lo trae su tipo, aunque el documento traiga otro."""
        documento = self._crear_documento(self.factura_tipo, comprobante=self.ajuste)
        self._crear_detalle_item(documento, self._crear_item())

        contabilizar.contabilizar([documento.pk])

        movimiento = ConMovimiento.objects.filter(documento=documento).first()
        self.assertEqual(movimiento.comprobante_id, self.comprobante.pk)


class DescontabilizarTests(_ContabilizarBase):
    """Descontabilizar deshace exactamente lo que hizo contabilizar."""

    def test_borra_los_movimientos_y_quita_el_contabilizado(self):
        documento = self._crear_documento(self.factura_tipo)
        self._crear_detalle_item(documento, self._crear_item())
        contabilizar.contabilizar([documento.pk])

        contabilizar.descontabilizar([documento.pk])

        documento.refresh_from_db()
        self.assertFalse(documento.estado_contabilizado)
        self.assertEqual(self._movimientos(documento), [])

    def test_rechaza_un_documento_que_no_esta_contabilizado(self):
        documento = self._crear_documento(self.factura_tipo)

        with self.assertRaises(ValidationError):
            contabilizar.descontabilizar([documento.pk])

    def test_rechaza_un_periodo_bloqueado(self):
        documento = self._crear_documento(self.factura_tipo)
        self._crear_detalle_item(documento, self._crear_item())
        contabilizar.contabilizar([documento.pk])
        self.periodo.estado_bloqueado = True
        self.periodo.save(update_fields=['estado_bloqueado'])

        with self.assertRaises(ValidationError):
            contabilizar.descontabilizar([documento.pk])

    def test_el_periodo_sale_de_los_movimientos_y_no_de_la_fecha(self):
        """
        El periodo se guarda en el movimiento y de ahí se lee al descontabilizar.
        Si se recalculara desde la fecha, un documento cuya `fecha_contable`
        cambió después de contabilizarse se revisaría contra un periodo que no es
        el que realmente se afectó —acá uno que ni existe— y no se podría
        descontabilizar.
        """
        documento = self._crear_documento(self.factura_tipo)
        self._crear_detalle_item(documento, self._crear_item())
        contabilizar.contabilizar([documento.pk])
        GenDocumento.objects.filter(pk=documento.pk).update(
            fecha_contable=date(2030, 6, 1))

        contabilizar.descontabilizar([documento.pk])

        documento.refresh_from_db()
        self.assertFalse(documento.estado_contabilizado)
        self.assertEqual(self._movimientos(documento), [])

    def test_el_cierre_se_contabiliza_en_el_periodo_de_su_fecha_contable(self):
        """
        El cierre no tiene periodo propio: cae en el de su `fecha_contable` como
        cualquier otro documento. Lo único particular es que sus movimientos
        quedan marcados con `cierre`, para que los informes los puedan excluir.
        """
        cierre_tipo = GenDocumentoTipo.objects.create(
            pk=contabilizar.DOCUMENTO_TIPO_CIERRE, nombre='CIERRE CONTABLE',
            operacion=1, comprobante=self.comprobante,
        )
        documento = GenDocumento.objects.create(
            documento_tipo=cierre_tipo, fecha=date(2026, 1, 15),
            fecha_contable=date(2026, 1, 15), numero=1, estado_aprobado=True,
        )
        # El asiento va con su contrapartida: `_verificar_cuadre` no contabiliza
        # un documento descuadrado, y lo que se prueba acá es el periodo y la
        # marca de cierre, no el cuadre.
        GenDocumentoDetalle.objects.create(
            documento=documento, tipo_registro='C', cuenta=self.cuenta_venta,
            naturaleza='D', precio=Decimal('50'),
        )
        GenDocumentoDetalle.objects.create(
            documento=documento, tipo_registro='C', cuenta=self.cuenta_pagar,
            naturaleza='C', precio=Decimal('50'),
        )

        contabilizar.contabilizar([documento.pk])

        movimientos = ConMovimiento.objects.filter(documento=documento)
        self.assertEqual(movimientos.count(), 2)
        for movimiento in movimientos:
            self.assertEqual(movimiento.periodo_id, self.periodo.pk)
            self.assertTrue(movimiento.cierre)


class _PeriodoViewSinPermisos(ConPeriodoViewSet):
    """Variante de la vista sin auth/permiso/throttle para probar el action aislado."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class _InconsistenciaViewSinPermisos(ConInconsistenciaViewSet):
    """Variante de la vista sin auth/permiso/throttle para probar el action aislado."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class InconsistenciasMovimientoTests(TenantTestCase):
    """
    El análisis de inconsistencias, consultado en vivo por `periodo/<id>/inconsistencias`:
    es el mismo que corre `periodo/bloquear`, y el front lo consulta mientras corrige
    los asientos, así que tiene que devolver el detalle completo sin tocar el estado
    del periodo —si lo marcara como inconsistente, consultar sería un efecto secundario.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.comprobante = ConComprobante.objects.create(id=1, nombre='Comprobante')
        self.periodo = ConPeriodo.objects.create(anio=2026, mes=1)
        self.otro = ConPeriodo.objects.create(anio=2026, mes=2)
        self.clase = ConCuentaClase.objects.create(id=1, nombre='Activo')
        self.grupo = ConCuentaGrupo.objects.create(id=11, nombre='Disponible')
        self.cuenta_cuenta = ConCuentaCuenta.objects.create(id=1105, nombre='Caja')
        # `caja` no exige nada: es la contrapartida que cuadra el asiento sin
        # aportar inconsistencias propias.
        self.caja = self._cuenta('11050505')
        self.gasto = self._cuenta('51050505', exige_centro_costo=True)

    def _cuenta(self, codigo, **configuracion):
        configuracion.setdefault('permite_movimiento', True)
        return ConCuenta.objects.create(
            codigo=codigo, nombre=f'Cuenta {codigo}',
            cuenta_clase=self.clase, cuenta_grupo=self.grupo,
            cuenta_cuenta=self.cuenta_cuenta,
            **configuracion,
        )

    def _centro_costo(self):
        return ConCentroCosto.objects.create(nombre='Norte', codigo='N')

    def _contacto(self):
        """El tenant de pruebas no carga catálogos: la cadena ciudad -> estado -> país va acá."""
        pais, _ = GenPais.objects.get_or_create(id=250, nombre='Colombia', codigo='CO')
        estado, _ = GenEstado.objects.get_or_create(id=1, nombre='Antioquia', codigo='05', pais=pais)
        ciudad, _ = GenCiudad.objects.get_or_create(id=1, nombre='Medellín', codigo='05001', estado=estado)
        identificacion, _ = GenIdentificacion.objects.get_or_create(id=6, nombre='NIT', codigo='31')
        tipo_persona, _ = GenTipoPersona.objects.get_or_create(id=1, nombre='Jurídica')
        return GenContacto.objects.create(
            numero_identificacion='900', nombre_corto='Contacto',
            ciudad=ciudad, identificacion=identificacion, tipo_persona=tipo_persona,
            direccion='calle 1', telefono='1', correo='t@t.com',
        )

    def _movimiento(self, cuenta=None, periodo=None, debito=0, credito=0, numero=1,
                    centro_costo=None, contacto=None, base=0):
        return ConMovimiento.objects.create(
            fecha=date(2026, 1, 15),
            numero=numero,
            debito=Decimal(debito),
            credito=Decimal(credito),
            base=Decimal(base),
            naturaleza='D' if debito else 'C',
            comprobante=self.comprobante,
            periodo=periodo or self.periodo,
            cuenta=cuenta or self.caja,
            centro_costo=centro_costo,
            contacto=contacto,
        )

    def _inconsistencias(self):
        return [i['inconsistencia'] for i in self._get({'periodo': self.periodo.id})['inconsistencias']]

    def _tipos(self):
        return [
            i['inconsistencia_tipo_id']
            for i in self._get({'periodo': self.periodo.id})['inconsistencias']
        ]

    def _get(self, params, esperado=200):
        periodo = params['periodo']
        request = APIRequestFactory().get(f'/contabilidad/periodo/{periodo}/inconsistencias/')
        response = _PeriodoViewSinPermisos.as_view({'get': 'inconsistencias'})(request, pk=periodo)
        self.assertEqual(response.status_code, esperado)
        return response.data

    def _todo(self):
        """Sin periodo el servicio revisa la contabilidad entera; ningún endpoint lo expone."""
        return analizar_inconsistencias()

    def test_periodo_cuadrado_no_reporta_nada(self):
        self._movimiento(debito=1000)
        self._movimiento(credito=1000)
        self.assertEqual(self._get({'periodo': self.periodo.id}), {'inconsistencias': []})

    def test_reporta_el_comprobante_descuadrado(self):
        self._movimiento(debito=1000)
        self._movimiento(credito=900)
        inconsistencias = self._get({'periodo': self.periodo.id})['inconsistencias']
        self.assertEqual(len(inconsistencias), 1)
        self.assertEqual(inconsistencias[0]['comprobante_id'], self.comprobante.id)
        self.assertEqual(inconsistencias[0]['comprobante_nombre'], 'Comprobante')
        self.assertEqual(inconsistencias[0]['inconsistencia_tipo_id'], movimiento_servicio.TIPO_DESCUADRE)
        self.assertEqual(inconsistencias[0]['inconsistencia'], 'El total de débito y crédito no coinciden')

    def test_reporta_tambien_las_reglas_de_la_cuenta(self):
        """No es solo el descuadre: sale el análisis entero del servicio."""
        self._movimiento(cuenta=self.gasto, debito=1000)
        self._movimiento(credito=1000)
        inconsistencias = self._get({'periodo': self.periodo.id})['inconsistencias']
        self.assertEqual(
            [i['inconsistencia'] for i in inconsistencias],
            ['La cuenta 51050505 exige centro de costo y no tiene centro de costo'],
        )

    def test_solo_mira_el_periodo_pedido(self):
        self._movimiento(periodo=self.otro, debito=1000)
        self.assertEqual(self._get({'periodo': self.periodo.id}), {'inconsistencias': []})
        self.assertEqual(len(self._get({'periodo': self.otro.id})['inconsistencias']), 1)

    def test_no_modifica_el_estado_del_periodo(self):
        """A diferencia de `bloquear`, consultar no marca el periodo como inconsistente."""
        self._movimiento(debito=1000)
        self._get({'periodo': self.periodo.id})
        self.periodo.refresh_from_db()
        self.assertFalse(self.periodo.estado_inconsistencia)

    def test_sin_periodo_revisa_toda_la_contabilidad(self):
        """El periodo acota; sin él el servicio revisa todos los periodos."""
        self._movimiento(periodo=self.otro, debito=1000, numero=7)
        self.assertEqual([i['numero'] for i in self._todo()], [7])

    def test_sin_periodo_no_reporta_lo_que_cuadra(self):
        self._movimiento(debito=1000)
        self._movimiento(credito=1000)
        self._movimiento(periodo=self.otro, debito=500, numero=7)
        self._movimiento(periodo=self.otro, credito=500, numero=7)
        self.assertEqual(self._todo(), [])

    def test_periodo_que_no_existe_es_404(self):
        self._get({'periodo': self.periodo.id + 50}, esperado=404)

    def test_reporta_la_cuenta_que_no_permite_movimiento(self):
        cuenta = self._cuenta('11050510', permite_movimiento=False)
        self._movimiento(cuenta=cuenta, debito=1000)
        self._movimiento(credito=1000)
        self.assertEqual(
            self._inconsistencias(),
            ['La cuenta 11050510 no permite movimientos y tiene movimientos en el periodo'],
        )
        self.assertEqual(self._tipos(), [movimiento_servicio.TIPO_CUENTA_NO_PERMITE_MOVIMIENTO])

    def test_reporta_el_centro_de_costo_que_la_cuenta_no_exige(self):
        """La exigencia se revisa en los dos sentidos: lo que no se exige tampoco puede estar."""
        self._movimiento(debito=1000, centro_costo=self._centro_costo())
        self._movimiento(credito=1000)
        self.assertEqual(
            self._inconsistencias(),
            ['La cuenta 11050505 no exige centro de costo y tiene centro de costo'],
        )

    def test_reporta_el_contacto_que_la_cuenta_no_exige(self):
        self._movimiento(debito=1000, contacto=self._contacto())
        self._movimiento(credito=1000)
        self.assertEqual(
            self._inconsistencias(),
            ['La cuenta 11050505 no exige contacto y tiene contacto'],
        )

    def test_reporta_la_base_que_la_cuenta_no_exige(self):
        self._movimiento(debito=1000, base=500)
        self._movimiento(credito=1000)
        self.assertEqual(
            self._inconsistencias(),
            ['La cuenta 11050505 no exige base y tiene base'],
        )

    def test_no_reporta_lo_que_la_cuenta_si_exige(self):
        cuenta = self._cuenta(
            '52050505', exige_centro_costo=True, exige_contacto=True, exige_base=True,
        )
        self._movimiento(
            cuenta=cuenta, debito=1000,
            centro_costo=self._centro_costo(), contacto=self._contacto(), base=500,
        )
        self._movimiento(credito=1000)
        self.assertEqual(self._inconsistencias(), [])

    def test_reporta_las_tres_exigencias_que_faltan(self):
        cuenta = self._cuenta(
            '52050505', exige_centro_costo=True, exige_contacto=True, exige_base=True,
        )
        self._movimiento(cuenta=cuenta, debito=1000)
        self._movimiento(credito=1000)
        self.assertEqual(
            self._inconsistencias(),
            [
                'La cuenta 52050505 exige centro de costo y no tiene centro de costo',
                'La cuenta 52050505 exige contacto y no tiene contacto',
                'La cuenta 52050505 exige base y no tiene base',
            ],
        )
        self.assertEqual(
            self._tipos(),
            [
                movimiento_servicio.TIPO_CENTRO_COSTO_FALTANTE,
                movimiento_servicio.TIPO_CONTACTO_FALTANTE,
                movimiento_servicio.TIPO_BASE_FALTANTE,
            ],
        )

    def test_reporta_las_tres_que_sobran(self):
        self._movimiento(
            debito=1000,
            centro_costo=self._centro_costo(), contacto=self._contacto(), base=500,
        )
        self._movimiento(credito=1000)
        self.assertEqual(
            self._inconsistencias(),
            [
                'La cuenta 11050505 no exige centro de costo y tiene centro de costo',
                'La cuenta 11050505 no exige contacto y tiene contacto',
                'La cuenta 11050505 no exige base y tiene base',
            ],
        )
        self.assertEqual(
            self._tipos(),
            [
                movimiento_servicio.TIPO_CENTRO_COSTO_SOBRANTE,
                movimiento_servicio.TIPO_CONTACTO_SOBRANTE,
                movimiento_servicio.TIPO_BASE_SOBRANTE,
            ],
        )

    def _documento(self, numero=1, fecha=None, contabilizado=False, contabilidad=True):
        tipo, _ = GenDocumentoTipo.objects.get_or_create(
            pk=901 if contabilidad else 902,
            defaults={
                'nombre': 'FACTURA' if contabilidad else 'COTIZACION',
                'contabilidad': contabilidad,
                'comprobante': self.comprobante,
            },
        )
        return GenDocumento.objects.create(
            documento_tipo=tipo,
            numero=numero,
            fecha=fecha or date(2026, 1, 15),
            estado_contabilizado=contabilizado,
        )

    def test_reporta_cada_documento_sin_contabilizar(self):
        """Uno por documento y no un resumen por tipo: hay que poder abrir el que falta."""
        primero = self._documento(numero=1)
        segundo = self._documento(numero=2)
        inconsistencias = self._get({'periodo': self.periodo.id})['inconsistencias']
        self.assertEqual(
            [
                (i['documento_id'], i['numero'], i['documento_tipo_id'], i['documento_tipo_nombre'])
                for i in inconsistencias
            ],
            [(primero.id, 1, 901, 'FACTURA'), (segundo.id, 2, 901, 'FACTURA')],
        )
        self.assertEqual(
            inconsistencias[0]['inconsistencia'],
            'El documento de tipo FACTURA número 1 no está contabilizado',
        )
        self.assertEqual(
            [i['inconsistencia_tipo_id'] for i in inconsistencias],
            [movimiento_servicio.TIPO_DOCUMENTO_SIN_CONTABILIZAR] * 2,
        )

    def test_el_comprobante_del_movimiento_va_con_su_nombre(self):
        """Las inconsistencias de movimiento nombran el comprobante, no solo su id."""
        self._movimiento(debito=1000, base=500)
        self._movimiento(credito=1000)
        inconsistencia = self._get({'periodo': self.periodo.id})['inconsistencias'][0]
        self.assertEqual(inconsistencia['comprobante_id'], self.comprobante.id)
        self.assertEqual(inconsistencia['comprobante_nombre'], 'Comprobante')

    def test_el_documento_sin_contabilizar_no_tiene_comprobante(self):
        """Sin asiento no hay comprobante que nombrar: las dos claves van en nulo."""
        self._documento()
        inconsistencia = self._get({'periodo': self.periodo.id})['inconsistencias'][0]
        self.assertIsNone(inconsistencia['comprobante_id'])
        self.assertIsNone(inconsistencia['comprobante_nombre'])

    def test_documento_sin_numero_se_identifica_por_id(self):
        documento = self._documento(numero=None)
        inconsistencias = self._get({'periodo': self.periodo.id})['inconsistencias']
        self.assertEqual(
            [i['inconsistencia'] for i in inconsistencias],
            [f'El documento de tipo FACTURA id {documento.id} no está contabilizado'],
        )

    def test_no_reporta_el_documento_ya_contabilizado(self):
        self._documento(contabilizado=True)
        self.assertEqual(self._get({'periodo': self.periodo.id}), {'inconsistencias': []})

    def test_no_reporta_el_documento_de_un_tipo_que_no_es_contable(self):
        self._documento(contabilidad=False)
        self.assertEqual(self._get({'periodo': self.periodo.id}), {'inconsistencias': []})

    def test_el_periodo_acota_los_documentos(self):
        self._documento(fecha=date(2026, 2, 15))
        self.assertEqual(self._get({'periodo': self.periodo.id}), {'inconsistencias': []})
        self.assertEqual(len(self._todo()), 1)

    def _excel(self, filtros=None):
        request = APIRequestFactory().post(
            '/contabilidad/inconsistencia/excel/', {'filtros': filtros or []}, format='json',
        )
        response = _InconsistenciaViewSinPermisos.as_view({'post': 'excel'})(request)
        self.assertEqual(response.status_code, 200)
        hoja = load_workbook(BytesIO(response.content)).active
        return [[celda.value for celda in fila] for fila in hoja.rows]

    def test_excel_de_lo_guardado_respeta_los_filtros(self):
        """El Excel estándar sale de `con_inconsistencia`, con los filtros de la lista."""
        ConInconsistenciaTipo.objects.create(id=movimiento_servicio.TIPO_DESCUADRE, nombre='Descuadre')
        self._movimiento(debito=1000)
        self._movimiento(credito=900)
        self._movimiento(periodo=self.otro, debito=500, numero=7)
        movimiento_servicio.guardar_inconsistencias(self.periodo)
        movimiento_servicio.guardar_inconsistencias(self.otro)

        filas = self._excel([{'propiedad': 'periodo_id', 'operador': '=', 'valor': self.periodo.id}])

        encabezados = filas[0]
        self.assertEqual(encabezados[:4], ['ID', 'Periodo', 'Tipo de inconsistencia', 'Resolver automático'])
        self.assertEqual(len(filas), 2)
        fila = dict(zip(encabezados, filas[1]))
        self.assertEqual(fila['Periodo'], self.periodo.id)
        self.assertEqual(fila['Tipo de inconsistencia'], 'Descuadre')
        self.assertEqual(fila['Resolver automático'], 'No')
        self.assertEqual(fila['Descripción'], 'El total de débito y crédito no coinciden')


class CertificadoRetencionPdfTests(_InformeBase):
    """
    El PDF del certificado.

    A diferencia de `lista/` y `excel/`, que sirven la tabla del informe tal
    cual, el PDF es un documento por tercero: reagrupa las mismas filas al revés
    —por contacto, y dentro de él una línea por cuenta— porque eso es lo que se
    entrega y se firma.
    """

    informe = 'certificado_retencion'

    def setUp(self):
        super().setUp()
        self.retencion = self._cuenta('13551505', self.grupo_caja, exige_base=True)
        self.uno = self._contacto('900000001')
        self.dos = self._contacto('900000002')

    def _filas(self, filtros=None):
        """
        Las filas tal como las recibe el formato: las del servicio, no las de
        `lista/`.

        No es lo mismo: `lista/` pasa por el serializer, que convierte los
        decimales a texto. El endpoint `pdf/` arma el documento con la salida
        cruda de `filas_certificado`, y con esa hay que probarlo.
        """
        agrupado = balance.certificado_retencion(date(2026, 1, 1), date(2026, 1, 31))
        if filtros:
            agrupado = aplicar_filtros(agrupado, filtros, balance.CAMPOS_FILTRABLES)
        return balance.filas_certificado(agrupado)

    def _formato(self, filas=None, configuracion=None):
        return FormatoCertificadoRetencion(
            filas if filas is not None else self._filas(),
            configuracion,
            date(2026, 1, 1),
            date(2026, 1, 31),
        )

    @staticmethod
    def _tablas(elementos):
        return [e for e in elementos if isinstance(e, Table)]

    def test_una_hoja_por_tercero(self):
        """El informe sale ordenado por cuenta; el certificado, por tercero."""
        self._movimiento(self.retencion, date(2026, 1, 5), debito=40, base=1000,
                         contacto=self.uno)
        self._movimiento(self.retencion, date(2026, 1, 6), debito=8, base=200,
                         contacto=self.dos)

        elementos = self._formato().construir()

        # Dos terceros, un salto de página entre ellos: dos hojas.
        self.assertEqual(sum(1 for e in elementos if isinstance(e, PageBreak)), 1)

    def test_un_tercero_con_varias_cuentas_va_en_una_sola_hoja(self):
        otra = self._cuenta('13551510', self.grupo_caja, exige_base=True)
        self._movimiento(self.retencion, date(2026, 1, 5), debito=40, base=1000,
                         contacto=self.uno)
        self._movimiento(otra, date(2026, 1, 6), debito=10, base=250, contacto=self.uno)

        elementos = self._formato().construir()

        self.assertEqual(sum(1 for e in elementos if isinstance(e, PageBreak)), 0)

    def test_descarta_los_movimientos_sin_tercero(self):
        """
        En el informe son una fila legítima —una retención cuya cuenta no exige
        contacto—, pero un certificado se expide *a alguien*. Sin este corte
        saldría una hoja dirigida a nadie.
        """
        self._movimiento(self.retencion, date(2026, 1, 5), debito=40, base=1000,
                         contacto=self.uno)
        self._movimiento(self.caja, date(2026, 1, 6), debito=8, base=200)

        filas = self._filas()
        self.assertEqual(len(filas), 2)  # el informe sí las trae
        self.assertIsNone(next(f for f in filas if f['contacto_id'] is None)['contacto'])

        elementos = self._formato(filas).construir()
        self.assertEqual(sum(1 for e in elementos if isinstance(e, PageBreak)), 0)

    def test_sin_ningun_tercero_no_se_emite_un_pdf_vacio(self):
        self._movimiento(self.caja, date(2026, 1, 6), debito=8, base=200)

        with self.assertRaises(ValidationError) as caso:
            self._formato().construir()

        self.assertIn('tercero', str(caso.exception))

    def test_el_pie_totaliza_las_lineas_del_tercero(self):
        otra = self._cuenta('13551510', self.grupo_caja, exige_base=True)
        self._movimiento(self.retencion, date(2026, 1, 5), debito=40, base=1000,
                         contacto=self.uno)
        self._movimiento(otra, date(2026, 1, 6), debito=10, base=250, contacto=self.uno)

        # La última tabla de la hoja es la de conceptos; su última fila, el total.
        tabla = self._tablas(self._formato().construir())[-1]
        total_base, total_retenido = tabla._cellvalues[-1][1:]

        self.assertEqual(total_base, '$1,250.00')
        self.assertEqual(total_retenido, '$50.00')

    def test_un_valor_negativo_lleva_el_signo_delante_del_peso(self):
        """`$-40.00` se lee como si el signo fuera parte del importe."""
        self._movimiento(self.retencion, date(2026, 1, 5), credito=40, base=1000,
                         contacto=self.uno)

        tabla = self._tablas(self._formato().construir())[-1]

        self.assertEqual(tabla._cellvalues[-1][2], '-$40.00')

    def test_la_tabla_cabe_en_el_ancho_util(self):
        """
        Regresión de dos milímetros.

        Con los anchos puestos a mano en centímetros, la tabla medía 17,40 cm
        dentro de un marco de 17,19 y se desbordaba sin que nada avisara.
        """
        self._movimiento(self.retencion, date(2026, 1, 5), debito=40, base=1000,
                         contacto=self.uno)

        for tabla in self._tablas(self._formato().construir()):
            self.assertLessEqual(sum(tabla._argW), ANCHO_CONTENIDO)

    def test_el_pdf_se_arma_sin_configuracion_de_empresa(self):
        """
        Un tenant sin configuración tiene que poder imprimir igual.

        El encabezado sale con los datos en blanco; lo que no puede es reventar.
        """
        self._movimiento(self.retencion, date(2026, 1, 5), debito=40, base=1000,
                         contacto=self.uno)

        contenido, nombre = self._formato(configuracion=None).pdf()

        self.assertTrue(contenido.startswith(b'%PDF'))
        self.assertEqual(nombre, 'certificado_retencion2026-01-01.pdf')

    def test_el_endpoint_devuelve_un_pdf(self):
        self._movimiento(self.retencion, date(2026, 1, 5), debito=40, base=1000,
                         contacto=self.uno)

        respuesta = self._post('pdf')

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta['Content-Type'], 'application/pdf')
        self.assertIn('certificado_retencion', respuesta['Content-Disposition'])
        self.assertTrue(respuesta.content.startswith(b'%PDF'))

    def test_el_filtro_por_contacto_deja_un_solo_certificado(self):
        """Es lo que consume la ficha del tercero: su certificado y no los 177."""
        self._movimiento(self.retencion, date(2026, 1, 5), debito=40, base=1000,
                         contacto=self.uno)
        self._movimiento(self.retencion, date(2026, 1, 6), debito=8, base=200,
                         contacto=self.dos)

        filas = self._filas(filtros=[
            {'propiedad': 'contacto_id', 'operador': '=', 'valor': self.uno.id},
        ])

        self.assertEqual({fila['contacto_id'] for fila in filas}, {self.uno.id})
        self.assertEqual(
            sum(1 for e in self._formato(filas).construir() if isinstance(e, PageBreak)), 0,
        )

    def test_un_informe_sin_pdf_lo_dice(self):
        respuesta = self._post('pdf', informe='balance_prueba')

        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('PDF', str(respuesta.data['informe']))


class CargarActivoTests(TenantTestCase):
    """
    El cargue de depreciación arma el documento del periodo: una línea por activo
    con saldo, prorrateada por los días que el activo estuvo vivo en el mes.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.cuenta_gasto = ConCuenta.objects.create(
            codigo='5160', nombre='Gasto depreciación', permite_movimiento=True,
        )
        self.cuenta_depreciacion = ConCuenta.objects.create(
            codigo='1592', nombre='Depreciación acumulada', permite_movimiento=True,
        )
        self.centro_costo = ConCentroCosto.objects.create(nombre='Administración')
        self.activo_grupo = ConActivoGrupo.objects.create(id=1, nombre='Muebles')
        self.metodo = ConMetodoDepreciacion.objects.create(id=1, nombre='Línea recta')
        self.depreciacion_tipo = GenDocumentoTipo.objects.create(
            pk=depreciacion.DOCUMENTO_TIPO_DEPRECIACION, nombre='DEPRECIACION',
        )
        self.otro_tipo = GenDocumentoTipo.objects.create(pk=901, nombre='FACTURA')

    def _crear_activo(self, fecha_activacion, periodo='3000', saldo='30000',
                      fecha_baja=None, codigo='1'):
        return ConActivo.objects.create(
            codigo=codigo, nombre=f'Activo {codigo}',
            fecha_compra=fecha_activacion, fecha_activacion=fecha_activacion,
            fecha_baja=fecha_baja,
            depreciacion_periodo=Decimal(periodo), depreciacion_saldo=Decimal(saldo),
            activo_grupo=self.activo_grupo, metodo_depreciacion=self.metodo,
            cuenta_gasto=self.cuenta_gasto, cuenta_depreciacion=self.cuenta_depreciacion,
            centro_costo=self.centro_costo,
        )

    def _crear_documento(self, fecha=date(2026, 1, 15), documento_tipo=None, **extra):
        return GenDocumento.objects.create(
            documento_tipo=documento_tipo or self.depreciacion_tipo, fecha=fecha, **extra,
        )

    def _detalles(self, documento):
        return list(documento.documentos_detalles_documento_rel.order_by('activo_id'))

    # ----------------------------------------------------------- el cargue ----

    def test_carga_una_linea_por_activo_y_deja_el_total_en_el_documento(self):
        uno = self._crear_activo(date(2025, 6, 1), codigo='1')
        dos = self._crear_activo(date(2025, 6, 1), periodo='1500', codigo='2')
        documento = self._crear_documento()

        depreciacion.cargar_activos(documento.pk)

        detalles = self._detalles(documento)
        self.assertEqual([d.activo_id for d in detalles], [uno.pk, dos.pk])
        self.assertEqual([d.precio for d in detalles], [Decimal('3000'), Decimal('1500')])
        documento.refresh_from_db()
        self.assertEqual(documento.total, Decimal('4500'))

    def test_la_linea_es_un_apunte_contable_del_activo(self):
        activo = self._crear_activo(date(2025, 6, 1))
        documento = self._crear_documento()

        depreciacion.cargar_activos(documento.pk)

        detalle = self._detalles(documento)[0]
        # 'D' es lo que después lleva `contabilizar` a la cuenta de gasto y a la
        # de depreciación acumulada del activo.
        self.assertEqual(detalle.tipo_registro, 'D')
        self.assertEqual(detalle.activo_id, activo.pk)
        self.assertEqual(detalle.dias, 30)
        # Un apunte contable no deriva totales de cantidad x precio.
        self.assertEqual(detalle.total, Decimal('0'))

    def test_la_linea_expone_el_activo_para_el_front(self):
        activo = self._crear_activo(date(2025, 6, 1))
        documento = self._crear_documento()
        depreciacion.cargar_activos(documento.pk)

        datos = GenDocumentoDetalleSerializer(self._detalles(documento)[0]).data

        self.assertEqual(datos['activo'], activo.pk)
        self.assertEqual(datos['activo_codigo'], activo.codigo)
        self.assertEqual(datos['activo_nombre'], activo.nombre)

    def test_la_linea_expone_los_dias_depreciados(self):
        self._crear_activo(date(2026, 1, 11))
        documento = self._crear_documento()
        depreciacion.cargar_activos(documento.pk)

        datos = GenDocumentoDetalleSerializer(self._detalles(documento)[0]).data

        self.assertEqual(datos['dias'], 20)

    def test_una_linea_sin_activo_lo_expone_en_nulo(self):
        documento = self._crear_documento()
        detalle = GenDocumentoDetalle.objects.create(documento=documento, tipo_registro='C')

        datos = GenDocumentoDetalleSerializer(detalle).data

        self.assertIsNone(datos['activo'])
        self.assertIsNone(datos['activo_codigo'])
        self.assertIsNone(datos['activo_nombre'])

    def test_el_contacto_del_documento_baja_a_la_linea(self):
        self._crear_activo(date(2025, 6, 1))
        # El tenant de pruebas no carga catálogos: la cadena ciudad -> estado -> país va acá.
        pais = GenPais.objects.create(id=250, nombre='Colombia', codigo='CO')
        estado = GenEstado.objects.create(id=1, nombre='Antioquia', codigo='05', pais=pais)
        ciudad = GenCiudad.objects.create(id=1, nombre='Medellín', codigo='05001', estado=estado)
        identificacion = GenIdentificacion.objects.create(id=6, nombre='NIT', codigo='31')
        tipo_persona = GenTipoPersona.objects.create(id=1, nombre='Jurídica')
        contacto = GenContacto.objects.create(
            numero_identificacion='900', nombre_corto='Contacto', ciudad=ciudad,
            identificacion=identificacion, tipo_persona=tipo_persona,
            direccion='calle 1', telefono='1', correo='t@t.com',
        )
        documento = self._crear_documento(contacto=contacto)

        depreciacion.cargar_activos(documento.pk)

        self.assertEqual(self._detalles(documento)[0].contacto_id, contacto.pk)

    def test_el_centro_costo_del_documento_baja_a_la_linea(self):
        self._crear_activo(date(2025, 6, 1))
        otro = ConCentroCosto.objects.create(nombre='Operaciones')
        documento = self._crear_documento(centro_costo=otro)

        depreciacion.cargar_activos(documento.pk)

        self.assertEqual(self._detalles(documento)[0].centro_costo_id, otro.pk)

    def test_no_toca_el_saldo_del_activo(self):
        """El documento es la constancia; el saldo del activo no lo mueve el cargue."""
        activo = self._crear_activo(date(2025, 6, 1))
        documento = self._crear_documento()

        depreciacion.cargar_activos(documento.pk)

        activo.refresh_from_db()
        self.assertEqual(activo.depreciacion_saldo, Decimal('30000'))
        self.assertEqual(activo.depreciacion_acumulada, Decimal('0'))

    # --------------------------------------------------- qué activo entra ----

    def test_el_activo_sin_saldo_no_entra(self):
        self._crear_activo(date(2025, 6, 1), saldo='0')
        documento = self._crear_documento()

        depreciacion.cargar_activos(documento.pk)

        self.assertEqual(self._detalles(documento), [])

    def test_el_activo_que_se_activa_despues_del_mes_no_entra(self):
        self._crear_activo(date(2026, 2, 1))
        documento = self._crear_documento()

        depreciacion.cargar_activos(documento.pk)

        self.assertEqual(self._detalles(documento), [])

    def test_el_activo_dado_de_baja_antes_del_mes_no_entra(self):
        self._crear_activo(date(2025, 6, 1), fecha_baja=date(2025, 12, 31))
        documento = self._crear_documento()

        depreciacion.cargar_activos(documento.pk)

        self.assertEqual(self._detalles(documento), [])

    def test_el_activo_dado_de_baja_el_primer_dia_no_deja_linea(self):
        """Cero días depreciados: la línea sería en cero y no aporta al asiento."""
        self._crear_activo(date(2025, 6, 1), fecha_baja=date(2026, 1, 1))
        documento = self._crear_documento()

        depreciacion.cargar_activos(documento.pk)

        self.assertEqual(self._detalles(documento), [])
        documento.refresh_from_db()
        self.assertEqual(documento.total, Decimal('0'))

    # ------------------------------------------------------------ prorrateo ----

    def test_el_activo_del_mes_completo_deprecia_la_cuota_entera(self):
        self._crear_activo(date(2025, 6, 1))
        documento = self._crear_documento()

        depreciacion.cargar_activos(documento.pk)

        self.assertEqual(self._detalles(documento)[0].precio, Decimal('3000'))

    def test_el_activo_activado_dentro_del_mes_deprecia_por_dias(self):
        self._crear_activo(date(2026, 1, 11))
        documento = self._crear_documento()

        depreciacion.cargar_activos(documento.pk)

        detalle = self._detalles(documento)[0]
        self.assertEqual(detalle.dias, 20)
        self.assertEqual(detalle.precio, Decimal('2000'))

    def test_el_activo_dado_de_baja_dentro_del_mes_pierde_los_dias_que_faltan(self):
        self._crear_activo(date(2025, 6, 1), fecha_baja=date(2026, 1, 21))
        documento = self._crear_documento()

        depreciacion.cargar_activos(documento.pk)

        detalle = self._detalles(documento)[0]
        self.assertEqual(detalle.dias, 19)
        self.assertEqual(detalle.precio, Decimal('1900'))

    def test_febrero_completa_los_dias_que_le_faltan_al_mes_comercial(self):
        """Activado el 1 de febrero: 27 días de calendario + 2 para llegar a 29."""
        self._crear_activo(date(2026, 2, 1))
        documento = self._crear_documento(fecha=date(2026, 2, 15))

        depreciacion.cargar_activos(documento.pk)

        detalle = self._detalles(documento)[0]
        self.assertEqual(detalle.dias, 29)
        self.assertEqual(detalle.precio, Decimal('2900'))

    def test_el_activo_sin_cuota_deja_la_linea_en_cero(self):
        """El corte es por días vividos en el mes, no por el valor de la cuota."""
        self._crear_activo(date(2025, 6, 1), periodo='0')
        documento = self._crear_documento()

        depreciacion.cargar_activos(documento.pk)

        detalle = self._detalles(documento)[0]
        self.assertEqual(detalle.dias, 30)
        self.assertEqual(detalle.precio, Decimal('0'))

    def test_nunca_deprecia_mas_que_el_saldo_pendiente(self):
        self._crear_activo(date(2025, 6, 1), periodo='3000', saldo='1000')
        documento = self._crear_documento()

        depreciacion.cargar_activos(documento.pk)

        self.assertEqual(self._detalles(documento)[0].precio, Decimal('1000'))

    # --------------------------------------------------------- validaciones ----

    def test_un_documento_que_no_es_de_depreciacion_se_rechaza(self):
        self._crear_activo(date(2025, 6, 1))
        documento = self._crear_documento(documento_tipo=self.otro_tipo)

        with self.assertRaises(ValidationError):
            depreciacion.cargar_activos(documento.pk)

        self.assertEqual(self._detalles(documento), [])

    def test_un_documento_ya_cargado_se_rechaza(self):
        """No descuenta saldo, así que recargar depreciaría el mismo mes dos veces."""
        self._crear_activo(date(2025, 6, 1))
        documento = self._crear_documento()
        depreciacion.cargar_activos(documento.pk)

        with self.assertRaises(ValidationError):
            depreciacion.cargar_activos(documento.pk)

        self.assertEqual(len(self._detalles(documento)), 1)

    def test_un_documento_aprobado_se_rechaza(self):
        self._crear_activo(date(2025, 6, 1))
        documento = self._crear_documento(estado_aprobado=True)

        with self.assertRaises(ValidationError):
            depreciacion.cargar_activos(documento.pk)

    def test_un_documento_sin_fecha_se_rechaza(self):
        self._crear_activo(date(2025, 6, 1))
        documento = self._crear_documento(fecha=None)

        with self.assertRaises(ValidationError):
            depreciacion.cargar_activos(documento.pk)

    def test_un_documento_que_no_existe_se_rechaza(self):
        with self.assertRaises(NotFound):
            depreciacion.cargar_activos(999999)


class _DocumentoViewSinPermisos(GenDocumentoViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class AfectarActivoTests(TenantTestCase):
    """
    Lo depreciado le llega al activo cuando el documento se aprueba y se le
    devuelve si se desaprueba o se anula. Lo acumulado no se lleva sumando y
    restando: es lo que digan los documentos aprobados y sin anular.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.cuenta_gasto = ConCuenta.objects.create(
            codigo='5160', nombre='Gasto depreciación', permite_movimiento=True,
        )
        self.cuenta_depreciacion = ConCuenta.objects.create(
            codigo='1592', nombre='Depreciación acumulada', permite_movimiento=True,
        )
        self.centro_costo = ConCentroCosto.objects.create(nombre='Administración')
        self.activo_grupo = ConActivoGrupo.objects.create(id=1, nombre='Muebles')
        self.metodo = ConMetodoDepreciacion.objects.create(id=1, nombre='Línea recta')
        self.tipo = GenDocumentoTipo.objects.create(
            pk=depreciacion.DOCUMENTO_TIPO_DEPRECIACION, nombre='DEPRECIACION',
            documento_clase=GenDocumentoClase.objects.create(id=602, nombre='Depreciación'),
        )
        # Costó 1.200.000 y entró ya depreciado en 1.000.000: le quedan dos cuotas.
        self.activo = self._crear_activo()

    def _crear_activo(self, codigo='1', valor_compra='1200000', inicial='1000000', periodo='100000'):
        return ConActivo.objects.create(
            codigo=codigo, nombre=f'Activo {codigo}',
            fecha_compra=date(2025, 6, 1), fecha_activacion=date(2025, 6, 1),
            valor_compra=Decimal(valor_compra), depreciacion_inicial=Decimal(inicial),
            depreciacion_periodo=Decimal(periodo),
            depreciacion_saldo=Decimal(valor_compra) - Decimal(inicial),
            activo_grupo=self.activo_grupo, metodo_depreciacion=self.metodo,
            cuenta_gasto=self.cuenta_gasto, cuenta_depreciacion=self.cuenta_depreciacion,
            centro_costo=self.centro_costo,
        )

    def _cargado(self, fecha=date(2026, 1, 15)):
        """Un documento de depreciación de ese mes, con sus líneas y sin aprobar."""
        documento = GenDocumento.objects.create(documento_tipo=self.tipo, fecha=fecha)
        depreciacion.cargar_activos(documento.pk)
        return documento

    def _con_linea(self, valor, activo=None, **estado):
        """Un documento con una línea de depreciación de ese valor, sin pasar por el cargue."""
        documento = GenDocumento.objects.create(
            documento_tipo=self.tipo, fecha=date(2026, 1, 15), **estado,
        )
        GenDocumentoDetalle.objects.create(
            documento=documento, tipo_registro='D', activo=activo or self.activo,
            precio=Decimal(valor),
        )
        return documento

    def _saldos(self, activo=None):
        activo = activo or self.activo
        activo.refresh_from_db()
        return activo.depreciacion_acumulada, activo.depreciacion_saldo

    # ------------------------------------------- aprobar, desaprobar, anular ----

    def test_aprobar_le_suma_lo_depreciado_al_activo(self):
        documento = self._cargado()
        self.assertEqual(self._saldos(), (Decimal('0'), Decimal('200000')))

        documento_servicio.aprobar(documento.pk)

        self.assertEqual(self._saldos(), (Decimal('100000'), Decimal('100000')))

    def test_desaprobar_se_lo_devuelve(self):
        documento = self._cargado()
        documento_servicio.aprobar(documento.pk)

        documento = documento_servicio.desaprobar(documento.pk)

        self.assertFalse(documento.estado_aprobado)
        self.assertEqual(self._saldos(), (Decimal('0'), Decimal('200000')))

    def test_aprobar_desaprobar_y_volver_a_aprobar_no_deprecia_dos_veces(self):
        documento = self._cargado()
        documento_servicio.aprobar(documento.pk)
        documento_servicio.desaprobar(documento.pk)

        documento_servicio.aprobar(documento.pk)

        self.assertEqual(self._saldos(), (Decimal('100000'), Decimal('100000')))

    def test_anular_tambien_se_lo_devuelve(self):
        enero = self._cargado()
        documento_servicio.aprobar(enero.pk)
        febrero = self._cargado(date(2026, 2, 15))
        documento_servicio.aprobar(febrero.pk)
        self.assertEqual(self._saldos(), (Decimal('200000'), Decimal('0')))

        documento_servicio.anular(enero.pk)

        self.assertEqual(self._saldos(), (Decimal('100000'), Decimal('100000')))

    def test_el_activo_agotado_no_entra_al_cargue_siguiente(self):
        for fecha in (date(2026, 1, 15), date(2026, 2, 15)):
            documento_servicio.aprobar(self._cargado(fecha).pk)

        marzo = GenDocumento.objects.create(documento_tipo=self.tipo, fecha=date(2026, 3, 15))
        depreciacion.cargar_activos(marzo.pk)

        self.assertFalse(marzo.documentos_detalles_documento_rel.exists())

    def test_el_cargue_sigue_sin_tocar_el_activo(self):
        self._cargado()

        self.assertEqual(self._saldos(), (Decimal('0'), Decimal('200000')))

    def test_cada_activo_recibe_lo_suyo(self):
        otro = self._crear_activo(codigo='2', valor_compra='900000', inicial='0', periodo='30000')
        documento = self._cargado()

        documento_servicio.aprobar(documento.pk)

        self.assertEqual(self._saldos(), (Decimal('100000'), Decimal('100000')))
        self.assertEqual(self._saldos(otro), (Decimal('30000'), Decimal('870000')))

    def test_un_documento_sin_lineas_de_activo_no_toca_los_activos(self):
        ConActivo.objects.filter(pk=self.activo.pk).update(depreciacion_acumulada=Decimal('7'))
        otro_tipo = GenDocumentoTipo.objects.create(pk=901, nombre='OTRO')
        documento = GenDocumento.objects.create(documento_tipo=otro_tipo, fecha=date(2026, 1, 15))
        GenDocumentoDetalle.objects.create(documento=documento, tipo_registro='C')

        documento_servicio.aprobar(documento.pk)

        # Ni siquiera corrige el descuadre: no tiene líneas de ningún activo.
        self.assertEqual(self._saldos()[0], Decimal('7'))

    # ------------------------------------------------- validación del saldo ----

    def test_no_se_aprueba_un_documento_que_deprecia_mas_de_lo_que_queda(self):
        """Dos documentos cargados antes de aprobar ninguno caben cada uno por su lado y juntos no."""
        ConActivo.objects.filter(pk=self.activo.pk).update(depreciacion_inicial=Decimal('1100000'))
        depreciacion.recalcular_activos()
        uno = self._cargado()
        dos = self._cargado()
        documento_servicio.aprobar(uno.pk)

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(dos.pk)

        self.assertEqual(
            str(caso.exception.detail[0]),
            'El activo 1 - Activo 1 solo tiene 0.00 por depreciar y el documento le deprecia 100,000.00.',
        )
        dos.refresh_from_db()
        self.assertFalse(dos.estado_aprobado)
        self.assertIsNone(dos.numero)
        self.assertEqual(self._saldos(), (Decimal('100000'), Decimal('0')))

    def test_se_aprueba_el_que_deprecia_justo_lo_que_queda(self):
        documento = self._con_linea('200000')

        documento_servicio.aprobar(documento.pk)

        self.assertEqual(self._saldos(), (Decimal('200000'), Decimal('0')))

    def test_el_saldo_se_valida_sumando_las_lineas_del_mismo_activo(self):
        documento = self._con_linea('150000')
        GenDocumentoDetalle.objects.create(
            documento=documento, tipo_registro='D', activo=self.activo, precio=Decimal('50001'),
        )

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(documento.pk)

        self.assertIn('solo tiene 200,000.00 por depreciar', str(caso.exception.detail[0]))
        self.assertIn('le deprecia 200,001.00', str(caso.exception.detail[0]))

    def test_el_saldo_se_valida_contra_lo_que_dicen_los_documentos_y_no_contra_el_campo(self):
        """Un documento aprobado antes de que esto existiera no le había llegado al activo."""
        self._con_linea('150000', estado_aprobado=True)
        self.assertEqual(self._saldos(), (Decimal('0'), Decimal('200000')))
        documento = self._con_linea('100000')

        with self.assertRaises(ValidationError) as caso:
            documento_servicio.aprobar(documento.pk)

        self.assertIn('solo tiene 50,000.00 por depreciar', str(caso.exception.detail[0]))

    # ------------------------------------------------------------ recálculo ----

    def test_recalcular_deja_el_activo_en_lo_que_dicen_sus_documentos(self):
        self._con_linea('100000', estado_aprobado=True)
        self._con_linea('30000', estado_aprobado=True)
        ConActivo.objects.filter(pk=self.activo.pk).update(
            depreciacion_acumulada=Decimal('999'), depreciacion_saldo=Decimal('-5'),
        )

        depreciacion.recalcular_activos()

        self.assertEqual(self._saldos(), (Decimal('130000'), Decimal('70000')))

    def test_recalcular_no_cuenta_lo_que_no_esta_aprobado_ni_lo_anulado(self):
        self._con_linea('100000', estado_aprobado=True)
        self._con_linea('20000')
        self._con_linea('30000', estado_aprobado=True, estado_anulado=True)

        depreciacion.recalcular_activos()

        self.assertEqual(self._saldos(), (Decimal('100000'), Decimal('100000')))

    def test_recalcular_solo_cuenta_las_lineas_de_depreciacion(self):
        documento = self._con_linea('100000', estado_aprobado=True)
        GenDocumentoDetalle.objects.create(
            documento=documento, tipo_registro='C', activo=self.activo, precio=Decimal('5000'),
        )

        depreciacion.recalcular_activos()

        self.assertEqual(self._saldos(), (Decimal('100000'), Decimal('100000')))

    def test_recalcular_un_activo_sin_documentos_lo_deja_sin_acumulado(self):
        ConActivo.objects.filter(pk=self.activo.pk).update(
            depreciacion_acumulada=Decimal('50000'), depreciacion_saldo=Decimal('150000'),
        )

        depreciacion.recalcular_activos()

        self.assertEqual(self._saldos(), (Decimal('0'), Decimal('200000')))

    def test_recalcular_con_ids_solo_toca_esos_activos(self):
        otro = self._crear_activo(codigo='2')
        ConActivo.objects.update(depreciacion_acumulada=Decimal('999'))

        depreciacion.recalcular_activos([otro.pk])

        self.assertEqual(self._saldos(otro), (Decimal('0'), Decimal('200000')))
        self.assertEqual(self._saldos()[0], Decimal('999'))

    # ------------------------------------------------------------- endpoint ----

    def test_depreciacion_validar_pone_al_dia_todos_los_activos(self):
        otro = self._crear_activo(codigo='2')
        self._con_linea('100000', estado_aprobado=True)
        self._con_linea('40000', activo=otro, estado_aprobado=True)
        vista = _DocumentoViewSinPermisos.as_view({'post': 'depreciacion_validar'})
        peticion = APIRequestFactory().post('/general/documento/depreciacion-validar/')
        force_authenticate(peticion, user=SegUsuario(id=1))

        respuesta = vista(peticion)

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.data, {'ejecutado': True})
        self.assertEqual(self._saldos(), (Decimal('100000'), Decimal('100000')))
        self.assertEqual(self._saldos(otro), (Decimal('40000'), Decimal('160000')))

    def test_depreciacion_validar_solo_pide_membresia_y_suscripcion(self):
        """Como los demás procesos de validación mientras no tenga su ruta y su permiso."""
        self.assertEqual(
            GenDocumentoViewSet.depreciacion_validar.kwargs['permission_classes'],
            [EsMiembroDelTenant, SuscripcionVigente],
        )


class ActivoDepreciacionTests(TenantTestCase):
    """
    La cuota y el saldo del activo no se capturan: se derivan del valor de compra
    y la duración, y sin ellos el activo nunca entra al cargue de depreciación.
    """

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        self.cuenta_gasto = ConCuenta.objects.create(
            codigo='5160', nombre='Gasto depreciación', permite_movimiento=True,
        )
        self.cuenta_depreciacion = ConCuenta.objects.create(
            codigo='1592', nombre='Depreciación acumulada', permite_movimiento=True,
        )
        self.centro_costo = ConCentroCosto.objects.create(nombre='Administración')
        self.activo_grupo = ConActivoGrupo.objects.create(id=1, nombre='Vehículos')
        self.metodo = ConMetodoDepreciacion.objects.create(id=1, nombre='Línea recta')

    def _datos(self, **overrides):
        datos = {
            'codigo': '1',
            'nombre': 'MOTOCARRO',
            'fecha_compra': '2025-05-10',
            'fecha_activacion': '2025-05-10',
            'duracion': 360,
            'valor_compra': '15000000',
            'depreciacion_inicial': '0',
            'activo_grupo': self.activo_grupo.pk,
            'metodo_depreciacion': self.metodo.pk,
            'cuenta_gasto': self.cuenta_gasto.pk,
            'cuenta_depreciacion': self.cuenta_depreciacion.pk,
            'centro_costo': self.centro_costo.pk,
        }
        datos.update(overrides)
        return datos

    def _fila(self, **overrides):
        fila = {
            'codigo': '1',
            'nombre': 'MOTOCARRO',
            'fecha_compra': '2025-05-10',
            'fecha_activacion': '2025-05-10',
            'duracion': '360',
            'valor_compra': '15000000',
            'depreciacion_inicial': '0',
            'activo_grupo.id': self.activo_grupo.pk,
            'metodo_depreciacion.id': self.metodo.pk,
            'cuenta_gasto.id': self.cuenta_gasto.pk,
            'cuenta_depreciacion.id': self.cuenta_depreciacion.pk,
            'centro_costo.id': self.centro_costo.pk,
        }
        fila.update(overrides)
        return fila

    # --------------------------------------------------------- el cálculo ----

    def test_la_cuota_es_el_valor_de_compra_repartido_en_los_meses(self):
        activo = ConActivo(valor_compra=Decimal('2499000'), duracion=60)

        activo.calcular_depreciacion()

        self.assertEqual(activo.depreciacion_periodo, Decimal('41650.000000'))

    def test_el_saldo_descuenta_lo_que_ya_venia_depreciado(self):
        activo = ConActivo(
            valor_compra=Decimal('3764168'), duracion=60,
            depreciacion_inicial=Decimal('2896318'),
        )

        activo.calcular_depreciacion()

        self.assertEqual(activo.depreciacion_saldo, Decimal('867850'))

    def test_el_saldo_no_le_devuelve_al_activo_lo_ya_depreciado(self):
        """Editar un activo no puede resucitarle el saldo que ya se gastó."""
        activo = ConActivo(
            valor_compra=Decimal('1000000'), duracion=10,
            depreciacion_inicial=Decimal('100000'),
            depreciacion_acumulada=Decimal('300000'),
        )

        activo.calcular_depreciacion()

        self.assertEqual(activo.depreciacion_saldo, Decimal('600000'))

    def test_un_activo_sin_duracion_no_deprecia(self):
        for duracion in (None, 0):
            with self.subTest(duracion=duracion):
                activo = ConActivo(valor_compra=Decimal('15000000'), duracion=duracion)

                activo.calcular_depreciacion()

                self.assertEqual(activo.depreciacion_periodo, Decimal('0'))

    # ------------------------------------------------------ POST y PATCH ----

    def test_al_crear_el_activo_queda_con_cuota_y_saldo(self):
        serializer = ConActivoSerializer(data=self._datos())
        self.assertTrue(serializer.is_valid(), serializer.errors)

        activo = serializer.save()

        self.assertEqual(activo.depreciacion_periodo, Decimal('41666.666667'))
        self.assertEqual(activo.depreciacion_saldo, Decimal('15000000'))

    def test_al_editar_la_duracion_se_recalcula_la_cuota(self):
        serializer = ConActivoSerializer(data=self._datos())
        serializer.is_valid(raise_exception=True)
        activo = serializer.save()

        serializer = ConActivoSerializer(activo, data={'duracion': 60}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        activo = serializer.save()

        self.assertEqual(activo.depreciacion_periodo, Decimal('250000.000000'))

    def test_una_edicion_que_no_toca_la_plata_deja_la_cuota_igual(self):
        serializer = ConActivoSerializer(data=self._datos())
        serializer.is_valid(raise_exception=True)
        activo = serializer.save()

        serializer = ConActivoSerializer(activo, data={'nombre': 'MOTOCARRO 2'}, partial=True)
        serializer.is_valid(raise_exception=True)
        activo = serializer.save()

        self.assertEqual(activo.nombre, 'MOTOCARRO 2')
        self.assertEqual(activo.depreciacion_periodo, Decimal('41666.666667'))
        self.assertEqual(activo.depreciacion_saldo, Decimal('15000000'))

    def test_la_cuota_y_el_saldo_no_se_pueden_mandar_por_la_api(self):
        """Son derivados: lo que mande el front se ignora."""
        serializer = ConActivoSerializer(data=self._datos(
            depreciacion_periodo='999', depreciacion_saldo='999',
        ))
        serializer.is_valid(raise_exception=True)

        activo = serializer.save()

        self.assertEqual(activo.depreciacion_periodo, Decimal('41666.666667'))
        self.assertEqual(activo.depreciacion_saldo, Decimal('15000000'))

    # ------------------------------------------------------- importación ----

    def test_el_importador_calcula_la_cuota_y_el_saldo(self):
        creados, errores = ConActivoImportarSerializer().procesar_lote([(2, self._fila(
            duracion='60', valor_compra='3764168', depreciacion_inicial='2896318',
        ))])

        self.assertEqual(errores, [])
        self.assertEqual(creados, 1)
        activo = ConActivo.objects.get()
        self.assertEqual(activo.depreciacion_periodo, Decimal('62736.133333'))
        self.assertEqual(activo.depreciacion_saldo, Decimal('867850'))

    def test_el_importador_trae_la_fecha_de_baja(self):
        creados, errores = ConActivoImportarSerializer().procesar_lote([
            (2, self._fila(fecha_baja='2026-03-31')),
        ])

        self.assertEqual(errores, [])
        self.assertEqual(creados, 1)
        self.assertEqual(ConActivo.objects.get().fecha_baja, date(2026, 3, 31))

    def test_la_fecha_de_baja_es_opcional(self):
        creados, errores = ConActivoImportarSerializer().procesar_lote([(2, self._fila())])

        self.assertEqual(errores, [])
        self.assertEqual(creados, 1)
        self.assertIsNone(ConActivo.objects.get().fecha_baja)

    def test_una_fecha_de_baja_con_formato_malo_da_error(self):
        creados, errores = ConActivoImportarSerializer().procesar_lote([
            (2, self._fila(fecha_baja='31 de marzo')),
        ])

        self.assertEqual(creados, 0)
        self.assertEqual(errores[0]['fila'], 2)
        self.assertIn('Fecha baja', errores[0]['mensaje'])

    def test_el_activo_importado_entra_al_cargue_de_depreciacion(self):
        """La prueba de punta a punta de lo que estaba fallando."""
        ConActivoImportarSerializer().procesar_lote([(2, self._fila(duracion='60'))])
        documento_tipo = GenDocumentoTipo.objects.create(
            pk=depreciacion.DOCUMENTO_TIPO_DEPRECIACION, nombre='DEPRECIACION',
        )
        documento = GenDocumento.objects.create(
            documento_tipo=documento_tipo, fecha=date(2026, 9, 1),
        )

        depreciacion.cargar_activos(documento.pk)

        detalle = documento.documentos_detalles_documento_rel.get()
        self.assertEqual(detalle.precio, Decimal('250000.000000'))
        documento.refresh_from_db()
        self.assertEqual(documento.total, Decimal('250000.000000'))
