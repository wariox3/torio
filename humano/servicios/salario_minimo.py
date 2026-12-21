"""
Actualización masiva del salario mínimo.

El mínimo vive en la configuración (`hum_salario_minimo`), pero cada contrato
guarda su propio salario: subir el primero no toca los segundos. Este proceso
cambia los dos juntos. El auxilio de transporte solo está en la configuración (el
contrato dice si aplica), así que basta con cambiarlo ahí.

Suben los contratos sin terminar con un salario menor al nuevo mínimo, y no los
que ganaban exactamente el anterior: así entran también los que quedan por debajo
del nuevo y los rezagados de otros años. Un contrato de medio tiempo guarda el
salario del tiempo completo (la nómina le reduce las horas), y entra igual.

No hay historial de salarios: lo que falte por generar del año que cierra tomará
el salario nuevo.
"""
from django.db import transaction

from general.models import GenConfiguracion
from general.signals import _crear_log
from humano.models import HumContrato
from humano.servicios.novedad import CONTRATO_TIPOS_BASE_MINIMO


class SalarioMinimoError(ValueError):
    """Un motivo para no actualizar; va como `detail`."""

    def __init__(self, detail):
        self.detail = detail
        super().__init__(detail)


def _contratos(**filtros):
    """Los sin terminar, menos aprendices y practicantes: su pago puede tener otra regla."""
    return HumContrato.objects.filter(estado_terminado=False, **filtros).exclude(
        contrato_tipo_id__in=CONTRATO_TIPOS_BASE_MINIMO,
    ).order_by('id')


def _exigir_configuracion(configuracion):
    if configuracion is None:
        raise SalarioMinimoError('Falta la configuración general de la empresa.')


def _validar(configuracion, salario_minimo):
    _exigir_configuracion(configuracion)
    if salario_minimo < configuracion.hum_salario_minimo:
        raise SalarioMinimoError(
            f'El salario mínimo no puede ser menor al configurado ({configuracion.hum_salario_minimo:,.0f}).'
        )


def previsualizar():
    """
    Los valores configurados y cuántos contratos sin terminar ganan el mínimo actual
    o menos. No es exactamente lo que sube `aplicar`, que además alcanza a los que
    ganan entre el mínimo actual y el nuevo.
    """
    configuracion = GenConfiguracion.objects.filter(pk=1).first()
    _exigir_configuracion(configuracion)
    return {
        'salario_minimo_actual': configuracion.hum_salario_minimo,
        'auxilio_transporte_actual': configuracion.hum_auxilio_transporte,
        'contratos': _contratos(salario__lte=configuracion.hum_salario_minimo).count(),
    }


def aplicar(salario_minimo, auxilio_transporte):
    """
    Actualiza la configuración y sube al nuevo mínimo los contratos que ganan menos.
    Todo o nada. Devuelve cuántos contratos actualizó.

    Cada contrato deja su registro en `gen_log` con el salario anterior y el nuevo:
    no queda en ninguna otra parte.
    """
    with transaction.atomic():
        configuracion = GenConfiguracion.objects.select_for_update().filter(pk=1).first()
        _validar(configuracion, salario_minimo)

        contratos = list(_contratos(salario__lt=salario_minimo).select_for_update())

        configuracion.hum_salario_minimo = salario_minimo
        configuracion.hum_auxilio_transporte = auxilio_transporte
        configuracion.save(update_fields=['hum_salario_minimo', 'hum_auxilio_transporte'])

        anteriores = {contrato.pk: contrato.salario for contrato in contratos}
        for contrato in contratos:
            contrato.salario = salario_minimo
        HumContrato.objects.bulk_update(contratos, ['salario'], batch_size=500)
        for contrato in contratos:
            _crear_log(accion_codigo='actualizar', instance=contrato, datos={
                'proceso': 'actualizar_salario_minimo',
                'salario_anterior': anteriores[contrato.pk],
                'salario_nuevo': salario_minimo,
            })
    return len(contratos)
