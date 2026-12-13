# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

Activate the virtual environment before running any command:

```bash
source .venv/bin/activate
```

```bash
python manage.py runserver                            # Start dev server
python manage.py migrate                              # Apply migrations
python manage.py makemigrations                       # Generate migrations
python manage.py cargar_geodata                       # Load public-schema reference data from contenedor/catalogos/ (idempotent)
python manage.py cargar_datos_tenant                  # Load tenant reference data into all tenant schemas (idempotent)
python manage.py cargar_datos_tenant --schema demo    # Load tenant reference data into a specific schema
python manage.py test                                 # Run all tests
python manage.py test contenedor                      # Run tests for a specific app
python manage.py createsuperuser                      # Create admin user
```

## Architecture

This is a **Django 5.2.13** multi-tenant SaaS project using **PostgreSQL schema-based tenancy** via `django-tenants` and `django-tenant-users`.

### Apps

- **`torioapp/`** — Django project config (settings, root URLs, WSGI/ASGI)
- **`contenedor/`** — Shared (public schema). Tenant registry: `CtnCliente` (`TenantBase` subclass) maps each tenant to a PostgreSQL schema. `auto_create_schema = True` creates the schema on save.
- **`seguridad/`** — Shared (public schema). Authentication and user management.
- **`general/`** — Tenant app. Core reference models (contacts, cities, banks, etc.) isolated per tenant.
- **`contabilidad/`** — Tenant app. Accounting models (chart of accounts, etc.) isolated per tenant.
- **`compra/`**, **`cartera/`**, **`tesoreria/`** — Tenant apps without models: only the home-page cards (`views/tarjeta.py`), computed from general's documents.

**Functional architecture — nothing goes outside it.** Every application is made only of
administradores, funciones, documentos, procesos, utilidades, informes and tarjetas. A new
tenant endpoint must be one of those (or part of one) and carry that component's permission;
if it fits none, ask before building it. Definitions and what still doesn't comply:
**`docs/arquitectura_funcional.md`**.

### Multi-tenancy model

Each `CtnCliente` owns a separate PostgreSQL schema. `seguridad.middleware.TenantHeaderMiddleware` resolves the tenant from the **`X-Tenant` request header** (the schema name) — not from the `Host`, and not via `CtnDominio`.

- **No `X-Tenant` header** (or the public schema name) → public schema → `torioapp/urls_public.py` → `contenedor/`, `seguridad/`
- **`X-Tenant: <schema>`** → that tenant's schema → `torioapp/urls_tenant.py` → `general/`, `contabilidad/`, `turno/`, `humano/`, `inventario/`, `venta/`, `compra/`, `cartera/`, `tesoreria/`
- An unknown schema name gets a 404 from the middleware.
- A container whose `CtnCliente.estado` is not `listo` (still being created, or creation failed) gets a 409 — see *Container creation* below.

The middleware only resolves the schema; it does **not** authorize. Membership is checked by `seguridad.permissions.EsMiembroDelTenant` (in `DEFAULT_PERMISSION_CLASSES`), which runs after DRF authenticates — otherwise an anonymous request could probe any container by guessing its name. `CtnDominio` still exists because django-tenants requires `TENANT_DOMAIN_MODEL` and the API exposes each client's primary domain, but nothing routes by it.

Tenant isolation is covered by `contenedor/tests_aislamiento.py` (`python manage.py test contenedor.tests_aislamiento`), one test class per layer: schema, header, container state (`creando`/`error` → 409), membership, per-tenant permissions, subscription, and connection reuse between requests.

**Staff support access.** Platform staff (`is_staff` in the *public* schema, `EsStaff`) see every
container at `GET /contenedor/cliente/administrar/` and enter one with
`POST /contenedor/cliente/<id>/soporte/` (MFA required): that creates a normal membership with
`SegUsuarioCliente.soporte = True`, which grants every permission, so all tenant permission
checks work unchanged. It never expires — it is closed with the regular
`DELETE /seguridad/usuario-cliente/<id>/` (the staff member or the owner) and leaves no history.
A support membership is **not** a user of the client: `es_superusuario` returns `False` for it
(it can't modify or delete the container), the owner can't edit its groups, it skips
`SuscripcionVigente`, and the panel's `usuarios` count excludes it. Any new code that reads
`SegUsuarioCliente` as "the client's users" must decide what to do with `soporte`.

**Tenant authorization: all-or-nothing flags on the public membership, the rest in the
tenant.** Inside a container, `SegUsuario.has_perm()` / `is_superuser` (overridden in
`seguridad/models/usuario.py`) read the `SegUsuarioCliente` flags (`propietario`,
`administrador`, `soporte`); for a regular member the permissions come from the container's
own tables — `GenSeguridadUsuarioModelo` plus the `GenSeguridadGrupoModelo` of their
`GenSeguridadUsuarioGrupo` (`general/servicios/seguridad.py::permisos_usuario`) — as
leer/crear/editar/eliminar per `GenModelo`. Documents go per `GenDocumentoTipo` instead, with two
more actions (aprobar, anular): `GenSeguridadUsuarioDocumento`/`GenSeguridadGrupoDocumento`,
enforced in the views with `filtrar_documentos` (reads) and `exigir_documentos`/
`exigir_documento_tipo` (writes) from that same module — a new document action must call
one of them (`docs/permisos.md` §10). **Not** django-tenant-users'
`UserTenantPermissions` (still created, empty, only for library compatibility), nor
`auth.Group`/`auth.Permission` (the product groups were removed on 2026-12-02). The
*functions* (humano's programación, aporte, liquidación; conciliación, exógena; venta's turno
de caja; turno's programación and soporte; `GenModelo` type `F`)
are not permitted per model: their `GenSeguridadPermiso` type `F` opens every action of
their viewsets and their details (`permiso_seguridad = (app, 'F', codigo)`). Reports, cards, utilities and processes use the catalog
`GenSeguridadPermiso` (yes/no) through `TienePermisoSeguridad` and the view's
`permisos_seguridad = {action: (app, tipo, codigo)}`; today every home card. In the
public schema the library behaviour is untouched (`EsStaff`, `createsuperuser`). Permissions **add up**, never
subtract: a `False` row removes nothing. Being the container's owner (`propietario`), an
administrator (`administrador`) or a support membership (`soporte`) grants everything —
there is no `is_superuser` column on the membership; the API's `is_superuser` is computed
as `propietario OR administrador OR soporte`. `es_superusuario` (administer the container: edit it and its image, invite,
groups, permissions, administrators, remove members, retry creation) excludes support;
`es_propietario` (only the owner: transfer ownership at `POST .../transferir/` with the
password, and delete the container) excludes administrators too.
An invitation
carries optional `aplicacion_ids` (`CtnAplicacion`): accepting it grants those
applications and copies their models and cards from `general/plantilla_seguridad/` into the
tenant's `GenSeguridadUsuarioModelo` and `GenSeguridadUsuarioPermiso` (`resumen_negocio` is in no
application: only those with everything, or a direct grant), but no group; afterwards the owner or an administrator manages
them at `/general/seguridad-*/` (`EscribeAdministrador`). The menu and
pending-item visibility come from the member's applications (`SegUsuarioClienteAplicacion`,
`/seguridad/usuario-cliente-aplicacion/`; `CtnPendienteTipo.aplicacion`).

Full design and rationale: **`docs/permisos.md`**.

**Pending items per module.** `analizar_pendientes` (run daily) enters every `listo`
container with a current subscription, runs the detectors (`DETECTORES` in the command;
functions in `<app>/servicios/pendiente.py`) and replaces that container's `CtnPendiente`
rows (public) in one transaction; a failing detector keeps the previous rows.
`GET /contenedor/pendiente/` reads them without `X-Tenant`. Full design: **`docs/pendientes.md`**.

`SHARED_APPS` run in the public schema. `TENANT_APPS` run in each tenant's isolated schema.

### Catalog system

Reference data lives in JSON files under each app's **`catalogos/`** directory (called
`fixtures/` until 2026-09 — the whole ecosystem now says *catálogo*, and catalog models
are `GenModelo.tipo = 'C'`). Two separate loaders, both idempotent (`update_or_create`):

**Public schema** — `python manage.py cargar_geodata`
- Reads from `contenedor/catalogos/*.json` and `seguridad/catalogos/*.json`
- Loads into the public schema

**Tenant schemas** — `python manage.py cargar_datos_tenant`
- Reads from `<app>/catalogos/*.json` (`CATALOGOS_DIRS`: general, contabilidad, humano, turno)
- With `--inicial` (only at tenant creation) also `<app>/datos_inicial/*.json`
  (`DATOS_INICIAL_DIRS`): tenant-editable seeds, loaded with `get_or_create`
- Loads into every `listo` tenant schema (or one with `--schema <name>`)

Both use the same JSON format:

```json
{
  "model": "general.GenPais",
  "data": [
    { "id": "CO", "nombre": "Colombia", "codigo": "169" }
  ]
}
```

Optional field `"actualizar_secuencia": true` resets the PostgreSQL sequence after loading — use this when the model has a manual `BigIntegerField(primary_key=True)` and the next auto-generated PK could collide.

Optional field `"solo_crear": true` (tenant loader only) inserts each row **only if it doesn't already exist** (`get_or_create`) and never overwrites it on later runs — use this for tenant-editable singletons/config seeded once at tenant creation (e.g. `GenConfiguracion`), so re-running `cargar_datos_tenant` for other catalogs doesn't clobber the tenant's edits.

### Authentication and MFA

Login lives in the **public schema** (`seguridad/views/autenticacion.py`) and issues JWTs in
httpOnly cookies, with rotation and blacklist. Two things are easy to get wrong:

- **MFA belongs to the account, not the tenant.** All four `SegMfa*` models live in the
  public schema. Nothing about MFA touches `contenedor/` or a tenant schema, and there is no
  endpoint to administer another user's MFA — not even for a container owner.
- **`POST /seguridad/login/` does not always issue tokens.** If the account has MFA active and
  the browser is not remembered, it returns `{mfa_requerido, mfa_token, metodo}` and the
  session is only issued by `POST /seguridad/login/mfa/`.

Three methods, offered in this order: **email**, **SMS** (both send a code through `Zinc()`
and share the `METODOS_ENVIADOS` path) and **TOTP** (`pyotp`, no delivery involved). The
order lives in `METODOS` (`seguridad/models/mfa_usuario.py`) and is served to the front by
`GET /seguridad/mfa/metodos/` — don't hardcode it anywhere else. SMS
reads `SegUsuario.celular`, which is free text, so it goes through `celular_para_sms()` —
Zinc requires exactly 10 digits.

All the mechanics (challenges, codes, backup codes, remembered devices) live in
`seguridad/mfa.py`; views only translate `MfaError` into an HTTP response. Requires `MFA_ENCRYPTION_KEY` in `.env` — a Fernet key, deliberately separate
from `SECRET_KEY`:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Session lifetimes: access 15 min, refresh 1 day (an *inactivity* timeout — rotation slides
it), and `SESION_MAXIMA` 30 days as an absolute cap carried in the custom `ses` claim, so
every session eventually goes back through `/login/`, the only place MFA is verified.

Full design and rationale: **`docs/mfa.md`**.

### Google sign-in

`POST /seguridad/login/google/` (public schema) takes the Google `id_token` in `credencial`
and replaces **only the password step**: both logins end in `_continuar_login`, which
enforces MFA — never call `_emitir_sesion` directly from a first step. Accounts are matched
by Google's `sub` (`SegUsuarioGoogle`), not by email. Linking an existing **unverified**
account voids its password (someone else may have registered it). Accounts created this way
have no password (`tiene_clave` in `/me/`), so `check_password` always fails for them.

Full design and rationale: **`docs/google.md`**.

### Login audit trail

Every login attempt writes a `SegAcceso` row (public schema) through
`seguridad/acceso.py` — successes **and** failures, including attempts against emails that
don't exist. Successes are recorded in `_emitir_sesion`, the single place that issues
cookies, so both the MFA and non-MFA paths are covered; a login with MFA leaves two rows
(`mfa_pendiente`, then `ok` or `mfa_fallido`). The user reads their own history at
`GET /seguridad/acceso/` — filtered by `request.user`, never by a parameter — and staff
read it from the admin, which is deliberately read-only.

`ip_del_request()` in the same module is the only source of the client IP, shared by
`SegAcceso`, `SegMfaDesafio` and `SegMfaDispositivo`. It honours `X-Forwarded-For` only
when `CONFIAR_EN_PROXY` is on, because without a proxy rewriting that header any client
can forge its own IP. DRF throttling keys on the **whole** `X-Forwarded-For`, so nginx must
pass exactly one IP, the real one. The API sits behind Cloudflare and the frontend server
calls it *through* Cloudflare, so `CF-Connecting-IP` would be the frontend for every user:
nginx instead uses `real_ip_recursive` over `X-Forwarded-For`, trusting Cloudflare's ranges
plus the frontend's IP (`DESPLIEGUE.md` §9 › *Cloudflare adelante*).

Full design and rationale: **`docs/accesos.md`**.

### Rededoc webhook

`POST /contenedor/rededoc/webhook/` lives in the **public schema** (no `X-Tenant`, no user
auth): rededoc sends the tenant in the body as `cliente`, and the view enters that schema
with `schema_context`. What proves the notice comes from rededoc is an **HMAC signature**
over `<X-Rededoc-Fecha>.<raw body>`, checked **before** `request.data` is touched — once DRF
parses the body it can't be re-read. With no `REDEDOC_WEBHOOK_SECRETO` set it rejects
everything. `REDEDOC_WEBHOOK_SECRETO` is not `REDEDOC_KEY`: that one authenticates torio to
rededoc, this one rededoc to torio.

Full contract (payload, response codes, retries, test vector): **`docs/webhook_rededoc.md`**.

A `validacion` notice of a **sales** document (`GenDocumentoTipo.venta`; a documento soporte
or a payroll is only marked validated) queues the customer notification in **Celery** (broker RabbitMQ,
`CELERY_BROKER_URL`; task `general.tasks.notificar_documento`). It is enqueued with
`transaction.on_commit`, and a broker failure is logged but never fails the webhook:
an error there would make rededoc retry, get 200 for an identical validation without
re-enqueueing anything, and the notification would be lost. A validation that differs
(other CUFE or date) gets 409.
Tasks run outside any request, so they receive `schema_name` and enter it with
`schema_context` — without that they would run in the public schema. With
`acks_late`, every task must be safe to run twice.

Each task type gets **its own queue, named after the task** (`CELERY_TASK_ROUTES`;
`notificar_documento`, `crear_contenedor` and `notificar_nomina` today). The worker only consumes the queues passed with `-Q`,
so a new routed task needs its queue added there (or its own worker) — otherwise it
sits in RabbitMQ with no consumer.

### Container creation

`POST /contenedor/cliente/` does **not** build the container. In a millisecond
transaction it saves `CtnCliente` with `estado='creando'`, an **empty** schema, the
domain, the owner's `SegUsuarioCliente` and the trial subscription, and answers **202**.
`contenedor.tasks.crear_contenedor` (queue `crear_contenedor`, consumed by the same
`torio-celery` worker as the notifications) then migrates, creates the owner's (empty) `UserTenantPermissions`, loads
catalogs with `--inicial` and sets `listo`. The front polls
`GET /contenedor/cliente/<id>/estado/`; `POST .../reintentar/` re-enqueues one in `error`.

Why: tenant migrations create FKs to `seg_usuario`, `auth_group` and `auth_permission`,
and each FK holds `ShareRowExclusiveLock` on them until COMMIT. In one transaction that
blocked every login for ~10 s. The task runs `migrate_schemas` **outside any `atomic`**
so each migration commits and releases its locks — don't wrap it.

Things that are easy to break:

- **`estado` defaults to `listo`**, because `TenantTestCase`, the shell and the admin
  build the container synchronously on `save()`. Only the view marks `creando`, and it
  sets `auto_create_schema = False` **on the instance**, never on the class.
- Anything that enters a tenant schema must skip non-`listo` containers: the middleware
  (409), `cargar_datos_tenant` without `--schema`, the rededoc webhook, invitations.
- Validate schema names with `CtnCliente.SCHEMA_NAME_VALIDO`, not django-tenants'
  `is_valid_schema_name` — that one accepts quotes, and the name is interpolated in SQL.
- The worker has two processes, so two runs for the **same** container can overlap
  (double retry, `acks_late` redelivery). `_candado` takes a per-container
  `pg_try_advisory_lock` on its own connection — not Django's, which `migrate_schemas`
  closes — and the loser exits.
- Deploys stop `torio-celery` before `migrate` (`DESPLIEGUE.md` §10), so `migrate`
  never migrates the same schema as a creation in progress.

Full design and rationale: **`docs/creacion_contenedor.md`**.

### Attachments and images

Two generic features, both keyed by `modelo` (FK to `GenModelo`) + `objeto_id`, so they
work for any tenant model with a `GenModelo` row without touching that model:

- **Adjuntos** — `GenArchivo`, `/general/archivo/`, `general/servicios/archivo.py`. The file
  is stored as-is in `B2_BUCKET_PRIVADO` and only read through `descargar/`.
- **Imágenes** — `GenImagen`, `/general/imagen/`, `general/servicios/imagen.py`. Converted to
  WebP in two sizes and stored in `B2_BUCKET_PUBLICO` at
  `<cliente_pk>/imagenes/<uuid>/{original,thumb}.webp`; the front loads the URL directly, so
  the uuid is the only thing protecting it. A record has several images and exactly one
  `principal` (a partial unique constraint enforces it).

To show the main image of a model in its API, add `ImagenPrincipalSerializerMixin` to the
serializer and pass the viewset queryset through `anotar_imagen_principal` (one subquery
instead of a query per row). Neither feature cascades on its own — there is no FK — so a
viewset whose records have images calls `eliminar_imagenes_de` in `perform_destroy`
(`GenItem` and `GenContacto` do today).

### Module home cards (tarjeta)

The cards and charts on each module's home page get their data from
`<app>/views/tarjeta.py`: a model-less `ViewSet` registered as `tarjeta`, one `@action` per
card at `GET /<app>/tarjeta/<tarjeta>/` (`/general/tarjeta/resumen-negocio/`,
`/venta/tarjeta/resumen/`, `/compra/tarjeta/resumen/`, `/cartera/tarjeta/resumen/`,
`/tesoreria/tarjeta/resumen/`, `/contabilidad/tarjeta/estado-resultados/`,
`/humano/tarjeta/contrato/`…). They were called *tablero* until 2026-12. The filter comes
from the route, not from a parameter (`venta`/`compra` instead of `?tipo=`). The computation
lives in `<app>/servicios/`, aggregated in the database, and takes an optional `hoy` so tests
can pin the date. Permissions are `EsMiembroDelTenant` + `SuscripcionVigente` on the class —
no model permission, it's the home page — plus `TienePermisoSeguridad` for a card that
declares its `GenSeguridadPermiso` in `permisos_seguridad` (every card today; a new card
needs its row in `general/catalogos/23_seguridad_permiso.json`).
`resumen-negocio` also carries the receivables (`cartera`) and payables (`tesoreria`), the
same figures as `/cartera/tarjeta/resumen/` and `/tesoreria/tarjeta/resumen/`. Don't
hang new summaries off a model viewset as `xxx-resumen`.

### Development notes

- Cookie domain is set to `.localhost` so JWT cookies work across all tenant subdomains.
- In `DEBUG=True`, the login response includes `access_token` in the body for Postman testing.
- Add `.localhost` to `ALLOWED_HOSTS` in `.env` to accept all tenant subdomains locally.
- The cache is **Redis** (`django-redis`, `REDIS_URL`), shared by all gunicorn workers, so DRF
  throttling counts globally. Keys carry the schema (`django_tenants.cache.make_key`) and
  the project prefix `torio` (`KEY_PREFIX`), since the Redis may be shared with other
  projects — which also each need their own Redis DB number, because `cache.clear()` is
  `FLUSHDB` (`DESPLIEGUE.md` §2). With
  `IGNORE_EXCEPTIONS`, a Redis outage makes the cache answer empty and throttling **lets
  everything through** — so anything that must actually limit attempts (like the MFA
  challenge) counts in the database, not in the cache. `manage.py test` swaps in
  `LocMemCache`, so tests don't need Redis. In dev `REDIS_URL` defaults to localhost; in
  production it is a **managed service** — DigitalOcean's Valkey (Redis-compatible), and `settings/prod.py` requires `REDIS_URL`
  with `rediss://` (TLS) — without it the app refuses to start rather than silently
  running with no throttling.
