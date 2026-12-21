"""
Permisos dentro de un contenedor (`docs/permisos.md`).

Quién tiene todo sale de la membresía, en el público (`SegUsuarioCliente.propietario`,
`administrador`, `soporte`). Lo que puede un miembro normal sale de las tablas del
contenedor: `GenSeguridadUsuarioModelo` y los `GenSeguridadGrupoModelo` de sus
`GenSeguridadUsuarioGrupo` para los modelos (`TienePermisoModelo`), y
`GenSeguridadUsuarioPermiso`/`GenSeguridadGrupoPermiso` para las tarjetas
(`TienePermisoSeguridad`). El menú y los pendientes salen de sus aplicaciones
(`SegUsuarioClienteAplicacion`).

Hace falta un contenedor real, con su schema migrado, porque las peticiones entran
con `X-Tenant`. Se crea una sola vez para el módulo (`setUpModule`), igual que en
`contenedor/tests_soporte.py`: cada `TestCase` revierte lo suyo.

Las peticiones llevan un JWT de verdad, así que en cada una la autenticación vuelve a
leer el usuario y sus permisos no quedan en caché de una petición a la otra.

Correr solo esto:

    python manage.py test seguridad.tests_permisos
"""

import json
from datetime import timedelta
from pathlib import Path

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django_tenants.utils import get_public_schema_name, schema_context, tenant_context
from rest_framework_simplejwt.tokens import RefreshToken
from tenant_users.permissions.models import UserTenantPermissions

from contenedor.models import (
    CtnAplicacion,
    CtnCliente,
    CtnDominio,
    CtnInvitacion,
    CtnPendiente,
    CtnPendienteTipo,
    CtnSuscripcion,
    CtnSuscripcionTipo,
)
from general.models import (
    GenAplicacion,
    GenDocumentoTipo,
    GenModelo,
    GenSeguridadGrupo,
    GenSeguridadGrupoDocumento,
    GenSeguridadGrupoModelo,
    GenSeguridadGrupoPermiso,
    GenSeguridadPermiso,
    GenSeguridadUsuarioDocumento,
    GenSeguridadUsuarioGrupo,
    GenSeguridadUsuarioModelo,
    GenSeguridadUsuarioPermiso,
)
from general.servicios.seguridad import (
    ACCIONES_DOCUMENTO,
    asignar_permisos_iniciales,
    eliminar_permisos_usuario,
)
from seguridad.models import SegUsuario, SegUsuarioCliente, SegUsuarioClienteAplicacion

ESQUEMA = 'permisos_membresia'
RUTA_ITEM = '/general/item/'
RUTA_CONTACTO = '/general/contacto/'
RUTA_RESUMEN_NEGOCIO = '/general/tarjeta/resumen-negocio/?periodo=mes'
RUTA_PERMISOS_USUARIO = '/general/seguridad-permiso/usuario/'
ACCIONES = ('leer', 'crear', 'editar', 'eliminar')
TODO = dict.fromkeys(ACCIONES, True)

# La migración 0066 siembra las aplicaciones: 1 Venta, 2 Compra… 7 Contabilidad.
VENTA, COMPRA, CONTABILIDAD = 1, 2, 7


def _sin_search_path(consultas):
    return [c['sql'] for c in consultas.captured_queries if not c['sql'].startswith('SET search_path')]


class Escenario:
    cliente = None
    owner = None
    tipo = None


def _usuario(email):
    """Idempotente: con `--keepdb` el usuario sobrevive de una corrida a otra."""
    usuario, _ = SegUsuario.objects.get_or_create(
        email=email, defaults={'is_active': True, 'is_verified': True},
    )
    return usuario


def _cargar_catalogo(schema, archivo):
    """El schema recién creado no tiene catálogos: se cargan del JSON los que hacen falta."""
    with open(archivo) as fuente:
        contenido = json.load(fuente)
    modelo = {
        'general.GenAplicacion': GenAplicacion,
        'general.GenModelo': GenModelo,
        'general.GenSeguridadPermiso': GenSeguridadPermiso,
    }[contenido['model']]
    with schema_context(schema):
        for fila in contenido['data']:
            modelo.objects.get_or_create(id=fila['id'], defaults=fila)


def setUpModule():
    from general.signals import limpiar_caches

    limpiar_caches()
    with schema_context(get_public_schema_name()):
        Escenario.owner = _usuario('owner.permisos@ejemplo.com')
        Escenario.tipo, _ = CtnSuscripcionTipo.objects.get_or_create(
            id=95, defaults={'nombre': 'Plan permisos', 'precio': 0, 'suscripcion_categoria_id': 95},
        )
        cliente = CtnCliente(
            schema_name=ESQUEMA, nombre='Contenedor permisos', celular='+573000000000',
            correo='permisos@ejemplo.com', owner=Escenario.owner,
        )
        cliente.save(verbosity=0)
        CtnDominio.objects.create(tenant=cliente, domain='permisos.torio.test', is_primary=True)
        hoy = timezone.localdate()
        suscripcion = CtnSuscripcion.objects.create(
            cliente=cliente, usuario=Escenario.owner, suscripcion_tipo=Escenario.tipo,
            fecha_inicio=hoy - timedelta(days=1), fecha_fin=hoy + timedelta(days=30),
            frecuencia=CtnSuscripcion.FRECUENCIA_PRUEBA,
        )
        CtnCliente.objects.filter(pk=cliente.pk).update(suscripcion=suscripcion)
        cliente.refresh_from_db()
        cliente.add_user(Escenario.owner, propietario=True)
        Escenario.cliente = cliente
    _cargar_catalogo(ESQUEMA, 'general/catalogos/00_aplicacion.json')
    _cargar_catalogo(ESQUEMA, 'general/catalogos/15_modelo.json')
    _cargar_catalogo(ESQUEMA, 'general/catalogos/23_seguridad_permiso.json')
    # De los tipos solo importan el id, el nombre y la aplicación: las otras FK (clase,
    # comprobante) no se cargan.
    with open('general/catalogos/11_documento_tipo.json') as fuente, schema_context(ESQUEMA):
        GenDocumentoTipo.objects.bulk_create(
            [GenDocumentoTipo(id=f['id'], nombre=f['nombre'], aplicacion_id=f['aplicacion_id']) for f in json.load(fuente)['data']],
            ignore_conflicts=True,
        )


def tearDownModule():
    from general.signals import limpiar_caches

    with schema_context(get_public_schema_name()):
        if Escenario.cliente is not None:
            SegUsuarioCliente.objects.filter(cliente=Escenario.cliente).delete()
            CtnCliente.objects.filter(pk=Escenario.cliente.pk).update(suscripcion=None)
            CtnSuscripcion.objects.filter(cliente=Escenario.cliente).delete()
            CtnDominio.objects.filter(tenant=Escenario.cliente).delete()
            Escenario.cliente.delete(force_drop=True)
    limpiar_caches()


class PermisosBase(TestCase):
    """
    Las filas del schema del contenedor no las revierte el `TestCase` (va por la
    conexión, pero en otro schema que la prueba no limpia): se borran a mano.
    """

    def setUp(self):
        cache.clear()
        self.addCleanup(connection.set_schema_to_public)
        self.addCleanup(self._limpiar_contenedor)
        self.cliente = Escenario.cliente

    @staticmethod
    def _limpiar_contenedor():
        with schema_context(ESQUEMA):
            for modelo in (
                GenSeguridadUsuarioModelo, GenSeguridadUsuarioDocumento, GenSeguridadUsuarioPermiso,
                GenSeguridadUsuarioGrupo, GenSeguridadGrupoModelo, GenSeguridadGrupoDocumento, GenSeguridadGrupoPermiso, GenSeguridadGrupo,
            ):
                modelo.objects.all().delete()

    # ---- armado ----

    @staticmethod
    def _modelo(clase):
        with schema_context(ESQUEMA):
            return GenModelo.objects.get(clase=clase)

    @staticmethod
    def _permiso(app, codigo, tipo='T'):
        with schema_context(ESQUEMA):
            return GenSeguridadPermiso.objects.get(aplicacion__codigo=app, tipo=tipo, codigo=codigo)

    def _miembro(self, email='miembro.permisos@ejemplo.com', modelos=None, permisos=(), grupos=(),
                 aplicaciones=(), **membresia):
        """
        `modelos`: {clase: {acción: bool}} propios del usuario. `permisos`: [(app,
        código, permitir)] propios, con un cuarto elemento para un tipo distinto de
        tarjeta (`'I'`, `'U'`, `'P'`). `grupos`: [{'modelos': …, 'permisos': …}], cada uno
        un `GenSeguridadGrupo` nuevo con esas filas.
        """
        usuario = _usuario(email)
        fila = SegUsuarioCliente.objects.create(usuario=usuario, cliente=self.cliente, **membresia)
        for aplicacion_id in aplicaciones:
            SegUsuarioClienteAplicacion.objects.create(usuario_cliente=fila, aplicacion_id=aplicacion_id)
        with schema_context(ESQUEMA):
            for clase, acciones in (modelos or {}).items():
                GenSeguridadUsuarioModelo.objects.create(
                    usuario_id=usuario.pk, modelo=self._modelo(clase), **acciones,
                )
            for app, codigo, permitir, *tipo in permisos:
                GenSeguridadUsuarioPermiso.objects.create(
                    usuario_id=usuario.pk, permiso=self._permiso(app, codigo, *tipo), permitir=permitir,
                )
            for indice, grupo_datos in enumerate(grupos):
                grupo = GenSeguridadGrupo.objects.create(nombre=f'{email} {indice}')
                GenSeguridadUsuarioGrupo.objects.create(usuario_id=usuario.pk, grupo=grupo)
                for clase, acciones in grupo_datos.get('modelos', {}).items():
                    GenSeguridadGrupoModelo.objects.create(grupo=grupo, modelo=self._modelo(clase), **acciones)
                for app, codigo, permitir, *tipo in grupo_datos.get('permisos', ()):
                    GenSeguridadGrupoPermiso.objects.create(
                        grupo=grupo, permiso=self._permiso(app, codigo, *tipo), permitir=permitir,
                    )
        return usuario, fila

    @staticmethod
    def _headers(usuario, tenant=None):
        cabeceras = {'authorization': f'Bearer {RefreshToken.for_user(usuario).access_token}'}
        if tenant:
            cabeceras['x-tenant'] = tenant
        return {'headers': cabeceras}

    def _get(self, ruta, usuario, tenant=ESQUEMA, **kwargs):
        return self.client.get(ruta, **kwargs, **self._headers(usuario, tenant))

    def _post(self, ruta, datos, usuario, tenant=ESQUEMA):
        return self.client.post(
            ruta, datos, content_type='application/json', **self._headers(usuario, tenant),
        )

    def _delete(self, ruta, usuario, tenant=ESQUEMA):
        return self.client.delete(ruta, **self._headers(usuario, tenant))


# --------------------------------------------------------------------------- #
# La regla de los modelos: lo propio y lo de los grupos se suma
# --------------------------------------------------------------------------- #

class ReglaDePermisosTests(PermisosBase):

    def test_sin_filas_no_puede_nada(self):
        usuario, _ = self._miembro()

        self.assertEqual(self._get(RUTA_ITEM, usuario).status_code, 403)

    def test_cada_accion_es_un_metodo(self):
        """leer → GET, crear → POST, editar → PATCH, eliminar → DELETE."""
        for accion, (metodo, esperado) in {
            'leer': ('get', 200), 'crear': ('post', 400), 'editar': ('patch', 404), 'eliminar': ('delete', 404),
        }.items():
            with self.subTest(accion=accion):
                usuario, fila = self._miembro(f'{accion}.permisos@ejemplo.com', modelos={'GenItem': {accion: True}})
                for otro, (otro_metodo, _) in {
                    'leer': ('get', 0), 'crear': ('post', 0), 'editar': ('patch', 0), 'eliminar': ('delete', 0),
                }.items():
                    ruta = RUTA_ITEM if otro_metodo in ('get', 'post') else f'{RUTA_ITEM}999999/'
                    respuesta = getattr(self.client, otro_metodo)(
                        ruta, {}, content_type='application/json', **self._headers(usuario, ESQUEMA),
                    )
                    self.assertEqual(respuesta.status_code, esperado if otro == accion else 403, otro)
                fila.delete()

    def test_un_grupo_da_sus_modelos_y_solo_esos(self):
        usuario, _ = self._miembro(grupos=[{'modelos': {'GenItem': {'leer': True, 'crear': True}}}])

        self.assertEqual(self._get(RUTA_ITEM, usuario).status_code, 200)
        creado = self._post(RUTA_ITEM, {'nombre': 'Item permitido'}, usuario)
        self.assertEqual(creado.status_code, 201, creado.content)
        self.assertEqual(self._delete(f'{RUTA_ITEM}{creado.json()["id"]}/', usuario).status_code, 403)
        self.assertEqual(self._get(RUTA_CONTACTO, usuario).status_code, 403)

    def test_un_false_no_quita_lo_que_da_otra_fila(self):
        usuario, _ = self._miembro(
            modelos={'GenItem': dict.fromkeys(ACCIONES, False)},
            grupos=[{'modelos': {'GenItem': {'leer': True}}}, {'modelos': {'GenItem': {'leer': False}}}],
        )

        self.assertEqual(self._get(RUTA_ITEM, usuario).status_code, 200)

    def test_propietario_administrador_y_soporte_pueden_todo_sin_filas(self):
        for marca in ('administrador', 'soporte'):
            with self.subTest(marca=marca):
                usuario, fila = self._miembro(f'{marca}.todo@ejemplo.com', **{marca: True})
                self.assertEqual(self._get(RUTA_ITEM, usuario).status_code, 200)
                self.assertEqual(self._get(RUTA_CONTACTO, usuario).status_code, 200)
                fila.delete()
        self.assertEqual(self._get(RUTA_ITEM, Escenario.owner).status_code, 200)

    def test_userTenantPermissions_no_autoriza(self):
        """Lo de la librería, aunque diga superusuario, no cuenta dentro del contenedor."""
        usuario, _ = self._miembro()
        with schema_context(ESQUEMA):
            UserTenantPermissions.objects.create(profile=usuario, is_superuser=True)

        self.assertEqual(self._get(RUTA_ITEM, usuario).status_code, 403)

    def test_las_filas_de_quien_ya_no_es_miembro_no_cuentan(self):
        """`usuario_id` va sin FK: pueden quedar filas de alguien que salió."""
        usuario, fila = self._miembro(modelos={'GenItem': TODO})
        fila.delete()

        self.assertEqual(self._get(RUTA_ITEM, usuario).status_code, 403)

    def test_lista_y_excel_exigen_solo_leer(self):
        usuario, _ = self._miembro(modelos={'GenItem': {'leer': True}})

        self.assertEqual(self._post(f'{RUTA_ITEM}lista/', {}, usuario).status_code, 200)
        self.assertEqual(self._post(f'{RUTA_ITEM}excel/', {}, usuario).status_code, 200)
        self.assertEqual(self._post(RUTA_ITEM, {'nombre': 'No'}, usuario).status_code, 403)

    def test_seleccionar_no_exige_permiso(self):
        usuario, _ = self._miembro()

        self.assertEqual(self._get(f'{RUTA_ITEM}seleccionar/', usuario).status_code, 200)

    def test_documento_no_valida_permisos(self):
        """`GenModelo.CLASES_SIN_VALIDACION`: basta con ser miembro."""
        usuario, _ = self._miembro()

        self.assertEqual(self._post('/general/documento/lista/', {}, usuario).status_code, 200)
        self.assertEqual(
            self._post('/general/documento/lista/', {}, _usuario('ajeno.doc@ejemplo.com')).status_code, 403,
        )


class HasPermTests(PermisosBase):
    """`SegUsuario.has_perm` y compañía, sin pasar por una vista."""

    def test_calcula_una_vez_por_peticion(self):
        self._miembro(modelos={'GenItem': {'leer': True, 'crear': True}})
        usuario = SegUsuario.objects.get(email='miembro.permisos@ejemplo.com')

        with tenant_context(self.cliente):
            with CaptureQueriesContext(connection) as consultas:
                self.assertTrue(usuario.has_perm('general.view_genitem'))
            # La membresía + los permisos del contenedor. El `SET search_path` que
            # django-tenants pone antes de cada una no es una consulta de datos.
            self.assertEqual(len(_sin_search_path(consultas)), 2)
            with CaptureQueriesContext(connection) as consultas:
                self.assertTrue(usuario.has_perm('general.add_genitem'))
                self.assertFalse(usuario.has_perm('general.delete_genitem'))
                self.assertTrue(usuario.has_perms(['general.view_genitem', 'general.add_genitem']))
                self.assertTrue(usuario.has_module_perms('general'))
                self.assertFalse(usuario.has_module_perms('contabilidad'))
                self.assertEqual(
                    usuario.get_all_permissions(), {'general.view_genitem', 'general.add_genitem'},
                )
                self.assertFalse(usuario.is_superuser)
            self.assertEqual(_sin_search_path(consultas), [])

    def test_sin_membresia_no_tiene_nada(self):
        usuario = SegUsuario.objects.get(pk=_usuario('ajeno.permisos@ejemplo.com').pk)

        with tenant_context(self.cliente):
            self.assertFalse(usuario.has_perm('general.view_genitem'))
            self.assertFalse(usuario.is_superuser)
            self.assertEqual(usuario.get_all_permissions(), set())

    def test_inactivo_no_tiene_nada(self):
        usuario, _ = self._miembro(administrador=True)
        SegUsuario.objects.filter(pk=usuario.pk).update(is_active=False)
        usuario = SegUsuario.objects.get(pk=usuario.pk)

        with tenant_context(self.cliente):
            self.assertFalse(usuario.has_perm('general.view_genitem'))
            self.assertFalse(usuario.has_module_perms('general'))

    def test_administrador_tiene_todos_los_permisos(self):
        usuario, _ = self._miembro(administrador=True)
        usuario = SegUsuario.objects.get(pk=usuario.pk)

        with tenant_context(self.cliente):
            self.assertTrue(usuario.is_superuser)
            self.assertTrue(usuario.has_perm('contabilidad.delete_concuenta'))
            self.assertIn('general.view_genitem', usuario.get_all_permissions())

    def test_en_el_publico_se_comporta_como_la_libreria(self):
        """Ahí `is_staff`/`is_superuser` son de la plataforma, no de un contenedor."""
        usuario, _ = self._miembro(administrador=True)
        UserTenantPermissions.objects.create(profile=usuario, is_staff=True)
        usuario = SegUsuario.objects.get(pk=usuario.pk)

        self.assertTrue(usuario.is_staff)
        # Administrar un contenedor no lo hace superusuario de la plataforma.
        self.assertFalse(usuario.is_superuser)


# --------------------------------------------------------------------------- #
# Tarjetas: `TienePermisoSeguridad`
# --------------------------------------------------------------------------- #

class PermisoDeTarjetaTests(PermisosBase):

    def test_sin_el_permiso_403_sin_permisos(self):
        usuario, _ = self._miembro()

        respuesta = self._get(RUTA_RESUMEN_NEGOCIO, usuario)

        self.assertEqual(respuesta.status_code, 403)
        self.assertEqual(respuesta.json()['detail'], 'Sin permisos.')

    def test_lo_da_la_fila_propia_o_la_del_grupo_con_permitir(self):
        casos = {
            'propia': {'permisos': [('general', 'resumen_negocio', True)]},
            'grupo': {'grupos': [{'permisos': [('general', 'resumen_negocio', True)]}]},
        }
        for caso, filas in casos.items():
            with self.subTest(caso=caso):
                usuario, fila = self._miembro(f'{caso}.tarjeta@ejemplo.com', **filas)
                self.assertEqual(self._get(RUTA_RESUMEN_NEGOCIO, usuario).status_code, 200)
                fila.delete()

    def test_permitir_false_no_lo_da(self):
        usuario, _ = self._miembro(
            permisos=[('general', 'resumen_negocio', False)],
            grupos=[{'permisos': [('general', 'resumen_negocio', False)]}],
        )

        self.assertEqual(self._get(RUTA_RESUMEN_NEGOCIO, usuario).status_code, 403)

    def test_el_permiso_de_una_tarjeta_no_abre_otra(self):
        usuario, _ = self._miembro(permisos=[('cartera', 'resumen', True)])

        self.assertEqual(self._get('/cartera/tarjeta/resumen/', usuario).status_code, 200)
        self.assertEqual(self._get('/tesoreria/tarjeta/resumen/', usuario).status_code, 403)
        self.assertEqual(self._get(RUTA_RESUMEN_NEGOCIO, usuario).status_code, 403)

    def test_quien_tiene_todo_las_ve_sin_filas(self):
        self.assertEqual(self._get(RUTA_RESUMEN_NEGOCIO, Escenario.owner).status_code, 200)


# --------------------------------------------------------------------------- #
# Informes, utilidades y procesos de los módulos: cada ruta, su permiso
# --------------------------------------------------------------------------- #

# (ruta, cuerpo, permiso). El cuerpo vacío de `emitir/` no llega a emitir nada:
# con permiso responde 400 por los `ids`. Igual el salario mínimo, por sus campos.
RUTAS_MODULO = (
    ('/venta/informe/venta-item/', {}, ('venta', 'venta_item', True, 'I')),
    ('/venta/informe/pedido-cliente-pendiente/', {}, ('venta', 'pedido_cliente_pendiente', True, 'I')),
    ('/venta/utilidad/emitir-electronico/', {}, ('venta', 'emitir_electronico', True, 'U')),
    ('/venta/utilidad/emitir-electronico/emitir/', {}, ('venta', 'emitir_electronico', True, 'U')),
    ('/venta/proceso/regenerar-afectado/', {}, ('venta', 'regenerar_afectado', True, 'P')),
    ('/compra/utilidad/emitir-electronico/', {}, ('compra', 'emitir_electronico', True, 'U')),
    ('/compra/utilidad/emitir-electronico/emitir/', {}, ('compra', 'emitir_electronico', True, 'U')),
    ('/compra/proceso/regenerar-afectado/', {}, ('compra', 'regenerar_afectado', True, 'P')),
    ('/tesoreria/informe/pagar-pendiente/', {}, ('tesoreria', 'pagar_pendiente', True, 'I')),
    ('/tesoreria/informe/pagar-corte/', {'fecha': '2026-11-30'}, ('tesoreria', 'pagar_corte', True, 'I')),
    ('/tesoreria/proceso/validar-cartera/', {}, ('tesoreria', 'validar_cartera', True, 'P')),
    ('/cartera/informe/cobrar-pendiente/', {}, ('cartera', 'cobrar_pendiente', True, 'I')),
    ('/cartera/informe/cobrar-corte/', {'fecha': '2026-11-30'}, ('cartera', 'cobrar_corte', True, 'I')),
    ('/cartera/proceso/validar-cartera/', {}, ('cartera', 'validar_cartera', True, 'P')),
    ('/inventario/informe/existencia/', {}, ('inventario', 'existencia', True, 'I')),
    ('/inventario/informe/existencia-almacen/', {}, ('inventario', 'existencia_almacen', True, 'I')),
    ('/inventario/informe/existencia-lote/', {}, ('inventario', 'existencia_lote', True, 'I')),
    ('/inventario/informe/inventario-valorizado/', {}, ('inventario', 'inventario_valorizado', True, 'I')),
    ('/inventario/informe/historial-movimiento/', {}, ('inventario', 'historial_movimiento', True, 'I')),
    ('/humano/informe/nomina/', {}, ('humano', 'nomina', True, 'I')),
    ('/humano/informe/nomina-detalle/', {}, ('humano', 'nomina_detalle', True, 'I')),
    ('/humano/informe/nomina-electronica/', {}, ('humano', 'nomina_electronica', True, 'I')),
    ('/humano/utilidad/emitir-electronico/', {}, ('humano', 'emitir_electronico', True, 'U')),
    ('/humano/utilidad/emitir-electronico/emitir/', {}, ('humano', 'emitir_electronico', True, 'U')),
    ('/humano/proceso/actualizar-salario-minimo/', {}, ('humano', 'actualizar_salario_minimo', True, 'P')),
    ('/humano/proceso/actualizar-salario-minimo/aplicar/', {}, ('humano', 'actualizar_salario_minimo', True, 'P')),
)


class PermisoDeRutasModuloTests(PermisosBase):

    def test_sin_el_permiso_403(self):
        usuario, _ = self._miembro()
        for ruta, cuerpo, _permiso in RUTAS_MODULO:
            with self.subTest(ruta=ruta):
                respuesta = self._post(ruta, cuerpo, usuario)

                self.assertEqual(respuesta.status_code, 403)
                self.assertEqual(respuesta.json()['detail'], 'Sin permisos.')

    def test_con_su_permiso_propio_o_de_grupo_entra(self):
        for indice, (ruta, cuerpo, permiso) in enumerate(RUTAS_MODULO):
            for caso, filas in {'propio': {'permisos': [permiso]}, 'grupo': {'grupos': [{'permisos': [permiso]}]}}.items():
                with self.subTest(ruta=ruta, caso=caso):
                    usuario, fila = self._miembro(f'{caso}.{indice}.rutas.venta@ejemplo.com', **filas)

                    self.assertNotEqual(self._post(ruta, cuerpo, usuario).status_code, 403)
                    fila.delete()

    def test_el_permiso_de_una_ruta_no_abre_las_otras(self):
        usuario, _ = self._miembro(permisos=[('venta', 'venta_item', True, 'I')])

        self.assertEqual(self._post('/venta/informe/venta-item/', {}, usuario).status_code, 200)
        for ruta, cuerpo, _permiso in RUTAS_MODULO[1:]:
            with self.subTest(ruta=ruta):
                self.assertEqual(self._post(ruta, cuerpo, usuario).status_code, 403)

    def test_el_permiso_de_venta_no_abre_la_misma_utilidad_de_compra(self):
        usuario, _ = self._miembro(permisos=[('venta', 'emitir_electronico', True, 'U')])

        self.assertEqual(self._post('/venta/utilidad/emitir-electronico/', {}, usuario).status_code, 200)
        self.assertEqual(self._post('/compra/utilidad/emitir-electronico/', {}, usuario).status_code, 403)

    def test_la_tarjeta_de_venta_no_abre_sus_informes(self):
        usuario, _ = self._miembro(permisos=[('venta', 'resumen', True)])

        self.assertEqual(self._post('/venta/informe/venta-item/', {}, usuario).status_code, 403)

    def test_quien_tiene_todo_entra_sin_filas(self):
        for ruta, cuerpo, _permiso in RUTAS_MODULO:
            with self.subTest(ruta=ruta):
                self.assertNotEqual(self._post(ruta, cuerpo, Escenario.owner).status_code, 403)


class PermisosDelUsuarioTests(PermisosBase):
    """`GET /general/seguridad-permiso/usuario/`."""

    def test_suma_lo_propio_y_lo_de_los_grupos(self):
        usuario, _ = self._miembro(
            modelos={'GenItem': {'leer': True}, 'GenContacto': dict.fromkeys(ACCIONES, False)},
            permisos=[('general', 'resumen_negocio', True), ('venta', 'resumen', False)],
            grupos=[{
                'modelos': {'GenItem': {'eliminar': True}},
                'permisos': [('cartera', 'resumen', True), ('general', 'resumen_negocio', True)],
            }],
        )

        datos = self._get(RUTA_PERMISOS_USUARIO, usuario).json()

        self.assertIs(datos['todo'], False)
        por_clase = {fila['modelo_clase']: fila for fila in datos['modelos']}
        # Un modelo con todo en false no sale; los documentos salen con todo porque no validan.
        self.assertEqual(set(por_clase), {'GenItem', 'GenDocumento'})
        self.assertEqual(
            {accion: por_clase['GenItem'][accion] for accion in ACCIONES},
            {'leer': True, 'crear': False, 'editar': False, 'eliminar': True},
        )
        self.assertEqual(
            sorted((p['app'], p['codigo']) for p in datos['permisos']),
            [('cartera', 'resumen'), ('general', 'resumen_negocio')],
        )

    def test_quien_tiene_todo_recibe_todo(self):
        datos = self._get(RUTA_PERMISOS_USUARIO, Escenario.owner).json()

        with schema_context(ESQUEMA):
            modelos = GenModelo.objects.filter(tipo__in=GenModelo.TIPOS_CON_PERMISO).count()
            permisos = GenSeguridadPermiso.objects.count()
        self.assertIs(datos['todo'], True)
        self.assertEqual(len(datos['modelos']), modelos)
        self.assertTrue(all(fila[accion] for fila in datos['modelos'] for accion in ACCIONES))
        self.assertEqual(len(datos['permisos']), permisos)

    def test_sin_x_tenant_no_existe(self):
        self.assertEqual(self._get(RUTA_PERMISOS_USUARIO, Escenario.owner, tenant=None).status_code, 404)


# --------------------------------------------------------------------------- #
# /general/seguridad-usuario-modelo/: quién administra los permisos
# --------------------------------------------------------------------------- #

class AdministrarPermisosTests(PermisosBase):

    RUTA = '/general/seguridad-usuario-modelo/'

    def _crear(self, usuario_destino, quien):
        return self._post(self.RUTA, {
            'usuario_id': usuario_destino.pk, 'modelo': self._modelo('GenItem').pk, 'leer': True,
        }, quien)

    def test_el_administrador_lo_da_y_vale_en_la_peticion_siguiente(self):
        usuario, _ = self._miembro()
        admin, _ = self._miembro('admin.permisos@ejemplo.com', administrador=True)
        self.assertEqual(self._get(RUTA_ITEM, usuario).status_code, 403)

        respuesta = self._crear(usuario, admin)

        self.assertEqual(respuesta.status_code, 201, respuesta.content)
        self.assertEqual(self._get(RUTA_ITEM, usuario).status_code, 200)

    def test_un_miembro_lo_lee_pero_no_lo_escribe(self):
        usuario, _ = self._miembro(modelos={'GenItem': TODO})

        self.assertEqual(self._get(self.RUTA, usuario).status_code, 200)
        self.assertEqual(self._crear(usuario, usuario).status_code, 403)

    def test_soporte_no_lo_escribe_ni_se_le_escribe(self):
        staff, _ = self._miembro('soporte.permisos@ejemplo.com', soporte=True)
        usuario, _ = self._miembro()

        self.assertEqual(self._crear(usuario, staff).status_code, 403)
        respuesta = self._crear(staff, Escenario.owner)
        self.assertEqual(respuesta.status_code, 400)
        self.assertIn('soporte', respuesta.json()['detail'])

    def test_datos_invalidos_400_con_detail(self):
        usuario, _ = self._miembro(modelos={'GenItem': {'leer': True}})
        casos = {
            'no es miembro': {'usuario_id': _usuario('ajeno.admin@ejemplo.com').pk, 'modelo': 10004},
            'repetido': {'usuario_id': usuario.pk, 'modelo': 10004},
            'catálogo': {'usuario_id': usuario.pk, 'modelo': self._modelo('GenPais').pk},
        }
        for caso, datos in casos.items():
            with self.subTest(caso):
                respuesta = self._post(self.RUTA, datos, Escenario.owner)
                self.assertEqual(respuesta.status_code, 400, respuesta.content)
                self.assertIsInstance(respuesta.json()['detail'], str)


# --------------------------------------------------------------------------- #
# La membresía: entrar, salir, menú
# --------------------------------------------------------------------------- #

class MembresiaTests(PermisosBase):

    def test_salir_del_contenedor_borra_sus_permisos_del_contenedor(self):
        usuario, fila = self._miembro(
            modelos={'GenItem': TODO}, permisos=[('general', 'resumen_negocio', True)],
            grupos=[{'modelos': {'GenContacto': TODO}}],
        )

        respuesta = self._delete(f'/seguridad/usuario-cliente/{fila.id}/', Escenario.owner, tenant=None)

        self.assertEqual(respuesta.status_code, 204, respuesta.content)
        with schema_context(ESQUEMA):
            for modelo in (GenSeguridadUsuarioModelo, GenSeguridadUsuarioPermiso, GenSeguridadUsuarioGrupo):
                self.assertFalse(modelo.objects.filter(usuario_id=usuario.pk).exists(), modelo.__name__)
            # El grupo es de la empresa: queda.
            self.assertTrue(GenSeguridadGrupo.objects.exists())

    def test_eliminar_la_cuenta_la_saca_del_contenedor(self):
        usuario, fila = self._miembro('eliminar.permisos@ejemplo.com', modelos={'GenItem': TODO})
        usuario.set_password('clave-de-prueba-123')
        usuario.save()
        with schema_context(ESQUEMA):
            UserTenantPermissions.objects.create(profile=usuario)

        respuesta = self.client.delete(
            f'/seguridad/usuario/{usuario.pk}/', {'password': 'clave-de-prueba-123'},
            content_type='application/json', **self._headers(usuario),
        )

        self.assertEqual(respuesta.status_code, 204, respuesta.content)
        self.assertFalse(SegUsuario.objects.filter(pk=usuario.pk).exists())
        self.assertFalse(SegUsuarioCliente.objects.filter(pk=fila.pk).exists())
        with schema_context(ESQUEMA):
            self.assertFalse(UserTenantPermissions.objects.filter(profile_id=usuario.pk).exists())

    def test_lista_usuario_trae_superusuario_y_aplicaciones(self):
        usuario, _ = self._miembro(aplicaciones=[VENTA, CONTABILIDAD])

        [propia] = self._get('/contenedor/cliente/lista-usuario/', usuario, tenant=None).json()['results']
        [la_del_owner] = self._get('/contenedor/cliente/lista-usuario/', Escenario.owner, tenant=None).json()['results']

        self.assertEqual((propia['is_superuser'], sorted(propia['aplicaciones'])), (False, [VENTA, CONTABILIDAD]))
        self.assertNotIn('grupos', propia)
        self.assertIs(la_del_owner['is_superuser'], True)

    def test_add_user_guarda_las_aplicaciones_en_la_membresia(self):
        usuario = _usuario('nuevo.permisos@ejemplo.com')

        fila = self.cliente.add_user(usuario, aplicaciones=[CtnAplicacion.objects.get(pk=VENTA)])

        self.assertFalse(self.cliente.es_superusuario(usuario))
        self.assertEqual(list(fila.aplicaciones.values_list('aplicacion_id', flat=True)), [VENTA])
        with schema_context(ESQUEMA):
            permisos = UserTenantPermissions.objects.get(profile=usuario)
            self.assertFalse(permisos.is_superuser)
            self.assertFalse(permisos.groups.exists())

    def test_es_superusuario_lee_la_membresia_y_excluye_soporte(self):
        normal, _ = self._miembro('normal.permisos@ejemplo.com')
        admin, _ = self._miembro('admin.super@ejemplo.com', administrador=True)
        soporte, _ = self._miembro('soporte.super@ejemplo.com', soporte=True)

        self.assertTrue(self.cliente.es_superusuario(Escenario.owner))
        self.assertTrue(self.cliente.es_superusuario(admin))
        self.assertFalse(self.cliente.es_superusuario(normal))
        self.assertFalse(self.cliente.es_superusuario(soporte))


class AceptarInvitacionTests(PermisosBase):
    """Al aceptar, las aplicaciones pasan a la membresía y sus modelos al contenedor."""

    def _aceptar(self, aplicaciones):
        invitado = _usuario('invitado.permisos@ejemplo.com')
        invitacion = CtnInvitacion.objects.create(
            cliente=self.cliente, usuario=Escenario.owner, usuario_invitado=invitado,
        )
        invitacion.aplicaciones.set(aplicaciones)
        respuesta = self._post(f'/contenedor/invitacion/{invitacion.pk}/aceptar/', {}, invitado, tenant=None)
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        return invitado

    @staticmethod
    def _plantilla(aplicacion_id, archivo='seguridad_usuario_modelo.json', campo='modelo_id'):
        with open(f'general/plantilla_seguridad/{archivo}') as fuente:
            return {fila[campo] for fila in json.load(fuente) if fila['aplicacion_id'] == aplicacion_id}

    def _tarjetas(self, usuario):
        with schema_context(ESQUEMA):
            return list(
                GenSeguridadUsuarioPermiso.objects.filter(usuario_id=usuario.pk).values_list('permiso_id', 'permitir')
            )

    def test_copia_las_tarjetas_de_sus_aplicaciones_permitidas(self):
        invitado = self._aceptar([CONTABILIDAD])

        tarjetas = self._tarjetas(invitado)
        self.assertEqual(
            {permiso for permiso, _ in tarjetas},
            self._plantilla(CONTABILIDAD, 'seguridad_usuario_permiso.json', 'permiso_id'),
        )
        self.assertTrue(all(permitir for _, permitir in tarjetas))
        # Ya puede ver la tarjeta de su módulo, y no la de otro.
        self.assertEqual(self._get('/contabilidad/tarjeta/pendiente-contabilizar/', invitado).status_code, 200)
        self.assertEqual(self._get('/venta/tarjeta/resumen/?periodo=mes', invitado).status_code, 403)

    def test_resumen_negocio_no_viene_con_ninguna_aplicacion(self):
        invitado = self._aceptar([VENTA, COMPRA, 3, 4, 5, 6, CONTABILIDAD, 8])

        self.assertNotIn(self._permiso('general', 'resumen_negocio').pk, {p for p, _ in self._tarjetas(invitado)})
        self.assertEqual(self._get(RUTA_RESUMEN_NEGOCIO, invitado).status_code, 403)

    def test_sin_aplicaciones_no_trae_tarjetas(self):
        invitado = self._aceptar([])

        self.assertEqual(self._tarjetas(invitado), [])

    def test_copia_las_aplicaciones_y_los_modelos_de_la_plantilla(self):
        invitado = self._aceptar([CONTABILIDAD])

        membresia = SegUsuarioCliente.objects.get(usuario=invitado, cliente=self.cliente)
        self.assertEqual(list(membresia.aplicaciones.values_list('aplicacion_id', flat=True)), [CONTABILIDAD])
        with schema_context(ESQUEMA):
            modelos = set(
                GenSeguridadUsuarioModelo.objects.filter(usuario_id=invitado.pk).values_list('modelo_id', flat=True)
            )
        self.assertEqual(modelos, self._plantilla(CONTABILIDAD))
        # Ningún grupo: los permisos son solo los suyos.
        with schema_context(ESQUEMA):
            self.assertFalse(GenSeguridadUsuarioGrupo.objects.filter(usuario_id=invitado.pk).exists())

    def test_un_modelo_en_varias_aplicaciones_queda_en_una_fila(self):
        invitado = self._aceptar([VENTA, COMPRA])

        with schema_context(ESQUEMA):
            modelos = list(
                GenSeguridadUsuarioModelo.objects.filter(usuario_id=invitado.pk).values_list('modelo_id', flat=True)
            )
        self.assertEqual(len(modelos), len(set(modelos)))
        self.assertEqual(set(modelos), self._plantilla(VENTA) | self._plantilla(COMPRA))


class PlantillaSeguridadTests(TestCase):
    """
    Las plantillas apuntan por id a catálogos que viven en otros archivos: un id que no
    existe se omite en silencio al aceptar, así que acá se cuida que no pase.
    """

    @staticmethod
    def _json(ruta):
        with open(ruta) as fuente:
            return json.load(fuente)

    def test_los_ids_existen_en_sus_catalogos(self):
        aplicaciones = {f['id'] for f in self._json('contenedor/catalogos/10_aplicacion.json')['data']}
        modelos = {f['id']: f['tipo'] for f in self._json('general/catalogos/15_modelo.json')['data']}
        permisos = {f['id'] for f in self._json('general/catalogos/23_seguridad_permiso.json')['data']}

        for fila in self._json('general/plantilla_seguridad/seguridad_usuario_modelo.json'):
            self.assertIn(fila['aplicacion_id'], aplicaciones, fila)
            self.assertIn(modelos.get(fila['modelo_id']), GenModelo.TIPOS_CON_PERMISO, fila)
        for fila in self._json('general/plantilla_seguridad/seguridad_usuario_permiso.json'):
            self.assertIn(fila['aplicacion_id'], aplicaciones, fila)
            self.assertIn(fila['permiso_id'], permisos, fila)

    def test_sin_filas_repetidas_y_sin_resumen_negocio(self):
        tarjetas = [
            (f['aplicacion_id'], f['permiso_id'])
            for f in self._json('general/plantilla_seguridad/seguridad_usuario_permiso.json')
        ]

        self.assertEqual(len(tarjetas), len(set(tarjetas)))
        self.assertNotIn(12001, {permiso for _, permiso in tarjetas})


# --------------------------------------------------------------------------- #
# GET /contenedor/pendiente/
# --------------------------------------------------------------------------- #

class PermisoDeDocumentoTests(PermisosBase):
    """Permisos por tipo de documento: se asignan y se informan, todavía no se exigen."""

    RUTA = '/general/seguridad-usuario-documento/'
    FACTURA, COMPRA, ASIENTO, CONTRATO_SERVICIO = 1, 5, 13, 34

    def _documentos(self, usuario):
        filas = self._get(RUTA_PERMISOS_USUARIO, usuario).json()['documentos']
        return {f['documento_tipo_id']: {a for a in ACCIONES_DOCUMENTO if f[a]} for f in filas}

    def test_suma_lo_propio_y_lo_de_los_grupos(self):
        usuario, _ = self._miembro()
        with schema_context(ESQUEMA):
            grupo = GenSeguridadGrupo.objects.create(nombre='Facturación')
            GenSeguridadUsuarioGrupo.objects.create(usuario_id=usuario.pk, grupo=grupo)
            GenSeguridadGrupoDocumento.objects.create(
                grupo=grupo, documento_tipo_id=self.FACTURA, aprobar=True,
            )
            GenSeguridadUsuarioDocumento.objects.create(
                usuario_id=usuario.pk, documento_tipo_id=self.FACTURA, leer=True,
            )
            GenSeguridadUsuarioDocumento.objects.create(
                usuario_id=usuario.pk, documento_tipo_id=self.COMPRA,
            )

        # La compra, sin ninguna acción, no sale.
        self.assertEqual(self._documentos(usuario), {self.FACTURA: {'leer', 'aprobar'}})

    def test_quien_tiene_todo_recibe_todos_los_tipos(self):
        documentos = self._documentos(Escenario.owner)
        with schema_context(ESQUEMA):
            self.assertEqual(len(documentos), GenDocumentoTipo.objects.count())
        self.assertTrue(all(acciones == set(ACCIONES_DOCUMENTO) for acciones in documentos.values()))

    def test_solo_un_administrador_los_escribe(self):
        miembro, _ = self._miembro()
        datos = {'usuario_id': miembro.pk, 'documento_tipo': self.FACTURA, 'leer': True, 'anular': True}

        self.assertEqual(self._post(self.RUTA, datos, miembro).status_code, 403)
        creado = self._post(self.RUTA, datos, Escenario.owner)
        self.assertEqual(creado.status_code, 201, creado.content)
        self.assertEqual(creado.json()['documento_tipo_nombre'], 'FACTURA ELECTRÓNICA DE VENTA')
        self.assertEqual(creado.json()['documento_tipo_aplicacion_nombre'], 'Venta')
        self.assertEqual(self._documentos(miembro), {self.FACTURA: {'leer', 'anular'}})

        repetido = self._post(self.RUTA, datos, Escenario.owner)
        self.assertEqual(repetido.status_code, 400)
        self.assertIn('ya tiene este tipo de documento', repetido.json()['detail'])

    def test_no_se_le_da_a_soporte_ni_a_quien_no_es_miembro(self):
        soporte, _ = self._miembro('soporte.documento@ejemplo.com', soporte=True)
        ajeno = _usuario('ajeno.documento@ejemplo.com')
        for usuario in (soporte, ajeno):
            with self.subTest(usuario.email):
                datos = {'usuario_id': usuario.pk, 'documento_tipo': self.FACTURA, 'leer': True}
                respuesta = self._post(self.RUTA, datos, Escenario.owner)
                self.assertEqual(respuesta.status_code, 400)
                self.assertIn('detail', respuesta.json())

    def test_el_grupo_no_repite_tipo_ni_lo_cambia(self):
        with schema_context(ESQUEMA):
            grupo = GenSeguridadGrupo.objects.create(nombre='Compras')
        ruta = '/general/seguridad-grupo-documento/'
        datos = {'grupo': grupo.pk, 'documento_tipo': self.COMPRA, 'leer': True}

        creado = self._post(ruta, datos, Escenario.owner)
        self.assertEqual(creado.status_code, 201, creado.content)
        self.assertEqual(self._post(ruta, datos, Escenario.owner).status_code, 400)

        def editar(cambios):
            return self.client.patch(
                f"{ruta}{creado.json()['id']}/", cambios, content_type='application/json',
                **self._headers(Escenario.owner, ESQUEMA),
            )

        self.assertEqual(editar({'documento_tipo': self.FACTURA}).status_code, 400)
        self.assertIs(editar({'aprobar': True}).json()['aprobar'], True)

    def test_los_filtros_de_la_lista_funcionan(self):
        miembro, _ = self._miembro()
        for tipo in (self.FACTURA, self.COMPRA):
            self._post(
                self.RUTA, {'usuario_id': miembro.pk, 'documento_tipo': tipo}, Escenario.owner,
            )
        respuesta = self._get(
            f'{self.RUTA}?usuario_id={miembro.pk}&documento_tipo_id={self.COMPRA}', Escenario.owner,
        )
        self.assertEqual(
            [f['documento_tipo'] for f in respuesta.json()['results']], [self.COMPRA],
        )

    def test_la_plantilla_da_los_tipos_de_sus_aplicaciones_y_se_van_al_salir(self):
        miembro, _ = self._miembro()
        with schema_context(ESQUEMA):
            # Contrato de servicio está en Venta y en Turno: una sola fila.
            asignar_permisos_iniciales(miembro.pk, [VENTA, 8])
        documentos = self._documentos(miembro)
        self.assertEqual(documentos[self.FACTURA], set(ACCIONES_DOCUMENTO))
        self.assertIn(self.CONTRATO_SERVICIO, documentos)
        self.assertNotIn(self.COMPRA, documentos)
        self.assertNotIn(self.ASIENTO, documentos)

        with schema_context(ESQUEMA):
            eliminar_permisos_usuario(miembro.pk)
            self.assertFalse(
                GenSeguridadUsuarioDocumento.objects.filter(usuario_id=miembro.pk).exists()
            )

    def test_la_plantilla_cubre_todos_los_tipos_sin_repetir(self):
        with open('general/plantilla_seguridad/seguridad_usuario_documento.json') as fuente:
            filas = json.load(fuente)
        with open('general/catalogos/11_documento_tipo.json') as fuente:
            tipos = {f['id']: f['aplicacion_id'] for f in json.load(fuente)['data']}
        pares = [(f['aplicacion_id'], f['documento_tipo_id']) for f in filas]
        self.assertEqual(len(pares), len(set(pares)))
        # Un tipo nuevo sin aplicación no lo recibiría ningún invitado.
        self.assertEqual({tipo for _, tipo in pares}, set(tipos))
        # Cada tipo lo da, al menos, su propia aplicación.
        for tipo, aplicacion in tipos.items():
            self.assertIn((aplicacion, tipo), pares)

    def test_las_aplicaciones_son_las_mismas_del_publico(self):
        """`GenAplicacion` es un espejo: si los ids se separan, `aplicacion_id` deja de valer."""
        with open('general/catalogos/00_aplicacion.json') as fuente:
            contenedor = {f['id']: f['nombre'] for f in json.load(fuente)['data']}
        publico = json.loads(next(Path('contenedor/catalogos').glob('*aplicacion.json')).read_text())
        self.assertEqual(contenedor, {f['id']: f['nombre'] for f in publico['data']})

    def test_seleccionar_tipo_filtra_por_aplicacion(self):
        miembro, _ = self._miembro()
        ruta = '/general/documento-tipo/seleccionar/?aplicacion_id='
        filas = self._get(f'{ruta}3', miembro).json()['results']
        self.assertEqual(
            {(f['id'], f['aplicacion_nombre']) for f in filas}, {(8, 'Tesoreria'), (19, 'Tesoreria')},
        )
        self.assertEqual(self._get(f'{ruta}x', miembro).status_code, 400)

    def test_seleccionar_aplicacion(self):
        miembro, _ = self._miembro()
        filas = self._get('/general/aplicacion/seleccionar/?search=compra', miembro).json()['results']
        self.assertEqual(filas, [{'id': 2, 'nombre': 'Compra'}])


class PendientesVisiblesTests(PermisosBase):

    def setUp(self):
        super().setUp()
        self.tipo = CtnPendienteTipo.objects.create(id=901, nombre='Prueba', aplicacion_id=CONTABILIDAD)
        CtnPendiente.objects.create(
            cliente=self.cliente, pendiente_tipo=self.tipo, mensaje='Hay 2 cosas', cantidad=2,
        )

    def _pendientes(self, usuario, **params):
        return self.client.get('/contenedor/pendiente/', params, **self._headers(usuario))

    def test_lo_ve_quien_tiene_la_aplicacion(self):
        usuario, _ = self._miembro(aplicaciones=[CONTABILIDAD])

        [pendiente] = self._pendientes(usuario).json()

        self.assertEqual(
            (pendiente['cantidad'], pendiente['pendiente_tipo_aplicacion_id']), (2, CONTABILIDAD),
        )

    def test_lo_ve_quien_tiene_todo(self):
        self.assertEqual(len(self._pendientes(Escenario.owner).json()), 1)

    def test_no_lo_ve_quien_no_tiene_la_aplicacion(self):
        """Los permisos de modelo no cuentan: los pendientes van por aplicación."""
        usuario, _ = self._miembro(aplicaciones=[VENTA], modelos={'ConPeriodo': TODO})

        self.assertEqual(self._pendientes(usuario).json(), [])

    def test_no_lo_ve_quien_no_es_miembro(self):
        self.assertEqual(self._pendientes(_usuario('ajeno.pend@ejemplo.com')).json(), [])

    def test_no_se_ven_los_de_un_contenedor_vencido(self):
        CtnSuscripcion.objects.filter(pk=self.cliente.suscripcion_id).update(
            fecha_fin=timezone.localdate() - timedelta(days=1),
        )

        self.assertEqual(self._pendientes(Escenario.owner).json(), [])

    def test_no_se_ven_los_de_cantidad_cero(self):
        CtnPendiente.objects.update(cantidad=0)

        self.assertEqual(self._pendientes(Escenario.owner).json(), [])

    def test_filtrar_por_cliente(self):
        self.assertEqual(len(self._pendientes(Escenario.owner, cliente=self.cliente.id).json()), 1)
        self.assertEqual(self._pendientes(Escenario.owner, cliente=999999).json(), [])
        invalido = self._pendientes(Escenario.owner, cliente='abc')
        self.assertEqual(invalido.status_code, 400)
        self.assertIsInstance(invalido.json()['detail'], str)

    def test_anonimo_401(self):
        self.assertEqual(self.client.get('/contenedor/pendiente/').status_code, 401)
