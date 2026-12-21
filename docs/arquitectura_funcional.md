# Arquitectura funcional

Cómo se organiza torio (RedDoc ERP) desde el negocio. Cada empresa trabaja en su propio
contenedor, con datos aislados; adentro todo se agrupa por **aplicaciones**
(`GenAplicacion`), y cada una puede tener siete tipos de componente.

**Regla: nada se sale de esta arquitectura.** Toda ruta nueva es uno de los siete
componentes de una aplicación (o parte de uno, como sus detalles) y lleva el permiso de ese
componente. Los catálogos, adjuntos, configuración y seguridad de General son la base común.
Excepciones por decisión: los adjuntos, las imágenes y contabilizar no validan permisos.
Lo que todavía no cumple está en la sección 5.

## 1. Componentes

| Componente | Qué es | Dónde se registra | Cómo se permite |
|---|---|---|---|
| **Administradores** | Datos maestros: contactos, ítems, cuentas | `GenModelo`, tipo `A` | leer, crear, editar, eliminar |
| **Funciones** | Un trabajo por etapas de la aplicación, con cabecera, detalle y acciones propias. No es un documento, aunque puede generarlos | `GenSeguridadPermiso`, tipo `F`, y su `GenModelo`, también `F` | sí / no |
| **Documentos** | Las transacciones del negocio: factura, egreso, nómina | `GenDocumentoTipo` | las cuatro, más aprobar y anular |
| **Procesos** | Recalculan, validan o contabilizan por lotes | `GenSeguridadPermiso`, tipo `P` | sí / no |
| **Utilidades** | Herramientas de apoyo: emitir, recibir | `GenSeguridadPermiso`, tipo `U` | sí / no |
| **Informes** | Consultas, con salida a Excel | `GenSeguridadPermiso`, tipo `I` | sí / no |
| **Tarjetas** | Indicadores de la página de inicio | `GenSeguridadPermiso`, tipo `T` | sí / no |

Los permisos están en `docs/permisos.md`.

## 2. Aplicaciones

| Aplicación | Administradores | Funciones | Documentos |
|---|---|---|---|
| **Venta** | Caja | Turno de caja | Factura electrónica, recurrente y POS, notas, cuenta de cobro, pedido, remisión, contrato y pedido de servicio |
| **Compra** | – | – | Compra, recurrente, notas, documento soporte y su ajuste |
| **Cartera** | – | – | Pago, saldo inicial por cobrar |
| **Tesorería** | – | – | Egreso, saldo inicial por pagar |
| **Inventario** | Almacén | – | Entrada, salida, traslado |
| **Humano** | Contrato, cargo, grupo, sucursal, crédito, adicional, novedad | Programación, aporte, liquidación | Nómina, nómina electrónica, prima, cesantía, interés de cesantía, liquidación, seguridad social |
| **Contabilidad** | Cuenta, centro de costo, periodo, activo | Conciliación, exógena | Asiento, depreciación, cierre |
| **Turno** | Programador, puesto, turno, secuencia, prototipo | Programación, soporte | Usa contrato y pedido de servicio, que son de Venta |

| Aplicación | Procesos | Utilidades | Informes | Tarjetas |
|---|---|---|---|---|
| **Venta** | Regenerar afectado, generar recurrentes | Emitir electrónico | Ventas por ítem, pendiente por facturar | Resumen |
| **Compra** | Regenerar afectado, generar recurrentes | Emitir electrónico, recepción electrónica | – | Resumen |
| **Cartera** | Validar cartera | – | Cuentas por cobrar, cartera al corte | Resumen |
| **Tesorería** | Validar cartera | – | Cuentas por pagar, cartera al corte | Resumen |
| **Inventario** | – | Corregir fechas de lote | Existencias, por almacén, por lote, valorizado, historial | – |
| **Humano** | Validar créditos, actualizar salario mínimo | Emitir electrónico | Nóminas, detalle de nómina, nómina electrónica | Contratos |
| **Contabilidad** | Validar depreciación, contabilizar | Saldos iniciales | Movimientos, balances, auxiliares, bases, certificado de retención, estados financieros | Estado de resultados, pendiente por contabilizar |
| **Turno** | Regenerar horas | – | – | Analítica de horas |

**General** no se asigna a nadie: es la base común. Tiene los administradores que usan todas
(contacto, ítem, precio, asesor, cuenta bancaria, sede, resolución, forma de pago,
equivalencia de ítem), los catálogos, los adjuntos e imágenes, los grupos de permisos y la
tarjeta Resumen negocio.

## 3. Funciones

| Función | Aplicación | Permiso | Qué se hace en ella | Genera |
|---|---|---|---|---|
| `hum_programacion` | Humano | 45001 `programacion` | Cargar contratos, generar, aprobar, notificar | Nómina, prima, cesantía, interés de cesantía |
| `hum_aporte` | Humano | 45002 `aporte` | Cargar contratos, generar, aprobar, plano del operador | Seguridad social |
| `hum_liquidacion` | Humano | 45003 `liquidacion` | Reliquidar, generar, aprobar | Liquidación |
| `con_conciliacion` | Contabilidad | 25001 `conciliacion` | Cargar los movimientos, cruzarlos con el extracto, desconciliar | – |
| `con_exogena` | Contabilidad | 25002 `exogena` | Cargar los formatos del año | – |
| `ven_turno` | Venta | 65001 `turno` | Abrir y cerrar el turno de caja, ver el arqueo | – |
| `tur_programacion` | Turno | 35001 `programacion` | Programar, simular, eliminar | – |
| `tur_soporte` | Turno | 35002 `soporte` | El soporte de horas y sus detalles | – |

Quien tiene el permiso hace todo en sus rutas, incluidos sus detalles: ver, crear, generar,
aprobar, eliminar. Sin él no ve nada; solo queda abierto `seleccionar/`, que llena los
selectores de otros formularios.

## 4. Cómo se conectan

1. **El documento es la pieza central.** Todos comparten estructura (`GenDocumento`); su
   tipo define si mueve inventario, genera cartera, se contabiliza o se emite a la DIAN.
2. **Al aprobarse produce sus efectos**: una factura de venta descarga inventario y queda
   por cobrar.
3. **Pagos y egresos cruzan saldos**: Cartera cobra lo de Venta; Tesorería paga lo de
   Compra y Humano.
4. **Contabilidad recibe de las demás**: convierte los documentos en movimientos contables.

La **configuración** de la base común la lee cualquier miembro y la cambia solo quien tiene
todo (`EscribeSuperusuario`): la empresa y su logotipo, la facturación electrónica (emisor,
software y certificado), los tipos de documento, los impuestos y las plantillas de arranque.
El **log** (`/general/log/`) solo lo consulta quien tiene todo (`SoloSuperusuario`).

## 5. Rutas que no están en su módulo

Las rutas del contenedor se revisaron el 2026-12-13 y lo que no cumplía ya tiene su
componente. Estas se conservan mientras el front se cambia; hacen lo mismo y piden el mismo
permiso que la nueva:

| Ruta anterior | Ruta nueva | Permiso |
|---|---|---|
| `POST /general/documento/generar-recurrente/` | `/venta/proceso/generar-recurrente/` y `/compra/proceso/generar-recurrente/` | 64002 y 74002, según el tipo de destino |
| `POST /general/documento-detalle/regenerar-horas/` | `/turno/proceso/regenerar-horas/` | 34001 |
| `POST /humano/credito/validar/` | `/humano/proceso/validar-creditos/` | 44001 |
| `GET /general/documento/analitica-horas/` | `/turno/tarjeta/analitica-horas/` | 32001 |

`/contabilidad/movimiento/` no cambia de ruta: consultarlo y exportarlo es el informe
Movimientos; importar y `eliminar-masivo` son la utilidad Saldos iniciales (23001).

Generar recurrentes ya no pide permiso sobre los tipos de documento, pero la plantilla y el
destino tienen que ser del mismo módulo.
