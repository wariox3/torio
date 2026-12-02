from rest_framework.routers import DefaultRouter

from tesoreria.views import TesTarjetaViewSet

router = DefaultRouter()
router.register(r'tarjeta', TesTarjetaViewSet, basename='tarjeta')

urlpatterns = router.urls
