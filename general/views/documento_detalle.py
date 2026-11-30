from django.db import transaction
from django.db.models import Sum
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from general.models import GenDocumento, GenDocumentoDetalle, GenModalidad, GenSector
from general.serializers import (
    GenDocumentoDetalleImportarSerializer,
    GenDocumentoDetalleLotePendienteSerializer,
    GenDocumentoDetallePendienteSerializer,
    GenDocumentoDetalleSerializer,
)
from general.servicios import (
    LiquidadorSupervigilancia,
    asignar_operacion,
    crear_detalle,
    sincronizar_impuestos,
)
from general.servicios.documento_lote import ajustar_lotes, lotes_pendientes, sincronizar_lotes
from turno.models import TurProgramacion
from utilidades.filtros import aplicar_filtros, aplicar_ordenamientos
from utilidades.mixins import FiltrosDinamicosMixin, ImportarExcelMixin
from utilidades.mixins.filtros import BusquedaRequest
from utilidades.throttles import ImportarUsuarioTenantThrottle

# Solo se regeneran horas de los documentos de este tipo (programación de turnos).
DOCUMENTO_TIPO_REGENERAR_HORAS = 35


class RegenerarHorasRequestSerializer(serializers.Serializer):
    anio = serializers.IntegerField()
    mes = serializers.IntegerField(min_value=1, max_value=12)


class CalcularPrecioSupervigilanciaRequestSerializer(serializers.Serializer):
    salario = serializers.DecimalField(max_digits=20, decimal_places=2)
    hora_desde = serializers.TimeField()
    hora_hasta = serializers.TimeField()
    modalidad_id = serializers.IntegerField()
    sector_id = serializers.IntegerField()
    precio_adicional = serializers.DecimalField(max_digits=20, decimal_places=2, default=0)
    lunes = serializers.BooleanField(default=False)
    martes = serializers.BooleanField(default=False)
    miercoles = serializers.BooleanField(default=False)
    jueves = serializers.BooleanField(default=False)
    viernes = serializers.BooleanField(default=False)
    sabado = serializers.BooleanField(default=False)
    domingo = serializers.BooleanField(default=False)
    festivo = serializers.BooleanField(default=False)


_LIST_PARAMS = [
    OpenApiParameter('documento_id', int, description='Filtrar por documento'),
]

_DOCUMENTO_PARAM = OpenApiParameter(
    'documento', int, required=True,
    description='Documento padre sobre el que se van a importar los detalles.',
)

_ImportarDetalleRequest = inline_serializer(
    name='ImportarDocumentoDetalleRequest',
    fields={
        'archivo': serializers.FileField(help_text='Archivo .xlsx'),
        'documento': serializers.IntegerField(help_text='Documento padre'),
    },
)


@extend_schema(tags=['DocumentoDetalle'])
class GenDocumentoDetalleViewSet(
    FiltrosDinamicosMixin,
    ImportarExcelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = GenDocumentoDetalleSerializer

    def get_queryset(self):
        qs = GenDocumentoDetalle.objects.select_related(
            *GenDocumentoDetalleSerializer.select_related_lista
        ).prefetch_related(*GenDocumentoDetalleSerializer.prefetch_related_lista)
        documento_id = self.request.query_params.get('documento_id')
        if documento_id:
            qs = qs.filter(documento_id=documento_id)
        return qs

    @extend_schema(parameters=_LIST_PARAMS)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def _bloquear_documento(self, documento_id):
        """Bloquea un documento por su PK (FOR UPDATE) y valida que sea modificable."""
        try:
            documento = GenDocumento.objects.select_for_update().get(pk=documento_id)
        except GenDocumento.DoesNotExist:
            raise NotFound('Documento no encontrado.')
        if not documento.es_mutable():
            raise ValidationError('El documento no es modificable.')
        return documento

    def _bloquear_documento_de_detalle(self, detalle_id):
        """Bloquea el documento dueño de un detalle y valida que sea modificable."""
        try:
            detalle = GenDocumentoDetalle.objects.get(pk=detalle_id)
        except GenDocumentoDetalle.DoesNotExist:
            raise NotFound('Detalle no encontrado.')
        return self._bloquear_documento(detalle.documento_id)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        datos = dict(serializer.validated_data)
        documento_payload = datos.pop('documento', None)
        if documento_payload is None:
            raise ValidationError({'documento': 'Este campo es requerido.'})

        with transaction.atomic():
            documento = self._bloquear_documento(documento_payload.pk)
            detalle = crear_detalle(documento, datos)
            documento.recalcular_totales()
            documento.save()

        return Response(self.get_serializer(detalle).data, status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        with transaction.atomic():
            documento = self._bloquear_documento_de_detalle(kwargs['pk'])
            detalle = documento.documentos_detalles_documento_rel.get(pk=kwargs['pk'])

            serializer = self.get_serializer(detalle, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            datos = dict(serializer.validated_data)
            impuestos = datos.pop('impuestos_ids', None)
            lotes = datos.pop('documentos_detalles_lotes_documento_detalle_rel', None)
            item_id_anterior, cantidad_anterior = detalle.item_id, detalle.cantidad
            for campo, valor in datos.items():
                setattr(detalle, campo, valor)
            if impuestos is not None:
                sincronizar_impuestos(detalle, impuestos)
            asignar_operacion(detalle)
            if lotes is not None:
                sincronizar_lotes(detalle, lotes)
            else:
                ajustar_lotes(detalle, item_id_anterior, cantidad_anterior)
            detalle.calcular()
            detalle.save()
            documento.recalcular_totales()
            documento.save()

        return Response(self.get_serializer(detalle).data)

    def destroy(self, request, *args, **kwargs):
        with transaction.atomic():
            documento = self._bloquear_documento_de_detalle(kwargs['pk'])
            documento.documentos_detalles_documento_rel.filter(pk=kwargs['pk']).delete()
            documento.recalcular_totales()
            documento.save()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['post'], url_path='masivo')
    def masivo(self, request):
        """Crea varios detalles a la vez sobre un documento existente."""
        documento_id = request.data.get('documento')
        if documento_id is None:
            raise ValidationError({'documento': 'Este campo es requerido.'})

        serializer = self.get_serializer(data=request.data.get('detalles', []), many=True)
        serializer.is_valid(raise_exception=True)
        if not serializer.validated_data:
            raise ValidationError({'detalles': 'Debe enviar al menos un detalle.'})

        with transaction.atomic():
            documento = self._bloquear_documento(documento_id)
            detalles = [crear_detalle(documento, datos) for datos in serializer.validated_data]
            documento.recalcular_totales()
            documento.save()

        return Response(
            self.get_serializer(detalles, many=True).data,
            status=status.HTTP_201_CREATED,
        )

    # ---- importación ----
    #
    # Un detalle no existe sin su documento, así que el padre no viaja en el Excel:
    # lo manda el front en `documento` y se valida antes de mirar el archivo. De ese
    # padre sale el `documento_tipo`, y del tipo salen las columnas de la plantilla.

    def _documento_de_importacion(self, *, exigir_mutable):
        """
        Resuelve y valida el padre que manda el front en `documento`.

        `exigir_mutable` separa las dos acciones: bajar la plantilla es una
        lectura que solo necesita el `documento_tipo`, y un documento aprobado
        tiene tipo igual que uno en borrador. Exigirlo ahí le negaba al usuario
        ver qué columnas lleva un documento que ya no puede editar.
        """
        origen = (
            self.request.query_params
            if self.request.method == 'GET'
            else self.request.data
        )
        valor = origen.get('documento')
        if valor in (None, ''):
            raise ValidationError({'documento': 'Este campo es requerido.'})
        try:
            pk = int(valor)
        except (TypeError, ValueError):
            raise ValidationError({'documento': f'Debe ser un número (PK), recibido: "{valor}"'})

        try:
            documento = GenDocumento.objects.select_related('documento_tipo').get(pk=pk)
        except GenDocumento.DoesNotExist:
            raise NotFound('Documento no encontrado.')
        if exigir_mutable and not documento.es_mutable():
            raise ValidationError('El documento no es modificable.')
        return documento

    def get_serializer_importar(self):
        # Escribir exige un padre modificable; bajar la plantilla no. La puerta
        # real igual está en `procesar_lote`, que relee el documento bloqueado.
        return GenDocumentoDetalleImportarSerializer(
            self._documento_de_importacion(exigir_mutable=self.action != 'importar_ejemplo')
        )

    @extend_schema(
        summary='Descargar plantilla de importación de detalles',
        description=(
            'Devuelve un archivo .xlsx con las columnas que corresponden al tipo del '
            'documento indicado en `documento`. No exige que el documento sea '
            'modificable —la plantilla solo depende de su tipo—; eso lo valida '
            '`importar`. Responde 404 si el documento no existe, y 400 si su tipo no '
            'tiene establecida una estructura de importación (hoy ASIENTO, ENTRADA '
            'ALMACEN, SALIDA ALMACEN, FACTURA y COMPRA).'
        ),
        parameters=[_DOCUMENTO_PARAM],
    )
    @action(detail=False, methods=['get'], url_path='importar-ejemplo')
    def importar_ejemplo(self, request):
        return super().importar_ejemplo(request)

    @extend_schema(
        summary='Importar detalles desde Excel',
        description=(
            'Agrega detalles al documento indicado en `documento`. Cada fila pasa por '
            'la misma creación que el POST individual (impuestos y cálculo de totales), '
            'y al cerrar se recalculan los totales del documento. Procesamiento '
            'todo-o-nada: si alguna fila falla, no se guarda nada.'
        ),
        request={'multipart/form-data': _ImportarDetalleRequest},
    )
    @action(
        detail=False, methods=['post'],
        parser_classes=[MultiPartParser],
        throttle_classes=[ImportarUsuarioTenantThrottle],
    )
    def importar(self, request):
        return super().importar(request)

    @extend_schema(request=BusquedaRequest)
    @action(detail=False, methods=['post'], url_path='pendiente')
    def pendiente(self, request):
        """
        Lista detalles con saldo pendiente (> 0) usando un serializer liviano.

        La invariante `pendiente > 0` la garantiza el servidor: el cliente solo
        puede *agregar* filtros/ordenamientos (whitelist del serializer liviano),
        nunca quitarla.
        """
        serializer_cls = GenDocumentoDetallePendienteSerializer
        ordenamientos = request.data.get('ordenamientos') or []

        qs = (
            GenDocumentoDetalle.objects.filter(pendiente__gt=0)
            .select_related(*serializer_cls.select_related_lista)
            .prefetch_related(*serializer_cls.prefetch_related_lista)
        )
        qs = aplicar_filtros(qs, request.data.get('filtros') or [], serializer_cls.campos_filtrables)
        qs = aplicar_ordenamientos(qs, ordenamientos, serializer_cls.campos_filtrables)
        if not ordenamientos:
            qs = qs.order_by(*serializer_cls.ordenamiento_default_lista)

        pagina = self.paginate_queryset(qs)
        return self.get_paginated_response(serializer_cls(pagina, many=True).data)

    @extend_schema(
        summary='Lotes que se pueden devolver o descargar de una línea',
        description=(
            'Para la nota, la devolución o la factura que afecta esta línea: sus lotes '
            'con lo que queda de cada uno, primero el que vence antes. Vacío si la '
            'línea no tiene lotes o su documento no está aprobado.'
        ),
        responses=GenDocumentoDetalleLotePendienteSerializer(many=True),
    )
    @action(detail=True, methods=['get'], url_path='lotes-pendientes', pagination_class=None)
    def lotes_pendientes(self, request, pk=None):
        pendientes = lotes_pendientes(self.get_object())
        return Response(GenDocumentoDetalleLotePendienteSerializer(pendientes, many=True).data)

    @action(detail=False, methods=['post'], url_path='regenerar-afectado')
    def regenerar_afectado(self, request):
        """Recalcula afectado y pendiente de todos los detalles a partir de sus afectaciones."""
        with transaction.atomic():
            afectaciones = dict(
                GenDocumentoDetalle.objects
                .filter(documento_detalle_afectado__isnull=False)
                .values_list('documento_detalle_afectado_id')
                .annotate(total=Sum('total'))
            )

            detalles = list(GenDocumentoDetalle.objects.all())
            for detalle in detalles:
                detalle.afectado = afectaciones.get(detalle.pk, 0)
                detalle.pendiente = detalle.total - detalle.afectado

            GenDocumentoDetalle.objects.bulk_update(detalles, ['afectado', 'pendiente'])

        return Response({'actualizados': len(detalles)}, status=status.HTTP_200_OK)

    @extend_schema(request=RegenerarHorasRequestSerializer)
    @action(detail=False, methods=['post'], url_path='regenerar-horas')
    def regenerar_horas(self, request):
        """
        Regenera las horas programadas de los detalles de un periodo (anio/mes).

        Toma los documento_detalle de documentos con `fecha` en el anio/mes,
        deja sus horas programadas (diurnas/nocturnas) en cero y les asigna la
        suma de todas sus programaciones relacionadas.
        """
        serializer = RegenerarHorasRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        anio = serializer.validated_data['anio']
        mes = serializer.validated_data['mes']

        with transaction.atomic():
            agregados = {
                fila['documento_detalle']: fila
                for fila in TurProgramacion.objects
                .filter(
                    documento_detalle__documento__documento_tipo_id=DOCUMENTO_TIPO_REGENERAR_HORAS,
                    documento_detalle__documento__fecha__year=anio,
                    documento_detalle__documento__fecha__month=mes,
                )
                .values('documento_detalle')
                .annotate(
                    horas=Sum('horas'),
                    horas_diurnas=Sum('horas_diurnas'),
                    horas_nocturnas=Sum('horas_nocturnas'),
                )
            }

            detalles = list(
                GenDocumentoDetalle.objects.filter(
                    documento__documento_tipo_id=DOCUMENTO_TIPO_REGENERAR_HORAS,
                    documento__fecha__year=anio,
                    documento__fecha__month=mes,
                )
            )
            for detalle in detalles:
                fila = agregados.get(detalle.pk)
                detalle.horas_programadas = fila['horas'] if fila else 0
                detalle.horas_diurnas_programadas = fila['horas_diurnas'] if fila else 0
                detalle.horas_nocturnas_programadas = fila['horas_nocturnas'] if fila else 0

            GenDocumentoDetalle.objects.bulk_update(
                detalles,
                ['horas_programadas', 'horas_diurnas_programadas', 'horas_nocturnas_programadas'],
            )

            documentos = list(
                GenDocumento.objects.filter(
                    documento_tipo_id=DOCUMENTO_TIPO_REGENERAR_HORAS,
                    fecha__year=anio,
                    fecha__month=mes,
                )
            )
            for documento in documentos:
                documento.recalcular_totales()
            GenDocumento.objects.bulk_update(
                documentos,
                ['horas_programadas', 'horas_diurnas_programadas', 'horas_nocturnas_programadas'],
            )

        return Response(
            {'actualizados': len(detalles), 'documentos': len(documentos)},
            status=status.HTTP_200_OK,
        )

    @extend_schema(request=CalcularPrecioSupervigilanciaRequestSerializer)
    @action(detail=False, methods=['post'], url_path='calcular-precio-supervigilancia')
    def calcular_precio_supervigilancia(self, request):
        serializer = CalcularPrecioSupervigilanciaRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        datos = serializer.validated_data

        try:
            sector = GenSector.objects.get(pk=datos['sector_id'])
        except GenSector.DoesNotExist:
            return Response(
                {'detail': 'Sector no encontrado', 'mensaje': 'Sector no encontrado', 'codigo': 1},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            modalidad = GenModalidad.objects.get(pk=datos['modalidad_id'])
        except GenModalidad.DoesNotExist:
            return Response(
                {'detail': 'Modalidad no encontrada', 'mensaje': 'Modalidad no encontrada', 'codigo': 1},
                status=status.HTTP_400_BAD_REQUEST,
            )

        resultado = LiquidadorSupervigilancia.calcular_precio(
            salario=datos['salario'],
            hora_desde=datos['hora_desde'],
            hora_hasta=datos['hora_hasta'],
            sector=sector,
            modalidad=modalidad,
            precio_adicional=datos['precio_adicional'],
            lunes=datos['lunes'],
            martes=datos['martes'],
            miercoles=datos['miercoles'],
            jueves=datos['jueves'],
            viernes=datos['viernes'],
            sabado=datos['sabado'],
            domingo=datos['domingo'],
            festivo=datos['festivo'],
        )
        return Response(resultado, status=status.HTTP_200_OK)
