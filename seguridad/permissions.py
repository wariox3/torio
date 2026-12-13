from django.db import connection
from django.utils import timezone
from django_tenants.utils import get_public_schema_name
from rest_framework import permissions
from rest_framework.permissions import DjangoModelPermissions


class EsMiembroDelTenant(permissions.IsAuthenticated):
    """
    Requiere que el usuario autenticado pertenezca al tenant resuelto por
    `TenantHeaderMiddleware` a partir del header `X-Tenant`. En el schema público
    se omite la validación porque no aplica (allí no hay membresías de tenant).

    Es la única barrera entre contenedores para las vistas que se quedan con las
    permission_classes por defecto: el header lo pone el cliente, así que resolver
    el schema no autoriza nada por sí solo.
    """

    message = 'No tienes acceso a este contenedor.'

    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False

        tenant = connection.tenant
        if tenant is None or tenant.schema_name == get_public_schema_name():
            return True

        from seguridad.models import SegUsuarioCliente
        return SegUsuarioCliente.objects.filter(
            usuario=request.user,
            cliente=tenant,
        ).exists()


class EsStaff(permissions.IsAuthenticated):
    """
    Personal de la plataforma: `is_staff` en el schema público.

    Con django-tenant-users, `is_staff` no es una columna del usuario sino de sus
    permisos en el tenant activo (`UserTenantPermissions`), así que solo significa
    «staff de la plataforma» evaluado en el público. Fuera de él —con `X-Tenant`—
    se niega: ahí el mismo atributo diría si es staff de ese contenedor, que es
    otra cosa.
    """

    message = 'No tienes acceso a esta sección.'

    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        tenant = connection.tenant
        if tenant is not None and tenant.schema_name != get_public_schema_name():
            return False
        return bool(request.user.is_staff)


class SuscripcionVigente(permissions.BasePermission):
    """
    Bloquea el acceso al tenant cuando su suscripción no existe o está vencida.
    En el schema público se omite para no interrumpir flujos de renovación o
    administración del cliente.

    La fecha se compara contra la fecha actual en la zona horaria del proyecto
    (America/Bogota): una suscripción con fecha_fin = hoy sigue siendo válida
    hasta las 23:59 locales y deja de serlo a las 00:00 del día siguiente.

    Esta comprobación estuvo en un middleware (`SuscripcionActivaMiddleware`),
    que corría antes de que DRF autenticara: cualquier anónimo podía leer el
    estado de suscripción de un contenedor mandando su nombre en X-Tenant. Acá
    corre con el usuario ya resuelto, así que a un no autenticado DRF le
    responde 401 sin revelar nada del contenedor.
    """

    # dict en vez de str para conservar el cuerpo que devolvía el middleware:
    # DRF usa un `message` de tipo dict como body completo de la respuesta, así
    # que el front sigue recibiendo `codigo: 'suscripcion_vencida'`.
    message = {
        'detail': 'La suscripción del contenedor no está vigente.',
        'codigo': 'suscripcion_vencida',
    }

    def has_permission(self, request, view):
        tenant = connection.tenant
        if tenant is None or tenant.schema_name == get_public_schema_name():
            return True

        if self._vigente(tenant):
            return True
        # El staff en soporte entra igual: buena parte del soporte es justamente
        # por pagos. Solo se consulta cuando la suscripción no está vigente.
        from seguridad.models import SegUsuarioCliente
        return SegUsuarioCliente.objects.filter(
            usuario=request.user, cliente=tenant, soporte=True,
        ).exists()

    @staticmethod
    def _vigente(tenant):
        suscripcion_id = getattr(tenant, 'suscripcion_id', None)
        if suscripcion_id is None:
            return False

        from contenedor.models import CtnSuscripcion
        fecha_fin = CtnSuscripcion.objects.filter(
            pk=suscripcion_id,
        ).values_list('fecha_fin', flat=True).first()

        if fecha_fin is None:
            return False

        return fecha_fin >= timezone.localdate()


# Acciones de solo lectura que van por POST (el cuerpo lleva filtros): `lista`
# de `FiltrosDinamicosMixin` y `excel` de `ExportarExcelMixin`. Por método
# exigirían `add_<modelo>`; se evalúan como un GET, con `view_<modelo>`.
ACCIONES_LECTURA = frozenset({'lista', 'excel'})

# Acciones que no exigen permiso sobre el modelo, solo membresía y suscripción:
# `seleccionar` llena los selectores de otros formularios (un contacto en una
# factura), y quien no puede administrar el modelo igual necesita elegirlo.
ACCIONES_SIN_PERMISO_MODELO = frozenset({'seleccionar'})


class EscribeAdministrador(EsMiembroDelTenant):
    """
    Membresía + suscripción vigente para leer; para escribir, además, ser propietario
    o administrador del contenedor (`CtnCliente.es_superusuario`, que excluye soporte).

    Es para lo que decide los permisos de los demás: si se diera por un permiso,
    quien lo tuviera podría darse los que quisiera.
    """

    message = 'Solo un administrador del contenedor puede modificar los permisos.'

    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            self.message = EsMiembroDelTenant.message
            return False

        suscripcion = SuscripcionVigente()
        if not suscripcion.has_permission(request, view):
            self.message = suscripcion.message
            return False

        if (
            request.method in permissions.SAFE_METHODS
            or getattr(view, 'action', None) in ACCIONES_LECTURA
        ):
            return True

        return self._puede_escribir(request)

    def _puede_escribir(self, request):
        return connection.tenant.es_superusuario(request.user)


class EscribeSuperusuario(EscribeAdministrador):
    """
    Como `EscribeAdministrador`, pero también escribe soporte: para catálogos que se
    configuran sin permiso de modelo (cuentas y conceptos de nómina), que no deciden los
    permisos de nadie.
    """

    message = 'Solo un administrador del contenedor puede modificar esta configuración.'

    def _puede_escribir(self, request):
        return request.user.is_superuser


class SoloSuperusuario(EscribeSuperusuario):
    """
    Membresía + suscripción vigente + tener todo (propietario, administrador o soporte),
    también para leer.
    """

    message = 'Solo un administrador del contenedor puede consultar esto.'

    def has_permission(self, request, view):
        return super().has_permission(request, view) and self._puede_escribir(request)


class _DjangoModelPermissionsConVer(DjangoModelPermissions):
    """
    DjangoModelPermissions no exige nada en GET por defecto; acá sí exige
    `view_<modelo>`, también para las `ACCIONES_LECTURA` aunque vayan por POST.

    El modelo es el del queryset, salvo que el viewset declare `modelo_permiso`: un
    detalle que se decide con el permiso de su padre.
    """

    perms_map = {
        **DjangoModelPermissions.perms_map,
        'GET': ['%(app_label)s.view_%(model_name)s'],
    }

    def has_permission(self, request, view):
        if not request.user or (
            not request.user.is_authenticated and self.authenticated_users_only
        ):
            return False
        if getattr(view, '_ignore_model_permissions', False):
            return True

        metodo = 'GET' if getattr(view, 'action', None) in ACCIONES_LECTURA else request.method
        modelo = getattr(view, 'modelo_permiso', None) or self._queryset(view).model
        return request.user.has_perms(self.get_required_permissions(metodo, modelo))


class TienePermisoModelo(EsMiembroDelTenant):
    """
    Membresía en el tenant + suscripción vigente + permiso (leer/crear/editar/eliminar)
    sobre el modelo del ViewSet, resuelto con los permisos del usuario y de sus grupos en
    las tablas del contenedor (`SegUsuario.has_perm`).
    """

    message = 'No tienes permiso para realizar esta acción sobre este recurso.'

    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False

        suscripcion = SuscripcionVigente()
        if not suscripcion.has_permission(request, view):
            self.message = suscripcion.message
            return False

        if request.user.is_superuser:
            return True

        if getattr(view, 'action', None) in ACCIONES_SIN_PERMISO_MODELO:
            return True

        return _DjangoModelPermissionsConVer().has_permission(request, view)


class TienePermisoSeguridad(permissions.BasePermission):
    """
    Exige el informe, tarjeta, utilidad, proceso o función (`GenSeguridadPermiso`) que la vista
    declare para la acción en `permisos_seguridad`::

        permisos_seguridad = {'resumen_negocio': ('general', 'T', 'resumen_negocio')}

    El que vale para todo el viewset (una función) va en `permiso_seguridad`: rige las
    acciones que no estén en el dict, menos `seleccionar`::

        permiso_seguridad = ('humano', 'F', 'programacion')

    Una acción sin permiso declarado no exige nada acá. Va después de la membresía y
    la suscripción en `permission_classes`. Propietario, administrador y soporte lo
    tienen todo.
    """

    message = 'Sin permisos.'

    def has_permission(self, request, view):
        accion = getattr(view, 'action', None)
        permiso = getattr(view, 'permisos_seguridad', {}).get(accion)
        if permiso is None and accion not in ACCIONES_SIN_PERMISO_MODELO:
            permiso = getattr(view, 'permiso_seguridad', None)
        if permiso is None or request.user.is_superuser:
            return True

        from general.servicios.seguridad import tiene_permiso

        return tiene_permiso(request.user.pk, *permiso)
