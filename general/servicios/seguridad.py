"""
Permisos de los usuarios dentro del contenedor (`GenSeguridadUsuario*`).

Los modelos, los tipos de documento y los permisos con los que arranca un invitado
salen de `general/plantilla_seguridad/` (`seguridad_usuario_modelo.json`,
`seguridad_usuario_documento.json` y `seguridad_usuario_permiso.json`), según las
aplicaciones (`CtnAplicacion`) que traía su invitación. Es un punto de partida: se copian una sola vez, al aceptar, y desde ahí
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
from rest_framework.exceptions import PermissionDenied

from general.models import (
    GenDocumento,
    GenDocumentoTipo,
    GenModelo,
    GenSeguridadGrupoDocumento,
    GenSeguridadGrupoModelo,
    GenSeguridadGrupoPermiso,
    GenSeguridadPermiso,
    GenSeguridadUsuarioGrupo,
    GenSeguridadUsuarioDocumento,
    GenSeguridadUsuarioModelo,
    GenSeguridadUsuarioPermiso,
)

logger = logging.getLogger(__name__)

RUTA_PLANTILLA = Path(settings.BASE_DIR) / 'general' / 'plantilla_seguridad'
RUTA_MODELOS = RUTA_PLANTILLA / 'seguridad_usuario_modelo.json'
RUTA_DOCUMENTOS = RUTA_PLANTILLA / 'seguridad_usuario_documento.json'
RUTA_PERMISOS = RUTA_PLANTILLA / 'seguridad_usuario_permiso.json'

# Acción del contenedor -> prefijo del permiso que pregunta `has_perm`.
PREFIJOS = {'leer': 'view', 'crear': 'add', 'editar': 'change', 'eliminar': 'delete'}
ACCIONES = tuple(PREFIJOS)

# Los documentos se permiten por tipo y tienen dos acciones más. `aprobar` cubre también
# emitir y notificar; `anular`, también desaprobar. Contabilizar no está:
# no lleva permiso.
ACCIONES_DOCUMENTO = (*ACCIONES, 'aprobar', 'anular')


# Las funciones (`docs/arquitectura_funcional.md`): clase del modelo -> su permiso. No se
# permiten por modelo: quien tiene el permiso hace todo en sus rutas.
FUNCIONES = {
    'HumProgramacion': ('humano', 'F', 'programacion'),
    'HumAporte': ('humano', 'F', 'aporte'),
    'HumLiquidacion': ('humano', 'F', 'liquidacion'),
    'ConConciliacion': ('contabilidad', 'F', 'conciliacion'),
    'ConExogena': ('contabilidad', 'F', 'exogena'),
    'VenTurno': ('venta', 'F', 'turno'),
    'TurProgramacion': ('turno', 'F', 'programacion'),
    # El buffer donde se prueba la programación: es parte de ella, no otra función.
    'TurProgramacionSimulacion': ('turno', 'F', 'programacion'),
    'TurSoporte': ('turno', 'F', 'soporte'),
}


def _permisos_seguridad(usuario_id):
    """Los `GenSeguridadPermiso` del usuario, por él o por sus grupos."""
    return GenSeguridadPermiso.objects.filter(
        Q(pk__in=GenSeguridadUsuarioPermiso.objects.filter(
            usuario_id=usuario_id, permitir=True,
        ).values('permiso_id'))
        | Q(pk__in=GenSeguridadGrupoPermiso.objects.filter(
            grupo__usuarios__usuario_id=usuario_id, permitir=True,
        ).values('permiso_id')),
    )


def permisos_usuario(usuario_id):
    """
    Lo que el usuario puede hacer en el contenedor, como `app.accion_modelo`: los
    códigos que pregunta `has_perm`.

    Se suman sus modelos y los de sus grupos; un `False` no quita lo que otra fila dé.
    """
    campos = ('modelo__aplicacion__codigo', 'modelo__clase', *ACCIONES)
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
    ¿El usuario tiene el informe, tarjeta, utilidad, proceso o función (`GenSeguridadPermiso`)?

    Lo da su propia fila o la de alguno de sus grupos, con `permitir`. Quien tiene todo
    (propietario, administrador, soporte) no pasa por acá. Un permiso que no está en el
    catálogo del contenedor no lo tiene nadie más.
    """
    filtro = {
        'permiso__aplicacion__codigo': app,
        'permiso__tipo': tipo,
        'permiso__codigo': codigo,
        'permitir': True,
    }
    return (
        GenSeguridadUsuarioPermiso.objects.filter(usuario_id=usuario_id, **filtro).exists()
        or GenSeguridadGrupoPermiso.objects.filter(
            grupo__usuarios__usuario_id=usuario_id, **filtro,
        ).exists()
    )


def _tipos_documento(usuario, accion):
    """Los `GenDocumentoTipo` sobre los que el usuario tiene `accion`, por él o por sus grupos."""
    return GenDocumentoTipo.objects.filter(
        Q(pk__in=GenSeguridadUsuarioDocumento.objects.filter(
            usuario_id=usuario.pk, **{accion: True},
        ).values('documento_tipo_id'))
        | Q(pk__in=GenSeguridadGrupoDocumento.objects.filter(
            grupo__usuarios__usuario_id=usuario.pk, **{accion: True},
        ).values('documento_tipo_id')),
    ).order_by()


def tipos_documento_permitidos(usuario, accion):
    """
    Los ids de tipo de documento sobre los que el usuario tiene `accion`
    (`ACCIONES_DOCUMENTO`), o `None` si los tiene todos (propietario, administrador,
    soporte).
    """
    if usuario.is_superuser:
        return None
    return frozenset(_tipos_documento(usuario, accion).values_list('pk', flat=True))


def filtrar_documentos(queryset, usuario, campo='documento_tipo_id'):
    """
    Deja en `queryset` solo lo de los documentos que el usuario puede leer. `campo` es
    el camino al tipo: `documento__documento_tipo_id` en sus detalles o sus pagos.
    """
    if usuario.is_superuser:
        return queryset
    return queryset.filter(**{f'{campo}__in': _tipos_documento(usuario, 'leer').values('pk')})


def exigir_filtro_documentos(usuario, filtros, campo='documento_tipo_id'):
    """
    403 si los `filtros` de `lista` o `excel` piden tipos concretos (`=` o `in` sobre
    `campo`) y el usuario no puede leer ninguno: sin esto vería una lista vacía, como si
    no hubiera datos. Si puede leer alguno no hace nada; `filtrar_documentos` deja esos.

    No es lo que protege los datos, solo avisa. Por eso un filtro que un `OR` vuelve
    opcional se ignora, y uno mal formado lo reporta `aplicar_filtros`.
    """
    if not isinstance(filtros, list) or not all(isinstance(f, dict) for f in filtros):
        return
    permitidos = tipos_documento_permitidos(usuario, 'leer')
    if permitidos is None:
        return

    # Se evalúan en secuencia: un `OR` vuelve opcional lo que va antes y a él mismo.
    obligatorios = []
    for indice, filtro in enumerate(filtros):
        if indice and str(filtro.get('operador_logico') or 'AND').upper() == 'OR':
            obligatorios = []
        else:
            obligatorios.append(filtro)

    for filtro in obligatorios:
        operador, valor = filtro.get('operador'), filtro.get('valor')
        if filtro.get('propiedad') != campo or operador not in ('=', 'in'):
            continue
        try:
            pedidos = {int(v) for v in (valor if operador == 'in' else [valor])}
        except (TypeError, ValueError):
            continue
        if pedidos and not pedidos & permitidos:
            # Un tipo que no existe no es falta de permiso: la lista sale vacía.
            existentes = GenDocumentoTipo.objects.filter(pk__in=pedidos)
            exigir_documento_tipo(usuario, 'leer', *existentes.values_list('pk', flat=True))


def exigir_documento_tipo(usuario, accion, *tipo_ids):
    """`PermissionDenied` (403) si al usuario le falta `accion` sobre alguno de los tipos."""
    permitidos = tipos_documento_permitidos(usuario, accion)
    if permitidos is None:
        return
    negados = set(tipo_ids) - permitidos
    if negados:
        nombres = GenDocumentoTipo.objects.filter(pk__in=negados).order_by('pk').values_list('nombre', flat=True)
        raise PermissionDenied(f'No tienes permiso para {accion} documentos de tipo: {", ".join(nombres)}.')


def exigir_documentos(usuario, accion, documento_ids):
    """
    Como `exigir_documento_tipo`, con el tipo que cada documento tiene guardado. Uno no
    permitido rechaza el lote entero. Los que no existen los reporta quien los procesa.
    """
    if usuario.is_superuser:
        return
    exigir_documento_tipo(
        usuario, accion,
        *GenDocumento.objects.filter(pk__in=documento_ids)
        .order_by().values_list('documento_tipo_id', flat=True).distinct(),
    )


def _sumar_acciones(filas, nombres):
    """{id: {acción: bool}} de filas `(id, *acciones)`, sin los que quedan sin ninguna."""
    sumadas = {}
    for pk, *valores in filas:
        acciones = sumadas.setdefault(pk, dict.fromkeys(nombres, False))
        for accion, permitido in zip(nombres, valores):
            acciones[accion] = acciones[accion] or permitido
    return {pk: acciones for pk, acciones in sumadas.items() if any(acciones.values())}


def permisos_del_usuario(usuario_id, todo=False):
    """
    Todo lo que el usuario puede hacer en el contenedor, para que el front pinte menú,
    botones y tarjetas con una sola consulta.

    - `modelos`: cada modelo A o M con sus cuatro acciones, sumadas las filas del
      usuario y de sus grupos. Un modelo sin ninguna acción no sale. Los de
      `GenModelo.CLASES_SIN_VALIDACION` salen con todo, porque su vista no lo exige.
    - `documentos`: cada tipo de documento con sus seis acciones, sumadas igual.
    - `permisos`: los informes, tarjetas, utilidades, procesos y funciones permitidos.

    Con `todo` (propietario, administrador, soporte) salen todos los modelos y tipos de
    documento con todo, y todo el catálogo.
    """
    con_permiso = GenModelo.objects.filter(
        tipo__in=GenModelo.TIPOS_CON_PERMISO,
    )
    todas = dict.fromkeys(ACCIONES, True)

    if todo:
        modelos = {modelo_id: dict(todas) for modelo_id in con_permiso.values_list('pk', flat=True)}
        documentos = {
            tipo_id: dict.fromkeys(ACCIONES_DOCUMENTO, True)
            for tipo_id in GenDocumentoTipo.objects.values_list('pk', flat=True)
        }
        permisos = GenSeguridadPermiso.objects.all()
    else:
        campos = ('modelo_id', *ACCIONES)
        filas = [
            *GenSeguridadUsuarioModelo.objects.filter(
                usuario_id=usuario_id,
            ).filter(modelo__in=con_permiso).values_list(*campos),
            *GenSeguridadGrupoModelo.objects.filter(
                grupo__usuarios__usuario_id=usuario_id,
            ).filter(modelo__in=con_permiso).values_list(*campos),
        ]
        modelos = _sumar_acciones(filas, ACCIONES)
        for modelo_id in con_permiso.filter(
            clase__in=GenModelo.CLASES_SIN_VALIDACION,
        ).values_list('pk', flat=True):
            modelos[modelo_id] = dict(todas)
        campos = ('documento_tipo_id', *ACCIONES_DOCUMENTO)
        documentos = _sumar_acciones(
            [
                *GenSeguridadUsuarioDocumento.objects.filter(usuario_id=usuario_id).values_list(*campos),
                *GenSeguridadGrupoDocumento.objects.filter(
                    grupo__usuarios__usuario_id=usuario_id,
                ).values_list(*campos),
            ],
            ACCIONES_DOCUMENTO,
        )
        permisos = _permisos_seguridad(usuario_id)

    tipos = GenDocumentoTipo.objects.select_related('aplicacion').in_bulk(documentos)
    clases = dict(GenModelo.objects.filter(pk__in=modelos).values_list('pk', 'clase'))
    return {
        'todo': todo,
        'modelos': [
            {'modelo_id': pk, 'modelo_clase': clases[pk], **acciones}
            for pk, acciones in sorted(modelos.items())
        ],
        'documentos': [
            {
                'documento_tipo_id': pk,
                'documento_tipo_aplicacion_id': tipos[pk].aplicacion_id,
                'documento_tipo_aplicacion_nombre': (
                    tipos[pk].aplicacion.nombre if tipos[pk].aplicacion else None
                ),
                'documento_tipo_nombre': tipos[pk].nombre,
                **acciones,
            }
            for pk, acciones in sorted(documentos.items())
        ],
        'permisos': [
            {'permiso_id': p.pk, 'app': p.app, 'tipo': p.tipo, 'codigo': p.codigo}
            for p in permisos.select_related('aplicacion').order_by(
                'aplicacion_id', 'tipo', 'orden', 'id',
            )
        ],
    }


@lru_cache(maxsize=1)
def _modelos_por_aplicacion():
    return json.loads(RUTA_MODELOS.read_text(encoding='utf-8'))


@lru_cache(maxsize=1)
def _documentos_por_aplicacion():
    return json.loads(RUTA_DOCUMENTOS.read_text(encoding='utf-8'))


@lru_cache(maxsize=1)
def _permisos_por_aplicacion():
    return json.loads(RUTA_PERMISOS.read_text(encoding='utf-8'))


@transaction.atomic
def asignar_permisos_iniciales(usuario_id, aplicacion_ids):
    """Los permisos con los que arranca un invitado, según sus aplicaciones."""
    _asignar_modelos(usuario_id, aplicacion_ids)
    asignar_permisos_documento(usuario_id, aplicacion_ids)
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


def _acciones_de_plantilla(filas, aplicacion_ids, campo_id, nombres):
    """{id: {acción: bool}} de las filas de la plantilla que son de esas aplicaciones."""
    return _sumar_acciones(
        (
            (fila[campo_id], *(fila[accion] for accion in nombres))
            for fila in filas if fila['aplicacion_id'] in aplicacion_ids
        ),
        nombres,
    )


def asignar_permisos_documento(usuario_id, aplicacion_ids):
    """
    Crea los `GenSeguridadUsuarioDocumento` del usuario según sus aplicaciones, con las
    mismas reglas que `_asignar_modelos`.
    """
    acciones_de = _acciones_de_plantilla(
        _documentos_por_aplicacion(), aplicacion_ids, 'documento_tipo_id', ACCIONES_DOCUMENTO,
    )
    existentes = set(
        GenDocumentoTipo.objects.filter(pk__in=acciones_de).values_list('pk', flat=True)
    )
    faltantes = sorted(acciones_de.keys() - existentes)
    if faltantes:
        logger.warning('Permisos iniciales: no existen en GenDocumentoTipo los ids %s', faltantes)

    GenSeguridadUsuarioDocumento.objects.bulk_create(
        [
            GenSeguridadUsuarioDocumento(
                usuario_id=usuario_id, documento_tipo_id=documento_tipo_id, **acciones,
            )
            for documento_tipo_id, acciones in acciones_de.items()
            if documento_tipo_id in existentes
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
    acciones_de = _acciones_de_plantilla(
        _modelos_por_aplicacion(), aplicacion_ids, 'modelo_id', ACCIONES,
    )
    existentes = set(GenModelo.objects.filter(pk__in=acciones_de).values_list('pk', flat=True))
    faltantes = sorted(acciones_de.keys() - existentes)
    if faltantes:
        logger.warning('Permisos iniciales: no existen en GenModelo los ids %s', faltantes)

    GenSeguridadUsuarioModelo.objects.bulk_create(
        [
            GenSeguridadUsuarioModelo(
                usuario_id=usuario_id,
                modelo_id=modelo_id,
                **acciones,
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
    GenSeguridadUsuarioDocumento.objects.filter(usuario_id=usuario_id).delete()
    GenSeguridadUsuarioPermiso.objects.filter(usuario_id=usuario_id).delete()
