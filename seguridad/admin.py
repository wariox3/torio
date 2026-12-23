from django.contrib import admin

from seguridad.models import SegAcceso, SegLlaveApi


@admin.register(SegAcceso)
class SegAccesoAdmin(admin.ModelAdmin):
    """
    Bitácora de ingresos, de solo lectura.

    Las tres acciones de escritura van en False a propósito: un registro de auditoría
    que se puede editar o borrar desde el admin deja de servir como registro de
    auditoría. Se consulta acá y se corrige, si hiciera falta, en la base.
    """

    list_display = ['fecha', 'email', 'resultado', 'metodo_ingreso', 'ip', 'metodo_mfa',
                    'dispositivo_recordado', 'codigo_respaldo']
    list_filter = ['resultado', 'metodo_ingreso', 'metodo_mfa', 'dispositivo_recordado',
                   'codigo_respaldo', 'fecha']
    search_fields = ['email', 'ip']
    date_hierarchy = 'fecha'
    list_select_related = ['usuario']

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(SegLlaveApi)
class SegLlaveApiAdmin(admin.ModelAdmin):
    """
    Las llaves de `/integracion/`. Acá solo se consultan y se desactivan: crearlas va por
    `crear_llave_api`, que es quien muestra la credencial.
    """

    list_display = ['nombre', 'prefijo', 'activa', 'fecha_vence', 'ultimo_uso']
    list_filter = ['activa']
    fields = ['nombre', 'prefijo', 'activa', 'fecha_creacion', 'fecha_vence', 'ultimo_uso']
    readonly_fields = ['nombre', 'prefijo', 'fecha_creacion', 'fecha_vence', 'ultimo_uso']

    def has_add_permission(self, request):
        return False
