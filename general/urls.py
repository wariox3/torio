from rest_framework.routers import DefaultRouter

from general.views import (
    GenAplicacionViewSet,
    GenArchivoViewSet,
    GenAsesorViewSet,
    GenBancoViewSet,
    GenCiudadViewSet,
    GenConfiguracionViewSet,
    GenConfiguracionUsuarioViewSet,
    GenContactoViewSet,
    GenCuentaBancoClaseViewSet,
    GenCuentaBancoTipoViewSet,
    GenCuentaBancoViewSet,
    GenDocumentoClaseViewSet,
    GenDocumentoConceptoCorreccionViewSet,
    GenDocumentoDetalleViewSet,
    GenDocumentoElectronicoErrorViewSet,
    GenDocumentoPagoViewSet,
    GenDocumentoTipoViewSet,
    GenDocumentoViewSet,
    GenElectronicoViewSet,
    GenEstadoViewSet,
    GenFestivoViewSet,
    GenFormaPagoViewSet,
    GenIdentificacionViewSet,
    GenImagenViewSet,
    GenImpuestoTipoViewSet,
    GenImpuestoViewSet,
    GenItemViewSet,
    GenItemEquivalenciaViewSet,
    GenLogViewSet,
    GenMetodoPagoViewSet,
    GenModalidadViewSet,
    GenModeloViewSet,
    GenPaisViewSet,
    GenParametroViewSet,
    GenPlantillaViewSet,
    GenPlazoPagoViewSet,
    GenPrecioDetalleViewSet,
    GenPrecioViewSet,
    GenResolucionViewSet,
    GenResponsabilidadViewSet,
    GenSectorViewSet,
    GenSedeViewSet,
    GenSeguridadGrupoViewSet,
    GenSeguridadGrupoDocumentoViewSet,
    GenSeguridadGrupoModeloViewSet,
    GenSeguridadGrupoPermisoViewSet,
    GenSeguridadPermisoViewSet,
    GenSeguridadUsuarioGrupoViewSet,
    GenSeguridadUsuarioDocumentoViewSet,
    GenSeguridadUsuarioModeloViewSet,
    GenSeguridadUsuarioPermisoViewSet,
    GenTarjetaViewSet,
    GenTipoPersonaViewSet,
)

router = DefaultRouter()
router.register(r'aplicacion', GenAplicacionViewSet, basename='aplicacion')
router.register(r'archivo', GenArchivoViewSet, basename='archivo')
router.register(r'asesor', GenAsesorViewSet, basename='asesor')
router.register(r'banco', GenBancoViewSet, basename='banco')
router.register(r'ciudad', GenCiudadViewSet, basename='ciudad')
router.register(r'configuracion', GenConfiguracionViewSet, basename='configuracion')
router.register(
    r'configuracion-usuario', GenConfiguracionUsuarioViewSet, basename='configuracion-usuario',
)
router.register(r'contacto', GenContactoViewSet, basename='contacto')
router.register(r'cuenta-banco', GenCuentaBancoViewSet, basename='cuenta-banco')
router.register(r'cuenta-banco-clase', GenCuentaBancoClaseViewSet, basename='cuenta-banco-clase')
router.register(r'cuenta-banco-tipo', GenCuentaBancoTipoViewSet, basename='cuenta-banco-tipo')
router.register(r'documento', GenDocumentoViewSet, basename='documento')
router.register(r'documento-clase', GenDocumentoClaseViewSet, basename='documento-clase')
router.register(r'documento-detalle', GenDocumentoDetalleViewSet, basename='documento-detalle')
router.register(r'documento-pago', GenDocumentoPagoViewSet, basename='documento-pago')
router.register(
    r'documento-electronico-error', GenDocumentoElectronicoErrorViewSet,
    basename='documento-electronico-error',
)
router.register(r'documento-tipo', GenDocumentoTipoViewSet, basename='documento-tipo')
router.register(r'estado', GenEstadoViewSet, basename='estado')
router.register(
    r'electronico', GenElectronicoViewSet, basename='electronico',
)
router.register(r'festivo', GenFestivoViewSet, basename='festivo')
router.register(r'forma-pago', GenFormaPagoViewSet, basename='forma-pago')
router.register(r'identificacion', GenIdentificacionViewSet, basename='identificacion')
router.register(r'imagen', GenImagenViewSet, basename='imagen')
router.register(r'impuesto', GenImpuestoViewSet, basename='impuesto')
router.register(r'impuesto-tipo', GenImpuestoTipoViewSet, basename='impuesto-tipo')
router.register(r'item', GenItemViewSet, basename='item')
router.register(r'item-equivalencia', GenItemEquivalenciaViewSet, basename='item-equivalencia')
router.register(r'log', GenLogViewSet, basename='log')
router.register(r'metodo-pago', GenMetodoPagoViewSet, basename='metodo-pago')
router.register(
    r'documento-concepto-correccion', GenDocumentoConceptoCorreccionViewSet,
    basename='documento-concepto-correccion',
)
router.register(r'modalidad', GenModalidadViewSet, basename='modalidad')
router.register(r'modelo', GenModeloViewSet, basename='modelo')
router.register(r'pais', GenPaisViewSet, basename='pais')
router.register(r'parametro', GenParametroViewSet, basename='parametro')
router.register(r'plantilla', GenPlantillaViewSet, basename='plantilla')
router.register(r'plazo-pago', GenPlazoPagoViewSet, basename='plazo-pago')
router.register(r'precio', GenPrecioViewSet, basename='precio')
router.register(r'precio-detalle', GenPrecioDetalleViewSet, basename='precio-detalle')
router.register(r'resolucion', GenResolucionViewSet, basename='resolucion')
router.register(r'responsabilidad', GenResponsabilidadViewSet, basename='responsabilidad')
router.register(r'sector', GenSectorViewSet, basename='sector')
router.register(r'sede', GenSedeViewSet, basename='sede')
router.register(r'seguridad-grupo', GenSeguridadGrupoViewSet, basename='seguridad-grupo')
router.register(
    r'seguridad-grupo-documento', GenSeguridadGrupoDocumentoViewSet,
    basename='seguridad-grupo-documento',
)
router.register(
    r'seguridad-grupo-modelo', GenSeguridadGrupoModeloViewSet, basename='seguridad-grupo-modelo',
)
router.register(
    r'seguridad-grupo-permiso', GenSeguridadGrupoPermisoViewSet, basename='seguridad-grupo-permiso',
)
router.register(r'seguridad-permiso', GenSeguridadPermisoViewSet, basename='seguridad-permiso')
router.register(
    r'seguridad-usuario-grupo', GenSeguridadUsuarioGrupoViewSet, basename='seguridad-usuario-grupo',
)
router.register(
    r'seguridad-usuario-documento', GenSeguridadUsuarioDocumentoViewSet,
    basename='seguridad-usuario-documento',
)
router.register(
    r'seguridad-usuario-modelo', GenSeguridadUsuarioModeloViewSet,
    basename='seguridad-usuario-modelo',
)
router.register(
    r'seguridad-usuario-permiso', GenSeguridadUsuarioPermisoViewSet,
    basename='seguridad-usuario-permiso',
)
router.register(r'tarjeta', GenTarjetaViewSet, basename='tarjeta')
router.register(r'tipo-persona', GenTipoPersonaViewSet, basename='tipo-persona')

urlpatterns = router.urls
