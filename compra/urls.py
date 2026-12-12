from rest_framework.routers import DefaultRouter

from compra.views import ComProcesoViewSet, ComRecepcionViewSet, ComTarjetaViewSet, ComUtilidadViewSet

router = DefaultRouter()
router.register(r'proceso', ComProcesoViewSet, basename='proceso')
router.register(r'tarjeta', ComTarjetaViewSet, basename='tarjeta')
router.register(r'utilidad', ComUtilidadViewSet, basename='utilidad')
router.register(r'utilidad/recepcion', ComRecepcionViewSet, basename='utilidad-recepcion')

urlpatterns = router.urls
