"""
Los informes agregados sobre ConMovimiento (balances, auxiliares, bases y
certificado de retención) y los parámetros que comparten todos los informes de
contabilidad. Las rutas y los permisos están en `contabilidad/views/informe.py`.
"""
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ParseError, UnsupportedMediaType, ValidationError
from rest_framework.response import Response

from contabilidad.formatos import FormatoCertificadoRetencion
from contabilidad.serializers import (
    ConMovimientoInformeBaseAuxiliarContactoSerializer,
    ConMovimientoInformeBaseAuxiliarCuentaSerializer,
    ConMovimientoInformeBaseAuxiliarGeneralSerializer,
    ConMovimientoInformeBaseBalanceContactoSerializer,
    ConMovimientoInformeBaseBalanceSerializer,
    ConMovimientoInformeBaseBalanceTotalesSerializer,
    ConMovimientoInformeBaseBasesSerializer,
    ConMovimientoInformeBaseBasesTotalesSerializer,
    ConMovimientoInformeBaseCertificadoSerializer,
    ConMovimientoInformeBaseCertificadoTotalesSerializer,
)
from contabilidad.servicios import balance, balance_excel
from general.models import GenConfiguracion
from utilidades.filtros import aplicar_filtros

# Registro de informes sobre ConMovimiento.
# A diferencia de los informes de `general`, que filtran filas y declaran su
# invariante con un `Q`, acá cada informe se declara entero y no se programa.
# Hay dos familias y `detalle` las separa:
#
#   jerárquicos (detalle != None): `agrupar` da el agregado por cuenta que se
#       filtra en el WHERE, `movimiento` la segunda consulta cuando el detalle
#       la pide, y `balance.jerarquizar` arma la jerarquía. La aritmética y el
#       orden son los mismos para los cinco.
#   planos (detalle = None): `agrupar` da la única consulta y `filas` la
#       convierte en las filas del informe. No hay plan de cuentas que recorrer.
#
# `excel` es la forma de la tabla, que no se puede delegar en
# `ExportarExcelMixin` porque lleva bloque de título, y `totales` el serializer
# que además declara qué suma `totales/`.
INFORMES = {
    'balance_prueba': {
        'agrupar': balance.balance_prueba,
        'movimiento': None,
        'detalle': balance.SIN_DETALLE,
        'filas': None,
        'serializer': ConMovimientoInformeBaseBalanceSerializer,
        'totales': ConMovimientoInformeBaseBalanceTotalesSerializer,
        'excel': balance_excel.BALANCE,
    },
    'balance_prueba_contacto': {
        'agrupar': balance.balance_prueba_contacto,
        'movimiento': None,
        'detalle': balance.POR_TERCERO,
        'filas': None,
        'serializer': ConMovimientoInformeBaseBalanceContactoSerializer,
        'totales': ConMovimientoInformeBaseBalanceTotalesSerializer,
        'excel': balance_excel.BALANCE_CONTACTO,
    },
    'auxiliar_cuenta': {
        'agrupar': balance.balance_prueba,
        'movimiento': balance.movimientos,
        'detalle': balance.POR_MOVIMIENTO,
        'filas': None,
        'serializer': ConMovimientoInformeBaseAuxiliarCuentaSerializer,
        'totales': ConMovimientoInformeBaseBalanceTotalesSerializer,
        'excel': balance_excel.AUXILIAR_CUENTA,
    },
    'auxiliar_contacto': {
        'agrupar': balance.balance_prueba_contacto,
        'movimiento': balance.movimientos,
        'detalle': balance.POR_TERCERO_ANIDADO,
        'filas': None,
        'serializer': ConMovimientoInformeBaseAuxiliarContactoSerializer,
        'totales': ConMovimientoInformeBaseBalanceTotalesSerializer,
        'excel': balance_excel.AUXILIAR_CONTACTO,
    },
    'auxiliar_general': {
        'agrupar': balance.balance_prueba_contacto,
        'movimiento': balance.movimientos,
        'detalle': balance.POR_TERCERO_Y_MOVIMIENTO,
        'filas': None,
        'serializer': ConMovimientoInformeBaseAuxiliarGeneralSerializer,
        'totales': ConMovimientoInformeBaseBalanceTotalesSerializer,
        'excel': balance_excel.AUXILIAR_GENERAL,
    },
    'bases': {
        'agrupar': balance.movimientos_con_base,
        'movimiento': None,
        'detalle': None,
        'filas': balance.filas_movimiento,
        'serializer': ConMovimientoInformeBaseBasesSerializer,
        'totales': ConMovimientoInformeBaseBasesTotalesSerializer,
        'excel': balance_excel.BASES,
    },
    'certificado_retencion': {
        'agrupar': balance.certificado_retencion,
        'movimiento': None,
        'detalle': None,
        'filas': balance.filas_certificado,
        'serializer': ConMovimientoInformeBaseCertificadoSerializer,
        'totales': ConMovimientoInformeBaseCertificadoTotalesSerializer,
        'excel': balance_excel.CERTIFICADO_RETENCION,
        # Único informe con salida en PDF: el certificado es un documento que se
        # entrega al tercero, no una tabla que se consulta. Los demás informes no
        # declaran `pdf` y la acción los rechaza.
        'pdf': FormatoCertificadoRetencion,
    },
}

class InformeParametrosMixin:
    """
    Lectura de los parámetros que comparten los informes de contabilidad
    (`/contabilidad/informe/`): cada valor se busca en el body y, si no está, en
    el query string; el rango es obligatorio y los informes salen por código de
    cuenta, sin `ordenamientos`.
    """

    def _parametro(self, clave):
        request = getattr(self, 'request', None)
        if request is None:
            return None
        try:
            valor = request.data.get(clave)
        except (ParseError, UnsupportedMediaType, AttributeError):  # body mal formado o que no es un objeto
            valor = None
        # Comparar contra None y no por verdad: `solo_con_saldo: false` en el body
        # es un valor, no una ausencia, y con `or` se perdería.
        if valor is None:
            valor = request.query_params.get(clave)
        return valor

    def _fecha(self, clave):
        valor = self._parametro(clave)
        if not valor:
            raise ValidationError({clave: 'Este campo es requerido.'})
        try:
            return serializers.DateField().to_internal_value(valor)
        except ValidationError as error:
            raise ValidationError({clave: error.detail})

    def _rango(self):
        if getattr(self, 'swagger_fake_view', False):
            hoy = timezone.localdate()
            return hoy, hoy

        desde = self._fecha('fecha_desde')
        hasta = self._fecha('fecha_hasta')
        if desde > hasta:
            raise ValidationError({'fecha_desde': 'No puede ser posterior a `fecha_hasta`.'})
        return desde, hasta

    def _rechazar_ordenamientos(self, request):
        try:
            ordenamientos = request.data.get('ordenamientos')
        except (ParseError, UnsupportedMediaType, AttributeError):  # body mal formado o que no es un objeto
            ordenamientos = None
        if ordenamientos:
            raise ValidationError({
                'ordenamientos': 'Este informe no acepta ordenamientos; sale por código de cuenta.',
            })

    @staticmethod
    def _empresa():
        """Razón social para el encabezado del Excel; vacía si el tenant no la configuró."""
        configuracion = GenConfiguracion.objects.first()
        return configuracion.gen_empresa_razon_social if configuracion else ''

    def _opcion(self, clave, opciones, defecto):
        valor = self._parametro(clave) or defecto
        if valor not in opciones:
            raise ValidationError({clave: f'"{valor}" no es válido. Opciones: {list(opciones)}.'})
        return valor

    def _filtrar_estado(self, queryset):
        """Los `filtros` del body sobre el agregado de un estado financiero."""
        return aplicar_filtros(queryset, self.request.data.get('filtros') or [], balance.CAMPOS_FILTRABLES)


class InformeBaseMixin:
    """
    Los siete informes de `INFORMES`, cada uno en su ruta.

    Cinco son jerárquicos: el mismo esqueleto —el plan de cuentas con el
    movimiento de un rango— con más o menos detalle colgando de cada auxiliar.

        balance_prueba            nada
        balance_prueba_contacto   una fila TERCERO por contacto
        auxiliar_cuenta           una fila MOVIMIENTO por asiento del rango
        auxiliar_contacto         cada TERCERO seguido de sus MOVIMIENTO
        auxiliar_general          los TERCERO y después todos los MOVIMIENTO,
                                  con comprobante, número y fecha

    Los otros dos son planos: no recorren el plan de cuentas sino lo que pasó
    en el rango, así que no tienen jerarquía, subtotales ni `solo_con_saldo`.

        bases                     los asientos sobre cuentas que exigen base
        certificado_retencion     lo retenido a cada tercero, por cuenta

    Cada auxiliar del plan viene precedido por las filas de subtotal de su clase,
    grupo y cuenta, y el campo `tipo` dice qué es cada fila. `totales/` suma solo
    las de tipo `AUXILIAR`: tanto los subtotales como el detalle están hechos de
    ellas, así que sumarlo todo multiplicaría el balance.

    Los `filtros` se aplican antes de agrupar y sobre las dos consultas, así que
    acotan por igual el saldo anterior, el movimiento del rango y el detalle.

    Los asientos de cierre entran al saldo anterior pero no a las columnas del
    rango ni al detalle: cancelan las cuentas de resultado contra el ejercicio, y
    contarlos como movimiento del periodo duplicaría el resultado del año en la
    columna de diciembre. Los dos informes planos sí los traen.

    El informe sale siempre ordenado por código de cuenta y no acepta
    `ordenamientos`: dentro de una cuenta el orden lo fija el informe —los
    terceros por contacto, los movimientos por fecha y número— y reordenar por
    encima despegaría el detalle de su cuenta.
    """

    def _solo_con_saldo(self):
        valor = self._parametro('solo_con_saldo')
        if valor is None or valor == '':
            return False
        try:
            return serializers.BooleanField().to_internal_value(valor)
        except ValidationError as error:
            raise ValidationError({'solo_con_saldo': error.detail})

    def _base_filas(self, request, clave):
        """
        Filas jerarquizadas del informe. Es lo que sirven la lista, el Excel, los
        totales y el PDF, para que ninguno pueda entregar un número distinto.
        """
        self._rechazar_ordenamientos(request)
        informe = INFORMES[clave]
        filtros = request.data.get('filtros') or []
        campos_filtrables = getattr(informe['serializer'], 'campos_filtrables', set())
        desde, hasta = self._rango()

        agrupado = aplicar_filtros(informe['agrupar'](desde, hasta), filtros, campos_filtrables)

        detalle = informe['detalle']
        if detalle is None:
            return informe['filas'](agrupado)

        # Los mismos filtros van a las dos consultas: si solo acotaran el
        # agregado, el auxiliar mostraría un total filtrado con un detalle que no
        # lo explica.
        movimiento = ()
        if informe['movimiento'] is not None:
            movimiento = aplicar_filtros(informe['movimiento'](desde, hasta), filtros, campos_filtrables)
        return balance.jerarquizar(agrupado, movimiento, detalle, self._solo_con_saldo())

    def _base_responder(self, request, clave, excel):
        """La página JSON del informe o, con `excel`, su .xlsx con bloque de título."""
        filas = self._base_filas(request, clave)
        if not excel:
            pagina = self.paginate_queryset(filas)
            return self.get_paginated_response(INFORMES[clave]['serializer'](pagina, many=True).data)
        desde, hasta = self._rango()
        contenido, nombre = balance_excel.excel(INFORMES[clave]['excel'], filas, self._empresa(), desde, hasta)
        response = HttpResponse(
            contenido, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = f'attachment; filename="{nombre}"'
        return response

    def _base_totales(self, request, clave):
        serializer = INFORMES[clave]['totales']
        totales = balance.totalizar(self._base_filas(request, clave), serializer.tipo_fila, serializer.columnas)
        return Response(serializer(totales).data)

    def _base_pdf(self, request, clave):
        desde, hasta = self._rango()
        contenido, nombre = INFORMES[clave]['pdf'](
            self._base_filas(request, clave), self._configuracion(), desde, hasta,
        ).pdf()
        response = HttpResponse(contenido, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{nombre}"'
        return response

    @staticmethod
    def _configuracion():
        """La configuración del tenant, de donde salen los datos del agente retenedor."""
        return (
            GenConfiguracion.objects
            .select_related('gen_empresa_ciudad__estado')
            .first()
        )
