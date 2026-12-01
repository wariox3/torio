"""
El bloque de datos que va bajo el encabezado de la empresa: qué se imprime y
cuánto suma, en columnas de «etiqueta  valor» dentro de un recuadro.

    DatosEncabezado(
        [Dato('Código', 2), Dato('Desde', desde)],
        [DatoNumero('Devengado', 100), DatoNumero('Total', 90, total=True)],
        fracciones=(0.6, 0.4),
    ).construir()

Cada formato armaba el suyo con párrafos `<b>Etiqueta:</b> valor`: los valores
empezaban donde terminaba cada etiqueta y los números no se podían comparar.
"""
from dataclasses import dataclass
from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import Paragraph, Table, TableStyle

from utilidades.formatos.pagina import anchos

_GRIS_BORDE = colors.HexColor('#d9d9d9')
_GRIS_LINEA = colors.HexColor('#9e9e9e')
_GRIS_ETIQUETA = colors.HexColor('#595959')
_FONDO_TOTAL = colors.HexColor('#f2f2f2')

_TAMANO = 8.5
_RELLENO = 8
# Entre la etiqueta y su valor.
_SEPARACION = 10

_ETIQUETA = ParagraphStyle(
    'dato_etiqueta', fontName='Helvetica', fontSize=_TAMANO, leading=11, textColor=_GRIS_ETIQUETA,
)
_ETIQUETA_TOTAL = ParagraphStyle(
    'dato_etiqueta_total', parent=_ETIQUETA, fontName='Helvetica-Bold', textColor=colors.black,
)
_VALOR = ParagraphStyle('dato_valor', fontName='Helvetica', fontSize=_TAMANO, leading=11)
_NUMERO = ParagraphStyle('dato_numero', parent=_VALOR, alignment=TA_RIGHT)
_NUMERO_TOTAL = ParagraphStyle('dato_numero_total', parent=_NUMERO, fontName='Helvetica-Bold')


@dataclass(frozen=True)
class Dato:
    """Un texto, una fecha o un código: a la izquierda. Sin valor, queda en blanco."""

    etiqueta: str
    valor: Any = None

    total = False
    estilo = _VALOR

    def texto(self):
        return '' if self.valor is None else str(self.valor)


@dataclass(frozen=True)
class DatoNumero(Dato):
    """Una cantidad o un importe: a la derecha. Con `total`, resaltado."""

    decimales: int = 0
    total: bool = False

    @property
    def estilo(self):
        return _NUMERO_TOTAL if self.total else _NUMERO

    def texto(self):
        return f'{self.valor or 0:,.{self.decimales}f}'


class DatosEncabezado:
    """
    Cada argumento es una columna del bloque, de arriba abajo. `fracciones` reparte
    el ancho de la hoja entre ellas; sin él, son iguales. `pie` es un `Dato` a todo
    el ancho bajo las columnas, para un texto largo como un comentario.
    """

    def __init__(self, *columnas, fracciones=None, pie=None):
        if not columnas:
            raise ValueError('Se necesita al menos una columna.')
        if fracciones is None:
            fracciones = (1 / len(columnas),) * len(columnas)
        if len(fracciones) != len(columnas):
            raise ValueError('Se necesita una fracción por columna.')
        self.columnas = columnas
        self.anchos = anchos(*fracciones)
        self.pie = pie

    def construir(self):
        """La tabla: dos columnas —etiqueta y valor— por cada columna del bloque."""
        alto = max(len(columna) for columna in self.columnas)
        filas = [[''] * (2 * len(self.columnas)) for _ in range(alto)]
        medidas = []
        estilo = [
            ('BOX', (0, 0), (-1, -1), 0.6, _GRIS_BORDE),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('LEFTPADDING', (0, 0), (-1, -1), _RELLENO),
            ('RIGHTPADDING', (0, 0), (-1, -1), _RELLENO),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ]
        for indice, (columna, ancho) in enumerate(zip(self.columnas, self.anchos)):
            etiqueta, valor = 2 * indice, 2 * indice + 1
            ancho_etiqueta = self._ancho_etiqueta(columna, ancho)
            medidas += [ancho_etiqueta, ancho - ancho_etiqueta]
            estilo += [
                ('RIGHTPADDING', (etiqueta, 0), (etiqueta, -1), 0),
                ('LEFTPADDING', (valor, 0), (valor, -1), 0),
            ]
            if indice:
                estilo.append(('LINEBEFORE', (etiqueta, 0), (etiqueta, alto - 1), 0.6, _GRIS_BORDE))
            for fila, dato in enumerate(columna):
                filas[fila][etiqueta] = Paragraph(
                    escape(dato.etiqueta), _ETIQUETA_TOTAL if dato.total else _ETIQUETA,
                )
                # Escapado: un nombre con «&» o «<» rompería el párrafo.
                filas[fila][valor] = Paragraph(escape(dato.texto()), dato.estilo)
                if dato.total:
                    estilo += [
                        ('BACKGROUND', (etiqueta, fila), (valor, fila), _FONDO_TOTAL),
                        ('LINEABOVE', (etiqueta, fila), (valor, fila), 0.6, _GRIS_LINEA),
                    ]
        if self.pie is not None:
            etiqueta = f'<font color="{_GRIS_ETIQUETA.hexval()}">{escape(self.pie.etiqueta)}</font>'
            filas.append([
                Paragraph(f'{etiqueta}&nbsp;&nbsp;&nbsp;{escape(self.pie.texto())}', _VALOR),
                *[''] * (2 * len(self.columnas) - 1),
            ])
            estilo += [
                ('SPAN', (0, -1), (-1, -1)),
                ('RIGHTPADDING', (0, -1), (0, -1), _RELLENO),
                ('LINEABOVE', (0, -1), (-1, -1), 0.6, _GRIS_BORDE),
            ]
        tabla = Table(filas, colWidths=medidas)
        tabla.setStyle(TableStyle(estilo))
        return tabla

    @staticmethod
    def _ancho_etiqueta(columna, ancho):
        """El de la etiqueta más larga, para que los valores arranquen alineados."""
        # Se mide en negrita, la más ancha de las dos letras en que puede salir.
        textos = [stringWidth(dato.etiqueta, 'Helvetica-Bold', _TAMANO) for dato in columna]
        # Con tope: una etiqueta larga pasa a otra línea en vez de dejar sin ancho al valor.
        return min(_RELLENO + max(textos, default=0) + _SEPARACION, ancho * 0.6)
