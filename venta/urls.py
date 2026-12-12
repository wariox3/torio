from rest_framework.routers import DefaultRouter

from venta.views import VenCajaViewSet, VenInformeViewSet, VenProcesoViewSet, VenTarjetaViewSet, VenTurnoDetalleViewSet, VenTurnoViewSet, VenUtilidadViewSet

router = DefaultRouter()
router.register(r'caja', VenCajaViewSet, basename='caja')
router.register(r'informe', VenInformeViewSet, basename='informe')
router.register(r'proceso', VenProcesoViewSet, basename='proceso')
router.register(r'tarjeta', VenTarjetaViewSet, basename='tarjeta')
router.register(r'turno', VenTurnoViewSet, basename='turno')
router.register(r'turno-detalle', VenTurnoDetalleViewSet, basename='turno-detalle')
router.register(r'utilidad', VenUtilidadViewSet, basename='utilidad')

urlpatterns = router.urls
