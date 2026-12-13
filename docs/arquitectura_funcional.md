# Arquitectura funcional

Cómo se organiza torio (RedDoc ERP) desde el negocio. Cada empresa trabaja en su propio
contenedor, con datos aislados; adentro todo se agrupa por **aplicaciones**
(`GenAplicacion`), y cada una puede tener siete tipos de componente.

**Regla: nada se sale de esta arquitectura.** Toda ruta nueva es uno de los siete
componentes de una aplicación (o parte de uno, como sus detalles) y lleva el permiso de ese
componente. Los catálogos, adjuntos, configuración y seguridad de General son la base común.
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
| **Venta** | Caja | – | Factura electrónica, recurrente y POS, notas, cuenta de cobro, pedido, remisión, contrato y pedido de servicio |
| **Compra** | – | – | Compra, recurrente, notas, documento soporte y su ajuste |
| **Cartera** | – | – | Pago, saldo inicial por cobrar |
| **Tesorería** | – | – | Egreso, saldo inicial por pagar |
| **Inventario** | Almacén | – | Entrada, salida, traslado |
| **Humano** | Contrato, cargo, grupo, sucursal, crédito, adicional, novedad | Programación, aporte, liquidación | Nómina, nómina electrónica, prima, cesantía, interés de cesantía, liquidación, seguridad social |
| **Contabilidad** | Cuenta, centro de costo, periodo, activo | Conciliación, exógena | Asiento, depreciación, cierre |
| **Turno** | Programador, puesto, turno, secuencia, prototipo, simulación | – | Usa contrato y pedido de servicio, que son de Venta |

| Aplicación | Procesos | Utilidades | Informes | Tarjetas |
|---|---|---|---|---|
| **Venta** | Regenerar afectado | Emitir electrónico | Ventas por ítem, pendiente por facturar | Resumen |
| **Compra** | Regenerar afectado | Emitir electrónico, recepción electrónica | – | Resumen |
| **Cartera** | Validar cartera | – | Cuentas por cobrar, cartera al corte | Resumen |
| **Tesorería** | Validar cartera | – | Cuentas por pagar, cartera al corte | Resumen |
| **Inventario** | – | – | Existencias, por almacén, por lote, valorizado, historial | – |
| **Humano** | – | Emitir electrónico | Nóminas, detalle de nómina, nómina electrónica | Contratos |
| **Contabilidad** | Validar depreciación, contabilizar | – | Movimientos, balances, auxiliares, bases, certificado de retención, estados financieros | Estado de resultados, pendiente por contabilizar |
| **Turno** | – | – | – | – |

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

## 5. Lo que todavía no cumple

Revisión de todas las rutas del contenedor, 2026-12-13. La columna «Propuesta» está sin
decidir.

| Qué | Hoy | Propuesta |
|---|---|---|
| Turno de caja (`venta/turno`) | Movimiento, permiso por modelo | Función de Venta |
| Programación de turnos (`turno/programacion`) y su simulación | Movimiento y administrador | Función de Turno |
| Soporte de turnos (`turno/soporte`) | Movimiento; su detalle no pide permiso | Función de Turno |
| Regenerar horas (`documento-detalle/regenerar-horas`) | Pide editar pedidos de servicio | Proceso de Turno |
| Analítica de horas (`documento/analitica-horas`) | Pide leer pedidos de servicio | Tarjeta de Turno |
| Movimiento contable (`contabilidad/movimiento`) | Movimiento; ya existe el informe Movimientos | Dejar el informe, y `eliminar-masivo` como utilidad |
| Generar recurrentes (`documento/generar-recurrente`) | Pide crear el tipo de destino | Proceso de Venta y de Compra |
| Corregir fechas de lote (`inventario/existencia-lote`) | No pide permiso | Utilidad de Inventario |
| Inconsistencias (`contabilidad/inconsistencia`) | No pide permiso | Parte del administrador Periodo |
| Cuentas por concepto (`humano/concepto-cuenta`), detalle de precio (`general/precio-detalle`) | No piden permiso para escribir | La de configuración de nómina; la del administrador Precio |

Y en la base común, configuración que **cualquier miembro puede cambiar** porque no pide
ningún permiso. Propuesta: que la cambie solo quien tiene todo (`EscribeSuperusuario`), como
la configuración de nómina.

| Qué | Ruta |
|---|---|
| Emisor, software y certificado de facturación electrónica | `general/electronico` |
| Configuración de la empresa y logotipo | `general/configuracion` |
| Tipos de documento (cuentas, resolución) | `general/documento-tipo` |
| Cuentas de los impuestos | `general/impuesto` |
| Carga de plantillas | `general/plantilla` |
