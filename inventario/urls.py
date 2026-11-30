from rest_framework.routers import DefaultRouter

from inventario.views import InvAlmacenViewSet, InvExistenciaLoteViewSet, InvInformeViewSet

router = DefaultRouter()
router.register(r'almacen', InvAlmacenViewSet, basename='almacen')
router.register(r'existencia-lote', InvExistenciaLoteViewSet, basename='existencia-lote')
router.register(r'informe', InvInformeViewSet, basename='informe')

urlpatterns = router.urls
