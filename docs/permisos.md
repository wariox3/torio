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
 ├─ gen_seguridad_usuario_documento      → seis acciones sobre un gen_documento_tipo (sin exigir aún)
 ├─ gen_seguridad_usuario_grupo          → gen_seguridad_grupo
 │                                          ├─ gen_seguridad_grupo_modelo
 │                                          ├─ gen_seguridad_grupo_documento (sin exigir aún)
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
| `gen_seguridad_usuario_documento`, `gen_seguridad_grupo_documento` | Lo que se puede hacer sobre los documentos de un tipo (sección 10). |
| `gen_seguridad_permiso` y `gen_seguridad_*_permiso` | Informes, tarjetas, utilidades, procesos y funciones (sí/no). |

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
- El modelo es el de `GenModelo` (`aplicacion.codigo` + `clase`). Sobre uno que no esté ahí, `has_perm`
  solo le responde que sí a quien tiene todo.
- `GenDocumento` no usa el permiso por modelo (`GenModelo.CLASES_SIN_VALIDACION`): factura,
  compra y nómina son el mismo modelo, así que se permite por tipo de documento (sección 10).
- Las **funciones** (programación, aporte, liquidación, conciliación, exógena, turno de caja,
  programación y soporte de turnos) no se permiten
  por modelo (`GenModelo` tipo `F`): tienen su permiso en `GenSeguridadPermiso` (sección 5) y
  no salen en `modelos`.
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

Un viewset puede decidirse con el permiso de otro modelo declarando `modelo_permiso`: el
detalle de precio usa el de `GenPrecio` para escribir (leerlo es abierto: de ahí sacan el
precio la factura y el POS), las inconsistencias el de `ConPeriodo` y el detalle
de soporte el de `TurSoporte`.

Excepción: las acciones de `ACCIONES_LECTURA` (`lista` de `FiltrosDinamicosMixin` y `excel`
de `ExportarExcelMixin`) van por `POST` porque el cuerpo lleva los filtros, pero exigen
`view_<modelo>`.

Las acciones de `ACCIONES_SIN_PERMISO_MODELO` (`seleccionar`) no exigen ningún permiso
sobre el modelo, solo membresía y suscripción vigente: llenan los selectores de otros
formularios, y quien no administra el modelo igual necesita elegir un registro.

La configuración —empresa y logotipo, facturación electrónica, tipos de documento, impuestos,
plantillas de arranque y, en nómina, conceptos, sus cuentas, configuración de aportes y de provisiones—
lleva `EscribeSuperusuario`: la lee cualquier miembro y la
escribe quien tiene todo.

### Informes, tarjetas, utilidades, procesos y funciones

`TienePermisoSeguridad` exige un permiso del catálogo `GenSeguridadPermiso` a las acciones
que la vista declare en `permisos_seguridad` (`{acción: (app, tipo, código)}`). Lo da la
fila propia del usuario (`gen_seguridad_usuario_permiso`) o la de alguno de sus grupos
(`gen_seguridad_grupo_permiso`), con `permitir`; propietario, administrador y soporte lo
tienen todo. Sin él responde 403 con `detail: "Sin permisos."`. Hoy lo usan todas las tarjetas de
inicio (`<app>/views/tarjeta.py`), con su permiso en `general/catalogos/23_seguridad_permiso.json`.

Una **función** (tipo `F`) declara `permiso_seguridad = (app, 'F', código)` para el viewset
entero, y también en los de sus detalles: con el permiso se hace todo en esas rutas y sin él
nada, salvo `seleccionar`. `GET /general/modelo/<id>/permiso/` responde las cuatro acciones
según ese permiso.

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
| Aceptar invitación | Las aplicaciones de la invitación (`aplicacion_ids`, opcional); y en el contenedor los `GenSeguridadUsuarioModelo`, `GenSeguridadUsuarioDocumento` y `GenSeguridadUsuarioPermiso` (tarjetas, con `permitir`) de `general/plantilla_seguridad/`. «Resumen negocio» no está en ninguna aplicación: solo lo ven quienes tienen todo o a quien se le dé |
| `/general/seguridad-usuario-modelo/`, `/general/seguridad-usuario-grupo/` | Los permisos y los grupos de un miembro |
| `/general/seguridad-grupo/`, `/general/seguridad-grupo-modelo/` | Los grupos de la empresa y lo que permiten |
| `/general/seguridad-usuario-documento/`, `/general/seguridad-grupo-documento/` | Los tipos de documento de un miembro o de un grupo |
| Salir del contenedor (`DELETE /seguridad/usuario-cliente/<id>/`) | Se borran la membresía (CASCADE) y sus `GenSeguridadUsuario*` del contenedor (`eliminar_permisos_usuario`) |

Los endpoints `seguridad-*` los escribe el **dueño** o un **administrador** del contenedor
(`EscribeAdministrador`, que excluye soporte); otro miembro recibe 403. El `GET` lo puede
hacer cualquier miembro del contenedor.

### Lo que se retiró

El 2026-12-02 se retiraron los grupos del producto (`auth.Group`, `seguridad/grupos.py`,
`sincronizar_grupos`), `seg_usuario_cliente_grupo`, `seg_usuario_cliente_permiso`,
`seg_rol`, `CtnInvitacion.grupos` y las rutas `/seguridad/usuario-cliente-grupo/`,
`/seguridad/usuario-cliente-permiso/`, `/seguridad/grupo/`, `/seguridad/permiso/` y
`/seguridad/rol/`. Lo que daban los grupos a cada miembro se pasó antes a
`gen_seguridad_usuario_modelo` de su contenedor (respaldo
`bdtorio_20261201_permisos_tenant.json`).

## 7. Menú y pendientes

- `lista-usuario` y `usuario-cliente` devuelven, por membresía, `is_superuser` (calculado:
  `true` para el propietario, el administrador y el soporte; no es una columna) y `aplicaciones`
  (ids). El front muestra el módulo de cada aplicación, y todos si es superusuario.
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
- **Los documentos todavía no validan permisos.** Las filas por tipo ya se asignan, pero
  nada las exige (sección 10).

## 9. Despliegue de este cambio

Al pasar a las tablas del contenedor (2026-12-01) los grupos y permisos de la membresía dejan
de contar. Lo que tenían los miembros se pasa **a mano** a `gen_seguridad_usuario_modelo` de
cada contenedor; hasta entonces un miembro normal sin filas recibe 403 en lo protegido.


Las migraciones 0032/0033 solo crean estructura. La 0035 (2026-11-11) quita
`seg_usuario_cliente.is_superuser`: antes pasa a `administrador` toda membresía que lo tuviera
sin ser propietaria ni de soporte (las que se marcaron con un `UPDATE` manual), así que nadie
pierde acceso y no hay que correr nada a mano.

## 10. Documentos

Facturas, compras, egresos, asientos y nóminas son un solo modelo, `GenDocumento`: un
permiso sobre el modelo los abriría todos. Se permiten por `GenDocumentoTipo`, sumando la
fila del usuario y las de sus grupos, con seis acciones:

| Acción | Qué cubre |
|---|---|
| `leer` | Lista, consulta, Excel, imprimir, XML |
| `crear` | Crear, importar, generar y cambiarle el tipo a uno |
| `editar` | Encabezado, detalles y pagos |
| `eliminar` | Borrar y desgenerar |
| `aprobar` | Aprobar, emitir, descartar la emisión electrónica y notificar |
| `anular` | Anular y desaprobar el documento, y anular un pago |

**Contabilizar, descontabilizar, los adjuntos y las imágenes no validan permisos**, por
decisión (2026-12-13): los usa cualquier miembro, sobre cualquier tipo de documento.

`GenDocumentoTipo.aplicacion` (FK a `GenAplicacion`) dice de qué aplicación es cada tipo,
para agruparlos en pantalla. `GenAplicacion` es el espejo de `CtnAplicacion` en el
contenedor, con los mismos ids más General (100). También apuntan a ella `GenModelo` y
`GenSeguridadPermiso`; su `codigo` es la etiqueta de la app de Django con la que se arman
los permisos de `has_perm`. Una aplicación nueva va en los dos catálogos
(`contenedor/catalogos/` y `general/catalogos/00_aplicacion.json`). Es una sola por tipo; la plantilla de invitados puede
dar un tipo con más de una (contrato y pedido de servicio son de venta y también los recibe
Turno).

### Cómo se exige

Todo está en `general/servicios/seguridad.py` y se llama desde las vistas, no desde los
servicios: los mismos servicios los usan procesos con su propio permiso (nómina, recepción
de compras, emisión por módulo) y tareas sin usuario.

- **Leer** filtra (`filtrar_documentos`): lista, Excel, impresión, detalles, pagos, errores
  de emisión solo traen lo de los tipos permitidos. Un documento que
  no se puede leer responde 404. En la lista y el Excel de documentos, si el filtro pide
  tipos concretos (`documento_tipo_id` con `=` o `in`) y no puede leer ninguno, responde 403
  en vez de salir vacío (`exigir_filtro_documentos`); si puede leer alguno, salen esos.
- **Lo demás** exige (`exigir_documentos`, `exigir_documento_tipo`) con el tipo que el
  documento tiene guardado, y responde 403 diciendo los tipos que faltan. En un lote, uno
  no permitido lo rechaza entero.
- **`actualizar-contabilidad`** lo hace quien puede leer el tipo: el contador corrige lo
  contable sin poder editar el documento.
- **Al importar**, el tipo va en cada fila del Excel: la que no se puede crear sale como
  error de esa fila.

Los informes no miran estos permisos: cada uno tiene el suyo (`GenSeguridadPermiso`).

### Leer lo de otra aplicación

La plantilla de invitados (`seguridad_usuario_documento.json`) da todas las acciones sobre
los tipos de la aplicación, y solo `leer` sobre los que necesita de otras:

| Aplicación | Lee además | Para qué |
|---|---|---|
| Cartera | Los tipos con `cobrar` | Cruzarlos en el pago |
| Tesorería | Los tipos con `pagar`, nóminas incluidas | Cruzarlos en el egreso |
| Contabilidad | Los tipos con `contabilidad`, nóminas incluidas | Verlos para contabilizarlos |

### Miembros anteriores

`asignar_permisos_documento` copia la plantilla a los miembros que no tienen ningún permiso
por documento, según sus aplicaciones, y les da los permisos
nuevos de sus aplicaciones (`PERMISOS_NUEVOS` en el comando). Sin `--aplicar` solo muestra qué haría. Hay que correrlo al
desplegar, después de `migrate` y `cargar_datos_tenant`: hasta entonces esos miembros no ven
documentos.

## 11. Pasar los miembros a las funciones

Antes, las funciones se permitían por modelo. `asignar_permisos_funcion` pasa al permiso de
función a los usuarios y grupos que tenían las cuatro acciones sobre su modelo, y borra esa
fila, que ya no cuenta. Quien tenía solo algunas queda sin la función y sale en el listado:
dársela le daría más de lo que tenía, y eso lo decide el propietario. Sin `--aplicar` solo
muestra qué haría. Va después de `migrate` y `cargar_datos_tenant`.

También reparte el permiso sobre Movimiento, que no es una función: leer pasa al informe
Movimientos y crear a la utilidad Saldos iniciales.
