from rest_framework.routers import DefaultRouter

from cartera.views import CarInformeViewSet, CarProcesoViewSet, CarTarjetaViewSet

router = DefaultRouter()
router.register(r'informe', CarInformeViewSet, basename='informe')
router.register(r'proceso', CarProcesoViewSet, basename='proceso')
router.register(r'tarjeta', CarTarjetaViewSet, basename='tarjeta')

urlpatterns = router.urls
