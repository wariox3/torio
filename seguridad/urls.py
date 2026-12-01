from django.urls import path
from rest_framework.routers import DefaultRouter

from seguridad.views import (
    LoginMfaReenviarView,
    LoginMfaView,
    LoginView,
    LogoutView,
    MeView,
    RefreshView,
    SegAccesoViewSet,
    SegGrupoViewSet,
    SegMfaViewSet,
    SegPermisoViewSet,
    SegRolViewSet,
    SegUsuarioClienteAplicacionViewSet,
    SegUsuarioClienteGrupoViewSet,
    SegUsuarioClientePermisoViewSet,
    SegUsuarioClienteViewSet,
    SegUsuarioViewSet,
)

router = DefaultRouter()
router.register(r'usuario', SegUsuarioViewSet)
router.register(r'usuario-cliente', SegUsuarioClienteViewSet, basename='usuario-cliente')
router.register(
    r'usuario-cliente-aplicacion', SegUsuarioClienteAplicacionViewSet,
    basename='usuario-cliente-aplicacion',
)
router.register(
    r'usuario-cliente-grupo', SegUsuarioClienteGrupoViewSet, basename='usuario-cliente-grupo',
)
router.register(
    r'usuario-cliente-permiso', SegUsuarioClientePermisoViewSet, basename='usuario-cliente-permiso',
)
router.register(r'rol', SegRolViewSet)
router.register(r'grupo', SegGrupoViewSet)
router.register(r'permiso', SegPermisoViewSet, basename='permiso')
router.register(r'mfa', SegMfaViewSet, basename='mfa')
router.register(r'acceso', SegAccesoViewSet, basename='acceso')

urlpatterns = [
    path('login/', LoginView.as_view()),
    path('login/mfa/', LoginMfaView.as_view()),
    path('login/mfa/reenviar/', LoginMfaReenviarView.as_view()),
    path('refresh/', RefreshView.as_view()),
    path('logout/', LogoutView.as_view()),
    path('me/', MeView.as_view()),
    *router.urls,
]
