from rest_framework.routers import DefaultRouter

from tesoreria.views import TesInformeViewSet, TesProcesoViewSet, TesTarjetaViewSet

router = DefaultRouter()
router.register(r'informe', TesInformeViewSet, basename='informe')
router.register(r'proceso', TesProcesoViewSet, basename='proceso')
router.register(r'tarjeta', TesTarjetaViewSet, basename='tarjeta')

urlpatterns = router.urls
