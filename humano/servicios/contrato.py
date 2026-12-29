from datetime import timedelta

from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from humano.models import HumContrato, HumNovedad
from humano.servicios.nomina import NOVEDAD_TIPO_VACACION
from humano.servicios.vacacion import recalcular_periodos

# Fechas de control: hasta cuándo está pagada cada cosa. Las mueven los procesos
# (aprobar la nómina, la prima, las vacaciones…) y a mano solo
# `actualizar_fechas_ultimo_pago`, nunca el editar del contrato.
FECHAS_ULTIMO_PAGO = {
    'fecha_ultimo_pago': 'nómina',
    'fecha_ultimo_pago_prima': 'prima',
    'fecha_ultimo_pago_cesantia': 'cesantías',
    'fecha_ultimo_pago_vacacion': 'vacaciones',
}


class ContratoError(ValueError):
    """Un motivo por el que el contrato no puede hacer lo que se pidió; va como `detail`."""

    def __init__(self, detail):
        self.detail = detail
        super().__init__(detail)


def actualizar_fechas_ultimo_pago(contrato, fechas):
    """
    Corrige las fechas de último pago del contrato, también si está terminado.
    `fechas` lleva solo las que cambian; `None` la deja sin pago previo.

    Ninguna puede ser anterior al día previo al inicio del contrato: la
    liquidación contaría días que no trabajó. No recalcula la liquidación: si ya
    existe, hay que reliquidarla.
    """
    with transaction.atomic():
        contrato = HumContrato.objects.select_for_update().get(pk=contrato.pk)
        minima = contrato.fecha_desde - timedelta(days=1)
        for campo, fecha in fechas.items():
            if fecha is not None and fecha < minima:
                raise ContratoError(
                    f'La fecha de último pago de {FECHAS_ULTIMO_PAGO[campo]} no puede ser '
                    f'anterior a {minima}, el día previo al inicio del contrato.'
                )

        cambios = dict(fechas)
        if 'fecha_ultimo_pago_vacacion' in cambios:
            # Sin vacaciones previas el corte es el día anterior al inicio, como al crear.
            cambios['fecha_ultimo_pago_vacacion'] = cambios['fecha_ultimo_pago_vacacion'] or minima
        cambios = {campo: fecha for campo, fecha in cambios.items() if getattr(contrato, campo) != fecha}
        if not cambios:
            return contrato

        # Con vacaciones aprobadas, la fecha la mueve `aprobar_vacacion`: cambiarla
        # a mano dejaría el contrato fuera de lo aprobado.
        if 'fecha_ultimo_pago_vacacion' in cambios and HumNovedad.objects.filter(
            contrato=contrato, novedad_tipo_id=NOVEDAD_TIPO_VACACION, estado_aprobado=True,
        ).exists():
            raise ContratoError(
                'El contrato tiene vacaciones aprobadas: la fecha de último pago de vacaciones no se puede cambiar.'
            )

        for campo, fecha in cambios.items():
            setattr(contrato, campo, fecha)
        contrato.save(update_fields=list(cambios))
        if 'fecha_ultimo_pago_vacacion' in cambios:
            # Corregir el corte corre el periodo de todas las vacaciones del contrato.
            recalcular_periodos({contrato.pk})
    return contrato


def resumen(hoy=None):
    """
    Cantidades de la tarjeta de inicio de humano, en un solo `aggregate`.

    Activo es lo que no está terminado (`estado_terminado`), no lo que tiene
    `fecha_hasta` futura: en un indefinido esa fecha no marca el fin del contrato.
    Activos y terminados suman el total.

    Del mes de `hoy`: ingreso es un contrato que empieza en el mes (terminado o
    no), y retiro uno terminado cuya `fecha_hasta` cae en el mes, que es donde
    `terminar_contrato` guarda la fecha de terminación.
    """
    hoy = hoy or timezone.localdate()
    ingresa_en_el_mes = Q(fecha_desde__year=hoy.year, fecha_desde__month=hoy.month)
    termina_en_el_mes = Q(fecha_hasta__year=hoy.year, fecha_hasta__month=hoy.month)

    agregados = HumContrato.objects.aggregate(
        contratos=Count('id'),
        contratos_activos=Count('id', filter=Q(estado_terminado=False)),
        contratos_terminados=Count('id', filter=Q(estado_terminado=True)),
        ingresos_mes=Count('id', filter=ingresa_en_el_mes),
        retiros_mes=Count('id', filter=termina_en_el_mes & Q(estado_terminado=True)),
    )
    return {'fecha': hoy, **agregados}
