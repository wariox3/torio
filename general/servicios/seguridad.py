"""
Permisos de los usuarios dentro del contenedor (`GenSeguridadUsuario*`).

Los modelos con los que arranca un invitado salen de
`general/plantilla_seguridad/seguridad_usuario_modelo.json`, según las aplicaciones
(`CtnAplicacion`) que traía su invitación. Es un punto de partida:
se copian una sola vez, al aceptar, y desde ahí los administra el propietario.
Cambiar el JSON no toca a quien ya es miembro.

Todo acá corre dentro del schema del contenedor.
"""

import json
import logging
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.db import transaction

from general.models import (
    GenModelo,
    GenSeguridadGrupoModelo,
    GenSeguridadGrupoPermiso,
    GenSeguridadUsuarioGrupo,
    GenSeguridadUsuarioModelo,
    GenSeguridadUsuarioPermiso,
)

logger = logging.getLogger(__name__)

RUTA_MODELOS = (
    Path(settings.BASE_DIR) / 'general' / 'plantilla_seguridad' / 'seguridad_usuario_modelo.json'
)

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


@lru_cache(maxsize=1)
def _modelos_por_aplicacion():
    return json.loads(RUTA_MODELOS.read_text(encoding='utf-8'))


@transaction.atomic
def asignar_modelos_iniciales(usuario_id, aplicacion_ids):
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
