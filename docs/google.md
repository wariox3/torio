# Ingreso con Google

Estado: **fase 1** — login, registro y vinculación automática. `seguridad/google.py`,
`LoginGoogleView` (`seguridad/views/autenticacion.py`), modelo `SegUsuarioGoogle`
(migración `0040_ingreso_google`) y tests en `seguridad/tests_google.py`. Falta la fase 2:
vincular y desvincular desde el perfil.

## Flujo

Google reemplaza **solo el primer paso** del login, el de la clave. El front muestra el
botón de Google Identity Services y manda el `credential` que recibe:

`POST /seguridad/login/google/` con `{"credencial": "<id_token>"}`, sin `X-Tenant`.

| Código | Cuándo |
|---|---|
| 200 | Igual que `/login/`: el usuario y las cookies, o `{mfa_requerido, mfa_token, metodo}` |
| 401 | Token inválido, o correo sin verificar en Google |
| 403 | Cuenta de torio desactivada |
| 409 | La cuenta existe y hay que entrar con la clave (`codigo: google_requiere_clave`) |
| 503 | Google no responde, o falta `GOOGLE_CLIENT_ID` |

Los dos logins terminan en `_continuar_login`, que exige el MFA: es de la cuenta, así que
entrar con Google no lo salta.

## A qué cuenta entra

Se busca por `sub`, no por correo: el correo puede cambiar de dueño. Si ese `sub` no está
vinculado, se busca el correo:

| Cuenta en torio | Qué pasa |
|---|---|
| No existe | Se crea verificada y **sin clave** |
| Sin verificar | Se vincula y se **anula su clave**: pudo registrarla otra persona con ese correo |
| Verificada, y Google es autoridad del correo | Se vincula; la clave sigue sirviendo |
| Verificada, y Google no es autoridad | 409 |
| Vinculada a otra cuenta de Google | 409 |

Google es autoridad de un correo `@gmail.com` o de un dominio de Workspace (claim `hd`).
De los demás solo sabe que se verificaron alguna vez.

## Cuentas sin clave

`/seguridad/me/` trae `tiene_clave`. Con `false`, las acciones que piden la clave
(eliminar la cuenta, transferir un contenedor, desactivar el MFA, regenerar los códigos de
respaldo, cambiar la clave) no se pueden completar: el front debe mandar a crear una con
`POST /seguridad/usuario/recuperar-clave/`.

## Correo en minúsculas

El registro guarda el correo en minúsculas y rechaza uno que ya exista con otra
capitalización. Las cuentas anteriores no se tocaron: el login prueba primero el correo
como se tecleó y después en minúsculas, y Google busca sin distinguir.

## Configuración

`GOOGLE_CLIENT_ID` en el `.env`: el client ID **web** de Google Cloud, el mismo que usa el
front. No hay *client secret*. En Google Cloud se registran los orígenes del front en
*Authorized JavaScript origins*. El servidor necesita salida a `www.googleapis.com` para
las claves públicas.
