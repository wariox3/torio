from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth.models import update_last_login
from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import OpenApiResponse, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import RefreshToken

from seguridad import acceso as servicio_acceso
from seguridad import google as servicio_google
from seguridad import mfa as servicio_mfa
from seguridad.models import (
    INGRESO_CLAVE,
    INGRESO_GOOGLE,
    METODOS_ENVIADOS,
    RESULTADO_CLAVE,
    RESULTADO_GOOGLE,
    RESULTADO_MFA_FALLIDO,
    RESULTADO_MFA_PENDIENTE,
    RESULTADO_NO_VERIFICADO,
    RESULTADO_OK,
    SegUsuario,
)
from seguridad.serializers import (
    SegLoginGoogleSerializer,
    SegLoginSerializer,
    SegMfaLoginSerializer,
    SegUsuarioMeSerializer,
)
from utilidades.turnstile import verify_turnstile

_RespuestaDetalle = inline_serializer(
    name='DetailResponse',
    fields={'detail': serializers.CharField()},
)
_SolicitudRefresco = inline_serializer(
    name='RefreshRequest',
    fields={'refresh': serializers.CharField(required=False)},
)
_SolicitudMfaToken = inline_serializer(
    name='MfaTokenRequest',
    fields={'mfa_token': serializers.CharField()},
)

_TIEMPO_MAXIMO_ACCESO = int(settings.SIMPLE_JWT['ACCESS_TOKEN_LIFETIME'].total_seconds())
_TIEMPO_MAXIMO_REFRESCO = int(settings.SIMPLE_JWT['REFRESH_TOKEN_LIFETIME'].total_seconds())
_ROTAR = settings.SIMPLE_JWT.get('ROTATE_REFRESH_TOKENS', False)
_LISTA_NEGRA = settings.SIMPLE_JWT.get('BLACKLIST_AFTER_ROTATION', False)
_SESION_MAXIMA = int(settings.SESION_MAXIMA.total_seconds())
_TIEMPO_MAXIMO_DISPOSITIVO = int(servicio_mfa.DURACION_DISPOSITIVO.total_seconds())

# Claim propio con el instante en que arrancó la sesión. Sobrevive a las rotaciones,
# a diferencia de `iat`, que `set_iat()` reescribe en cada refresco.
_CLAIM_INICIO_SESION = 'ses'

_COOKIE_DISPOSITIVO = 'mfa_dispositivo'


def _asignar_cookies_auth(respuesta, access_token, refresh_token=None):
    seguro = settings.AUTH_COOKIE_SECURE
    dominio = settings.AUTH_COOKIE_DOMAIN
    respuesta.set_cookie('access_token', access_token, max_age=_TIEMPO_MAXIMO_ACCESO,
                         httponly=True, secure=seguro, samesite='Lax', domain=dominio)
    if refresh_token:
        respuesta.set_cookie('refresh_token', refresh_token, max_age=_TIEMPO_MAXIMO_REFRESCO,
                             httponly=True, secure=seguro, samesite='Lax', domain=dominio)


def _rotar_refresh(refresh):
    """
    Renueva el refresh token de una sesión y devuelve el nuevo, ya codificado.

    Se copia el inicio original: la rotación renueva el token, no la sesión. El nuevo
    queda en `OutstandingToken`, que es lo que recorre `invalidar_sesiones`: sin
    `outstand()`, una sesión ya renovada no se podría cerrar.
    """
    inicio = refresh.payload.get(_CLAIM_INICIO_SESION) or refresh.payload.get('iat')
    if _LISTA_NEGRA:
        refresh.blacklist()
    refresh.set_jti()
    refresh.set_exp()
    refresh.set_iat()
    refresh[_CLAIM_INICIO_SESION] = inicio
    refresh.outstand()
    return str(refresh)


def cerrar_demas_sesiones(request, respuesta):
    """
    Cambió la protección de la cuenta: olvida los dispositivos recordados y cierra todas
    las sesiones del usuario, menos la de este navegador.

    Este navegador recibe un refresh token nuevo en vez de conservar el suyo: si se lo
    habían robado, quien lo tenga también queda afuera. Sin un refresh válido del propio
    usuario en la cookie no hay sesión que conservar y se cierran todas.
    """
    usuario = request.user
    token = request.COOKIES.get('refresh_token')
    refresh = None
    if token:
        try:
            # Antes de invalidar: después, este mismo token ya está en la lista negra.
            refresh = RefreshToken(token)
        except TokenError:
            pass
    if refresh is not None and str(refresh.payload.get('user_id')) != str(usuario.pk):
        refresh = None

    with transaction.atomic():
        servicio_mfa.olvidar_dispositivos(usuario)
        servicio_mfa.invalidar_sesiones(usuario)
        nuevo_refresh = _rotar_refresh(refresh) if refresh is not None else None

    if nuevo_refresh:
        _asignar_cookies_auth(respuesta, str(refresh.access_token), nuevo_refresh)


def _emitir_sesion(usuario, request=None, recordar_dispositivo=False,
                   metodo_mfa=None, dispositivo_recordado=False, codigo_respaldo=False,
                   metodo_ingreso=INGRESO_CLAVE):
    """
    Cierra el login: marca el ingreso, emite los JWT y arma la respuesta.

    Único punto donde se emiten cookies de sesión. Si el usuario tiene MFA activo, solo
    se llega acá después de resolver el segundo paso. Por eso es también el único lugar
    donde hay que registrar el ingreso exitoso: cubre las dos rutas.

    `recordar_dispositivo` es lo que el usuario acaba de pedir; `dispositivo_recordado`
    es si este ingreso se saltó el segundo paso por una cookie que ya existía.
    """
    update_last_login(None, usuario)
    servicio_acceso.registrar_acceso(
        request, RESULTADO_OK,
        usuario=usuario,
        metodo_mfa=metodo_mfa,
        dispositivo_recordado=dispositivo_recordado,
        codigo_respaldo=codigo_respaldo,
        metodo_ingreso=metodo_ingreso,
    )

    refresh = RefreshToken.for_user(usuario)
    refresh[_CLAIM_INICIO_SESION] = int(timezone.now().timestamp())
    access_token = str(refresh.access_token)

    data = SegUsuarioMeSerializer(usuario).data
    if settings.DEBUG:
        data['access_token'] = access_token

    respuesta = Response(data)
    _asignar_cookies_auth(respuesta, access_token, str(refresh))

    if recordar_dispositivo:
        token = servicio_mfa.recordar_dispositivo(
            usuario,
            servicio_acceso.agente_del_request(request),
            servicio_acceso.ip_del_request(request),
        )
        respuesta.set_cookie(
            _COOKIE_DISPOSITIVO, token, max_age=_TIEMPO_MAXIMO_DISPOSITIVO,
            httponly=True, secure=settings.AUTH_COOKIE_SECURE, samesite='Lax',
            domain=settings.AUTH_COOKIE_DOMAIN,
        )

    return respuesta


def _continuar_login(request, usuario, email, metodo_ingreso=INGRESO_CLAVE):
    """
    Lo que sigue al primer paso, sea la clave o Google: exigir la cuenta verificada y
    el segundo factor, y recién ahí emitir la sesión.

    Todo camino de login pasa por acá. Uno que llamara directo a `_emitir_sesion` se
    saltaría el MFA.
    """
    if not usuario.is_verified:
        servicio_acceso.registrar_acceso(
            request, RESULTADO_NO_VERIFICADO,
            usuario=usuario, email=email, metodo_ingreso=metodo_ingreso,
        )
        return Response(
            {'detail': 'Cuenta no verificada. Revisa tu correo para activarla.', 'verificado': False},
            status=status.HTTP_403_FORBIDDEN,
        )

    # El MFA se evalúa recién acá, con el primer paso ya validado: así el endpoint no
    # sirve como oráculo de "esta cuenta existe y tiene segundo factor".
    mfa = servicio_mfa.mfa_activo(usuario)
    # Se deja en la relación `usuario.mfa` para que SegUsuarioMeSerializer no la
    # vuelva a consultar. None cuando no hay MFA activo, que el serializer lee igual.
    SegUsuario.mfa.related.set_cached_value(usuario, mfa)
    recordado = bool(mfa) and servicio_mfa.dispositivo_recordado(
        usuario, request.COOKIES.get(_COOKIE_DISPOSITIVO)
    )
    if mfa and not recordado:
        desafio, codigo = servicio_mfa.crear_desafio(
            usuario, mfa.metodo, servicio_acceso.ip_del_request(request), metodo_ingreso,
        )
        if mfa.metodo in METODOS_ENVIADOS:
            servicio_mfa.enviar_codigo(usuario, codigo, mfa.metodo)
        # Vale la pena registrarlo aunque todavía no haya sesión: es la única huella
        # que deja quien pasó el primer paso y se frena ante el segundo factor.
        servicio_acceso.registrar_acceso(
            request, RESULTADO_MFA_PENDIENTE,
            usuario=usuario, email=email, metodo_mfa=mfa.metodo,
            metodo_ingreso=metodo_ingreso,
        )
        return Response({
            'mfa_requerido': True,
            'mfa_token': servicio_mfa.firmar_desafio(desafio),
            'metodo': mfa.metodo,
        })

    return _emitir_sesion(
        usuario,
        request=request,
        metodo_ingreso=metodo_ingreso,
        metodo_mfa=mfa.metodo if mfa else None,
        dispositivo_recordado=recordado,
    )


@extend_schema(
    tags=['Autenticación'],
    summary='Iniciar sesión',
    description=(
        'Valida credenciales y emite JWT en cookies httpOnly + body (para Bearer). '
        'Si la cuenta tiene verificación en dos pasos y el dispositivo no está recordado, '
        'no emite tokens: responde `mfa_requerido` con el `mfa_token` para `/login/mfa/`.'
    ),
    request=SegLoginSerializer,
    responses={
        200: SegUsuarioMeSerializer,
        401: OpenApiResponse(_RespuestaDetalle, description='Credenciales inválidas'),
        403: OpenApiResponse(_RespuestaDetalle, description='Cuenta no verificada'),
        429: OpenApiResponse(description='Demasiados intentos (rate limit 5/min)'),
    },
)
class LoginView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'login'

    def post(self, request):
        verify_turnstile(request.data.get('turnstile_token', ''), request.META.get('REMOTE_ADDR'))
        serializador = SegLoginSerializer(data=request.data)
        serializador.is_valid(raise_exception=True)

        email = serializador.validated_data['email']
        # El registro guarda el correo en minúsculas, pero hay cuentas anteriores con
        # mayúsculas: se prueba primero tal como se tecleó.
        if email != email.lower() and not SegUsuario.objects.filter(email=email).exists():
            email = email.lower()
        usuario = authenticate(
            request,
            username=email,
            password=serializador.validated_data['password'],
        )
        if usuario is None:
            # Se liga la cuenta cuando el correo sí existe, para que el titular vea el
            # intento en su historial. La respuesta no cambia: sigue siendo el mismo 401
            # para una clave mala y para un correo inventado.
            servicio_acceso.registrar_acceso(
                request, RESULTADO_CLAVE,
                # `=` y no `__iexact`: igual que `authenticate()`, y así usa el índice
                # único de `email` en vez de recorrer la tabla con UPPER().
                usuario=SegUsuario.objects.filter(email=email).first(),
                email=email,
            )
            return Response({'detail': 'Credenciales inválidas.'}, status=status.HTTP_401_UNAUTHORIZED)

        return _continuar_login(request, usuario, email)


@extend_schema(
    tags=['Autenticación'],
    summary='Iniciar sesión con Google',
    description=(
        'Recibe en `credencial` el `id_token` de Google Identity Services. Si el correo no '
        'tiene cuenta, la crea ya verificada y sin clave. Desde ahí responde igual que '
        '`/login/`, incluido `mfa_requerido`.'
    ),
    request=SegLoginGoogleSerializer,
    responses={
        200: SegUsuarioMeSerializer,
        401: OpenApiResponse(_RespuestaDetalle, description='Token de Google inválido'),
        403: OpenApiResponse(_RespuestaDetalle, description='Cuenta desactivada o no verificada'),
        409: OpenApiResponse(
            _RespuestaDetalle,
            description='La cuenta existe y hay que entrar con la clave (`codigo: google_requiere_clave`)',
        ),
        429: OpenApiResponse(description='Demasiados intentos (rate limit 10/min)'),
        503: OpenApiResponse(_RespuestaDetalle, description='Google no responde o no está configurado'),
    },
)
class LoginGoogleView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'login_google'

    def post(self, request):
        serializador = SegLoginGoogleSerializer(data=request.data)
        serializador.is_valid(raise_exception=True)

        try:
            identidad = servicio_google.validar_token(serializador.validated_data['credencial'])
            usuario = servicio_google.resolver_usuario(identidad)
        except servicio_google.GoogleNoDisponible as e:
            # Sin bitácora: es una falla nuestra o de Google, no un intento rechazado.
            return Response({'detail': str(e)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except servicio_google.GoogleError as e:
            servicio_acceso.registrar_acceso(
                request, RESULTADO_GOOGLE,
                usuario=e.usuario, email=e.email, metodo_ingreso=INGRESO_GOOGLE,
            )
            if isinstance(e, servicio_google.GoogleRequiereClave):
                return Response(
                    {'detail': str(e), 'codigo': 'google_requiere_clave'},
                    status=status.HTTP_409_CONFLICT,
                )
            if isinstance(e, servicio_google.GoogleCuentaInactiva):
                return Response({'detail': str(e)}, status=status.HTTP_403_FORBIDDEN)
            return Response({'detail': str(e)}, status=status.HTTP_401_UNAUTHORIZED)

        return _continuar_login(request, usuario, usuario.email, INGRESO_GOOGLE)


@extend_schema(
    tags=['Autenticación'],
    summary='Completar el segundo paso',
    description=(
        'Resuelve el desafío abierto por `/login/`. Acepta el código del método configurado '
        'o un código de respaldo. Con `recordar_dispositivo` deja una cookie de 30 días que '
        'permite saltar este paso en el mismo navegador.'
    ),
    request=SegMfaLoginSerializer,
    responses={
        200: SegUsuarioMeSerializer,
        401: OpenApiResponse(_RespuestaDetalle, description='Código inválido, desafío expirado o bloqueado'),
        429: OpenApiResponse(description='Demasiados intentos (rate limit 10/min)'),
    },
)
class LoginMfaView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'mfa_verificar'

    def post(self, request):
        serializador = SegMfaLoginSerializer(data=request.data)
        serializador.is_valid(raise_exception=True)

        mfa_token = serializador.validated_data['mfa_token']
        # Solo para la bitácora: si el token es basura no hay a quién ligar el intento,
        # pero si es legítimo se sabe qué cuenta está fallando el segundo paso.
        desafio = servicio_mfa.consultar_desafio(mfa_token)

        try:
            verificacion = servicio_mfa.verificar_desafio(
                mfa_token,
                serializador.validated_data['codigo'],
            )
        except servicio_mfa.MfaError as e:
            servicio_acceso.registrar_acceso(
                request, RESULTADO_MFA_FALLIDO,
                usuario=desafio.usuario if desafio else None,
                metodo_mfa=desafio.metodo if desafio else None,
                metodo_ingreso=desafio.metodo_ingreso if desafio else INGRESO_CLAVE,
            )
            return Response({'detail': str(e)}, status=status.HTTP_401_UNAUTHORIZED)

        return _emitir_sesion(
            verificacion.usuario,
            request=request,
            recordar_dispositivo=serializador.validated_data['recordar_dispositivo'],
            metodo_mfa=desafio.metodo if desafio else None,
            codigo_respaldo=verificacion.uso_respaldo,
            metodo_ingreso=desafio.metodo_ingreso if desafio else INGRESO_CLAVE,
        )


@extend_schema(
    tags=['Autenticación'],
    summary='Reenviar el código del segundo paso',
    description='Solo para el método correo. No reinicia el contador de intentos del desafío.',
    request=_SolicitudMfaToken,
    responses={
        200: _RespuestaDetalle,
        400: OpenApiResponse(_RespuestaDetalle, description='Desafío inválido, expirado o de otro método'),
        429: OpenApiResponse(description='Demasiados reenvíos (rate limit 3/min)'),
    },
)
class LoginMfaReenviarView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'mfa_envio_codigo'

    def post(self, request):
        try:
            servicio_mfa.reenviar_codigo(request.data.get('mfa_token', ''))
        except servicio_mfa.MfaError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'detail': 'Código reenviado.'})


@extend_schema(
    tags=['Autenticación'],
    summary='Renovar access token',
    description=(
        'Renueva el access token. Si rotación está activa, también emite nuevo refresh y '
        'blacklistea el anterior. La sesión caduca de todos modos al alcanzar su duración '
        'máxima, aunque se haya usado sin interrupciones.'
    ),
    request=_SolicitudRefresco,
    responses={
        200: _RespuestaDetalle,
        400: OpenApiResponse(_RespuestaDetalle, description='Refresh token no encontrado'),
        401: OpenApiResponse(_RespuestaDetalle, description='Token inválido, expirado o sesión caducada'),
    },
)
class RefreshView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'refresh'

    def post(self, request):
        token = request.COOKIES.get('refresh_token') or request.data.get('refresh')
        if not token:
            return Response({'detail': 'Refresh token no encontrado.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            refresh = RefreshToken(token)

            # Tope absoluto de sesión. Sin esto, `set_exp()` corre el vencimiento en cada
            # rotación y una sesión activa no caduca nunca: un refresh token robado que se
            # rote a diario viviría para siempre, porque el MFA solo se verifica en /login/.
            # `iat` como respaldo cubre los tokens emitidos antes de existir este claim.
            inicio = refresh.payload.get(_CLAIM_INICIO_SESION) or refresh.payload.get('iat')
            if inicio and timezone.now().timestamp() - inicio > _SESION_MAXIMA:
                return Response(
                    {'detail': 'La sesión alcanzó su duración máxima. Inicia sesión de nuevo.'},
                    status=status.HTTP_401_UNAUTHORIZED,
                )

            access_token = str(refresh.access_token)

            new_refresh_token = _rotar_refresh(refresh) if _ROTAR else None
        except TokenError:
            return Response({'detail': 'Token inválido o expirado.'}, status=status.HTTP_401_UNAUTHORIZED)

        respuesta = Response({'detail': 'Token renovado.'})
        _asignar_cookies_auth(respuesta, access_token, new_refresh_token)
        return respuesta


@extend_schema(
    tags=['Autenticación'],
    summary='Perfil del usuario autenticado',
    description='Retorna los datos del usuario que realiza la petición.',
    responses={200: SegUsuarioMeSerializer},
)
class MeView(APIView):
    def get(self, request):
        return Response(SegUsuarioMeSerializer(request.user).data)


@extend_schema(
    tags=['Autenticación'],
    summary='Cerrar sesión',
    description='Blacklistea el refresh token y limpia las cookies de autenticación.',
    request=_SolicitudRefresco,
    responses={200: _RespuestaDetalle},
)
class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        token = request.COOKIES.get('refresh_token') or request.data.get('refresh')
        if token:
            try:
                RefreshToken(token).blacklist()
            except TokenError:
                pass

        respuesta = Response({'detail': 'Logout exitoso.'})
        dominio = settings.AUTH_COOKIE_DOMAIN
        respuesta.delete_cookie('access_token', domain=dominio)
        respuesta.delete_cookie('refresh_token', domain=dominio)
        # La cookie de dispositivo sobrevive al logout a propósito: dice "este navegador
        # es de confianza", no "esta sesión está abierta". Se revoca desde el perfil.
        return respuesta
