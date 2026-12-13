"""
Procesos y tarjetas sobre documentos que son de un módulo (venta, compra, turno) y
conservan su ruta anterior en general. Cada pieza la heredan las dos vistas: hacen lo
mismo y exigen el mismo permiso.
"""
from datetime import datetime
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.db.models.functions import TruncMonth
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from general.models import GenDocumento, GenDocumentoClase, GenDocumentoDetalle
from general.serializers import GenDocumentoGenerarRecurrenteSerializer
from general.servicios import documento as documento_servicio
from general.servicios.seguridad import tiene_permiso
from turno.models import TurProgramacion

PERMISO_REGENERAR_HORAS = ('turno', 'P', 'regenerar_horas')
PERMISO_ANALITICA_HORAS = ('turno', 'T', 'analitica_horas')
# Por el grupo de clases del documento que se genera.
PERMISOS_GENERAR_RECURRENTE = {
    GenDocumentoClase.GRUPO_VENTA: ('venta', 'P', 'generar_recurrente'),
    GenDocumentoClase.GRUPO_COMPRA: ('compra', 'P', 'generar_recurrente'),
}

# Solo se regeneran horas de los documentos de este tipo (programación de turnos).
DOCUMENTO_TIPO_REGENERAR_HORAS = 35


class RegenerarHorasRequestSerializer(serializers.Serializer):
    anio = serializers.IntegerField()
    mes = serializers.IntegerField(min_value=1, max_value=12)


class GenerarRecurrenteMixin:
    """
    `generar-recurrente/`. El permiso es el del módulo del tipo de destino y se exige
    acá, no en `permisos_seguridad`, porque en la ruta de general depende del cuerpo.
    """

    # En la ruta de un módulo, el único grupo que acepta.
    grupo = None

    def _validar_grupo(self, usuario, datos):
        grupo = datos['documento_tipo_destino'].documento_clase.grupo
        permiso = PERMISOS_GENERAR_RECURRENTE.get(grupo)
        if permiso is None or (self.grupo is not None and grupo != self.grupo):
            raise ValidationError({'detail': 'El tipo de destino no se genera desde este módulo.'})
        if not (usuario.is_superuser or tiene_permiso(usuario.pk, *permiso)):
            raise PermissionDenied('Sin permisos.')
        # Sin esto, con el permiso de venta se copiaría una compra o una nómina.
        tipo_origen = datos.get('documento_tipo_origen')
        otro = tipo_origen is not None and tipo_origen.documento_clase.grupo != grupo
        if otro or GenDocumento.objects.filter(
            pk__in=datos.get('documento_ids') or [],
        ).exclude(documento_tipo__documento_clase__grupo=grupo).exists():
            raise ValidationError({'detail': 'La plantilla y el destino tienen que ser del mismo módulo.'})

    @extend_schema(
        summary='Generar documentos desde plantillas recurrentes',
        description=(
            'Genera un documento nuevo del `documento_tipo_destino` indicado desde cada '
            'plantilla recurrente, para el periodo `anio`/`mes`.\n\n'
            'Las plantillas se eligen con `documento_tipo_origen` (todas las de ese '
            'tipo), con `documento_ids`, o con los dos a la vez, donde los ids acotan '
            'la selección del tipo. Hay que mandar al menos uno de los dos.\n\n'
            '- **16 y 32** (factura de venta y de compra recurrente): se copian enteras '
            'con sus detalles e impuestos. Se emiten **con fecha de hoy** y vencen a los '
            'días del plazo de pago del origen.\n'
            '- **34** (contrato de servicio): los detalles se recortan a la ventana del '
            'periodo y se les recalculan horas, diurnas, nocturnas y días contra el '
            'calendario real con sus festivos.\n\n'
            '`validar_fechas` es requerido. Con `true` solo se toman las plantillas con '
            'fecha hasta el último día del periodo, y cada una que genera avanza su fecha '
            'al primer día del mes siguiente: volver a generar el mismo periodo no la toma '
            'otra vez. Con `false` se generan todas las plantillas seleccionadas sin mirar '
            'su fecha, y la fecha no se mueve; el contrato igual se recorta al periodo.\n\n'
            'El documento nuevo nace sin numerar y sin aprobar, y no apunta a la '
            'plantilla: ni `documento_referencia` en el encabezado ni '
            '`documento_detalle_afectado` en los detalles. Es una sola transacción: '
            'si un documento falla, no se crea ninguno.\n\n'
            'Exige el permiso del proceso en el módulo del destino (venta o compra); la '
            'plantilla tiene que ser del mismo módulo.\n\n'
            'Responde `{"generados": <n>}` con la cantidad creada.'
        ),
        request=GenDocumentoGenerarRecurrenteSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='generar-recurrente')
    def generar_recurrente(self, request):
        serializer = GenDocumentoGenerarRecurrenteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        datos = serializer.validated_data
        tipo_origen = datos.get('documento_tipo_origen')
        self._validar_grupo(request.user, datos)
        generados = documento_servicio.generar_recurrente(
            documento_tipo_destino_id=datos['documento_tipo_destino'].pk,
            anio=datos['anio'],
            mes=datos['mes'],
            validar_fechas=datos['validar_fechas'],
            documento_ids=datos.get('documento_ids'),
            documento_tipo_origen_id=tipo_origen.pk if tipo_origen else None,
        )
        return Response({'generados': len(generados)}, status=status.HTTP_201_CREATED)


class RegenerarHorasMixin:
    """`regenerar-horas/`: las horas programadas de los pedidos de servicio de un mes."""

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


class AnaliticaHorasMixin:
    """`analitica-horas/`: horas planeadas contra ejecutadas, por mes."""

    @extend_schema(
        parameters=[
            OpenApiParameter('fecha_desde', OpenApiTypes.DATE, description='Fecha desde (AAAA-MM-DD)'),
            OpenApiParameter('fecha_hasta', OpenApiTypes.DATE, description='Fecha hasta (AAAA-MM-DD)'),
        ],
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['get'], url_path='analitica-horas')
    def analitica_horas(self, request):
        # Recuerda: en el modelo `horas` = planeado y `horas_programadas` = ejecutado.
        # Validación de parámetros inline.
        fecha_desde = None
        fecha_hasta = None
        valor = request.query_params.get('fecha_desde')
        if valor:
            try:
                fecha_desde = datetime.strptime(valor.strip(), '%Y-%m-%d').date()
            except ValueError:
                raise ValidationError({'fecha_desde': 'Formato inválido, use AAAA-MM-DD.'})
        valor = request.query_params.get('fecha_hasta')
        if valor:
            try:
                fecha_hasta = datetime.strptime(valor.strip(), '%Y-%m-%d').date()
            except ValueError:
                raise ValidationError({'fecha_hasta': 'Formato inválido, use AAAA-MM-DD.'})
        if fecha_desde and fecha_hasta and fecha_desde > fecha_hasta:
            raise ValidationError({'fecha_desde': 'No puede ser mayor que fecha_hasta.'})

        # Solo documentos tipo 35 y válidos (aprobados y no anulados).
        qs = GenDocumento.objects.filter(
            documento_tipo_id=35, estado_aprobado=True, estado_anulado=False
        )
        if fecha_desde:
            qs = qs.filter(fecha__gte=fecha_desde)
        if fecha_hasta:
            qs = qs.filter(fecha__lte=fecha_hasta)

        # Una sola query: suma por mes en la BD.
        filas = (
            qs.annotate(periodo=TruncMonth('fecha'))
            .values('periodo')
            .annotate(
                planeadas=Sum('horas'),
                ejecutadas=Sum('horas_programadas'),
                planeadas_diurnas=Sum('horas_diurnas'),
                ejecutadas_diurnas=Sum('horas_diurnas_programadas'),
                planeadas_nocturnas=Sum('horas_nocturnas'),
                ejecutadas_nocturnas=Sum('horas_nocturnas_programadas'),
            )
            .order_by('periodo')
        )

        cero = Decimal('0')

        def cumplimiento(ejecutadas, planeadas):
            if not planeadas:
                return None
            return round(float(ejecutadas / planeadas * 100), 1)

        serie = []
        tot_plan = tot_ejec = cero
        tot_plan_diu = tot_ejec_diu = cero
        tot_plan_noc = tot_ejec_noc = cero
        for fila in filas:
            planeadas = fila['planeadas'] or cero
            ejecutadas = fila['ejecutadas'] or cero
            tot_plan += planeadas
            tot_ejec += ejecutadas
            tot_plan_diu += fila['planeadas_diurnas'] or cero
            tot_ejec_diu += fila['ejecutadas_diurnas'] or cero
            tot_plan_noc += fila['planeadas_nocturnas'] or cero
            tot_ejec_noc += fila['ejecutadas_nocturnas'] or cero
            serie.append({
                'periodo': fila['periodo'].strftime('%Y-%m'),
                'planeadas': planeadas,
                'ejecutadas': ejecutadas,
                'cumplimiento': cumplimiento(ejecutadas, planeadas),
            })

        resumen = {
            'horas_planeadas': tot_plan,
            'horas_ejecutadas': tot_ejec,
            'cumplimiento': cumplimiento(tot_ejec, tot_plan),
            'desviacion': tot_ejec - tot_plan,
            'diurnas': {'planeadas': tot_plan_diu, 'ejecutadas': tot_ejec_diu},
            'nocturnas': {'planeadas': tot_plan_noc, 'ejecutadas': tot_ejec_noc},
        }

        return Response({
            'resumen': resumen,
            'serie': serie,
            'agrupado_por': 'mes',
        })
