from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.response import Response

from humano.models import HumContrato, HumMotivoTerminacion
from humano.serializers import (
    HumContratoExportarSerializer,
    HumContratoImportarSerializer,
    HumContratoSeleccionarSerializer,
    HumContratoSerializer,
    HumLiquidacionSerializer,
)
from humano.servicios import ContratoError, LiquidacionError, actualizar_fechas_ultimo_pago, terminar_contrato
from seguridad.permissions import TienePermisoModelo
from utilidades.mixins import (
    ExportarExcelMixin,
    FiltrosDinamicosMixin,
    ImportarExcelMixin,
)
from utilidades.paginacion import SeleccionarPaginacion

_LIST_PARAMS = [
    OpenApiParameter('search', str, description='Buscar por empleado o identificación'),
    OpenApiParameter('estado_terminado', bool, description='Filtrar por terminado'),
    OpenApiParameter('empleado', bool, description='Filtrar por contacto empleado'),
]

_SELECCIONAR_PARAMS = [
    OpenApiParameter('search', str, description='Buscar por empleado o identificación'),
    OpenApiParameter('estado_terminado', bool, description='Filtrar por terminado'),
    OpenApiParameter('habilitado_turno', bool, description='Filtrar por habilitado para turnos'),
    OpenApiParameter('empleado', bool, description='Filtrar por contacto empleado'),
]


class TerminarContratoRequestSerializer(serializers.Serializer):
    contrato_id = serializers.IntegerField()
    fecha_terminacion = serializers.DateField()
    motivo_terminacion_id = serializers.IntegerField()


class FechasUltimoPagoRequestSerializer(serializers.Serializer):
    contrato_id = serializers.IntegerField()
    fecha_ultimo_pago = serializers.DateField(required=False, allow_null=True)
    fecha_ultimo_pago_prima = serializers.DateField(required=False, allow_null=True)
    fecha_ultimo_pago_cesantia = serializers.DateField(required=False, allow_null=True)
    fecha_ultimo_pago_vacacion = serializers.DateField(required=False, allow_null=True)


@extend_schema(tags=['Contrato'])
class HumContratoViewSet(
    FiltrosDinamicosMixin,
    ExportarExcelMixin,
    ImportarExcelMixin,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = HumContratoSerializer
    serializer_class_exportar = HumContratoExportarSerializer
    serializer_class_importar = HumContratoImportarSerializer
    permission_classes = [TienePermisoModelo]

    def get_queryset(self):
        qs = HumContrato.objects.select_related(
            *HumContratoSerializer.select_related_lista
        ).order_by('-id')

        search = self.request.query_params.get('search', '').strip()
        if search:
            qs = (
                qs.filter(contacto__nombre_corto__icontains=search)
                | qs.filter(contacto__numero_identificacion__icontains=search)
            )

        valor = self.request.query_params.get('estado_terminado')
        if valor is not None:
            qs = qs.filter(estado_terminado=valor.lower() == 'true')

        valor = self.request.query_params.get('empleado')
        if valor is not None:
            qs = qs.filter(contacto__empleado=valor.lower() == 'true')

        return qs

    @extend_schema(parameters=_LIST_PARAMS)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(parameters=_SELECCIONAR_PARAMS, responses=HumContratoSeleccionarSerializer(many=True))
    @action(detail=False, methods=['get'], pagination_class=SeleccionarPaginacion)
    def seleccionar(self, request):
        qs = HumContrato.objects.select_related('contacto').order_by('-id')
        search = request.query_params.get('search', '').strip()
        if search:
            qs = (
                qs.filter(contacto__nombre_corto__icontains=search)
                | qs.filter(contacto__numero_identificacion__icontains=search)
            )

        valor = request.query_params.get('estado_terminado')
        if valor is not None:
            qs = qs.filter(estado_terminado=valor.lower() == 'true')

        valor = request.query_params.get('habilitado_turno')
        if valor is not None:
            qs = qs.filter(habilitado_turno=valor.lower() == 'true')

        valor = request.query_params.get('empleado')
        if valor is not None:
            qs = qs.filter(contacto__empleado=valor.lower() == 'true')

        pagina = self.paginate_queryset(qs)
        serializer = HumContratoSeleccionarSerializer(pagina, many=True)
        return self.get_paginated_response(serializer.data)

    @extend_schema(request=TerminarContratoRequestSerializer, responses=HumLiquidacionSerializer)
    @action(detail=False, methods=['post'], url_path='terminar')
    def terminar(self, request):
        """Termina el contrato y crea su liquidación ya calculada, que es lo que responde."""
        serializer = TerminarContratoRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        datos = serializer.validated_data

        try:
            contrato = HumContrato.objects.get(pk=datos['contrato_id'])
        except HumContrato.DoesNotExist:
            raise NotFound('Contrato no encontrado.')
        try:
            motivo_terminacion = HumMotivoTerminacion.objects.get(pk=datos['motivo_terminacion_id'])
        except HumMotivoTerminacion.DoesNotExist:
            return Response({'detail': 'El motivo de terminación no existe.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            liquidacion = terminar_contrato(contrato, datos['fecha_terminacion'], motivo_terminacion)
        except LiquidacionError as e:
            return Response({'detail': e.detail}, status=status.HTTP_400_BAD_REQUEST)

        return Response(HumLiquidacionSerializer(liquidacion).data, status=status.HTTP_200_OK)

    # PATCH y no POST: así `TienePermisoModelo` exige editar el contrato, no crearlo.
    @extend_schema(request=FechasUltimoPagoRequestSerializer, responses=HumContratoSerializer)
    @action(detail=False, methods=['patch'], url_path='fechas-ultimo-pago')
    def fechas_ultimo_pago(self, request):
        """
        Corrige las fechas de último pago (nómina, prima, cesantías y vacaciones), que
        el editar no deja cambiar. Solo las que vengan; también en un contrato
        terminado, pero su liquidación hay que reliquidarla después.
        """
        serializer = FechasUltimoPagoRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        fechas = dict(serializer.validated_data)
        contrato_id = fechas.pop('contrato_id')
        if not fechas:
            return Response({'detail': 'Indique al menos una fecha.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            contrato = HumContrato.objects.get(pk=contrato_id)
        except HumContrato.DoesNotExist:
            raise NotFound('Contrato no encontrado.')
        try:
            contrato = actualizar_fechas_ultimo_pago(contrato, fechas)
        except ContratoError as e:
            return Response({'detail': e.detail}, status=status.HTTP_400_BAD_REQUEST)

        contrato = self.get_queryset().get(pk=contrato.pk)
        return Response(HumContratoSerializer(contrato).data, status=status.HTTP_200_OK)
