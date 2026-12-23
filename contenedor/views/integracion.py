"""
Consultas para herramientas externas (`/integracion/`), con llave de API y solo lectura.

Viven en el schema público y no entran a ningún contenedor: con `X-Tenant` la ruta no
existe. Diseño completo: `docs/integracion.md`.
"""

from django.db.models import Count, Q
from django.utils import timezone
from django_tenants.utils import get_public_schema_name
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import viewsets
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.throttling import ScopedRateThrottle

from contenedor.models import CtnCliente, CtnEventoPago, CtnMovimiento, CtnSuscripcion
from contenedor.serializers.integracion import (
    FiltrosClienteSerializer,
    FiltrosEventoPagoSerializer,
    FiltrosMovimientoSerializer,
    FiltrosSuscripcionSerializer,
    IntegracionClienteSerializer,
    IntegracionEventoPagoSerializer,
    IntegracionMovimientoSerializer,
    IntegracionSuscripcionSerializer,
)
from seguridad.llave_api import LlaveApiAuthentication


class IntegracionPaginacion(PageNumberPagination):
    page_size = 25
    page_size_query_param = 'page_size'
    max_page_size = 100


class _IntegracionViewSet(viewsets.ReadOnlyModelViewSet):
    """Cada subclase declara su `filtros_class` y cómo filtra la lista."""

    authentication_classes = [LlaveApiAuthentication]
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'integracion'
    pagination_class = IntegracionPaginacion
    filtros_class = None

    def filter_queryset(self, queryset):
        if self.action != 'list':
            return queryset
        # Un dict y no el QueryDict: con este, DRF toma un booleano ausente como False.
        # Un filtro vacío (`?estado=`) es no filtrar; uno mal escrito responde 400.
        parametros = {campo: valor for campo, valor in self.request.query_params.items() if valor != ''}
        filtros = self.filtros_class(data=parametros)
        filtros.is_valid(raise_exception=True)
        return self.filtrar(queryset, filtros.validated_data)

    def filtrar(self, queryset, filtros):
        raise NotImplementedError


def _por_fecha(queryset, filtros):
    if 'fecha_desde' in filtros:
        queryset = queryset.filter(fecha__date__gte=filtros['fecha_desde'])
    if 'fecha_hasta' in filtros:
        queryset = queryset.filter(fecha__date__lte=filtros['fecha_hasta'])
    return queryset


def _iguales(queryset, filtros, *campos):
    return queryset.filter(**{campo: filtros[campo] for campo in campos if campo in filtros})


@extend_schema(tags=['Integración evento pago'])
@extend_schema_view(list=extend_schema(parameters=[FiltrosEventoPagoSerializer]))
class IntegracionEventoPagoViewSet(_IntegracionViewSet):
    queryset = CtnEventoPago.objects.select_related('movimiento__cliente').defer('datos').order_by('-fecha', '-id')
    serializer_class = IntegracionEventoPagoSerializer
    filtros_class = FiltrosEventoPagoSerializer

    def filtrar(self, queryset, filtros):
        return _iguales(_por_fecha(queryset, filtros), filtros, 'estado', 'transaccion', 'referencia')


@extend_schema(tags=['Integración movimiento'])
@extend_schema_view(list=extend_schema(parameters=[FiltrosMovimientoSerializer]))
class IntegracionMovimientoViewSet(_IntegracionViewSet):
    queryset = CtnMovimiento.objects.select_related(
        'evento_pago', 'cliente', 'usuario',
        'contacto__identificacion', 'contacto__ciudad__estado__pais',
    ).defer('evento_pago__datos').order_by('-fecha', '-id')
    serializer_class = IntegracionMovimientoSerializer
    filtros_class = FiltrosMovimientoSerializer

    def filtrar(self, queryset, filtros):
        return _iguales(_por_fecha(queryset, filtros), filtros, 'cliente_id')


@extend_schema(tags=['Integración suscripción'])
@extend_schema_view(list=extend_schema(parameters=[FiltrosSuscripcionSerializer]))
class IntegracionSuscripcionViewSet(_IntegracionViewSet):
    queryset = CtnSuscripcion.objects.select_related(
        'cliente', 'usuario', 'suscripcion_tipo',
    ).order_by('fecha_fin', 'id')
    serializer_class = IntegracionSuscripcionSerializer
    filtros_class = FiltrosSuscripcionSerializer

    def filtrar(self, queryset, filtros):
        queryset = _iguales(queryset, filtros, 'cliente_id', 'suscripcion_tipo_id')
        if 'vence_hasta' in filtros:
            queryset = queryset.filter(fecha_fin__lte=filtros['vence_hasta'])
        if 'vigente' in filtros:
            # La regla de `SuscripcionVigente`: hasta el día de `fecha_fin` inclusive.
            vigente = Q(fecha_fin__gte=timezone.localdate())
            queryset = queryset.filter(vigente if filtros['vigente'] else ~vigente)
        return queryset


@extend_schema(tags=['Integración cliente'])
@extend_schema_view(list=extend_schema(parameters=[FiltrosClienteSerializer]))
class IntegracionClienteViewSet(_IntegracionViewSet):
    queryset = CtnCliente.objects.exclude(
        schema_name=get_public_schema_name(),
    ).select_related('owner', 'suscripcion__suscripcion_tipo').annotate(
        # El staff en soporte no es un usuario del cliente.
        usuarios=Count('segusuariocliente', filter=Q(segusuariocliente__soporte=False), distinct=True),
    ).order_by('nombre', 'id')
    serializer_class = IntegracionClienteSerializer
    filtros_class = FiltrosClienteSerializer

    def filtrar(self, queryset, filtros):
        queryset = _iguales(queryset, filtros, 'estado', 'activo')
        if 'nombre' in filtros:
            nombre = filtros['nombre']
            queryset = queryset.filter(Q(nombre__icontains=nombre) | Q(schema_name__icontains=nombre))
        if 'suscripcion_vigente' in filtros:
            hoy = timezone.localdate()
            if filtros['suscripcion_vigente']:
                queryset = queryset.filter(suscripcion__fecha_fin__gte=hoy)
            else:
                queryset = queryset.filter(Q(suscripcion=None) | Q(suscripcion__fecha_fin__lt=hoy))
        return queryset
