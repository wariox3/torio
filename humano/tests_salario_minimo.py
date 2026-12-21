"""
Proceso `/humano/proceso/actualizar-salario-minimo/` (vista previa) y su `aplicar/`:
sube el salario mínimo de la configuración y el de los contratos que quedan por debajo.
"""
import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django_tenants.test.cases import TenantTestCase
from rest_framework import permissions
from rest_framework.test import APIRequestFactory

from general import signals
from general.models import (
    GenAccion,
    GenAplicacion,
    GenCiudad,
    GenConfiguracion,
    GenContacto,
    GenEstado,
    GenIdentificacion,
    GenLog,
    GenModelo,
    GenPais,
    GenSeguridadPermiso,
    GenSeguridadUsuarioPermiso,
    GenTipoPersona,
)
from humano.models import HumContrato, HumContratoTipo, HumGrupo, HumTiempo
from humano.views.proceso import HumProcesoViewSet
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad

ANTERIOR = Decimal('1423500')
NUEVO = Decimal('1750905')


class _ProcesoViewSinPermisos(HumProcesoViewSet):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []


class ActualizarSalarioMinimoTests(TenantTestCase):

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.nombre = 'Test'
        tenant.celular = '0'
        tenant.correo = 'test@test.com'

    def setUp(self):
        # Los ids de acción y modelo se cachean por schema, y los de otra prueba no sirven.
        signals.limpiar_caches()
        self.addCleanup(signals.limpiar_caches)
        self.factory = APIRequestFactory()

        GenConfiguracion.objects.update_or_create(pk=1, defaults={
            'hum_salario_minimo': ANTERIOR, 'hum_auxilio_transporte': Decimal('200000'),
        })
        GenAccion.objects.get_or_create(id=2, defaults={'codigo': 'actualizar', 'nombre': 'Actualizar'})
        # Las aplicaciones las siembra una migración.
        self.aplicacion = GenAplicacion.objects.get(codigo='humano')
        GenModelo.objects.get_or_create(id=40023, defaults={
            'clase': 'HumContrato', 'nombre': 'Contrato', 'aplicacion': self.aplicacion,
        })
        pais = GenPais.objects.create(id=1, nombre='Colombia')
        estado = GenEstado.objects.create(id=1, nombre='Cundinamarca', pais=pais)
        self.contacto = GenContacto.objects.create(
            numero_identificacion='123', nombre_corto='Empleado', direccion='x', telefono='1',
            correo='e@e.com', empleado=True,
            ciudad=GenCiudad.objects.create(id=1, nombre='Bogotá', estado=estado),
            identificacion=GenIdentificacion.objects.create(id=1, nombre='CC'),
            tipo_persona=GenTipoPersona.objects.create(id=1, nombre='Natural'),
        )
        self.tipos = {
            pk: HumContratoTipo.objects.create(id=pk, nombre=nombre)
            for pk, nombre in ((1, 'Indefinido'), (4, 'Aprendiz'), (5, 'Practica'))
        }
        self.grupo = HumGrupo.objects.create(nombre='Grupo 1')

    def _contrato(self, salario=ANTERIOR, tipo=1, **campos):
        return HumContrato.objects.create(**{
            'fecha_desde': date(2026, 1, 1), 'fecha_hasta': date(2026, 12, 31),
            'salario': salario, 'contacto': self.contacto, 'grupo': self.grupo,
            'contrato_tipo': self.tipos[tipo], **campos,
        })

    def _post(self, accion, **datos):
        vista = _ProcesoViewSinPermisos.as_view({'post': accion})
        return vista(self.factory.post('/', datos, format='json'))

    def _previa(self, **datos):
        return self._post('actualizar_salario_minimo', **{'salario_minimo': str(NUEVO), **datos})

    def _aplicar(self, **datos):
        return self._post('actualizar_salario_minimo_aplicar', **{
            'salario_minimo': str(NUEVO), 'auxilio_transporte': '249095', **datos,
        })

    def _salario(self, contrato):
        contrato.refresh_from_db()
        return contrato.salario

    def _configurado(self):
        configuracion = GenConfiguracion.objects.get(pk=1)
        return configuracion.hum_salario_minimo, configuracion.hum_auxilio_transporte

    # ---- permiso ----

    def test_las_dos_rutas_exigen_el_permiso_del_catalogo(self):
        with open('general/catalogos/23_seguridad_permiso.json') as fuente:
            fila = next(f for f in json.load(fuente)['data'] if f['id'] == 44002)
        self.assertEqual(
            HumProcesoViewSet.permission_classes, [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad],
        )
        permiso = GenSeguridadPermiso.objects.create(**fila)
        usuario = SimpleNamespace(pk=77, is_superuser=False)

        def entra(accion):
            return TienePermisoSeguridad().has_permission(
                SimpleNamespace(user=usuario),
                SimpleNamespace(action=accion, permisos_seguridad=HumProcesoViewSet.permisos_seguridad),
            )

        acciones = ('actualizar_salario_minimo', 'actualizar_salario_minimo_aplicar')
        self.assertEqual([entra(a) for a in acciones], [False, False])
        GenSeguridadUsuarioPermiso.objects.create(usuario_id=77, permiso=permiso, permitir=True)
        self.assertEqual([entra(a) for a in acciones], [True, True])
        self.assertFalse(entra('validar_creditos'))

    # ---- vista previa ----

    def test_la_previa_responde_solo_los_valores_actuales_y_cuantos_suben(self):
        self._contrato()
        self._contrato(salario=Decimal('1600000'))  # sobre el anterior, bajo el nuevo
        self._contrato(salario=NUEVO)
        self._contrato(estado_terminado=True)
        self._contrato(tipo=4)
        self._contrato(tipo=5)

        respuesta = self._previa()

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertEqual(respuesta.data, {
            'salario_minimo_actual': '1423500.000000',
            'auxilio_transporte_actual': '200000.000000',
            'contratos': 2,
        })

    def test_la_previa_no_guarda_nada(self):
        contrato = self._contrato()

        self._previa()

        self.assertEqual(self._salario(contrato), ANTERIOR)
        self.assertEqual(self._configurado(), (ANTERIOR, Decimal('200000')))
        self.assertFalse(GenLog.objects.filter(modelo_id=40023).exists())

    # ---- aplicar ----

    def test_aplicar_sube_los_mismos_que_conto_la_previa(self):
        suben = [
            self._contrato(),
            self._contrato(salario=Decimal('1600000')),
            self._contrato(tiempo=HumTiempo.objects.create(id=2, nombre='Medio tiempo')),
        ]
        quedan = [
            self._contrato(salario=Decimal('3000000')),
            self._contrato(estado_terminado=True),
            self._contrato(tipo=4),
            self._contrato(tipo=5),
        ]
        antes = [contrato.salario for contrato in quedan]
        contados = self._previa().data['contratos']

        respuesta = self._aplicar()

        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertEqual(respuesta.data, {'ejecutado': True, 'actualizados': 3})
        self.assertEqual(contados, 3)
        self.assertEqual([self._salario(c) for c in suben], [NUEVO] * 3)
        self.assertEqual([self._salario(c) for c in quedan], antes)
        self.assertEqual(self._configurado(), (NUEVO, Decimal('249095')))

    def test_aplicar_deja_en_el_log_el_salario_anterior(self):
        contrato = self._contrato(salario=Decimal('1600000'))
        self._contrato(salario=Decimal('3000000'))

        self._aplicar()

        log = GenLog.objects.get(modelo_id=40023)
        self.assertEqual((log.objeto_id, log.accion.codigo), (str(contrato.pk), 'actualizar'))
        self.assertEqual(log.datos['proceso'], 'actualizar_salario_minimo')
        self.assertEqual(Decimal(log.datos['salario_anterior']), Decimal('1600000'))
        self.assertEqual(Decimal(log.datos['salario_nuevo']), NUEVO)

    def test_repetirlo_no_cambia_nada(self):
        contrato = self._contrato()
        self._aplicar()

        respuesta = self._aplicar()

        self.assertEqual(respuesta.data, {'ejecutado': True, 'actualizados': 0})
        self.assertEqual(self._salario(contrato), NUEVO)
        self.assertEqual(GenLog.objects.filter(modelo_id=40023).count(), 1)

    def test_sube_los_rezagados_aunque_la_configuracion_ya_tenga_el_nuevo(self):
        GenConfiguracion.objects.filter(pk=1).update(hum_salario_minimo=NUEVO)
        contrato = self._contrato()

        self.assertEqual(self._aplicar().data['actualizados'], 1)
        self.assertEqual(self._salario(contrato), NUEVO)

    def test_contrato_ids_sube_solo_esos_incluso_un_aprendiz(self):
        aprendiz, otro = self._contrato(tipo=4), self._contrato()

        respuesta = self._aplicar(contrato_ids=[aprendiz.pk])

        self.assertEqual(respuesta.data['actualizados'], 1)
        self.assertEqual(self._salario(aprendiz), NUEVO)
        self.assertEqual(self._salario(otro), ANTERIOR)

    def test_contrato_ids_vacio_solo_cambia_la_configuracion(self):
        contrato = self._contrato()

        self.assertEqual(self._aplicar(contrato_ids=[]).data['actualizados'], 0)
        self.assertEqual(self._salario(contrato), ANTERIOR)
        self.assertEqual(self._configurado(), (NUEVO, Decimal('249095')))

    def test_un_contrato_que_no_aplica_da_400_y_no_guarda_nada(self):
        bueno = self._contrato()
        for caso, ajeno in {
            'terminado': self._contrato(estado_terminado=True).pk,
            'ya gana más': self._contrato(salario=Decimal('3000000')).pk,
            'no existe': 999999,
        }.items():
            with self.subTest(caso=caso):
                respuesta = self._aplicar(contrato_ids=[bueno.pk, ajeno])

                self.assertEqual(respuesta.status_code, 400)
                self.assertIn(str(ajeno), respuesta.data['detail'])
                self.assertEqual(self._salario(bueno), ANTERIOR)
                self.assertEqual(self._configurado(), (ANTERIOR, Decimal('200000')))

    def test_si_falla_a_medias_no_queda_nada(self):
        contrato = self._contrato()

        with patch('humano.servicios.salario_minimo._crear_log', side_effect=RuntimeError('falla')):
            with self.assertRaises(RuntimeError):
                self._aplicar()

        self.assertEqual(self._salario(contrato), ANTERIOR)
        self.assertEqual(self._configurado(), (ANTERIOR, Decimal('200000')))

    # ---- validaciones ----

    def test_rechaza_un_minimo_menor_al_configurado(self):
        for llamar in (self._previa, self._aplicar):
            with self.subTest(llamar=llamar.__name__):
                respuesta = llamar(salario_minimo='1000000')

                self.assertEqual(respuesta.status_code, 400)
                self.assertIn('menor al configurado', respuesta.data['detail'])

    def test_sin_configuracion_da_400(self):
        GenConfiguracion.objects.all().delete()

        for llamar in (self._previa, self._aplicar):
            with self.subTest(llamar=llamar.__name__):
                self.assertEqual(llamar().status_code, 400)

    def test_campos_obligatorios(self):
        self.assertEqual(self._post('actualizar_salario_minimo').status_code, 400)
        # Aplicar exige además el auxilio; la previa no.
        respuesta = self._post('actualizar_salario_minimo_aplicar', salario_minimo=str(NUEVO))
        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(self._configurado(), (ANTERIOR, Decimal('200000')))
