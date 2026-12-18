from decimal import Decimal, InvalidOperation

from rest_framework import serializers

from humano.models import HumAdicional, HumConcepto, HumContrato, HumProgramacion, HumProgramacionDetalle
from humano.models.programacion_detalle import MENSAJE_PROGRAMACION_CERRADA


class HumAdicionalImportarSerializer(serializers.Serializer):
    """
    Define la estructura del Excel de importación de adicionales y la lógica de
    creación bulk.

    Es consumido por `ImportarExcelMixin`, construido por el ViewSet con lo que
    manda el front (ver `HumAdicionalViewSet.importar`): o son adicionales libres
    (`permanente=True`, sin programación) o son de una programación
    (`permanente=False`). El modo vale para todo el archivo y no viaja en el
    Excel: un adicional no permanente sin programación nunca lo recoge la
    liquidación, y uno permanente por error se paga en todas las nóminas.

    El empleado se indica por su número de identificación, por el id del
    contrato o por los dos (ver `_contrato_de_fila`): el id del contrato casi
    nunca está a mano, pero es lo único que desempata a quien tiene más de un
    contrato.

    Contrato esperado por el mixin:
        model:                clase del modelo
        campos_excel:         tuple[tuple[campo, encabezado], ...]
        campos_requeridos:    set[str]
        procesar_lote(filas)  -> (creados: int, errores: list[{fila, mensaje}])
    """

    model = HumAdicional
    nombre_archivo = 'adicionales'

    campos_excel = (
        ('contrato.contacto.numero_identificacion', 'Empleado'),
        ('contrato.id', 'Contrato'),
        ('concepto.id', 'Concepto'),
        ('valor', 'Valor'),
        ('horas', 'Horas'),
        ('aplica_dia_laborado', 'Aplica día laborado'),
        ('detalle', 'Detalle'),
    )
    # Empleado o Contrato es obligatorio, pero no cada uno: se exige en `_contrato_de_fila`.
    campos_requeridos = {'concepto.id'}
    valores_ejemplo = {
        'contrato.contacto.numero_identificacion': ('1234567890', '9876543210'),
        'contrato.id': (None, None),
    }

    LIMITE_ERRORES = 100
    BATCH_BULK_CREATE = 500

    def __init__(self, *, permanente, programacion=None, **kwargs):
        super().__init__(**kwargs)
        self.permanente = permanente
        self.programacion = programacion

    def procesar_lote(self, filas_validas):
        if not filas_validas:
            return 0, []

        programacion = None
        if self.programacion is not None:
            # Se relee bloqueada: entre validarla en el ViewSet y llegar acá pudo
            # generarse en otra petición.
            try:
                programacion = HumProgramacion.objects.select_for_update().get(pk=self.programacion.pk)
            except HumProgramacion.DoesNotExist:
                return 0, [{'mensaje': 'La programación ya no existe.'}]
            if programacion.estado_generado or programacion.estado_aprobado:
                return 0, [{'mensaje': MENSAJE_PROGRAMACION_CERRADA}]

        mapa_contrato = self._mapa_fk(filas_validas, 'contrato.id', HumContrato, 'contacto')
        contratos_identificacion = self._contratos_por_identificacion(filas_validas, programacion)
        mapa_concepto = self._mapa_fk(filas_validas, 'concepto.id', HumConcepto)

        errores = []
        nuevos = []

        for idx, datos in filas_validas:
            try:
                contrato = self._contrato_de_fila(datos, mapa_contrato, contratos_identificacion)
                concepto = self._fk_obligatorio(datos.get('concepto.id'), mapa_concepto, 'Concepto')
                nuevos.append(HumAdicional(
                    valor=self._decimal(datos.get('valor'), 'Valor'),
                    horas=self._decimal(datos.get('horas'), 'Horas'),
                    aplica_dia_laborado=self._si_no(datos.get('aplica_dia_laborado')),
                    permanente=self.permanente,
                    detalle=self._texto_o_none(datos.get('detalle')),
                    programacion=programacion,
                    contrato=contrato,
                    concepto=concepto,
                ))
            except Exception as e:  # noqa: BLE001 — el error de la fila se reporta al usuario
                errores.append({'fila': idx, 'mensaje': str(e)})
                if len(errores) >= self.LIMITE_ERRORES:
                    break

        if errores:
            return 0, errores

        if nuevos:
            HumAdicional.objects.bulk_create(nuevos, batch_size=self.BATCH_BULK_CREATE)
        return len(nuevos), []

    # ---- contrato ----

    def _contratos_por_identificacion(self, filas_validas, programacion):
        """
        `{numero_identificacion: [contratos]}` de las identificaciones del archivo.

        En una programación, los contratos que están en ella: así el adicional va
        al contrato que esa nómina paga aunque la persona tenga otro vigente en
        otro grupo. Sin programación, los vigentes.
        """
        identificaciones = {
            ident for _, datos in filas_validas
            if (ident := self._identificacion(datos.get('contrato.contacto.numero_identificacion')))
        }
        if not identificaciones:
            return {}
        if programacion is not None:
            contratos = HumContrato.objects.filter(
                id__in=HumProgramacionDetalle.objects.filter(programacion=programacion).values('contrato_id'),
            )
        else:
            contratos = HumContrato.objects.filter(estado_terminado=False)
        mapa = {}
        for contrato in contratos.filter(
            contacto__numero_identificacion__in=identificaciones,
        ).select_related('contacto').order_by('id'):
            mapa.setdefault(contrato.contacto.numero_identificacion, []).append(contrato)
        return mapa

    def _contrato_de_fila(self, datos, mapa_contrato, contratos_identificacion):
        identificacion = self._identificacion(datos.get('contrato.contacto.numero_identificacion'))
        contrato = self._fk_opcional(datos.get('contrato.id'), mapa_contrato, 'Contrato')

        if contrato is not None:
            # Las dos columnas: un dígito mal puesto en cualquiera de ellas no
            # puede pasarle el adicional a otra persona.
            if identificacion is not None and contrato.contacto.numero_identificacion != identificacion:
                raise ValueError(
                    f'El contrato {contrato.id} no es del empleado con identificación {identificacion}'
                )
            return contrato

        if identificacion is None:
            raise ValueError('Debe indicar el empleado (número de identificación) o el contrato')

        donde = 'en la programación' if self.programacion is not None else 'vigente'
        candidatos = contratos_identificacion.get(identificacion, [])
        if not candidatos:
            raise ValueError(f'El empleado con identificación {identificacion} no tiene contrato {donde}')
        if len(candidatos) > 1:
            ids = ', '.join(str(c.id) for c in candidatos)
            raise ValueError(
                f'El empleado con identificación {identificacion} tiene {len(candidatos)} contratos '
                f'{donde} ({ids}): indique la columna Contrato'
            )
        return candidatos[0]

    @staticmethod
    def _identificacion(valor):
        # Excel entrega como número una identificación escrita sin formato de texto.
        if isinstance(valor, float) and valor.is_integer():
            valor = int(valor)
        if valor is None or str(valor).strip() == '':
            return None
        return str(valor).strip()

    # ---- helpers ----

    def _mapa_fk(self, filas_validas, campo, modelo, *select_related):
        ids = self._ids_int(filas_validas, campo)
        if not ids:
            return {}
        return {o.id: o for o in modelo.objects.filter(id__in=ids).select_related(*select_related)}

    @staticmethod
    def _ids_int(filas_validas, campo):
        ids = set()
        for _, datos in filas_validas:
            valor = datos.get(campo)
            if valor in (None, ''):
                continue
            try:
                ids.add(int(valor))
            except (TypeError, ValueError):
                pass
        return ids

    @staticmethod
    def _fk_opcional(valor, mapa, etiqueta):
        if valor in (None, ''):
            return None
        try:
            pk = int(valor)
        except (TypeError, ValueError):
            raise ValueError(f'{etiqueta} debe ser un número (PK), recibido: "{valor}"')
        obj = mapa.get(pk)
        if obj is None:
            raise ValueError(f'{etiqueta} con id={pk} no existe')
        return obj

    def _fk_obligatorio(self, valor, mapa, etiqueta):
        obj = self._fk_opcional(valor, mapa, etiqueta)
        if obj is None:
            raise ValueError(f'{etiqueta} es obligatorio')
        return obj

    @staticmethod
    def _texto_o_none(v):
        if v is None or str(v).strip() == '':
            return None
        return str(v).strip()

    @staticmethod
    def _decimal(v, etiqueta, defecto=Decimal('0')):
        if v is None or str(v).strip() == '':
            return defecto
        try:
            return Decimal(str(v).strip())
        except (InvalidOperation, ValueError):
            raise ValueError(f'{etiqueta} debe ser un número, recibido: "{v}"')

    @staticmethod
    def _si_no(v, defecto=False):
        if v is None or v == '':
            return defecto
        return str(v).strip().lower() in ('sí', 'si', 'true', '1', 'yes', 'verdadero')
