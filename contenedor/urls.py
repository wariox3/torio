from rest_framework.routers import DefaultRouter

from contenedor.views import (
    CtnAplicacionViewSet,
    CtnArchivoViewSet,
    CtnCiudadViewSet,
    CtnClienteViewSet,
    CtnContactoViewSet,
    CtnEstadoViewSet,
    CtnEventoPagoViewSet,
    CtnIdentificacionViewSet,
    CtnInvitacionViewSet,
    CtnMesaAyudaViewSet,
    CtnMovimientoViewSet,
    CtnPaisViewSet,
    CtnPendienteViewSet,
    CtnRededocViewSet,
    CtnSolicitudViewSet,
    CtnSuscripcionTipoViewSet,
    CtnSuscripcionViewSet,
)

router = DefaultRouter()
router.register(r'aplicacion', CtnAplicacionViewSet, basename='aplicacion')
router.register(r'archivo', CtnArchivoViewSet, basename='archivo')
router.register(r'ciudad', CtnCiudadViewSet, basename='ciudad')
router.register(r'cliente', CtnClienteViewSet)
router.register(r'contacto', CtnContactoViewSet, basename='contacto')
router.register(r'estado', CtnEstadoViewSet, basename='estado')
router.register(r'evento-pago', CtnEventoPagoViewSet, basename='evento-pago')
router.register(r'identificacion', CtnIdentificacionViewSet, basename='identificacion')
router.register(r'mesa-ayuda', CtnMesaAyudaViewSet, basename='mesa-ayuda')
router.register(r'movimiento', CtnMovimientoViewSet, basename='movimiento')
router.register(r'pais', CtnPaisViewSet, basename='pais')
router.register(r'pendiente', CtnPendienteViewSet, basename='pendiente')
router.register(r'rededoc', CtnRededocViewSet, basename='rededoc')
router.register(r'solicitud', CtnSolicitudViewSet, basename='solicitud')
router.register(r'suscripcion', CtnSuscripcionViewSet, basename='suscripcion')
router.register(r'suscripcion-tipo', CtnSuscripcionTipoViewSet, basename='suscripcion-tipo')
router.register(r'invitacion', CtnInvitacionViewSet, basename='invitacion')

urlpatterns = router.urls
