from rest_framework.routers import SimpleRouter

from contenedor.views.integracion import (
    IntegracionClienteViewSet,
    IntegracionEventoPagoViewSet,
    IntegracionMovimientoViewSet,
    IntegracionSuscripcionViewSet,
)

# `SimpleRouter` y no `DefaultRouter`: la raíz de este último usa la autenticación por
# defecto, y acá no se entra con sesión.
router = SimpleRouter()
router.register(r'cliente', IntegracionClienteViewSet, basename='integracion-cliente')
router.register(r'evento-pago', IntegracionEventoPagoViewSet, basename='integracion-evento-pago')
router.register(r'movimiento', IntegracionMovimientoViewSet, basename='integracion-movimiento')
router.register(r'suscripcion', IntegracionSuscripcionViewSet, basename='integracion-suscripcion')

urlpatterns = router.urls
