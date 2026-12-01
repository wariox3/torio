# Permisos dentro de un contenedor

Estado: **implementado**. Las marcas de la membresía (`propietario`, `administrador`,
`soporte`) están en `seguridad/models/usuario_cliente.py`, en el público; los permisos de
un miembro normal, en las tablas `GenSeguridad*` de su contenedor
(`general/models/seguridad_*.py`). El cálculo está en `SegUsuario.has_perm` y compañía
(`seguridad/models/usuario.py`) con `permisos_usuario` (`general/servicios/seguridad.py`), y
la regla por petición en `TienePermisoModelo` (`seguridad/permissions.py`).

## 1. Por qué

django-tenant-users guarda los permisos en `UserTenantPermissions`, con los grupos y
permisos automáticos de Django: los mismos para todos los contenedores. Acá cada empresa
define sus grupos y lo que puede cada usuario sobre cada modelo, dentro de su contenedor.

Lo que se calcula desde el público, sin `X-Tenant` y para todos los contenedores del
usuario a la vez (el menú de `lista-usuario` y los pendientes), no necesita esos permisos:
sale de la membresía y de sus aplicaciones (sección 7).

## 2. Dónde vive cada cosa

```
public.seg_usuario_cliente                 (usuario + contenedor)
 ├─ propietario, administrador o soporte → todos los permisos en ese contenedor
 └─ seg_usuario_cliente_aplicacion       → menú y pendientes

<contenedor>                               (usuario_id sin FK)
 ├─ gen_seguridad_usuario_modelo         → leer/crear/editar/eliminar sobre un gen_modelo
 ├─ gen_seguridad_usuario_grupo          → gen_seguridad_grupo
 │                                          ├─ gen_seguridad_grupo_modelo
 │                                          └─ gen_seguridad_grupo_permiso   (sin consultar aún)
 └─ gen_seguridad_usuario_permiso                                            (sin consultar aún)
```

| Tabla | Qué es |
|---|---|
| `seg_usuario_cliente.propietario` | El dueño. **Tiene todo**: `has_perm`, pendientes y el `is_superuser` que calcula la API lo leen como `propietario OR administrador OR soporte`, y `es_superusuario` como `propietario OR administrador`. Solo él transfiere la propiedad y elimina el contenedor (`es_propietario`). |
| `seg_usuario_cliente.administrador` | Lo marca el dueño o otro administrador (`POST /seguridad/usuario-cliente/<id>/administrador/`), nunca sobre el propietario ni el soporte. **Tiene todo lo del dueño** —permisos (`has_perm`, pendientes, `is_superuser` de la API) y `es_superusuario`: editar el contenedor y su imagen, invitar, grupos, permisos, administradores, sacar miembros, reintentar la creación— **salvo transferir la propiedad y eliminar el contenedor**. Al transferir, el dueño anterior queda administrador. |
| `seg_usuario_cliente.soporte` | Staff de la plataforma dando soporte. **También basta para tener todos los permisos** (`has_perm`, pendientes, `is_superuser` de la API), pero no cuenta en `es_superusuario`: no modifica ni elimina el contenedor. |
| `gen_seguridad_usuario_modelo` | Lo que el usuario puede hacer sobre un modelo. |
| `gen_seguridad_grupo`, `gen_seguridad_grupo_modelo`, `gen_seguridad_usuario_grupo` | Los grupos de la empresa, lo que permiten sobre cada modelo y quién está en ellos. |
| `gen_seguridad_permiso` y `gen_seguridad_*_permiso` | Informes, tarjetas, utilidades y procesos (sí/no). Todavía nada los consulta. |
| `seg_usuario_cliente_grupo`, `seg_usuario_cliente_permiso`, `auth_group` | **Ya no dan permisos.** Se conservan hasta pasar a cada contenedor lo que tenían los miembros y retirarlos. |

`UserTenantPermissions` se sigue creando en cada schema (`add_user`, `crear_contenedor`),
**vacío**, solo porque la librería lo espera. Nada lo lee para autorizar dentro de un
contenedor.

## 3. La regla

```
superusuario en el contenedor            → todos los permisos
si no, una acción sobre un modelo se concede si:
    la permite su fila de ese modelo (gen_seguridad_usuario_modelo)
    o la de alguno de sus grupos (gen_seguridad_grupo_modelo)
sin membresía en el contenedor           → ningún permiso, aunque queden filas suyas
usuario inactivo                         → ningún permiso
```

- Los permisos **se suman, nunca se restan**: un `false` no quita lo que dé otra fila.
- El modelo es el de `GenModelo` (`app` + `clase`). Sobre uno que no esté ahí, `has_perm`
  solo le responde que sí a quien tiene todo.
- El permiso es por modelo, no por tipo de documento. Por eso `GenDocumento` todavía **no
  valida permisos** (`GenModelo.CLASES_SIN_VALIDACION`): cualquier miembro usa cualquier
  documento, sea factura, compra o nómina. La plantilla de invitados no lo trae.
- El menú y los pendientes salen de las aplicaciones (sección 7).

### En el público

Sin `X-Tenant`, `SegUsuario` se comporta como en la librería: `is_staff` e `is_superuser`
salen del `UserTenantPermissions` del schema público. Son los de **la plataforma**, no los
de un contenedor: los usa `EsStaff` (panel de administración y soporte) y los crea
`createsuperuser`.

## 4. Cómo se calcula

`SegUsuario._permisos_contenedor` (un `tenant_cached_property`) hace, por petición y por
schema:

1. Una consulta a `seg_usuario_cliente` por `(usuario_id, cliente_id)` para obtener la
   membresía, su `propietario`, su `administrador` y su `soporte`.
2. Si no tiene ninguna de las tres, una consulta con `UNION` en el contenedor: sus modelos
   y los de sus grupos.

El resultado se guarda en la instancia del usuario. En una petición real la instancia es
nueva cada vez (la autenticación JWT la busca), así que un cambio de permisos se ve en la
petición siguiente. **En los tests** con `APIClient.force_authenticate(usuario)` la misma
instancia se reutiliza entre peticiones: después de cambiar grupos o permisos hay que
volver a leer el usuario (`SegUsuario.objects.get(pk=...)`).

## 5. Qué exige cada vista

`TienePermisoModelo` (en `seguridad/permissions.py`) exige, en este orden:

1. Ser miembro del contenedor (`EsMiembroDelTenant`).
2. Suscripción vigente (`SuscripcionVigente`).
3. Si es superusuario en el contenedor, pasa.
4. Si no, el permiso sobre el modelo del viewset según el método HTTP. `has_perm` lo
   pregunta con la forma de Django (`app.accion_modelo`):

| Método | Columna | Código |
|---|---|---|
| `GET`, `HEAD`, `OPTIONS` | `leer` | `view_<modelo>` |
| `POST` | `crear` | `add_<modelo>` |
| `PUT`, `PATCH` | `editar` | `change_<modelo>` |
| `DELETE` | `eliminar` | `delete_<modelo>` |

Un viewset puede decidirse con el permiso de otro modelo declarando `modelo_permiso`
(`ConExogenaDetalle` usa el de `ConExogena`).

Excepción: las acciones de `ACCIONES_LECTURA` (`lista` de `FiltrosDinamicosMixin` y `excel`
de `ExportarExcelMixin`) van por `POST` porque el cuerpo lleva los filtros, pero exigen
`view_<modelo>`.

Las acciones de `ACCIONES_SIN_PERMISO_MODELO` (`seleccionar`) no exigen ningún permiso
sobre el modelo, solo membresía y suscripción vigente: llenan los selectores de otros
formularios, y quien no administra el modelo igual necesita elegir un registro.

Los catálogos configurables de nómina (conceptos, conceptos de nómina, configuración de
aportes y de provisiones) llevan `EscribeSuperusuario`: los lee cualquier miembro y los
escribe quien tiene todo.

Las vistas que se quedan con los permisos por defecto (`EsMiembroDelTenant` +
`SuscripcionVigente`) **no miran permisos**: cualquier miembro del contenedor las usa. Ver
la sección 8.

`GET /general/modelo/...` devuelve `ver`, `crear`, `editar` y `eliminar` con `has_perm()`:
es lo que usa el front para mostrar u ocultar botones.

## 6. Cómo se asignan

| Momento | Qué queda |
|---|---|
| Crear contenedor (`POST /contenedor/cliente/`) | El dueño: `propietario` |
| Marcar administrador (`POST /seguridad/usuario-cliente/<id>/administrador/`) | `administrador` |
| Transferir (`POST /contenedor/cliente/<id>/transferir/`, con clave) | El nuevo: `propietario`; el anterior: `administrador`. Se borran sus invitaciones pendientes |
| Soporte (`POST /contenedor/cliente/<id>/soporte/`) | `soporte` |
| Aceptar invitación | Las aplicaciones de la invitación (`aplicacion_ids`, opcional); y en el contenedor los `GenSeguridadUsuarioModelo` de `general/plantilla_seguridad/` |
| `/general/seguridad-usuario-modelo/`, `/general/seguridad-usuario-grupo/` | Los permisos y los grupos de un miembro |
| `/general/seguridad-grupo/`, `/general/seguridad-grupo-modelo/` | Los grupos de la empresa y lo que permiten |
| Salir del contenedor (`DELETE /seguridad/usuario-cliente/<id>/`) | Se borran la membresía (CASCADE) y sus `GenSeguridadUsuario*` del contenedor (`eliminar_permisos_usuario`) |

Los endpoints `seguridad-*` los escribe el **dueño** o un **administrador** del contenedor
(`EscribeAdministrador`, que excluye soporte); otro miembro recibe 403. El `GET` lo puede
hacer cualquier miembro del contenedor.

### `/seguridad/usuario-cliente-grupo/` y `/seguridad/usuario-cliente-permiso/`

**Ya no deciden nada**: siguen respondiendo hasta que se retiren.

Los grupos y los permisos personalizados de un miembro, gestionados de a uno. Los
catálogos para los selectores son `GET /seguridad/grupo/` y `GET /seguridad/permiso/`.

| Método | Ruta | Qué hace |
|---|---|---|
| `GET` | `?usuario_cliente_id=<id>` (opcional, también `grupo_id` / `permiso_id`) | Lista paginada |
| `POST` | `/lista/` | Filtros dinámicos sobre `id`, `usuario_cliente_id` y `grupo_id` (+ `heredar_permisos`) o `permiso_id` |
| `POST` | `/` | Agrega uno (201) |
| `DELETE` | `/<id>/` | Quita uno (204) |

```json
POST /seguridad/usuario-cliente-grupo/   { "usuario_cliente": 5, "grupo": 7, "heredar_permisos": false }
POST /seguridad/usuario-cliente-permiso/ { "usuario_cliente": 5, "permiso": 101 }
```

`heredar_permisos` es opcional (`true` por defecto). Cada fila de grupo trae `id`,
`usuario_cliente`, `grupo`, `grupo_name` y `heredar_permisos`; cada fila de permiso, `id`,
`usuario_cliente`, `permiso`, `permiso_codename`, `permiso_name`,
`permiso_content_type_app_label` y `permiso_content_type_model`.

No hay `PUT`: para cambiar `heredar_permisos` se quita el grupo y se vuelve a agregar. Las
validaciones están en el serializer y responden 400 con `detail`: membresía inexistente o
de un contenedor al que no se pertenece, membresía de soporte, grupo o permiso
inexistente, permiso de una app no asignable y repetido. Que solo el owner o un administrador
modifique se revisa en la vista (403). Las filas de un contenedor al que no se pertenece no se listan
y su `DELETE` da 404.

## 7. Menú y pendientes

- `lista-usuario` y `usuario-cliente` devuelven, por membresía, `is_superuser` (calculado:
  `true` para el propietario, el administrador y el soporte; no es una columna) `aplicaciones` (ids)
  y `grupos` (ids). El front muestra el módulo de cada aplicación, y todos si es superusuario.
- `CtnPendienteTipo.aplicacion` dice de qué módulo es cada pendiente. Un pendiente se ve si la
  membresía es propietaria, administradora o de soporte, o tiene esa aplicación (`SegUsuarioClienteAplicacion`) (`docs/pendientes.md`).

## 8. Límites conocidos

- **Vistas sin permiso de modelo.** Hay viewsets de los módulos que solo exigen ser
  miembro, entre ellos algunos que escriben (configuración de la empresa, facturación
  electrónica, documentos con sus detalles y pagos, detalles de precios y cuentas de los conceptos de nómina, fechas de los lotes).
  Mientras todos los miembros eran superusuarios no se notaba. Ver el análisis de
  seguridad.
- **Acciones de lectura por `POST` en los módulos** (`imprimir`, `pdf`, `totales`,
  `pendiente`…) exigen `add_<modelo>`. Solo `lista` y `excel` están en
  `ACCIONES_LECTURA`.
- **Sin permisos por tipo de documento.** Ver la regla en la sección 3.

## 9. Despliegue de este cambio

Al pasar a las tablas del contenedor (2026-12-01) los grupos y permisos de la membresía dejan
de contar. Lo que tenían los miembros se pasa **a mano** a `gen_seguridad_usuario_modelo` de
cada contenedor; hasta entonces un miembro normal sin filas recibe 403 en lo protegido.


Las migraciones 0032/0033 solo crean estructura. La 0035 (2026-11-11) quita
`seg_usuario_cliente.is_superuser`: antes pasa a `administrador` toda membresía que lo tuviera
sin ser propietaria ni de soporte (las que se marcaron con un `UPDATE` manual), así que nadie
pierde acceso y no hay que correr nada a mano.
