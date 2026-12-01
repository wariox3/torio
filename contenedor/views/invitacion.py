import logging

from django.conf import settings
from django.db import transaction
from django_tenants.utils import tenant_context
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    inline_serializer,
)
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from tenant_users.tenants.models import ExistsError

from contenedor.models import CtnAplicacion, CtnCliente, CtnInvitacion
from contenedor.serializers import (
    CtnInvitacionClienteSerializer,
    CtnInvitacionCrearSerializer,
    CtnInvitacionSerializer,
)
from general.servicios.seguridad import asignar_modelos_iniciales
from seguridad.models import SegUsuario, SegUsuarioCliente
from utilidades.zinc import Zinc

logger = logging.getLogger(__name__)

_RespuestaDetalle = inline_serializer(
    name='InvitacionDetailResponse',
    fields={'detail': serializers.CharField()},
)


@extend_schema(tags=['Invitación'])
class CtnInvitacionViewSet(viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = CtnInvitacionSerializer

    def get_queryset(self):
        return CtnInvitacion.objects.filter(usuario_invitado=self.request.user)

    @extend_schema(
        summary='Invitar usuario al contenedor',
        description='Envía una invitación a un usuario registrado. Solo el owner o un administrador.',
        request=CtnInvitacionCrearSerializer,
        responses={
            201: CtnInvitacionSerializer,
            400: OpenApiResponse(_RespuestaDetalle, description='El usuario ya es miembro'),
            403: OpenApiResponse(_RespuestaDetalle, description='No administra el contenedor'),
            404: OpenApiResponse(_RespuestaDetalle, description='Usuario no encontrado'),
        },
    )
    def create(self, request):
        serializador = CtnInvitacionCrearSerializer(data=request.data)
        serializador.is_valid(raise_exception=True)

        cliente = serializador.validated_data['cliente']
        usuario_id = serializador.validated_data['usuario_id']
        aplicaciones = serializador.validated_data.get('aplicaciones') or []

        if not cliente.es_superusuario(request.user):
            return Response(
                {'detail': 'Solo un administrador del contenedor puede invitar usuarios.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Aceptar la invitación escribe en el schema del contenedor, que hasta
        # estar listo puede no tener tablas.
        if cliente.estado != CtnCliente.ESTADO_LISTO:
            return Response(
                {'detail': 'El contenedor todavía no está listo.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            usuario = SegUsuario.objects.get(pk=usuario_id)
        except SegUsuario.DoesNotExist:
            return Response({'detail': 'Usuario no encontrado.'}, status=status.HTTP_404_NOT_FOUND)

        if not usuario.is_verified:
            return Response(
                {'detail': 'El usuario no ha verificado su cuenta.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if SegUsuarioCliente.objects.filter(usuario=usuario, cliente=cliente).exists():
            return Response(
                {'detail': 'El usuario ya es miembro del contenedor.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        invitacion_existente = CtnInvitacion.objects.filter(
            cliente=cliente,
            usuario_invitado=usuario,
        ).first()

        if invitacion_existente:
            if invitacion_existente.estado == CtnInvitacion.ESTADO_PENDIENTE:
                return Response(
                    {'detail': 'Ya existe una invitación pendiente para este usuario.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            invitacion_existente.estado = CtnInvitacion.ESTADO_PENDIENTE
            invitacion_existente.usuario = request.user
            invitacion_existente.save(update_fields=['estado', 'usuario'])
            invitacion = invitacion_existente
        else:
            invitacion = CtnInvitacion.objects.create(
                cliente=cliente,
                usuario_invitado=usuario,
                usuario=request.user,
                estado=CtnInvitacion.ESTADO_PENDIENTE,
            )

        # Las aplicaciones se fijan en los dos caminos: al reinvitar hay que
        # reemplazar las de la invitación anterior, no acumularlas. Los grupos que
        # trajera una anterior a las aplicaciones se descartan por lo mismo.
        invitacion.aplicaciones.set(aplicaciones)
        invitacion.grupos.clear()

        link = f'{settings.FRONTEND_CUENTA_URL}/invitaciones'
        html = (
            f'<h1>Te han invitado a {cliente.nombre}</h1>'
            f'<p>{request.user.nombre_corto} te ha invitado a colaborar en '
            f'<strong>{cliente.nombre}</strong>.</p>'
            f'<p>Inicia sesión y acepta la invitación desde tu panel:</p>'
            f'<a href="{link}">Ver invitaciones</a>'
        )
        try:
            Zinc().correo(usuario.email, f'Invitación a {cliente.nombre}', html)
        except Exception as e:  # noqa: BLE001 — un envío que falla no tumba la petición
            logger.warning('No se pudo enviar correo de invitación a %s: %s', usuario.email, e)

        return Response(CtnInvitacionSerializer(invitacion).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary='Invitaciones pendientes del usuario autenticado',
        description='Retorna las invitaciones pendientes recibidas por el usuario autenticado.',
        responses={200: CtnInvitacionSerializer(many=True)},
    )
    @action(detail=False, methods=['get'], url_path='pendiente-usuario')
    def pendiente_usuario(self, request):
        qs = self.get_queryset().filter(
            estado=CtnInvitacion.ESTADO_PENDIENTE
        ).select_related('cliente', 'usuario').prefetch_related('aplicaciones', 'grupos')
        pagina = self.paginate_queryset(qs)
        return self.get_paginated_response(CtnInvitacionSerializer(pagina, many=True).data)

    @extend_schema(
        summary='Invitaciones pendientes de un cliente',
        description=(
            'Retorna las invitaciones pendientes enviadas desde un cliente. Solo el '
            'owner o un administrador del contenedor.'
        ),
        parameters=[
            OpenApiParameter('cliente_id', int, required=True, description='ID del cliente'),
        ],
        responses={
            200: CtnInvitacionClienteSerializer(many=True),
            400: OpenApiResponse(_RespuestaDetalle, description='cliente_id requerido'),
            404: OpenApiResponse(_RespuestaDetalle, description='Cliente no encontrado o no lo administra'),
        },
    )
    @action(detail=False, methods=['get'], url_path='pendiente-cliente')
    def pendiente_cliente(self, request):
        cliente_id = request.query_params.get('cliente_id')
        if not cliente_id or not cliente_id.isdigit():
            return Response({'detail': 'cliente_id es requerido.'}, status=status.HTTP_400_BAD_REQUEST)

        # Las invitaciones traen nombre y correo de los invitados: solo las ven
        # el owner y los administradores. A cualquier otro se le responde como
        # si el cliente no existiera, para no confirmar qué ids son contenedores.
        cliente = CtnCliente.objects.filter(id=cliente_id).first()
        if cliente is None or not cliente.es_superusuario(request.user):
            return Response({'detail': 'Cliente no encontrado.'}, status=status.HTTP_404_NOT_FOUND)

        qs = CtnInvitacion.objects.filter(
            cliente_id=cliente_id,
            estado=CtnInvitacion.ESTADO_PENDIENTE,
        ).select_related('usuario_invitado').prefetch_related('aplicaciones', 'grupos')
        pagina = self.paginate_queryset(qs)
        return self.get_paginated_response(CtnInvitacionClienteSerializer(pagina, many=True).data)

    @extend_schema(
        summary='Aceptar invitación',
        description='El usuario autenticado acepta una invitación pendiente.',
        responses={
            200: _RespuestaDetalle,
            403: OpenApiResponse(_RespuestaDetalle, description='La invitación no te pertenece'),
            404: OpenApiResponse(_RespuestaDetalle, description='Invitación no encontrada'),
            409: OpenApiResponse(_RespuestaDetalle, description='Ya eres miembro'),
        },
    )
    @action(detail=True, methods=['post'], url_path='aceptar')
    @transaction.atomic
    def aceptar(self, request, pk=None):
        try:
            invitacion = CtnInvitacion.objects.select_related('cliente').get(pk=pk)
        except CtnInvitacion.DoesNotExist:
            return Response({'detail': 'Invitación no encontrada.'}, status=status.HTTP_404_NOT_FOUND)

        if invitacion.usuario_invitado_id != request.user.id:
            return Response({'detail': 'Esta invitación no te pertenece.'}, status=status.HTTP_403_FORBIDDEN)

        if invitacion.estado != CtnInvitacion.ESTADO_PENDIENTE:
            return Response({'detail': 'La invitación ya fue procesada.'}, status=status.HTTP_409_CONFLICT)

        aplicaciones = list(invitacion.aplicaciones.all())
        # Una invitación pendiente de antes de las aplicaciones solo trae grupos, que
        # tienen los mismos ids.
        if not aplicaciones:
            aplicaciones = list(CtnAplicacion.objects.filter(
                pk__in=invitacion.grupos.values('pk'),
            ))

        # add_user vuelve a comprobar la membresía dentro de su transacción, así
        # que dos aceptaciones simultáneas terminan en 409 y no en un 500.
        try:
            # Sin `propietario`: el invitado nunca es dueño del contenedor, esa
            # marca solo la pone `CtnClienteViewSet.create` para quien lo crea.
            invitacion.cliente.add_user(request.user, aplicaciones=aplicaciones)
        except ExistsError:
            return Response({'detail': 'Ya eres miembro de este contenedor.'}, status=status.HTTP_409_CONFLICT)

        # Solo al aceptar: de ahí en adelante los permisos los administra el propietario.
        with tenant_context(invitacion.cliente):
            asignar_modelos_iniciales(request.user.pk, [a.pk for a in aplicaciones])

        invitacion.estado = CtnInvitacion.ESTADO_ACEPTADA
        invitacion.save(update_fields=['estado'])

        return Response({'detail': f'Ahora eres miembro de {invitacion.cliente.nombre}.'})

    @extend_schema(
        summary='Rechazar invitación',
        description='El usuario autenticado rechaza una invitación pendiente.',
        responses={
            200: _RespuestaDetalle,
            403: OpenApiResponse(_RespuestaDetalle, description='La invitación no te pertenece'),
            404: OpenApiResponse(_RespuestaDetalle, description='Invitación no encontrada'),
        },
    )
    @action(detail=True, methods=['post'], url_path='rechazar')
    def rechazar(self, request, pk=None):
        try:
            invitacion = CtnInvitacion.objects.get(pk=pk)
        except CtnInvitacion.DoesNotExist:
            return Response({'detail': 'Invitación no encontrada.'}, status=status.HTTP_404_NOT_FOUND)

        if invitacion.usuario_invitado_id != request.user.id:
            return Response({'detail': 'Esta invitación no te pertenece.'}, status=status.HTTP_403_FORBIDDEN)

        if invitacion.estado != CtnInvitacion.ESTADO_PENDIENTE:
            return Response({'detail': 'La invitación ya fue procesada.'}, status=status.HTTP_409_CONFLICT)

        invitacion.delete()
        return Response({'detail': 'Invitación rechazada.'}, status=status.HTTP_200_OK)
