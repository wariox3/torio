from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, serializers, viewsets
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated

from seguridad.models import SegUsuarioCliente, SegUsuarioClienteAplicacion
from seguridad.serializers import SegUsuarioClienteAplicacionSerializer
from utilidades.mixins import FiltrosDinamicosMixin

_LIST_PARAMS = [
    OpenApiParameter('usuario_cliente_id', int, description='Filtrar por membresía'),
    OpenApiParameter('aplicacion_id', int, description='Filtrar por aplicación'),
]


@extend_schema(tags=['UsuarioClienteAplicacion'])
class SegUsuarioClienteAplicacionViewSet(
    FiltrosDinamicosMixin,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """
    Aplicaciones (módulos) de un miembro en un contenedor, de a una.

    Vive en el público: sin `X-Tenant`. Cualquier miembro ve las de su contenedor;
    solo el owner o un administrador las agrega o quita, y nunca a una membresía de
    soporte. No hay PUT: la fila es solo el par (miembro, aplicación).
    """

    serializer_class = SegUsuarioClienteAplicacionSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        # Solo las filas de los contenedores a los que pertenece quien consulta:
        # una de otro contenedor ni se encuentra (404).
        propios = SegUsuarioCliente.objects.filter(usuario=self.request.user).values('cliente_id')
        qs = SegUsuarioClienteAplicacion.objects.filter(
            usuario_cliente__cliente_id__in=propios,
        ).select_related(
            *SegUsuarioClienteAplicacionSerializer.select_related_lista,
            'usuario_cliente__cliente',
        ).order_by(*SegUsuarioClienteAplicacionSerializer.ordenamiento_default_lista)

        for filtro in ('usuario_cliente_id', 'aplicacion_id'):
            valor = self.request.query_params.get(filtro)
            if valor:
                qs = qs.filter(**{filtro: valor})

        return qs

    @extend_schema(parameters=_LIST_PARAMS)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def perform_create(self, serializer):
        cliente = serializer.validated_data['usuario_cliente'].cliente
        if not cliente.es_superusuario(self.request.user):
            raise PermissionDenied(
                'Solo un administrador del contenedor puede modificar las aplicaciones.'
            )
        serializer.save()

    def perform_destroy(self, instance):
        if not instance.usuario_cliente.cliente.es_superusuario(self.request.user):
            raise PermissionDenied(
                'Solo un administrador del contenedor puede modificar las aplicaciones.'
            )
        if instance.usuario_cliente.soporte:
            raise serializers.ValidationError(
                'Las aplicaciones de un usuario de soporte no se modifican.'
            )
        instance.delete()
