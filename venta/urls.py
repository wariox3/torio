from rest_framework.routers import DefaultRouter

from venta.views import VenCajaViewSet, VenTarjetaViewSet, VenTurnoViewSet

router = DefaultRouter()
router.register(r'caja', VenCajaViewSet, basename='caja')
router.register(r'tarjeta', VenTarjetaViewSet, basename='tarjeta')
router.register(r'turno', VenTurnoViewSet, basename='turno')

urlpatterns = router.urls
