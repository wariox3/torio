from rest_framework.routers import DefaultRouter

from compra.views import ComProcesoViewSet, ComTarjetaViewSet, ComUtilidadViewSet

router = DefaultRouter()
router.register(r'proceso', ComProcesoViewSet, basename='proceso')
router.register(r'tarjeta', ComTarjetaViewSet, basename='tarjeta')
router.register(r'utilidad', ComUtilidadViewSet, basename='utilidad')

urlpatterns = router.urls
