"""
Cliente del servicio RedEDoc (`api.rededoc.uk`, internamente "nobelio").

Un solo lugar para hablar con ese API: acá viven la URL base, el token y el
manejo de errores de red, y cada endpoint se agrega como un método de la clase.
Las credenciales salen de `settings.REDEDOC_URL` y `settings.REDEDOC_KEY`
(esta última se lee de la variable de entorno `REDEDOC_KEY`).

Todos los métodos públicos devuelven la misma forma de respuesta, igual que
`utilidades.zinc.Zinc`, para que quien llame no tenga que atrapar excepciones:

    {'error': bool, 'status': int, 'datos': dict}

`error=True` con `status=0` significa que la petición ni siquiera salió
(timeout, DNS, conexión rechazada).
"""

import hashlib
import hmac
import logging
import time

import httpx
from django.conf import settings

logger = logging.getLogger(__name__)


class Rededoc:

    # El API autentica por token en el header Authorization. El esquema va acá y
    # no repetido en cada método: si el servicio cambia de prefijo, se toca una línea.
    ESQUEMA_AUTH = 'Api-Key'
    TIMEOUT = 10

    def __init__(self, url: str | None = None, key: str | None = None, timeout: float | None = None):
        self.url = (url or settings.REDEDOC_URL).rstrip('/')
        self.key = key if key is not None else settings.REDEDOC_KEY
        self.timeout = timeout or self.TIMEOUT

    # --- Endpoints ---------------------------------------------------------

    def estado(self):
        """
        Prueba de vida del servicio. `GET /estado/` responde
        `{'servicio': 'nobelio', 'estado': 'ok'}`.
        """
        return self._peticion('GET', '/estado/')

    def crear_emisor(self, datos: dict):
        """
        Da de alta un emisor. `POST /api/emisores/emisor/`.
        """
        return self._peticion('POST', '/api/emisores/emisor/', datos=datos)

    def consultar_emisor(self, emisor_id):
        """El emisor tal como lo tiene rededoc. `GET /api/emisores/emisor/{id}/`."""
        return self._peticion('GET', f'/api/emisores/emisor/{emisor_id}/')

    def consultar_adquiriente(self, emisor_id, datos: dict):
        """
        Nombre y correo que la DIAN tiene registrados para un documento.
        `POST /api/emisores/emisor/{id}/consultar-adquiriente/` con
        `{tipo_identificacion, numero_identificacion}`; responde
        `{existe, nombre, correo, codigo, mensaje}`.
        """
        return self._peticion(
            'POST', f'/api/emisores/emisor/{emisor_id}/consultar-adquiriente/', datos=datos,
        )

    def actualizar_emisor(self, emisor_id, datos: dict):
        """
        Edita un emisor. `PATCH /api/emisores/emisor/{id}/`.

        Rededoc solo deja cambiar razón social, tipo de organización, dirección,
        ubicación y correo; cualquier otro campo responde 400.
        """
        return self._peticion('PATCH', f'/api/emisores/emisor/{emisor_id}/', datos=datos)

    def cargar_certificado(self, emisor_id, archivo, clave: str, nombre: str = 'certificado.p12'):
        """
        Sube el certificado de firma de un emisor.
        `POST /api/emisores/certificado/cargar/`, en multipart con `emisor`, `archivo` y `clave`.

        El archivo viaja como stream: no se lee entero en memoria ni se guarda de
        este lado, porque es la llave privada con la que se firman las facturas.
        """
        return self._peticion(
            'POST', '/api/emisores/certificado/cargar/',
            datos={'emisor': emisor_id, 'clave': clave},
            archivos={'archivo': (nombre, archivo, 'application/x-pkcs12')},
        )

    def consultar_certificados(self, emisor_id):
        """
        Los certificados de un emisor. `GET /api/emisores/certificado/?emisor={id}`.
        Rededoc deja uno solo por emisor, pero responde como listado.
        """
        return self._peticion('GET', '/api/emisores/certificado/', parametros={'emisor': emisor_id})

    def consultar_software(self, emisor_id, modulo: str | None = None):
        """
        Los registros de software DIAN de un emisor.
        `GET /api/emisores/software/?emisor={id}&modulo={facturacion|nomina}`;
        sin `modulo` trae todos los del emisor.
        """
        parametros = {'emisor': emisor_id}
        if modulo:
            parametros['modulo'] = modulo
        return self._peticion('GET', '/api/emisores/software/', parametros=parametros)

    def crear_software(self, datos: dict):
        """
        Registra el software DIAN de un emisor. `POST /api/emisores/software/`.
        Rededoc acepta uno por emisor y tipo, y no devuelve el `pin`.
        """
        return self._peticion('POST', '/api/emisores/software/', datos=datos)

    def consultar_un_software(self, software_id):
        """Un registro de software DIAN. `GET /api/emisores/software/{id}/`."""
        return self._peticion('GET', f'/api/emisores/software/{software_id}/')

    def actualizar_software(self, software_id, datos: dict):
        """
        Actualiza parcialmente un software DIAN. `PATCH /api/emisores/software/{id}/`.
        Rededoc no devuelve el `pin`.
        """
        return self._peticion('PATCH', f'/api/emisores/software/{software_id}/', datos=datos)

    # Rededoc consulta los rangos en la DIAN dentro de la misma llamada, y la
    # DIAN no siempre responde dentro del timeout general.
    TIMEOUT_VALIDAR_RESOLUCIONES = 30

    def validar_resoluciones(self, emisor_id, resoluciones: list):
        """
        Contrasta una lista de resoluciones con las que la DIAN le autorizó al
        emisor. `POST /api/emisores/resolucion/validar/`.

        Rededoc primero importa de la DIAN las resoluciones de los softwares
        aceptados del emisor y después busca cada una de la lista. Responde 200
        con una entrada por resolución, en el mismo orden: `validado` si el
        emisor la tiene, `inconsistencia` si la tiene pero el rango o la
        vigencia no coinciden, y los datos tal como están registrados. Sin
        ningún software aceptado, o si la DIAN no devuelve rangos, responde 400.
        """
        return self._peticion(
            'POST', '/api/emisores/resolucion/validar/',
            datos={'emisor': emisor_id, 'resoluciones': resoluciones},
            timeout=self.TIMEOUT_VALIDAR_RESOLUCIONES,
        )

    def importar_resoluciones(self, emisor_id, ambiente=None, modulo=None, pagina=None):
        """
        Hace que rededoc traiga de la DIAN las resoluciones del emisor y cree las
        que le falten. `POST /api/emisores/resolucion/importar-dian/`.

        Responde 200 con las resoluciones del emisor —las nuevas y las que ya
        tenía— igual que el listado: paginadas de a 10 (`count`, `next`,
        `previous`, `results`). `ambiente`, `modulo` y `pagina` van en la URL,
        con el mismo significado que en `GET /api/emisores/resolucion/`. Sin
        ningún software, o si la DIAN no devuelve rangos, responde 400.
        Consulta a la DIAN dentro de la misma llamada, igual que la validación.
        """
        parametros = {}
        if ambiente:
            parametros['ambiente'] = ambiente
        if modulo:
            parametros['modulo'] = modulo
        if pagina:
            parametros['page'] = pagina
        return self._peticion(
            'POST', '/api/emisores/resolucion/importar-dian/',
            datos={'emisor': emisor_id},
            parametros=parametros or None,
            timeout=self.TIMEOUT_VALIDAR_RESOLUCIONES,
        )

    def consultar_resolucion(self, resolucion_id, emisor_id):
        """
        Una resolución tal como la tiene rededoc. `GET /api/emisores/resolucion/{id}/`.

        Con `?emisor=` rededoc solo la encuentra si es de ese emisor; si no,
        responde 404. Trae su `emisor`, el `tipo_factura`, el número, el
        prefijo, el rango y la vigencia. La clave técnica no viene nunca.
        """
        return self._peticion(
            'GET', f'/api/emisores/resolucion/{resolucion_id}/',
            parametros={'emisor': emisor_id},
        )

    def consultar_documentos_recibidos(self, parametros: dict):
        """
        Los documentos que los proveedores le mandaron a un emisor, paginados.
        `GET /api/recepcion/documento/`. Sin `emisor` responde todos los que alcanza
        la llave, así que quien llama lo manda siempre.
        """
        return self._peticion('GET', '/api/recepcion/documento/', parametros=parametros)

    def consultar_correos_recibidos(self, parametros: dict):
        """
        Los correos y cargas manuales de la recepción de un emisor, paginados.
        `GET /api/recepcion/correo/`. Igual que los documentos: sin `emisor`
        responde todos los que alcanza la llave.
        """
        return self._peticion('GET', '/api/recepcion/correo/', parametros=parametros)

    def consultar_eventos_recibidos(self, parametros: dict):
        """
        Los eventos RADIAN (030 a 033) que un emisor registró sobre sus
        documentos recibidos, paginados. `GET /api/recepcion/evento/`. Igual que
        los documentos: sin `emisor` responde todos los que alcanza la llave.
        """
        return self._peticion('GET', '/api/recepcion/evento/', parametros=parametros)

    def consultar_adjuntos_recibidos(self, parametros: dict):
        """
        Los archivos que llegaron en los correos de recepción (XML, PDF y otros),
        paginados de a 10. `GET /api/recepcion/adjunto/`. Exige `emisor`: sin él
        rededoc responde 400.
        """
        return self._peticion('GET', '/api/recepcion/adjunto/', parametros=parametros)

    def descartar_documento_recibido(self, documento_id, emisor_id):
        """
        Descarta un documento recibido: queda intacto, pero ya no admite eventos
        RADIAN (tampoco el acuse automático). Devuelve el documento.
        `POST /api/recepcion/documento/{id}/descartar/?emisor=<id>`: con `emisor`,
        rededoc responde 404 si el documento es de otro emisor. 400 si ya está
        descartado, si su recepción terminó o si tiene algún evento.
        """
        return self._peticion(
            'POST', f'/api/recepcion/documento/{documento_id}/descartar/',
            parametros={'emisor': emisor_id},
        )

    def restaurar_documento_recibido(self, documento_id, emisor_id):
        """
        Quita el descarte de un documento recibido: vuelve a admitir eventos
        RADIAN, salvo una factura de contado verificada, que queda terminada. El
        acuse automático omitido no se pide solo. Devuelve el documento.
        `POST /api/recepcion/documento/{id}/restaurar/?emisor=<id>`: con `emisor`,
        rededoc responde 404 si el documento es de otro emisor. 400 si no está
        descartado.
        """
        return self._peticion(
            'POST', f'/api/recepcion/documento/{documento_id}/restaurar/',
            parametros={'emisor': emisor_id},
        )

    # Rededoc envía el evento a la DIAN en la misma llamada y le da hasta 20 s
    # (`eventos.TIMEOUT_DIAN` allá); con el timeout general se cortaría antes.
    TIMEOUT_EVENTO = 30

    def registrar_evento_recibido(self, documento_id, emisor_id, datos: dict):
        """
        Pide un evento RADIAN sobre un documento recibido y lo envía a la DIAN en
        la misma llamada. `POST /api/recepcion/documento/{id}/evento/?emisor=<id>`
        con `{codigo, persona?, concepto_reclamo?}`. Responde 201 con el evento
        como quedó: `registrado`, `rechazado` (motivo en `respuesta_descripcion`)
        o `error` si la DIAN no respondió (se reenvía con `reenviar_evento_recibido`).
        Con `emisor`, 404 si el documento es de otro emisor, y 400 si el evento no
        cabe (orden, plazos, factura descartada…).
        """
        return self._peticion(
            'POST', f'/api/recepcion/documento/{documento_id}/evento/',
            datos=datos, parametros={'emisor': emisor_id}, timeout=self.TIMEOUT_EVENTO,
        )

    # Aceptar envía hasta tres eventos seguidos, cada uno con hasta 20 s de la
    # DIAN. Va por debajo de los 60 s de gunicorn y nginx: si se corta, los
    # eventos siguen su curso en rededoc y se ven en el listado.
    TIMEOUT_ACEPTAR = 55

    def aceptar_documento_recibido(self, documento_id, emisor_id, persona: dict):
        """
        Acepta una factura recibida: envía lo que falte de 030 → 032 → 033, uno
        tras otro y en la misma llamada, saltándose los ya registrados.
        `POST /api/recepcion/documento/{id}/aceptar/?emisor=<id>` con `{persona}`.
        Responde 200 con `{completa, detalle, eventos}` —también si uno quedó
        rechazado o en error—, 404 si el documento es de otro emisor, y 400 si se
        detuvo sin enviar ninguno.
        """
        return self._peticion(
            'POST', f'/api/recepcion/documento/{documento_id}/aceptar/',
            datos={'persona': persona}, parametros={'emisor': emisor_id},
            timeout=self.TIMEOUT_ACEPTAR,
        )

    def reenviar_evento_recibido(self, evento_id, emisor_id):
        """
        Reenvía a la DIAN un evento en `error`, con el mismo XML y CUDE.
        `POST /api/recepcion/evento/{id}/enviar/?emisor=<id>`. Responde 200 con el
        evento como quedó (si vuelve a fallar, sigue en `error`); con `emisor`,
        404 si el evento es de otro emisor, y 400 si no está en `error`.
        """
        return self._peticion(
            'POST', f'/api/recepcion/evento/{evento_id}/enviar/',
            parametros={'emisor': emisor_id}, timeout=self.TIMEOUT_EVENTO,
        )

    def consultar_detalle_documento_recibido(self, documento_id, emisor_id):
        """
        Un documento recibido con sus eventos RADIAN (`eventos`, en cualquier
        estado) y, en `adjuntos`, sus archivos más los demás de su correo (rol
        `otro`), en una sola respuesta.
        `GET /api/recepcion/documento/{id}/detalle/?emisor=<id>`: con `emisor`,
        404 si el documento es de otro emisor. Solo metadatos: los archivos se
        bajan aparte.
        """
        return self._peticion(
            'GET', f'/api/recepcion/documento/{documento_id}/detalle/',
            parametros={'emisor': emisor_id},
        )

    def descargar_xml_factura_recibido(self, documento_id, emisor_id):
        """
        El XML del documento recibido, sin el AttachedDocument que lo envolvía
        (si llegó suelto, el mismo XML). `datos` trae los bytes.
        `GET /api/recepcion/documento/{id}/xml-factura/?emisor=<id>`: con
        `emisor`, 404 si el documento es de otro emisor; 400 si no tiene XML.
        """
        return self._peticion(
            'GET', f'/api/recepcion/documento/{documento_id}/xml-factura/',
            parametros={'emisor': emisor_id}, binario=True,
        )

    def registrar_compra_recibido(self, documento_id, emisor_id, referencia_externa: str):
        """
        Marca el documento recibido como registrado en compras, con el código que
        le dio el integrador. `POST /api/recepcion/documento/{id}/registrar-compra/
        ?emisor=<id>` con `{referencia_externa}`. Repetirlo con la misma referencia
        responde 200 sin cambiar nada; 400 si está descartado o ya se registró con
        otra referencia; con `emisor`, 404 si es de otro emisor.
        """
        return self._peticion(
            'POST', f'/api/recepcion/documento/{documento_id}/registrar-compra/',
            datos={'referencia_externa': referencia_externa}, parametros={'emisor': emisor_id},
        )

    def desvincular_compra_recibido(self, documento_id, emisor_id):
        """
        Quita la marca de compra: `registro_compra` en false y sin referencia.
        `POST /api/recepcion/documento/{id}/desvincular-compra/?emisor=<id>`. Si
        no estaba registrado responde 200 sin cambiar nada; con `emisor`, 404 si
        es de otro emisor.
        """
        return self._peticion(
            'POST', f'/api/recepcion/documento/{documento_id}/desvincular-compra/',
            parametros={'emisor': emisor_id},
        )

    def eliminar_evento_recibido(self, evento_id, emisor_id):
        """
        Elimina un evento `rechazado` y sus archivos: la DIAN no lo registró, así
        que no existe en RADIAN. Su número no se vuelve a usar.
        `DELETE /api/recepcion/evento/{id}/?emisor=<id>` responde 204 sin cuerpo;
        con `emisor`, 404 si el evento es de otro emisor. 400 si no está
        rechazado; 502 si falló B2 (la fila vuelve y repetir termina el trabajo).
        """
        return self._peticion(
            'DELETE', f'/api/recepcion/evento/{evento_id}/',
            parametros={'emisor': emisor_id},
        )

    def aceptar_contado_documento_recibido(self, documento_id, emisor_id):
        """
        Da por aceptada una factura de contado, que no admite eventos RADIAN
        (LGC62): pone `estado_recepcion` en `true` sin enviar nada a la DIAN.
        Devuelve el documento.
        `POST /api/recepcion/documento/{id}/aceptar-contado/?emisor=<id>`: con
        `emisor`, 404 si el documento es de otro emisor. 400 si no es factura de
        venta de contado, si la DIAN no la confirmó como válida, si está
        descartada o si su recepción ya terminó.
        """
        return self._peticion(
            'POST', f'/api/recepcion/documento/{documento_id}/aceptar-contado/',
            parametros={'emisor': emisor_id},
        )

    # Rededoc consulta a la DIAN (GetStatusEvent) en la misma llamada.
    TIMEOUT_CONSULTA_EVENTOS = 30

    def consultar_eventos_radian_recibido(self, documento_id, emisor_id):
        """
        Los eventos RADIAN que la DIAN tiene registrados sobre una factura
        recibida, consultados por el CUFE en el momento; no guarda nada.
        `GET /api/recepcion/documento/{id}/eventos-radian/?emisor=<id>`. Responde
        `{es_valido, codigo_estado, descripcion, errores, eventos: [{codigo,
        descripcion}]}`; con `emisor`, 404 si el documento es de otro emisor; 400
        si no tiene CUFE o el emisor no tiene certificado utilizable; 502 si la
        DIAN no responde.
        """
        return self._peticion(
            'GET', f'/api/recepcion/documento/{documento_id}/eventos-radian/',
            parametros={'emisor': emisor_id}, timeout=self.TIMEOUT_CONSULTA_EVENTOS,
        )

    def eliminar_documento_recibido(self, documento_id, emisor_id):
        """
        Elimina un documento recibido y sus archivos, si no tiene eventos.
        `DELETE /api/recepcion/documento/{id}/?emisor=<id>` responde 204 sin
        cuerpo; con `emisor`, 404 si el documento es de otro emisor. 400 si tiene
        algún evento RADIAN, en cualquier estado. El correo se queda con sus
        demás adjuntos; si era una carga manual y este su único documento, se
        elimina también.
        """
        return self._peticion(
            'DELETE', f'/api/recepcion/documento/{documento_id}/',
            parametros={'emisor': emisor_id},
        )

    def descargar_adjunto_recibido(self, adjunto_id, emisor_id):
        """
        El contenido de un adjunto de recepción.
        `GET /api/recepcion/adjunto/{id}/descargar/?emisor=<id>`: con `emisor`,
        rededoc responde 404 si el adjunto es de otro emisor.

        `datos` trae los bytes, y `cabeceras` el `Content-Type` y el
        `Content-Disposition` con el nombre original, que rededoc arma siempre
        como descarga.
        """
        return self._peticion(
            'GET', f'/api/recepcion/adjunto/{adjunto_id}/descargar/',
            parametros={'emisor': emisor_id}, binario=True,
            cabeceras=('Content-Type', 'Content-Disposition'),
        )

    def eliminar_certificado(self, certificado_id):
        """
        Da de baja un certificado y borra su .p12. `DELETE /api/emisores/certificado/{id}/`
        responde 204 sin cuerpo.
        """
        return self._peticion('DELETE', f'/api/emisores/certificado/{certificado_id}/')

    def crear_documento(self, datos: dict):
        """
        Crea un documento electrónico (factura, nota…) del emisor.
        `POST /api/documentos/documento/`. Crearlo reserva el consecutivo en
        rededoc; firmarlo y enviarlo a la DIAN es un paso aparte.
        """
        return self._peticion('POST', '/api/documentos/documento/', datos=datos)

    def crear_nomina(self, datos: dict):
        """
        Crea una nómina electrónica del emisor, con su empleado y sus conceptos.
        `POST /api/nomina/nomina/`. Queda en borrador: a diferencia del documento,
        rededoc no la emite sola, se emite con `emitir_nomina`.
        """
        return self._peticion('POST', '/api/nomina/nomina/', datos=datos)

    def emitir_nomina(self, nomina_id):
        """
        Firma y envía la nómina a la DIAN, o, si ya se envió sin veredicto (el Set
        de Pruebas), consulta su estado. `POST /api/nomina/nomina/<id>/emitir/`.
        Responde `estado` (aceptado, rechazado, enviado…), `cune` y `errores`.
        """
        return self._peticion('POST', f'/api/nomina/nomina/{nomina_id}/emitir/')

    def consultar_nomina(self, nomina_id):
        """
        La nómina tal como está en rededoc. `GET /api/nomina/nomina/<id>/`.
        Responde `estado_nombre` (borrador, firmado, enviado, aceptado, rechazado),
        `cune`, `fecha_validacion` y `errores` (`[{regla, tipo, mensaje}]`). No
        consulta a la DIAN: es lo último que rededoc sabe de ella.
        """
        return self._peticion('GET', f'/api/nomina/nomina/{nomina_id}/')

    # Notificar incluye el envío del correo por la pasarela, dentro de la misma
    # llamada: con el timeout general se cortaba antes de que rededoc respondiera.
    TIMEOUT_NOTIFICAR = 30

    def notificar_documento(self, documento_id, pdf: bytes, nombre: str, correo: str):
        """
        Le entrega el documento al adquiriente.
        `POST /api/documentos/documento/{id}/notificar/`, en multipart con `pdf` y
        `correo`, la dirección a la que se envía.

        Rededoc arma el zip —el AttachedDocument con el acuse de la DIAN más la
        representación gráfica—, lo envía por correo y marca el documento como
        notificado. Solo acepta documentos que la DIAN ya validó.
        """
        return self._peticion(
            'POST', f'/api/documentos/documento/{documento_id}/notificar/',
            datos={'correo': correo},
            archivos={'pdf': (nombre, pdf, 'application/pdf')},
            timeout=self.TIMEOUT_NOTIFICAR,
        )

    # Rededoc procesa el archivo en la misma llamada —descomprime, lee cada XML y
    # registra los documentos—, y uno de 10 MB con muchos documentos no cabe en el
    # timeout general.
    TIMEOUT_CARGAR = 60

    def cargar_documentos_recibidos(self, emisor_id, archivo, nombre: str, tipo_contenido: str):
        """
        Registra en la recepción de un emisor los documentos de un ZIP o XML.
        `POST /api/recepcion/documento/cargar/`, en multipart con `emisor` y `archivo`.
        Responde 201 si creó alguno y 200 si todos ya estaban registrados.
        """
        return self._peticion(
            'POST', '/api/recepcion/documento/cargar/',
            datos={'emisor': emisor_id},
            archivos={'archivo': (nombre, archivo, tipo_contenido)},
            timeout=self.TIMEOUT_CARGAR,
        )

    # Rededoc le pide el XML a la DIAN en la misma llamada, y la espera hasta 20 s.
    TIMEOUT_CARGAR_CUFE = 30

    def cargar_cufe_recibido(self, emisor_id, cufe: str):
        """
        Registra en la recepción de un emisor un documento solo con su CUFE, en el
        momento: rededoc le pide el XML a la DIAN.
        `POST /api/recepcion/documento/cargar-cufe/` con `{emisor, cufe}`. Responde el
        documento, con 201 si lo creó y 200 si ya estaba; 400 con el motivo si no se
        puede registrar, 429 si se pasa del límite (30 por minuto y 600 por hora,
        por llave) y 502 si la DIAN no respondió.
        """
        return self._peticion(
            'POST', '/api/recepcion/documento/cargar-cufe/',
            datos={'emisor': emisor_id, 'cufe': cufe},
            timeout=self.TIMEOUT_CARGAR_CUFE,
        )

    # Encola un mensaje por CUFE: no espera a la DIAN, pero son hasta 200.
    TIMEOUT_CARGAR_CUFES = 30

    def cargar_cufes_recibidos(self, emisor_id, cufes: list):
        """
        Encola en rededoc el registro de hasta 200 documentos por su CUFE.
        `POST /api/recepcion/documento/cargar-cufes/` con `{emisor, cufes}`. Responde
        202 con `{encolados, repetidos}`, dos cantidades. Lo que después no se pueda
        registrar se descarta allá sin avisar. 400 si el emisor no tiene certificado
        vigente, 429 si se pasa del límite (5 por hora, por llave) y 502 si la cola
        no está disponible.
        """
        return self._peticion(
            'POST', '/api/recepcion/documento/cargar-cufes/',
            datos={'emisor': emisor_id, 'cufes': cufes},
            timeout=self.TIMEOUT_CARGAR_CUFES,
        )

    # --- Interno -----------------------------------------------------------

    def _headers(self):
        headers = {'Accept': 'application/json'}
        if self.key:
            headers['Authorization'] = f'{self.ESQUEMA_AUTH} {self.key}'
        else:
            logger.warning('RedEDoc sin llave configurada (REDEDOC_KEY vacía)')
        return headers

    def consultar_eventos_radian_emitido(self, documento_id):
        """
        Los eventos RADIAN que el adquiriente registró sobre una factura emitida
        (acuse, recibo, aceptación expresa o tácita, reclamo), consultados en la
        DIAN por el CUFE en el momento; no guarda nada.
        `GET /api/documentos/documento/{id}/eventos-radian/`. Responde `{es_valido,
        codigo_estado, descripcion, errores, eventos: [{codigo, descripcion}]}`;
        400 si aún no tiene CUFE o el emisor no tiene certificado utilizable; 502
        si la DIAN no responde.
        """
        return self._peticion(
            'GET', f'/api/documentos/documento/{documento_id}/eventos-radian/',
            timeout=self.TIMEOUT_CONSULTA_EVENTOS,
        )

    def descargar_xml(self, documento_id):
        """
        El XML firmado de un documento. `GET /api/documentos/documento/{id}/xml/`.

        `datos` trae los bytes del archivo. Rededoc responde 400 si el documento
        todavía no está firmado.
        """
        return self._peticion(
            'GET', f'/api/documentos/documento/{documento_id}/xml/', binario=True,
        )

    def _peticion(self, metodo: str, ruta: str, datos: dict | None = None, parametros: dict | None = None,
                  archivos: dict | None = None, timeout: float | None = None, binario: bool = False,
                  cabeceras: tuple = ()):
        """
        Con `archivos` la petición sale como multipart y `datos` son los campos del
        formulario; sin ellos, `datos` va como cuerpo JSON. httpx pone el
        `Content-Type` con su boundary, por eso no se fija en `_headers()`.

        Con `binario` la respuesta es un archivo y `datos` trae sus bytes. Solo si
        salió bien: un error sigue llegando como JSON. Los headers que se nombren
        en `cabeceras` vuelven en la llave `cabeceras` (los que no vinieron, en None).
        """
        url_completa = self.url + ruta
        try:
            respuesta = httpx.request(
                metodo,
                url_completa,
                json=datos if archivos is None else None,
                data=datos if archivos is not None else None,
                files=archivos,
                params=parametros,
                headers=self._headers(),
                timeout=timeout or self.timeout,
            )
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            logger.error('RedEDoc %s %s falló: %s', metodo, url_completa, e)
            return {'error': True, 'status': 0, 'datos': {'mensaje': f'No se pudo contactar el servicio RedEDoc: {e}'}}

        cuerpo = self._cuerpo(respuesta)
        if respuesta.status_code >= 400:
            logger.warning('RedEDoc %s %s HTTP %s: %s', metodo, url_completa, respuesta.status_code, cuerpo)
            return {'error': True, 'status': respuesta.status_code, 'datos': cuerpo}
        if binario:
            cuerpo = respuesta.content
        resultado = {'error': False, 'status': respuesta.status_code, 'datos': cuerpo}
        if cabeceras:
            resultado['cabeceras'] = {nombre: respuesta.headers.get(nombre) for nombre in cabeceras}
        return resultado

    @staticmethod
    def _cuerpo(respuesta):
        """El API responde JSON, pero un 502 del proxy o un 404 de Apache llega en HTML."""
        try:
            return respuesta.json()
        except ValueError:  # JSONDecodeError y UnicodeDecodeError
            return {'mensaje': respuesta.text[:500]}


# --- Firma de los avisos del webhook -------------------------------------
#
# Rededoc firma cada aviso que le manda a torio:
#
#     X-Rededoc-Fecha: <timestamp unix, en segundos>
#     X-Rededoc-Firma: v1=<hex de HMAC-SHA256(secreto, "<fecha>.<cuerpo crudo>")>
#
# La fecha entra en lo firmado para que un aviso capturado no se pueda reenviar
# después de `TOLERANCIA_FIRMA`. El cuerpo es el crudo, tal cual llegó: firmar el
# JSON ya parseado dependería de cómo cada lado lo serializa.

HEADER_FECHA = 'X-Rededoc-Fecha'
HEADER_FIRMA = 'X-Rededoc-Firma'
VERSION_FIRMA = 'v1'
TOLERANCIA_FIRMA = 300  # segundos, hacia atrás y hacia adelante


def firmar_aviso(cuerpo: bytes, fecha: str, secreto: str) -> str:
    """El valor de `X-Rededoc-Firma` para ese cuerpo y esa fecha."""
    mensaje = fecha.encode() + b'.' + cuerpo
    digest = hmac.new(secreto.encode(), mensaje, hashlib.sha256).hexdigest()
    return f'{VERSION_FIRMA}={digest}'


def firma_valida(cuerpo: bytes, fecha: str, firma: str, ahora: float | None = None) -> bool:
    """
    ¿Viene el aviso de rededoc y es reciente?

    Se acepta con el secreto actual o con el anterior, para poder rotarlo sin
    rechazar los avisos que ya iban en camino. Sin ningún secreto configurado se
    rechaza todo: un webhook que acepta avisos sin verificar deja que cualquiera
    marque facturas como validadas.
    """
    secretos = [s for s in (settings.REDEDOC_WEBHOOK_SECRETO,
                            settings.REDEDOC_WEBHOOK_SECRETO_ANTERIOR) if s]
    if not secretos:
        logger.error('Aviso de rededoc rechazado: REDEDOC_WEBHOOK_SECRETO no está configurado')
        return False
    if not fecha or not firma:
        return False
    try:
        marca = int(fecha)
    except ValueError:
        return False
    ahora = time.time() if ahora is None else ahora
    if abs(ahora - marca) > TOLERANCIA_FIRMA:
        return False
    # `compare_digest` en todos los casos, para que el tiempo de respuesta no
    # diga cuánto de la firma coincidía.
    return any(
        hmac.compare_digest(firmar_aviso(cuerpo, fecha, secreto), firma)
        for secreto in secretos
    )
