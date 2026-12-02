from rest_framework.routers import DefaultRouter

from cartera.views import CarTarjetaViewSet

router = DefaultRouter()
router.register(r'tarjeta', CarTarjetaViewSet, basename='tarjeta')

urlpatterns = router.urls
