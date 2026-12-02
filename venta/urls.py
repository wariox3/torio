from rest_framework.routers import DefaultRouter

from venta.views import VenCajaViewSet, VenTarjetaViewSet, VenTurnoDetalleViewSet, VenTurnoViewSet

router = DefaultRouter()
router.register(r'caja', VenCajaViewSet, basename='caja')
router.register(r'tarjeta', VenTarjetaViewSet, basename='tarjeta')
router.register(r'turno', VenTurnoViewSet, basename='turno')
router.register(r'turno-detalle', VenTurnoDetalleViewSet, basename='turno-detalle')

urlpatterns = router.urls
