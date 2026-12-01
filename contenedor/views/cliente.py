from datetime import date, timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, connection, transaction
from django.db.models import BooleanField, Case, Count, OuterRef, Prefetch, Q, Subquery, Value, When
from django.http import Http404
from django.utils import timezone
from django_tenants.utils import get_public_schema_name, schema_exists
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema, inline_serializer
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from tenant_users.tenants.models import ExistsError

from contenedor import imagen as imagen_servicio
from contenedor.models import (
    CtnCliente, CtnDominio, CtnSuscripcion, CtnSuscripcionTipo,
)
from contenedor.serializers import CtnClienteSerializer
from contenedor.serializers.cliente import (
    CtnClienteActualizarSerializer,
    CtnClienteAdministrarSerializer,
    CtnClienteListaUsuarioSerializer,
)
from contenedor.tasks import clave_paso, programar_creacion
from seguridad.models import SegUsuario, SegUsuarioCliente
from seguridad.permissions import EsStaff

# Todo contenedor nuevo arranca en el mismo plan de prueba —'Prueba ERP', categoría
# 99, precio 0— por quince días. No es algo que elija quien crea el tenant: para
# cambiar de plan está `/contenedor/suscripcion/`.
SUSCRIPCION_TIPO_PRUEBA_ID = 13
DIAS_PRUEBA = 15

# Un contenedor tarda unos 20 s en crearse. Si sigue en `creando` pasado este
# tiempo, la tarea se perdió —un mensaje que RabbitMQ no entregó, un worker muerto
# por el límite duro— y `reintentar` lo deja volver a encolar.
CREACION_ATASCADA = timedelta(minutes=30)


@extend_schema(tags=['Cliente'])
class CtnClienteViewSet(viewsets.ModelViewSet):
    serializer_class = CtnClienteSerializer
    permission_classes = [IsAuthenticated]
    queryset = CtnCliente.objects.all()

    # Alcance del `ScopedRateThrottle` que `get_throttles` le suma a `create`.
    throttle_scope = 'crear_contenedor'

    def get_queryset(self):
        # Un usuario solo ve y opera sobre los contenedores de los que es
        # miembro. `create` no usa el queryset, así que no queda bloqueado.
        # La autorización fina de escritura (update/destroy) la refina cada
        # acción contra la membresía (`es_superusuario`, `es_propietario`).
        #
        # Un contenedor en `creando` ya aparece: la membresía del owner la crea
        # el request, no la tarea.
        return CtnCliente.objects.filter(
            segusuariocliente__usuario=self.request.user,
        ).distinct()

    def get_serializer_class(self):
        if self.action in ('update', 'partial_update'):
            return CtnClienteActualizarSerializer
        return CtnClienteSerializer

    def get_throttles(self):
        # Solo `create` lleva el límite propio; el resto de acciones, solo los
        # límites generales.
        throttles = super().get_throttles()
        if self.action == 'create':
            throttles.append(ScopedRateThrottle())
        elif self.action == 'transferir':
            # Exige la clave: sin un tope propio, una sesión robada la adivina
            # al ritmo del límite general.
            self.throttle_scope = 'transferir_contenedor'
            throttles.append(ScopedRateThrottle())
        return throttles

    @extend_schema(
        summary='Crear tenant',
        description=(
            'Registra el contenedor en `estado: creando` y responde 202 enseguida: el '
            'schema, las migraciones y los catálogos los termina una tarea en segundo '
            'plano. El front consulta `GET /contenedor/cliente/<id>/estado/` hasta que '
            'llegue a `listo` (o a `error`, que se reintenta con '
            '`POST /contenedor/cliente/<id>/reintentar/`). Mientras no esté listo, '
            'cualquier request con su `X-Tenant` responde 409.'
        ),
        responses={
            202: CtnClienteSerializer,
            400: OpenApiResponse(
                inline_serializer('ErrorSerializer', {'detail': serializers.CharField()}),
                description='Nombre de schema inválido o ya registrado',
            ),
            409: OpenApiResponse(
                inline_serializer('ClienteEnCreacionSerializer', {'detail': serializers.CharField()}),
                description='El usuario ya tiene un contenedor en creación',
            ),
        },
    )
    @transaction.atomic
    def create(self, request, *args, **kwargs):
        """
        La parte rápida de crear un contenedor: todo lo que vive en el schema
        público. Dura milisegundos; lo lento lo hace `contenedor.tasks.crear_contenedor`.

        Antes esto corría las 126 migraciones del tenant dentro de esta misma
        transacción, y las FKs hacia `seg_usuario` dejaban esa tabla bloqueada para
        escritura 10 s: nadie podía iniciar sesión mientras alguien creaba un
        contenedor. El porqué completo, en `docs/creacion_contenedor.md`.
        """
        serializador = CtnClienteSerializer(data=request.data)
        serializador.is_valid(raise_exception=True)

        schema_name = serializador.validated_data['schema_name']
        dominio = f'{schema_name}.{settings.TENANT_BASE_DOMAIN}'

        # Va interpolado en `CREATE SCHEMA` (ver `CtnCliente.SCHEMA_NAME_VALIDO`).
        if not CtnCliente.SCHEMA_NAME_VALIDO.match(schema_name):
            return Response(
                {'detail': (
                    f'"{schema_name}" no es un nombre de schema válido: solo letras '
                    'minúsculas, números y guion bajo, empezando por una letra y sin '
                    'el prefijo "pg_".'
                )},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # `schema_exists` cubre un schema huérfano, que quedó sin su CtnCliente:
        # reutilizarlo metería al contenedor nuevo los datos de otro.
        if CtnDominio.objects.filter(domain=dominio).exists() or schema_exists(schema_name):
            return Response(
                {'detail': f'El schema "{schema_name}" ya está registrado.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Se busca antes de crear nada: el FK admite null, así que sin esta guarda
        # el contenedor quedaría con una suscripción sin tipo y precio 0 en vez de
        # fallar. El catálogo lo carga `cargar_geodata` en el schema público.
        suscripcion_tipo = CtnSuscripcionTipo.objects.filter(pk=SUSCRIPCION_TIPO_PRUEBA_ID).first()
        if suscripcion_tipo is None:
            return Response(
                {'detail': f'Falta el tipo de suscripción de prueba (id={SUSCRIPCION_TIPO_PRUEBA_ID}).'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # Uno en creación por usuario. Se cuenta en la base y no en el throttle
        # porque este sí tiene que valer con Redis caído. El lock sobre la fila del
        # usuario pone en fila dos POST suyos simultáneos: sin él, los dos verían
        # cero contenedores en creación y pasarían.
        SegUsuario.objects.select_for_update().filter(pk=request.user.pk).first()
        if CtnCliente.objects.filter(owner=request.user, estado=CtnCliente.ESTADO_CREANDO).exists():
            return Response(
                {'detail': 'Ya tienes un contenedor en creación. Espera a que termine.'},
                status=status.HTTP_409_CONFLICT,
            )

        cliente = CtnCliente(
            **serializador.validated_data,
            owner=request.user,
            estado=CtnCliente.ESTADO_CREANDO,
        )
        # En la instancia y no en la clase: `TenantTestCase`, el shell y el admin
        # siguen creando el schema al guardar.
        cliente.auto_create_schema = False
        try:
            # Savepoint propio: si el INSERT choca, la transacción de afuera sigue
            # usable para responder.
            with transaction.atomic():
                cliente.save()
        except IntegrityError:
            # Dos POST con el mismo nombre a la vez: los dos pasaron la validación
            # del serializer, y el índice único frena al segundo.
            return Response(
                {'detail': f'El schema "{schema_name}" ya está registrado.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # El schema vacío va acá y no en la tarea: `migrate_schemas` de cada deploy
        # recorre todos los CtnCliente y se cae con uno que no tenga schema —por
        # ejemplo, uno que quedó en `error` porque RabbitMQ no respondió—.
        # `CREATE SCHEMA` no toca ninguna tabla, así que no bloquea nada.
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema_name}"')

        CtnDominio.objects.create(domain=dominio, is_primary=True, tenant=cliente)

        # La membresía sí va acá, aunque su `UserTenantPermissions` lo crea la
        # tarea: vive en el schema del tenant, que todavía no tiene tablas. Así el
        # contenedor aparece en `lista-usuario` desde ya. El owner no necesita
        # grupos: `propietario` se salta TienePermisoModelo.
        SegUsuarioCliente.objects.create(
            usuario=request.user,
            cliente=cliente,
            propietario=True,
        )

        fecha_inicio = date.today()
        suscripcion = CtnSuscripcion.objects.create(
            cliente=cliente,
            usuario=request.user,
            suscripcion_tipo=suscripcion_tipo,
            fecha_inicio=fecha_inicio,
            fecha_fin=fecha_inicio + timedelta(days=DIAS_PRUEBA),
            frecuencia=CtnSuscripcion.FRECUENCIA_PRUEBA,
        )
        cliente.suscripcion = suscripcion
        cliente.save(update_fields=['suscripcion'])

        programar_creacion(cliente.pk)

        return Response(CtnClienteSerializer(cliente).data, status=status.HTTP_202_ACCEPTED)

    @extend_schema(
        summary='Estado de creación del contenedor',
        description=(
            'Para consultar mientras el contenedor se crea. `paso` dice en qué va '
            '(`esquema`, `migraciones`, `permisos`, `catalogos`) y solo viene en '
            '`creando`; puede faltar aunque esté creando, porque se guarda en caché.'
        ),
        responses={200: inline_serializer('ClienteEstadoSerializer', {
            'estado': serializers.ChoiceField(choices=CtnCliente.ESTADO_CHOICES),
            'paso': serializers.CharField(allow_null=True),
        })},
    )
    @action(detail=True, methods=['get'], url_path='estado')
    def estado(self, request, pk=None):
        cliente = self.get_object()
        paso = None
        if cliente.estado == CtnCliente.ESTADO_CREANDO:
            paso = cache.get(clave_paso(cliente.pk))
        return Response({'estado': cliente.estado, 'paso': paso})

    @extend_schema(
        summary='Reintentar la creación del contenedor',
        description=(
            'Vuelve a encolar la creación de un contenedor en `error`, o en `creando` '
            'hace más de 30 minutos (la tarea se perdió). Retoma donde quedó: lo ya '
            'migrado o cargado no se repite. Owner o administrador.'
        ),
        request=None,
        responses={
            202: CtnClienteSerializer,
            403: OpenApiResponse(
                inline_serializer('ClienteReintentarForbiddenSerializer', {'detail': serializers.CharField()}),
                description='No administra el contenedor',
            ),
            409: OpenApiResponse(
                inline_serializer('ClienteReintentarConflictoSerializer', {'detail': serializers.CharField()}),
                description='El contenedor está listo o se sigue creando',
            ),
        },
    )
    @action(detail=True, methods=['post'], url_path='reintentar')
    @transaction.atomic
    def reintentar(self, request, pk=None):
        # El filtro de `get_queryset` sin su `distinct`, que PostgreSQL no admite
        # con FOR UPDATE. El lock pone en fila dos reintentos simultáneos.
        cliente = CtnCliente.objects.select_for_update(of=('self',)).filter(
            pk=pk, segusuariocliente__usuario=request.user,
        ).first()
        if cliente is None:
            return Response(
                {'detail': f'El cliente con id "{pk}" no existe.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        # `es_superusuario` lee la membresía, en el público: sirve aunque el
        # schema del contenedor fallido no tenga tablas.
        if not cliente.es_superusuario(request.user):
            return Response(
                {'detail': 'Solo un administrador del contenedor puede reintentar su creación.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        atascado = (
            cliente.estado == CtnCliente.ESTADO_CREANDO
            and cliente.fecha_creacion is not None
            and cliente.fecha_creacion < timezone.now() - CREACION_ATASCADA
        )
        if cliente.estado != CtnCliente.ESTADO_ERROR and not atascado:
            detalle = (
                'El contenedor ya está listo.'
                if cliente.estado == CtnCliente.ESTADO_LISTO
                else 'El contenedor se está creando.'
            )
            return Response({'detail': detalle}, status=status.HTTP_409_CONFLICT)

        # Reintentar uno atascado dos veces seguidas encola dos tareas, y no pasa
        # nada: si coinciden, el candado de la tarea deja pasar solo a una, y si no,
        # la segunda lo encuentra `listo` y no hace nada.
        # `update` y no `save`: el `save` de django-tenants crea el schema en ese
        # mismo llamado si no lo encuentra, y eso es justo lo que no va en el request.
        CtnCliente.objects.filter(pk=cliente.pk).update(estado=CtnCliente.ESTADO_CREANDO)
        cliente.estado = CtnCliente.ESTADO_CREANDO
        programar_creacion(cliente.pk)

        return Response(CtnClienteSerializer(cliente).data, status=status.HTTP_202_ACCEPTED)

    @extend_schema(
        summary='Actualizar contenedor',
        responses={
            200: CtnClienteActualizarSerializer,
            403: OpenApiResponse(
                inline_serializer('ClienteForbiddenSerializer', {'detail': serializers.CharField()}),
                description='Sin permisos de superusuario en el contenedor',
            ),
            409: OpenApiResponse(
                inline_serializer('ClienteNoListoSerializer', {'detail': serializers.CharField()}),
                description='El contenedor no está listo',
            ),
        },
    )
    def update(self, request, *args, **kwargs):
        cliente = self.get_object()
        # Editar un contenedor que se está creando o falló no tiene sentido.
        if cliente.estado != CtnCliente.ESTADO_LISTO:
            return Response(
                {'detail': 'El contenedor todavía no está listo.'},
                status=status.HTTP_409_CONFLICT,
            )
        if not cliente.es_superusuario(request.user):
            return Response(
                {'detail': 'Solo un superusuario del contenedor puede modificarlo.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        return super().update(request, *args, **kwargs)

    @extend_schema(
        summary='Eliminar contenedor',
        description=(
            'Elimina el cliente y su schema. Solo el propietario, también si la '
            'creación falló (`estado: error`). Uno en `creando` no se puede eliminar '
            'hasta que termine.'
        ),
        responses={
            204: None,
            403: OpenApiResponse(
                inline_serializer('ClienteDeleteForbiddenSerializer', {'detail': serializers.CharField()}),
                description='No es el propietario',
            ),
            409: OpenApiResponse(
                inline_serializer('ClienteDeleteCreandoSerializer', {'detail': serializers.CharField()}),
                description='El contenedor se está creando',
            ),
        },
    )
    def destroy(self, request, *args, **kwargs):
        try:
            cliente = self.get_object()
        except (Http404, PermissionDenied):
            return Response(
                {'detail': f'El cliente con id "{kwargs.get("pk")}" no existe.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Borrarlo mientras la tarea corre sería tirarle el schema debajo.
        if cliente.estado == CtnCliente.ESTADO_CREANDO:
            return Response(
                {'detail': 'El contenedor se está creando. Espera a que termine.'},
                status=status.HTTP_409_CONFLICT,
            )

        # Solo el dueño, por su membresía: un administrador no lo elimina. Vive en
        # el público, así que sirve también para un contenedor en `error`, cuyo
        # schema puede no tener tablas.
        if not cliente.es_propietario(request.user):
            return Response(
                {'detail': 'Solo el propietario del contenedor puede eliminarlo.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Se leen antes: `delete` deja el pk en None.
        cliente_id, imagen_uuid = cliente.pk, cliente.imagen_uuid
        cliente.delete(force_drop=True)
        # Después del delete: si este fallara, el contenedor seguiría vivo y sin
        # imagen. Sin FK que cascade, nadie más la borraría de B2.
        if imagen_uuid:
            imagen_servicio.borrar(cliente_id, imagen_uuid)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        summary='Ingresar al contenedor',
        description=(
            'Marca `fecha_ultima_conexion` del contenedor con la hora actual. El front '
            'lo llama una vez al entrar a un contenedor, no en cada petición. '
            'Cualquier miembro; uno que no esté `listo` responde 409.'
        ),
        request=None,
        responses={
            200: inline_serializer('ClienteIngresarSerializer', {
                'fecha_ultima_conexion': serializers.DateTimeField(),
            }),
            409: OpenApiResponse(
                inline_serializer('ClienteIngresarNoListoSerializer', {'detail': serializers.CharField()}),
                description='El contenedor no está listo',
            ),
        },
    )
    @action(detail=True, methods=['post'], url_path='ingresar')
    def ingresar(self, request, pk=None):
        # `get_object` filtra por membresía: a uno ajeno le responde 404.
        cliente = self.get_object()
        if cliente.estado != CtnCliente.ESTADO_LISTO:
            return Response(
                {'detail': 'El contenedor todavía no está listo.'},
                status=status.HTTP_409_CONFLICT,
            )
        ahora = timezone.now()
        # `update` y no `save`: el `save` de django-tenants crea el schema si no lo
        # encuentra, y acá solo se cambia una columna del schema público.
        CtnCliente.objects.filter(pk=cliente.pk).update(fecha_ultima_conexion=ahora)
        return Response({'fecha_ultima_conexion': ahora})

    @extend_schema(
        summary='Imagen del contenedor',
        description=(
            '`POST` (multipart, campo `imagen`) la carga o la reemplaza: acepta JPEG, '
            'PNG o WEBP (máx 5 MB) y genera original (1024px) y thumbnail (320×320) '
            'en WEBP. `DELETE` la quita; quitarla a uno sin imagen no es error. Las '
            'dos responden el contenedor, con `imagen` e `imagen_thumbnail`. Owner o '
            'administrador.\n\n'
            'Es la imagen que identifica al contenedor en la interfaz, no el logotipo '
            'de los formatos impresos (`/general/configuracion/logotipo/`).'
        ),
        request=inline_serializer(
            name='ClienteImagenRequest',
            fields={'imagen': serializers.ImageField()},
        ),
        responses={
            200: CtnClienteSerializer,
            400: OpenApiResponse(
                inline_serializer('ClienteImagenErrorSerializer', {'detail': serializers.CharField()}),
                description='Falta el archivo o la imagen no sirve',
            ),
            403: OpenApiResponse(
                inline_serializer('ClienteImagenForbiddenSerializer', {'detail': serializers.CharField()}),
                description='No administra el contenedor',
            ),
        },
    )
    @action(
        detail=True, methods=['post', 'delete'], url_path='imagen',
        parser_classes=[MultiPartParser],
    )
    def imagen(self, request, pk=None):
        cliente = self.get_object()
        # La imagen vive en el schema público, y `es_superusuario` también: no
        # depende de que el schema del tenant esté listo.
        if not cliente.es_superusuario(request.user):
            return Response(
                {'detail': 'Solo un administrador del contenedor puede cambiar su imagen.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        if request.method == 'DELETE':
            imagen_servicio.quitar(cliente)
            return Response(CtnClienteSerializer(cliente).data)

        archivo = request.FILES.get('imagen')
        if not archivo:
            return Response({'detail': 'Campo imagen requerido.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            # Un fallo de B2 sale como ErrorDeAlmacenamiento (502) desde la capa
            # de backblaze; acá solo se traduce lo que es culpa del archivo.
            imagen_servicio.subir(archivo, cliente)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(CtnClienteSerializer(cliente).data)

    @extend_schema(
        summary='Transferir la propiedad del contenedor',
        description=(
            'Pasa la propiedad a otro miembro del contenedor (`usuario_cliente` es el id '
            'de su membresía). Solo el propietario, con su clave, y con el contenedor `listo`. '
            'El nuevo queda `propietario`; el anterior, como miembro '
            '`administrador`. Se borran las invitaciones pendientes '
            'que envió el anterior dueño. No pide aceptación del destino. Sin `X-Tenant`.'
        ),
        request=inline_serializer('ClienteTransferirRequest', {
            'usuario_cliente': serializers.IntegerField(),
            'password': serializers.CharField(),
        }),
        responses={
            200: CtnClienteSerializer,
            400: OpenApiResponse(
                inline_serializer('ClienteTransferirErrorSerializer', {'detail': serializers.CharField()}),
                description='Clave incorrecta, o membresía faltante, ajena, de soporte o propia',
            ),
            403: OpenApiResponse(description='No es el propietario'),
            404: OpenApiResponse(description='El contenedor no existe o no es miembro'),
            409: OpenApiResponse(description='El contenedor no está listo'),
        },
    )
    @action(detail=True, methods=['post'], url_path='transferir')
    @transaction.atomic
    def transferir(self, request, pk=None):
        # Sin el `distinct` de `get_queryset`, que PostgreSQL no admite con FOR
        # UPDATE. El lock pone en fila dos transferencias simultáneas.
        cliente = CtnCliente.objects.select_for_update(of=('self',)).filter(
            pk=pk, segusuariocliente__usuario=request.user,
        ).first()
        if cliente is None:
            return Response(
                {'detail': f'El cliente con id "{pk}" no existe.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not cliente.es_propietario(request.user):
            return Response(
                {'detail': 'Solo el propietario del contenedor puede transferir su propiedad.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        if cliente.estado != CtnCliente.ESTADO_LISTO:
            return Response(
                {'detail': 'El contenedor todavía no está listo.'}, status=status.HTTP_409_CONFLICT,
            )

        password = request.data.get('password')
        if not password or not isinstance(password, str):
            return Response({'detail': 'password es requerido.'}, status=status.HTTP_400_BAD_REQUEST)
        if not request.user.check_password(password):
            return Response({'detail': 'La clave es incorrecta.'}, status=status.HTTP_400_BAD_REQUEST)

        usuario_cliente_id = request.data.get('usuario_cliente')
        if not isinstance(usuario_cliente_id, int) or isinstance(usuario_cliente_id, bool):
            return Response(
                {'detail': 'usuario_cliente es requerido y debe ser un id.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Una membresía de otro contenedor responde igual que una inexistente.
        membresia = SegUsuarioCliente.objects.filter(pk=usuario_cliente_id, cliente=cliente).first()
        if membresia is None:
            return Response(
                {'detail': 'El usuario no es miembro de este contenedor.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if membresia.usuario_id == request.user.id:
            return Response(
                {'detail': 'Ya eres el propietario de este contenedor.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if membresia.soporte:
            return Response(
                {'detail': 'La propiedad no se puede transferir a un usuario de soporte.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        cliente.transferir_propiedad(membresia)
        return Response(CtnClienteSerializer(cliente).data)

    @extend_schema(
        summary='Listar contenedores del usuario',
        description='Retorna los clientes-tenant vinculados al usuario autenticado. Acepta `nombre` como query param para filtrar.',
        parameters=[
            inline_serializer('FiltroNombreSerializer', {'nombre': serializers.CharField(required=False)}),
        ],
        responses={200: CtnClienteListaUsuarioSerializer(many=True)},
    )
    @action(detail=False, methods=['get'], url_path='lista-usuario')
    def lista_usuario(self, request):
        membresias = SegUsuarioCliente.objects.filter(
            usuario=request.user,
            cliente__activo=True,
        ).select_related(
            'cliente__suscripcion__suscripcion_tipo',
        ).prefetch_related(
            Prefetch(
                'cliente__domains',
                queryset=CtnDominio.objects.filter(is_primary=True),
                to_attr='_dominio_primario',
            ),
            'aplicaciones',
            'grupos',
        ).order_by('cliente__nombre')

        nombre = request.query_params.get('nombre')
        if nombre:
            membresias = membresias.filter(cliente__nombre__icontains=nombre)

        pagina = self.paginate_queryset(membresias)
        return self.get_paginated_response(CtnClienteListaUsuarioSerializer(pagina, many=True).data)

    @extend_schema(
        summary='Panel del staff: todos los contenedores',
        description=(
            'Solo para el staff de la plataforma (`is_staff` en el schema público). Lista '
            'todos los contenedores, sean o no del usuario, con su estado, propietario, '
            'suscripción y cantidad de usuarios. Solo lee el schema público: no entra a '
            'ningún contenedor. Filtros: `nombre` (también busca en el schema), `estado` '
            '(creando/listo/error), `activo` y `suscripcion_vigente` (true/false).'
        ),
        parameters=[
            OpenApiParameter('nombre', str),
            OpenApiParameter('estado', str, enum=[valor for valor, _ in CtnCliente.ESTADO_CHOICES]),
            OpenApiParameter('activo', bool),
            OpenApiParameter('suscripcion_vigente', bool),
        ],
        responses={200: CtnClienteAdministrarSerializer(many=True)},
    )
    @action(detail=False, methods=['get'], url_path='administrar', permission_classes=[EsStaff])
    def administrar(self, request):
        # Vigente con la misma regla que `SuscripcionVigente`: hasta el día de
        # `fecha_fin` inclusive; sin suscripción, no vigente.
        clientes = CtnCliente.objects.exclude(
            schema_name=get_public_schema_name(),
        ).select_related(
            'owner', 'suscripcion__suscripcion_tipo',
        ).prefetch_related(
            Prefetch(
                'domains',
                queryset=CtnDominio.objects.filter(is_primary=True),
                to_attr='_dominio_primario',
            )
        ).annotate(
            # Los usuarios del cliente: el staff en soporte no cuenta.
            usuarios=Count('segusuariocliente', filter=Q(segusuariocliente__soporte=False), distinct=True),
            soporte_id=Subquery(
                SegUsuarioCliente.objects.filter(
                    cliente=OuterRef('pk'), usuario=request.user, soporte=True,
                ).values('id')[:1]
            ),
            suscripcion_vigente=Case(
                When(suscripcion__fecha_fin__gte=timezone.localdate(), then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ),
        ).order_by('nombre', 'id')

        nombre = request.query_params.get('nombre')
        if nombre:
            clientes = clientes.filter(Q(nombre__icontains=nombre) | Q(schema_name__icontains=nombre))

        estado = request.query_params.get('estado')
        if estado:
            estados = [valor for valor, _ in CtnCliente.ESTADO_CHOICES]
            if estado not in estados:
                return Response(
                    {'detail': f'estado debe ser uno de: {", ".join(estados)}.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            clientes = clientes.filter(estado=estado)

        for campo in ('activo', 'suscripcion_vigente'):
            valor = request.query_params.get(campo)
            if valor is None or valor == '':
                continue
            if valor.lower() not in ('true', 'false'):
                return Response(
                    {'detail': f'{campo} debe ser true o false.'}, status=status.HTTP_400_BAD_REQUEST,
                )
            clientes = clientes.filter(**{campo: valor.lower() == 'true'})

        pagina = self.paginate_queryset(clientes)
        return self.get_paginated_response(CtnClienteAdministrarSerializer(pagina, many=True).data)

    @extend_schema(
        summary='Abrir soporte en un contenedor',
        description=(
            'Solo staff con MFA activo. Hace al staff miembro del contenedor marcado como '
            '`soporte`, con todos los permisos: desde ahí entra con '
            '`X-Tenant` como cualquier miembro, aunque la suscripción esté vencida. No '
            'puede modificar ni eliminar el contenedor. No vence: se cierra con '
            '`DELETE /seguridad/usuario-cliente/<id>/`, que puede hacer él, el owner o un administrador. '
            'Responde la membresía con la forma de `lista-usuario`.'
        ),
        request=None,
        responses={
            201: CtnClienteListaUsuarioSerializer,
            403: OpenApiResponse(description='No es staff, o no tiene MFA activo'),
            404: OpenApiResponse(description='El contenedor no existe'),
            409: OpenApiResponse(description='No está listo, o ya es miembro'),
        },
    )
    @action(detail=True, methods=['post'], url_path='soporte', permission_classes=[EsStaff])
    def soporte(self, request, pk=None):
        cliente = CtnCliente.objects.exclude(schema_name=get_public_schema_name()).filter(pk=pk).first()
        if cliente is None:
            return Response(
                {'detail': f'El cliente con id "{pk}" no existe.'}, status=status.HTTP_404_NOT_FOUND,
            )

        # Una cuenta de staff con soporte abierto tiene acceso total a datos de
        # clientes: no se abre con solo la clave.
        mfa = getattr(request.user, 'mfa', None)
        if not (mfa and mfa.activo):
            return Response(
                {'detail': 'Debes tener MFA activo para abrir un soporte.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        # `add_user` escribe en el schema del tenant, que mientras se crea no tiene tablas.
        if cliente.estado != CtnCliente.ESTADO_LISTO:
            return Response(
                {'detail': 'El contenedor todavía no está listo.'}, status=status.HTTP_409_CONFLICT,
            )

        # Ya miembro —o ya en soporte—: entra con lo que tiene. Mezclar las dos
        # cosas en una sola membresía haría que cerrar el soporte lo sacara del
        # contenedor.
        try:
            membresia = cliente.add_user(
                request.user,
                soporte=True,
            )
        except ExistsError:
            return Response(
                {'detail': 'Ya eres miembro de este contenedor.'}, status=status.HTTP_409_CONFLICT,
            )

        return Response(CtnClienteListaUsuarioSerializer(membresia).data, status=status.HTTP_201_CREATED)
