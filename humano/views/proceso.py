"""
Procesos de humano, bajo `/humano/proceso/<proceso>/`. Exige el permiso del proceso
(`GenSeguridadPermiso`), sin permiso de modelo.
"""
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from humano.servicios import credito as credito_servicio
from humano.servicios import salario_minimo as salario_minimo_servicio
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad

PERMISO_VALIDAR_CREDITOS = ('humano', 'P', 'validar_creditos')
PERMISO_ACTUALIZAR_SALARIO_MINIMO = ('humano', 'P', 'actualizar_salario_minimo')


class SalarioMinimoRequestSerializer(serializers.Serializer):
    salario_minimo = serializers.DecimalField(max_digits=20, decimal_places=2, min_value=1)


class SalarioMinimoRespuestaSerializer(serializers.Serializer):
    salario_minimo_actual = serializers.DecimalField(max_digits=20, decimal_places=6)
    auxilio_transporte_actual = serializers.DecimalField(max_digits=20, decimal_places=6)
    contratos = serializers.IntegerField(help_text='Cuántos contratos subirían al nuevo mínimo.')


class SalarioMinimoAplicarRequestSerializer(SalarioMinimoRequestSerializer):
    auxilio_transporte = serializers.DecimalField(max_digits=20, decimal_places=2, min_value=0)
    contrato_ids = serializers.ListField(
        child=serializers.IntegerField(), required=False,
        help_text='Contratos a subir. Sin él, todos menos aprendices y practicantes; vacío, ninguno.',
    )


@extend_schema(tags=['Humano proceso'])
class HumProcesoViewSet(viewsets.ViewSet):
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {
        'validar_creditos': PERMISO_VALIDAR_CREDITOS,
        'actualizar_salario_minimo': PERMISO_ACTUALIZAR_SALARIO_MINIMO,
        'actualizar_salario_minimo_aplicar': PERMISO_ACTUALIZAR_SALARIO_MINIMO,
    }

    @extend_schema(
        summary='Validar los saldos de los créditos',
        description=(
            'Recalcula desde su origen `abono`, `cuota_actual` y `saldo` de todos los '
            'créditos y corrige los que no coinciden con lo guardado; los que cuadran '
            'no se tocan. El abono es la suma de lo descontado por el crédito en '
            'documentos de nómina aprobados y sin anular, `cuota_actual` cuántas veces '
            'se descontó, y el saldo es `total - abono`.\n\n'
            'Responde `{"ejecutado": true, "corregidos": <n>}` cuando el proceso termina.'
        ),
        request=None,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='validar-creditos')
    def validar_creditos(self, request):
        corregidos = credito_servicio.validar()
        return Response({'ejecutado': True, 'corregidos': corregidos}, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Vista previa de la actualización del salario mínimo',
        description=(
            'El salario mínimo y el auxilio de transporte configurados hoy, y cuántos '
            'contratos subirían con el nuevo `salario_minimo`: los sin terminar que ganan '
            'menos, sin aprendices ni practicantes. No guarda nada.'
        ),
        request=SalarioMinimoRequestSerializer,
        responses=SalarioMinimoRespuestaSerializer,
    )
    @action(detail=False, methods=['post'], url_path='actualizar-salario-minimo')
    def actualizar_salario_minimo(self, request):
        serializer = SalarioMinimoRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            datos = salario_minimo_servicio.previsualizar(**serializer.validated_data)
        except salario_minimo_servicio.SalarioMinimoError as e:
            return Response({'detail': e.detail}, status=status.HTTP_400_BAD_REQUEST)
        return Response(SalarioMinimoRespuestaSerializer(datos).data, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Actualizar el salario mínimo',
        description=(
            'Cambia el salario mínimo y el auxilio de transporte de la configuración y sube '
            'al nuevo mínimo los contratos de `contrato_ids`, o todos si no viene '
            '(menos aprendices y practicantes). '
            'Todo o nada; cada contrato queda en el log con su salario anterior.\n\n'
            'Responde `{"ejecutado": true, "actualizados": <n>}`.'
        ),
        request=SalarioMinimoAplicarRequestSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='actualizar-salario-minimo/aplicar')
    def actualizar_salario_minimo_aplicar(self, request):
        serializer = SalarioMinimoAplicarRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            actualizados = salario_minimo_servicio.aplicar(**serializer.validated_data)
        except salario_minimo_servicio.SalarioMinimoError as e:
            return Response({'detail': e.detail}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'ejecutado': True, 'actualizados': actualizados}, status=status.HTTP_200_OK)
