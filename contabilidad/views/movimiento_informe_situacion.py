"""
El estado de situación financiera, en sus dos presentaciones. La ruta y el
permiso están en `contabilidad/views/informe.py` (`estado-situacion-financiera/`).
"""
from django.http import HttpResponse
from rest_framework.response import Response

from contabilidad.formatos import FormatoSituacionFinanciera
from contabilidad.serializers import (
    ConMovimientoInformeBaseEstadoSerializer,
    ConMovimientoInformeSituacionFormalSerializer,
)
from contabilidad.servicios import balance, balance_excel
from contabilidad.servicios import situacion_financiera as sf
from utilidades.formatos.empresa import configuracion_actual, datos_empresa

_EXCEL = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


class SituacionFinancieraMixin:
    """
    Estado de situación financiera, en sus dos presentaciones (`formal` en el body).

        formal=false  una fila por cuenta que movió en el rango, sin acotar la
                      clase (`balance.estado_situacion_financiera`), tal como sale
                      de itrio. Pide `fecha_desde` y `fecha_hasta`.
        formal=true   el estado presentado (`servicios.situacion_financiera`):
                      saldos acumulados a la fecha de corte (`fecha_hasta`), en
                      secciones de activo, pasivo y patrimonio con su parte
                      corriente y no corriente, el resultado del ejercicio dentro
                      del patrimonio y un corte anterior para comparar
                      (`comparar`). `nivel` elige el detalle: cuenta o grupo.

    No pagina: la base responde un arreglo de filas y el formal un objeto con
    `encabezado` (empresa, cortes, totales, cuadre y razones) y `filas`. Los
    `filtros` se aplican antes de agrupar; en el formal, por igual a los dos
    cortes. Un filtro puede descuadrar el estado, y `encabezado.actual.cuadrado`
    lo dice. No acepta `ordenamientos`: sale por código de cuenta.
    """

    def _situacion_base(self):
        desde, hasta = self._rango()
        filas = balance.filas_estado(self._filtrar_estado(balance.estado_situacion_financiera(desde, hasta)))
        return filas, desde, hasta

    def _situacion_formal(self):
        """`(filas, encabezado)` del formal."""
        corte = self._fecha('fecha_hasta')
        comparar = self._opcion('comparar', sf.COMPARACIONES, sf.CIERRE_ANTERIOR)
        nivel = self._opcion('nivel', sf.NIVELES, sf.CUENTA)
        anterior = sf.fecha_comparativo(corte, comparar)

        filas, resumen = sf.estado(
            self._filtrar_estado(sf.agrupar(corte)),
            self._filtrar_estado(sf.agrupar(anterior)) if anterior else None,
            nivel,
        )
        empresa = datos_empresa(configuracion_actual())
        return filas, {
            'empresa': empresa['razon_social'],
            'nit': empresa['nit'],
            'fecha_corte': corte,
            'fecha_anterior': anterior,
            'comparar': comparar,
            'nivel': nivel,
            'actual': resumen['actual'],
            'anterior': resumen['anterior'],
        }

    def _situacion_responder(self, request, formal, excel):
        self._rechazar_ordenamientos(request)
        if not formal:
            filas, desde, hasta = self._situacion_base()
            if not excel:
                return Response(ConMovimientoInformeBaseEstadoSerializer(filas, many=True).data)
            contenido, nombre = balance_excel.excel(
                balance_excel.ESTADO_SITUACION_FINANCIERA, filas, self._empresa(), desde, hasta,
            )
        else:
            filas, encabezado = self._situacion_formal()
            if not excel:
                return Response(ConMovimientoInformeSituacionFormalSerializer(
                    {'encabezado': encabezado, 'filas': filas},
                ).data)
            contenido, nombre = balance_excel.excel_situacion_financiera(
                filas, encabezado['empresa'], encabezado['fecha_corte'], encabezado['fecha_anterior'],
            )
        response = HttpResponse(contenido, content_type=_EXCEL)
        response['Content-Disposition'] = f'attachment; filename="{nombre}"'
        return response

    def _situacion_pdf(self, request):
        """Solo el formal: el estado listo para firmar."""
        self._rechazar_ordenamientos(request)
        filas, encabezado = self._situacion_formal()
        contenido, nombre = FormatoSituacionFinanciera(
            filas, configuracion_actual(), encabezado['fecha_corte'], encabezado['fecha_anterior'],
        ).pdf()
        response = HttpResponse(contenido, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{nombre}"'
        return response
