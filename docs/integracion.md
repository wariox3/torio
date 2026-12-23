# Integración con herramientas externas

Rutas de **solo lectura** para que una herramienta administrativa (hoy, talio) consulte
pagos, movimientos, suscripciones y contenedores. Viven en el schema público: se llaman
**sin** `X-Tenant` y no exponen datos de adentro de ningún contenedor.

## 1. Llave de API

    Authorization: Api-Key <prefijo>.<secreto>

La usa el **servidor** de la herramienta; nunca debe llegar al navegador. Representa a la
herramienta, no a una persona: torio no sabe quién consultó desde ella.

```bash
python manage.py crear_llave_api talio
```

- Una llave abre todas las rutas de `/integracion/`: no hay alcances por recurso.
- La credencial se muestra **una sola vez**; en la base queda su SHA-256 (`SegLlaveApi`).
- Vence a los 365 días (`--dias` lo cambia).
- **Rotar:** crear otra, cambiarla en la herramienta y desactivar la anterior.
- **Revocar:** desmarcar `activa` en el admin. Rige desde la siguiente petición.
- **Da acceso a datos personales**: los del contacto de facturación de cada movimiento, y
  los correos de pagadores, usuarios y dueños. Hay que tratarla como tal, y también lo que
  la herramienta exporte con ella.
- No se restringe por IP (decisión del 2026-12-23): quien tenga la llave puede usarla
  desde cualquier lado hasta que se desactive o venza.

La llave solo sirve en `/integracion/`, y ahí no sirve una sesión de usuario
(`seguridad/llave_api.py`). Cada petición autenticada deja una línea en el log con el
prefijo, el método, la ruta y la IP. Tope: 300 por minuto por llave.

## 2. Rutas

Todas tienen lista y detalle (`<id>/`). La lista responde `count`, `next`, `previous` y
`results`; se pagina con `page` y `page_size` (25, máximo 100).

| Ruta | Filtros |
|---|---|
| `GET /integracion/evento-pago/` | `fecha_desde`, `fecha_hasta`, `estado`, `transaccion`, `referencia` |
| `GET /integracion/movimiento/` | `fecha_desde`, `fecha_hasta`, `cliente_id` |
| `GET /integracion/suscripcion/` | `cliente_id`, `suscripcion_tipo_id`, `vigente`, `vence_hasta` |
| `GET /integracion/cliente/` | `nombre`, `estado`, `activo`, `suscripcion_vigente` |

Fechas `AAAA-MM-DD`, inclusive y en hora de Bogotá. `fecha_desde`/`fecha_hasta` van sobre
`fecha`: en un evento es cuándo llegó a torio; en un movimiento, cuándo se pagó.

- Un evento `APPROVED` con `movimiento_id` nulo es un pago que **no se aplicó**.
- Un movimiento incluye los datos de su **contacto de facturación**, en campos planos
  `contacto_*`: identificación, nombre, dirección, ciudad, departamento, país, celular,
  correo y usuario. talio los exporta a Excel con esos nombres: no renombrarlos.
- El JSON crudo de Wompi (`datos`) no se expone: trae datos personales del pagador.
- En suscripciones, `actual` marca la que rige el contenedor.

## 3. Errores

Siempre con `detail`.

| Código | Cuándo |
|---|---|
| 400 | Un filtro con un valor inválido |
| 401 | Sin llave, o inválida, inactiva o vencida |
| 404 | No existe el registro, o se mandó `X-Tenant` |
| 405 | Un método que no es de lectura |
| 429 | Más de 300 peticiones por minuto |

## 4. Si algún día escribe

Falta saber **quién** hizo cada cambio (la llave no lo dice), una clave de idempotencia
para que un reintento no se aplique dos veces, y acciones concretas en vez de un CRUD.
