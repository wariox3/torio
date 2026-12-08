# Webhook de rededoc hacia torio

Estado: **implementado del lado de torio**: vista `contenedor/views/rededoc.py`, firma en
`general/servicios/rededoc.py` (`firmar_aviso`, `firma_valida`), aplicación del aviso en
`general/servicios/factura_electronica.py` (`procesar_aviso`), con tests en
`contenedor/tests_rededoc.py`. **Nobelio ya envía los avisos** (`apps/emisores/servicios/
webhooks.py`), y el flujo completo —emitir, validación, notificación— está probado de punta
a punta. **Falta en nobelio** el aviso `habilitacion` (2026-10-07): torio ya lo recibe,
pero rededoc todavía no lo manda.

Este documento es el contrato: lo que nobelio tiene que mandar y cómo tiene que leer la
respuesta. Lo que no esté acá no forma parte del contrato.

## 1. Para qué

Torio crea los documentos en rededoc (`POST /api/documentos/documento/`) y guarda el id
que devuelve en `GenDocumento.electronico_id`. Lo que pasa después —que la DIAN lo valide,
que se le entregue al adquiriente— solo lo sabe rededoc. El webhook es cómo se lo cuenta a
torio.

## 2. La petición

```
POST https://<host de torio>/contenedor/rededoc/webhook/
Content-Type: application/json
X-Rededoc-Fecha: <timestamp unix, en segundos>
X-Rededoc-Firma: v1=<firma>
```

- **Sin `X-Tenant`.** El endpoint vive en el schema público. El tenant va en el cuerpo
  (`cliente`), y el middleware de torio respondería 404 a un `X-Tenant` que no reconoce.
- **Sin autenticación de usuario.** Lo que prueba que el aviso viene de rededoc es la
  firma (sección 4), no una sesión ni la API key.

### Cuerpo

| Campo | Tipo | Obligatorio | Qué es |
|---|---|---|---|
| `tipo` | texto | siempre | `validacion`, `notificacion`, `habilitacion` o `prueba` |
| `cliente` | entero | siempre | Id del cliente (tenant) en torio |
| `documento` | UUID | en `validacion` y `notificacion` | Id del documento en rededoc: el mismo que devolvió al crearlo. En `habilitacion` y `prueba` no se usa |
| `fecha_validacion` | fecha y hora ISO 8601 | en `validacion` | Cuándo lo validó la DIAN. Con hora: `2026-09-21` solo se rechaza |
| `cufe` | texto, hasta 150 | en `validacion` | CUFE/CUDE del documento |
| `emisor` | entero | en `habilitacion` | Id del emisor en rededoc. Tiene que ser el que el cliente tiene guardado |
| `operacion` | texto | en `habilitacion` | `facturacion`, `nomina` o `documento_equivalente` |

- **`validacion`**: la DIAN aceptó el documento. Torio lo marca validado y guarda el CUFE
  y la fecha.
- **`notificacion`**: el documento se le entregó al adquiriente. Torio lo marca
  notificado. `fecha_validacion` y `cufe` no se usan.
- **`habilitacion`**: la DIAN habilitó al emisor para una `operacion`. Torio enciende la
  bandera de esa operación (`GenParametro.gen_electronico_habilitado_facturacion`,
  `_nomina` o `_equivalente`). Solo enciende: no hay aviso para apagarla. Si el `emisor`
  no es el que el cliente tiene en `gen_rededoc_emisor` —un emisor ya desvinculado o
  reasignado— no toca nada y responde `404`.
- **`prueba`**: no es de ningún documento. Sirve para comprobar la configuración de un
  emisor antes de mandar avisos reales (sección 3, *Probar la configuración*). Torio
  verifica la firma y que el `cliente` exista, y no toca nada.

Incluya la zona horaria en `fecha_validacion` (`2026-09-21T10:15:00-05:00`). Sin ella,
torio la interpreta como hora de Bogotá.

Ejemplo:

```json
{"tipo": "validacion", "cliente": 12, "documento": "0b8f3c2e-5d7a-4e1b-9c6f-2a4d8e7b1f90", "fecha_validacion": "2026-09-21T10:15:00-05:00", "cufe": "abc123"}
```

```json
{"tipo": "habilitacion", "cliente": 12, "emisor": 77, "operacion": "nomina"}
```

## 3. La respuesta

Todo error trae `detail` con el mensaje. Un 200 no trae cuerpo, salvo el de `prueba`.

| Código | Cuándo | ¿Reintentar? |
|---|---|---|
| `200` | Aviso aplicado. También una `validacion` repetida con el mismo `cufe` y la misma `fecha_validacion`, una `notificacion` o una `habilitacion` repetidas, y una `prueba` que pasó | No: listo |
| `400` | Cuerpo inválido (campo que falta, `tipo` desconocido, fecha sin hora…). Trae el error por campo además de `detail` | No: el mismo cuerpo volverá a fallar |
| `401` | Firma inválida o fecha fuera de la ventana (sección 4) | Sí, **firmando de nuevo** con la hora actual. Si persiste, es el secreto o el reloj |
| `404` | El cliente no existe, o el documento no está en ese cliente. En `habilitacion`, el cliente no existe o el `emisor` no es el suyo (`El emisor no existe.`). Es la misma respuesta en los dos casos, a propósito, salvo en `prueba` | No |
| `409` | `validacion` de un documento que ya estaba validado con **otro** `cufe` u otra `fecha_validacion`. Torio **no** lo reescribe | No: es definitivo |
| `429` | Límite de peticiones de torio: 600 por minuto desde una misma IP | Sí, con espera |
| `5xx`, timeout, sin conexión | Falla de torio o de la red | Sí, con espera |

Una `validacion` repetida e idéntica —el caso de un `200` que se perdió en la red— recibe
`200` y no cambia nada: no se reescribe el documento ni se le vuelve a notificar al
adquiriente. La fecha se compara como instante, así que la misma hora en otra zona horaria
cuenta como igual. Un `409`, en cambio, quiere decir que torio tiene un CUFE o una fecha
**distintos** para ese documento: es una inconsistencia que hay que revisar a mano; torio
conserva el primero.

### Probar la configuración

Un aviso `prueba` recorre el mismo camino que uno real: la misma URL, la misma firma, el
mismo `cliente`. Así comprueba lo que un endpoint aparte no podría, que la URL configurada
es la correcta.

```json
{"tipo": "prueba", "cliente": 12}
```

| Respuesta | Qué quiere decir |
|---|---|
| `200 {"detail": "Aviso de prueba recibido."}` | URL, secreto, forma de firmar, reloj y `cliente` están bien |
| `401 Firma inválida.` | El secreto, la forma de firmar o el reloj (sección 4). No dice cuál, igual que en los avisos reales |
| `404 El cliente no existe.` | La firma está bien pero el `cliente` no: revise la `referencia_externa` del emisor (sección 5) |
| `400` | Falta `cliente` o no es un entero |
| `404` sin ese `detail`, o HTML | La URL está mal: la petición no llegó al webhook |

A diferencia de los avisos reales, en `prueba` el `404` sí dice que lo que falta es el
cliente: solo llega a esa respuesta quien firmó con el secreto, así que no sirve para
averiguar qué clientes existen. Un aviso `prueba` no se reintenta.

### Reintentos

Reintente con espera creciente (por ejemplo 1 min, 5 min, 30 min, 2 h, 12 h) y
márquelo como fallido al agotar los intentos. **Cada reintento se firma de nuevo** con su
propia `X-Rededoc-Fecha`: reenviar los headers del primer intento da `401` pasados cinco
minutos.

## 4. La firma

Rededoc y torio comparten un secreto. Del lado de torio es `REDEDOC_WEBHOOK_SECRETO`, y es
**distinto de `REDEDOC_KEY`**: esa autentica a torio ante rededoc; este, a rededoc ante
torio.

```
fecha   = timestamp unix actual, en segundos, como texto   → "1790000000"
mensaje = fecha + "." + cuerpo                              → bytes
firma   = "v1=" + hex(HMAC-SHA256(secreto, mensaje))
```

- **`cuerpo` son los bytes exactos que van en la petición.** Serialice el JSON una sola
  vez, firme esos bytes y mande esos mismos bytes. Firmar un dict y dejar que la librería
  HTTP lo vuelva a serializar produce otro orden de claves u otros espacios, y la firma no
  cuadra.
- **La fecha entra en lo firmado.** Torio rechaza una `X-Rededoc-Fecha` que se aleje más de
  **5 minutos** de su hora, en cualquier dirección. Así un aviso capturado no se puede
  reenviar después. Mantenga el reloj sincronizado (NTP).
- Hex en minúsculas, como lo da `hexdigest()`.

En Python:

```python
import hashlib, hmac, json, time
import httpx

cuerpo = json.dumps(aviso).encode()
fecha = str(int(time.time()))
firma = 'v1=' + hmac.new(secreto.encode(), fecha.encode() + b'.' + cuerpo, hashlib.sha256).hexdigest()

httpx.post(url, content=cuerpo, headers={
    'Content-Type': 'application/json',
    'X-Rededoc-Fecha': fecha,
    'X-Rededoc-Firma': firma,
}, timeout=10)
```

Nótese `content=cuerpo` y no `json=aviso`: es lo que garantiza que viajen los bytes
firmados.

### Vector de prueba

Para comprobar la implementación de nobelio sin torio de por medio:

- secreto: `secreto-de-ejemplo`
- `X-Rededoc-Fecha`: `1790000000`
- cuerpo (una sola línea, exactamente así):
  ```
  {"tipo": "validacion", "cliente": 12, "documento": "0b8f3c2e-5d7a-4e1b-9c6f-2a4d8e7b1f90", "fecha_validacion": "2026-09-21T10:15:00-05:00", "cufe": "abc123"}
  ```
- `X-Rededoc-Firma` esperada:
  ```
  v1=2baa83d05c60f6d0843109233e07935bfe0225aaa776c1c59dfcc6e1e2c0ba5e
  ```

### Rotar el secreto

Torio acepta dos secretos a la vez: `REDEDOC_WEBHOOK_SECRETO` y
`REDEDOC_WEBHOOK_SECRETO_ANTERIOR`.

1. En torio: el secreto actual pasa a `REDEDOC_WEBHOOK_SECRETO_ANTERIOR` y el nuevo va en
   `REDEDOC_WEBHOOK_SECRETO`. Desde ahí acepta los dos.
2. En nobelio: empezar a firmar con el nuevo.
3. Cuando ya no queden avisos pendientes firmados con el anterior (pasado el último
   reintento), vaciar `REDEDOC_WEBHOOK_SECRETO_ANTERIOR`.

Si torio no tiene ningún secreto configurado **rechaza todos los avisos** con `401`: es
preferible a aceptarlos sin verificar.

## 5. De dónde sale el `cliente`

Rededoc no conoce los tenants de torio: torio se lo dice **al crear el emisor**. En
`POST /api/emisores/emisor/` va `referencia_externa` con el id del cliente (tenant) en
torio (`general/servicios/factura_electronica.py`, `crear_emisor`). Rededoc lo guarda en
el emisor y lo devuelve como `cliente` en cada aviso de ese emisor.

El nombre es genérico a propósito —`referencia_externa` y no `tenant_id`—: es lo que el
ERP que integra quiera usar para reconocer a sus emisores, no un concepto de torio.

Un emisor creado antes de esto no tiene `referencia_externa`, y sus avisos no pueden
llegar a ningún tenant: hay que completarlo en rededoc con el id del cliente.

## 6. Qué no hace el webhook

- No crea ni corrige documentos: solo marca los que torio ya había creado en rededoc.
- No revierte una validación: un documento validado no vuelve a pendiente por un aviso.
- No informa rechazos de la DIAN. Si se necesitan, es un `tipo` nuevo y hay que acordarlo
  acá antes de mandarlo: hoy torio responde `400` a cualquier `tipo` que no conozca.
