"""
El estado de resultados, en sus dos presentaciones. La ruta y el permiso están en
`contabilidad/views/informe.py` (`estado-resultados/`).
"""
from django.http import HttpResponse
from rest_framework.response import Response

from contabilidad.serializers import (
    ConMovimientoInformeBaseEstadoSerializer,
    ConMovimientoInformeResultadoFormalSerializer,
)
from contabilidad.servicios import balance, balance_excel, estado_resultados
from contabilidad.servicios.tarjeta import anio_anterior

_EXCEL = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


class EstadoResultadosMixin:
    """
    Estado de resultados, en sus dos presentaciones (`formal` en el body).

        formal=false  una fila por cuenta auxiliar de resultado que movió en el
                      rango, sin estructura (`balance.estado_resultados`). Trae
                      los asientos de cierre, como los demás informes planos.
        formal=true   el estado presentado: secciones, subtotales, utilidades y
                      el mismo rango un año antes (`servicios.estado_resultados`).
                      Sin asientos de cierre.

    No pagina: la base responde un arreglo de filas y el formal un objeto con
    `encabezado` y `filas`, las mismas que van al Excel. Los `filtros` se aplican
    antes de agrupar; en el formal, por igual a los dos cortes. No acepta
    `ordenamientos`: sale por código de cuenta.
    """

    def _resultado_base(self, desde, hasta):
        return balance.filas_estado(self._filtrar_estado(balance.estado_resultados(desde, hasta)))

    def _resultado_formal(self, desde, hasta):
        """Las filas del formal y el rango anterior contra el que se comparan."""
        desde_anterior, hasta_anterior = anio_anterior(desde), anio_anterior(hasta)
        filas = estado_resultados.filas(
            self._filtrar_estado(estado_resultados.agrupar(desde, hasta)),
            self._filtrar_estado(estado_resultados.agrupar(desde_anterior, hasta_anterior)),
        )
        return filas, desde_anterior, hasta_anterior

    def _resultado_responder(self, request, formal, excel):
        self._rechazar_ordenamientos(request)
        desde, hasta = self._rango()
        if not formal:
            filas = self._resultado_base(desde, hasta)
            if not excel:
                return Response(ConMovimientoInformeBaseEstadoSerializer(filas, many=True).data)
            contenido, nombre = balance_excel.excel(
                balance_excel.ESTADO_RESULTADOS, filas, self._empresa(), desde, hasta,
            )
        else:
            filas, desde_anterior, hasta_anterior = self._resultado_formal(desde, hasta)
            if not excel:
                return Response(ConMovimientoInformeResultadoFormalSerializer({
                    'encabezado': {
                        'empresa': self._empresa(),
                        'fecha_desde': desde,
                        'fecha_hasta': hasta,
                        'fecha_desde_anterior': desde_anterior,
                        'fecha_hasta_anterior': hasta_anterior,
                    },
                    'filas': filas,
                }).data)
            contenido, nombre = balance_excel.excel_estado_resultados(
                filas, self._empresa(), desde, hasta, desde_anterior, hasta_anterior,
            )
        response = HttpResponse(contenido, content_type=_EXCEL)
        response['Content-Disposition'] = f'attachment; filename="{nombre}"'
        return response
