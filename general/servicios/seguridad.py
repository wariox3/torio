"""
Permisos de los usuarios dentro del contenedor (`GenSeguridadUsuario*`).

Los modelos y las tarjetas con los que arranca un invitado salen de
`general/plantilla_seguridad/` (`seguridad_usuario_modelo.json` y
`seguridad_usuario_permiso.json`), según las aplicaciones (`CtnAplicacion`) que traía
su invitación. Es un punto de partida: se copian una sola vez, al aceptar, y desde ahí
los administra el propietario. Cambiar el JSON no toca a quien ya es miembro.

«Resumen negocio» no está en ninguna aplicación a propósito: muestra cifras de toda la
empresa, así que solo lo ven quienes tienen todo y a quien se le dé directamente.

Todo acá corre dentro del schema del contenedor.
"""

import json
import logging
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.db.models import Q

from general.models import (
    GenModelo,
    GenSeguridadGrupoModelo,
    GenSeguridadGrupoPermiso,
    GenSeguridadPermiso,
    GenSeguridadUsuarioGrupo,
    GenSeguridadUsuarioModelo,
    GenSeguridadUsuarioPermiso,
)

logger = logging.getLogger(__name__)

RUTA_PLANTILLA = Path(settings.BASE_DIR) / 'general' / 'plantilla_seguridad'
RUTA_MODELOS = RUTA_PLANTILLA / 'seguridad_usuario_modelo.json'
RUTA_PERMISOS = RUTA_PLANTILLA / 'seguridad_usuario_permiso.json'

# Acción del contenedor -> prefijo del permiso que pregunta `has_perm`.
PREFIJOS = {'leer': 'view', 'crear': 'add', 'editar': 'change', 'eliminar': 'delete'}
ACCIONES = tuple(PREFIJOS)


def permisos_usuario(usuario_id):
    """
    Lo que el usuario puede hacer en el contenedor, como `app.accion_modelo`: los
    códigos que pregunta `has_perm`.

    Se suman sus modelos y los de sus grupos; un `False` no quita lo que otra fila dé.
    """
    campos = ('modelo__app', 'modelo__clase', *ACCIONES)
    propios = GenSeguridadUsuarioModelo.objects.filter(
        usuario_id=usuario_id,
    ).values_list(*campos).order_by()
    de_grupos = GenSeguridadGrupoModelo.objects.filter(
        grupo__usuarios__usuario_id=usuario_id,
    ).values_list(*campos).order_by()
    return frozenset(
        f'{app}.{prefijo}_{clase.lower()}'
        for app, clase, *valores in propios.union(de_grupos)
        for prefijo, permitido in zip(PREFIJOS.values(), valores)
        if permitido
    )


def tiene_permiso(usuario_id, app, tipo, codigo):
    """
    ¿El usuario tiene el informe, tarjeta, utilidad o proceso (`GenSeguridadPermiso`)?

    Lo da su propia fila o la de alguno de sus grupos, con `permitir`. Quien tiene todo
    (propietario, administrador, soporte) no pasa por acá. Un permiso que no está en el
    catálogo del contenedor no lo tiene nadie más.
    """
    filtro = {'permiso__app': app, 'permiso__tipo': tipo, 'permiso__codigo': codigo, 'permitir': True}
    return (
        GenSeguridadUsuarioPermiso.objects.filter(usuario_id=usuario_id, **filtro).exists()
        or GenSeguridadGrupoPermiso.objects.filter(
            grupo__usuarios__usuario_id=usuario_id, **filtro,
        ).exists()
    )


def permisos_del_usuario(usuario_id, todo=False):
    """
    Todo lo que el usuario puede hacer en el contenedor, para que el front pinte menú,
    botones y tarjetas con una sola consulta.

    - `modelos`: cada modelo A o M con sus cuatro acciones, sumadas las filas del
      usuario y de sus grupos. Un modelo sin ninguna acción no sale. Los de
      `GenModelo.CLASES_SIN_VALIDACION` salen con todo, porque su vista no lo exige.
    - `permisos`: los informes, tarjetas, utilidades y procesos permitidos.

    Con `todo` (propietario, administrador, soporte) salen todos los modelos con todo y
    todo el catálogo.
    """
    con_permiso = GenModelo.objects.filter(tipo__in=GenModelo.TIPOS_CON_PERMISO)
    todas = dict.fromkeys(ACCIONES, True)

    if todo:
        modelos = {modelo_id: dict(todas) for modelo_id in con_permiso.values_list('pk', flat=True)}
        permisos = GenSeguridadPermiso.objects.all()
    else:
        modelos = {}
        campos = ('modelo_id', *ACCIONES)
        filas = [
            *GenSeguridadUsuarioModelo.objects.filter(usuario_id=usuario_id).values_list(*campos),
            *GenSeguridadGrupoModelo.objects.filter(
                grupo__usuarios__usuario_id=usuario_id,
            ).values_list(*campos),
        ]
        for modelo_id, *valores in filas:
            acciones = modelos.setdefault(modelo_id, dict.fromkeys(ACCIONES, False))
            for accion, permitido in zip(ACCIONES, valores):
                acciones[accion] = acciones[accion] or permitido
        modelos = {pk: acciones for pk, acciones in modelos.items() if any(acciones.values())}
        for modelo_id in con_permiso.filter(
            clase__in=GenModelo.CLASES_SIN_VALIDACION,
        ).values_list('pk', flat=True):
            modelos[modelo_id] = dict(todas)
        permisos = GenSeguridadPermiso.objects.filter(
            Q(genseguridadusuariopermiso__usuario_id=usuario_id,
              genseguridadusuariopermiso__permitir=True)
            | Q(genseguridadgrupopermiso__grupo__usuarios__usuario_id=usuario_id,
                genseguridadgrupopermiso__permitir=True),
        ).distinct()

    clases = dict(GenModelo.objects.filter(pk__in=modelos).values_list('pk', 'clase'))
    return {
        'todo': todo,
        'modelos': [
            {'modelo_id': pk, 'modelo_clase': clases[pk], **acciones}
            for pk, acciones in sorted(modelos.items())
        ],
        'permisos': [
            {'permiso_id': p.pk, 'app': p.app, 'tipo': p.tipo, 'codigo': p.codigo}
            for p in permisos.order_by('app', 'tipo', 'orden', 'id')
        ],
    }


@lru_cache(maxsize=1)
def _modelos_por_aplicacion():
    return json.loads(RUTA_MODELOS.read_text(encoding='utf-8'))


@lru_cache(maxsize=1)
def _permisos_por_aplicacion():
    return json.loads(RUTA_PERMISOS.read_text(encoding='utf-8'))


@transaction.atomic
def asignar_permisos_iniciales(usuario_id, aplicacion_ids):
    """Los modelos y las tarjetas con los que arranca un invitado, según sus aplicaciones."""
    _asignar_modelos(usuario_id, aplicacion_ids)
    _asignar_permisos(usuario_id, aplicacion_ids)


def _asignar_permisos(usuario_id, aplicacion_ids):
    """
    Crea los `GenSeguridadUsuarioPermiso` del usuario, con `permitir`. Una tarjeta que
    está en varias aplicaciones queda en una sola fila; una que no está en el catálogo
    del contenedor se omite.
    """
    permiso_ids = {
        fila['permiso_id'] for fila in _permisos_por_aplicacion()
        if fila['aplicacion_id'] in aplicacion_ids
    }
    existentes = set(GenSeguridadPermiso.objects.filter(pk__in=permiso_ids).values_list('pk', flat=True))
    faltantes = sorted(permiso_ids - existentes)
    if faltantes:
        logger.warning('Permisos iniciales: no existen en GenSeguridadPermiso los ids %s', faltantes)

    GenSeguridadUsuarioPermiso.objects.bulk_create(
        [
            GenSeguridadUsuarioPermiso(usuario_id=usuario_id, permiso_id=permiso_id, permitir=True)
            for permiso_id in sorted(existentes)
        ],
        ignore_conflicts=True,
    )


def _asignar_modelos(usuario_id, aplicacion_ids):
    """
    Crea los `GenSeguridadUsuarioModelo` del usuario según sus aplicaciones.

    Un modelo que está en varias aplicaciones queda en una sola fila con la unión de sus
    acciones. Un modelo que no existe en el contenedor se omite: con la FK haría
    fallar toda la aceptación de la invitación.
    """
    acciones_de = {}
    for fila in _modelos_por_aplicacion():
        if fila['aplicacion_id'] not in aplicacion_ids:
            continue
        acciones = acciones_de.setdefault(fila['modelo_id'], set())
        acciones.update(accion for accion in ACCIONES if fila[accion])

    existentes = set(GenModelo.objects.filter(pk__in=acciones_de).values_list('pk', flat=True))
    faltantes = sorted(acciones_de.keys() - existentes)
    if faltantes:
        logger.warning('Permisos iniciales: no existen en GenModelo los ids %s', faltantes)

    GenSeguridadUsuarioModelo.objects.bulk_create(
        [
            GenSeguridadUsuarioModelo(
                usuario_id=usuario_id,
                modelo_id=modelo_id,
                **{accion: accion in acciones for accion in ACCIONES},
            )
            for modelo_id, acciones in acciones_de.items()
            if modelo_id in existentes
        ],
        ignore_conflicts=True,
    )


def eliminar_permisos_usuario(usuario_id):
    """Borra los grupos y permisos del usuario en el contenedor, al salir de él."""
    GenSeguridadUsuarioGrupo.objects.filter(usuario_id=usuario_id).delete()
    GenSeguridadUsuarioModelo.objects.filter(usuario_id=usuario_id).delete()
    GenSeguridadUsuarioPermiso.objects.filter(usuario_id=usuario_id).delete()
