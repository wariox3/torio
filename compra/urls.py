from rest_framework.routers import DefaultRouter

from compra.views import ComTarjetaViewSet

router = DefaultRouter()
router.register(r'tarjeta', ComTarjetaViewSet, basename='tarjeta')

urlpatterns = router.urls
