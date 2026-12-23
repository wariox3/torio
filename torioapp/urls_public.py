from django.conf import settings
from django.contrib import admin
from django.urls import include, path

# Rutas que sirve el schema público (gestión de tenants, super-admin, etc.).
urlpatterns = [
    path('admin/', admin.site.urls),
    path('contenedor/', include('contenedor.urls')),
    path('seguridad/', include('seguridad.urls')),
    # Herramientas externas, con llave de API (docs/integracion.md).
    path('integracion/', include('contenedor.urls_integracion')),
]

if settings.ENABLE_API_DOCS:
    from torioapp.urls_docs import CONTENEDOR, PUBLICO, rutas

    # Los dos schemas se sirven acá, sin `X-Tenant`, porque es lo único que el
    # navegador puede abrir: /api/docs/ el público y /api/contenedor/docs/ el de tenant.
    urlpatterns += rutas(PUBLICO)
    urlpatterns += rutas(CONTENEDOR, prefijo='api/contenedor/', sufijo='-contenedor')
