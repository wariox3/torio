from rest_framework.routers import DefaultRouter

from turno.views import (
    TurProcesoViewSet,
    TurProgramacionSimulacionViewSet,
    TurProgramacionViewSet,
    TurProgramadorViewSet,
    TurPrototipoViewSet,
    TurPuestoViewSet,
    TurSecuenciaViewSet,
    TurSoporteDetalleViewSet,
    TurSoporteViewSet,
    TurTarjetaViewSet,
    TurTurnoViewSet,
)

router = DefaultRouter()
router.register(r'proceso', TurProcesoViewSet, basename='proceso')
router.register(r'programacion', TurProgramacionViewSet, basename='programacion')
router.register(r'programacion-simulacion', TurProgramacionSimulacionViewSet, basename='programacion-simulacion')
router.register(r'programador', TurProgramadorViewSet, basename='programador')
router.register(r'prototipo', TurPrototipoViewSet, basename='prototipo')
router.register(r'puesto', TurPuestoViewSet, basename='puesto')
router.register(r'secuencia', TurSecuenciaViewSet, basename='secuencia')
router.register(r'soporte', TurSoporteViewSet, basename='soporte')
router.register(r'soporte-detalle', TurSoporteDetalleViewSet, basename='soporte-detalle')
router.register(r'tarjeta', TurTarjetaViewSet, basename='tarjeta')
router.register(r'turno', TurTurnoViewSet, basename='turno')

urlpatterns = router.urls
