from datetime import datetime
from decimal import Decimal

from django.db import transaction
from django.db.models import CharField, Sum
from django.db.models.functions import Cast, TruncMonth
from django.http import HttpResponse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view, inline_serializer
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import MultiPartParser
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from contabilidad.models import ConCentroCosto
from contabilidad.servicios import depreciacion as depreciacion_servicio
from general.models import (
    GenContacto,
    GenDocumento,
    GenDocumentoConceptoCorreccion,
    GenDocumentoTipo,
    GenResolucion,
    GenSede,
)
from general.serializers import (
    GenDocumentoConImpuestosSerializer,
    GenDocumentoCrearSerializer,
    GenDocumentoExportarSerializer,
    GenDocumentoGenerarRecurrenteSerializer,
    GenDocumentoImportarSerializer,
    GenDocumentoReferenciaSeleccionarSerializer,
    GenDocumentoSerializer,
)
from general.serializers.documento_exportar import EXPORTAR_POR_CLASE
from general.serializers.documento_importar import IMPORTAR_POR_CLASE
from general.servicios import contabilizar as contabilizar_servicio
from general.servicios import documento as documento_servicio
from general.servicios import documento_imprimir
from general.servicios import factura_electronica as factura_electronica_servicio
from general.servicios.seguridad import (
    exigir_documento_tipo,
    exigir_documentos,
    filtrar_documentos,
    tiene_permiso,
    tipos_documento_permitidos,
)
from humano.servicios import nomina_electronica as nomina_electronica_servicio
from seguridad.permissions import EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad
from utilidades.throttles import ImportarUsuarioTenantThrottle
from utilidades.filtros import aplicar_filtros
from utilidades.mixins import (
    ExportarExcelMixin,
    FiltrosDinamicosMixin,
    ImportarExcelMixin,
)
from utilidades.mixins.filtros import BusquedaRequest, _FiltroItemSerializer
from utilidades.paginacion import SeleccionarPaginacion


class DocumentoAccionRequestSerializer(serializers.Serializer):
    """Un documento sobre el que actuar. El id va crudo al servicio, que es quien
    resuelve la fila con `select_for_update` y responde 404 si no existe."""

    id = serializers.IntegerField(min_value=1, help_text='Id del documento.')


class DocumentoIdsRequestSerializer(serializers.Serializer):
    ids = serializers.ListField(
        child=serializers.IntegerField(),
        allow_empty=False,
        help_text='Ids de los documentos a procesar.',
    )


class DocumentoActualizarElectronicoRequestSerializer(serializers.Serializer):
    id = serializers.IntegerField(min_value=1, help_text='Id del documento.')
    numero = serializers.IntegerField(min_value=1, required=False)
    resolucion = serializers.PrimaryKeyRelatedField(
        queryset=GenResolucion.objects.all(), required=False,
    )
    fecha = serializers.DateField(required=False)
    fecha_vence = serializers.DateField(required=False)
    documento_concepto_correccion = serializers.PrimaryKeyRelatedField(
        queryset=GenDocumentoConceptoCorreccion.objects.all(), required=False, allow_null=True,
    )


class DocumentoActualizarContabilidadDetalleSerializer(serializers.Serializer):
    # Solo se cambia lo que venga; cada detalle tiene que traer al menos uno.
    id = serializers.IntegerField(min_value=1, help_text='Id del detalle.')
    centro_costo = serializers.PrimaryKeyRelatedField(
        queryset=ConCentroCosto.objects.all(), required=False, allow_null=True,
    )
    contacto = serializers.PrimaryKeyRelatedField(
        queryset=GenContacto.objects.all(), required=False, allow_null=True,
        help_text='Solo en una línea de cuenta, y si su cuenta exige contacto.',
    )
    base = serializers.DecimalField(
        max_digits=20, decimal_places=6, min_value=0, required=False,
        help_text='Solo en una línea de cuenta, y si su cuenta exige base.',
    )


class DocumentoActualizarContabilidadRequestSerializer(serializers.Serializer):
    id = serializers.IntegerField(min_value=1, help_text='Id del documento.')
    sede = serializers.PrimaryKeyRelatedField(
        queryset=GenSede.objects.all(), required=False, allow_null=True,
    )
    detalles = DocumentoActualizarContabilidadDetalleSerializer(many=True, required=False)


_SELECCIONAR_REFERENCIA_PARAMS = [
    OpenApiParameter('contacto_id', int, required=True, description='Contacto dueño de los documentos'),
    OpenApiParameter(
        'documento_clase_id', int, required=True,
        description='Clase de los documentos a referenciar (100 factura venta, 300 compra)',
    ),
    OpenApiParameter(
        'documento_tipo_id', int,
        description='Solo los de este tipo (dentro de la clase 105: 24 POS electrónica, 27 POS)',
    ),
    OpenApiParameter('search', str, description='Buscar por número'),
    OpenApiParameter('con_pendiente', bool, description='Solo los que tienen saldo pendiente'),
    OpenApiParameter('electronico', bool, description='Solo los validados por la DIAN'),
]


# Generar y desgenerar reciben el tipo y el periodo; hoy solo los usa la nómina electrónica.
_PERIODO_TIPO = inline_serializer('DocumentoGenerarPeriodo', {
    'documento_tipo': serializers.IntegerField(),
    'anio': serializers.IntegerField(),
    'mes': serializers.IntegerField(min_value=1, max_value=12),
})


_EXCEL_REQUEST = inline_serializer('DocumentoExcelRequest', {
    'filtros': _FiltroItemSerializer(many=True, required=False),
    'ordenamientos': serializers.ListField(
        child=serializers.CharField(), required=False,
        help_text='Lista de campos. Prefijo "-" para descendente.',
    ),
    'formato_excel': serializers.IntegerField(
        required=False,
        help_text=(
            'Id de la clase de documento cuyas columnas usar (100 venta, 300 compra, '
            '601 contable…). Sin él, o con una clase sin formato propio, sale el estándar.'
        ),
    ),
})


@extend_schema(tags=['Documento'])
@extend_schema_view(excel=extend_schema(request=_EXCEL_REQUEST))
class GenDocumentoViewSet(
    FiltrosDinamicosMixin,
    ExportarExcelMixin,
    ImportarExcelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = GenDocumentoSerializer
    serializer_class_exportar = GenDocumentoExportarSerializer
    serializer_class_importar = GenDocumentoImportarSerializer
    # Sin `TienePermisoModelo`: el permiso es por tipo de documento (`docs/permisos.md`
    # §10). Lo que se lee sale de `get_queryset`, ya filtrado; cada acción que escribe
    # exige la suya con `exigir_documentos` o `exigir_documento_tipo`. Una acción nueva
    # que no use `get_queryset` tiene que exigir la suya.
    permission_classes = [EsMiembroDelTenant, SuscripcionVigente, TienePermisoSeguridad]
    permisos_seguridad = {
        'contabilizar': ('contabilidad', 'P', 'contabilizar'),
        'descontabilizar': ('contabilidad', 'P', 'contabilizar'),
    }

    def get_serializer_class(self):
        if self.action == 'create':
            return GenDocumentoCrearSerializer
        return GenDocumentoSerializer

    def get_queryset(self):
        return filtrar_documentos(self._documentos(), self.request.user)

    @staticmethod
    def _documentos():
        return GenDocumento.objects.select_related(*GenDocumentoSerializer.select_related_lista)

    def get_serializer_exportar(self):
        """
        `formato_excel` (opcional, en el body) es el id de una clase de documento
        y elige las columnas del Excel. Sin él, o con una clase sin perfil en
        `EXPORTAR_POR_CLASE`, sale el estándar. Solo cambia las columnas: las
        filas las deciden los `filtros`.
        """
        formato = self.request.data.get('formato_excel')
        if formato is None:
            return GenDocumentoExportarSerializer()
        if isinstance(formato, bool):
            raise ValidationError({'detail': '`formato_excel` debe ser un entero.'})
        try:
            formato = int(formato)
        except (TypeError, ValueError):
            raise ValidationError({'detail': '`formato_excel` debe ser un entero.'})
        return EXPORTAR_POR_CLASE.get(formato, GenDocumentoExportarSerializer)()

    def get_serializer_importar(self):
        """
        `documento_tipo_id` (query string en `importar-ejemplo`, formulario en
        `importar`) elige la plantilla por la clase del tipo. Sin él, o con un tipo
        sin plantilla propia en `IMPORTAR_POR_CLASE`, va la general, que trae el
        tipo como columna del Excel.
        """
        origen = self.request.query_params if self.request.method == 'GET' else self.request.data
        valor = origen.get('documento_tipo_id')
        # Solo `importar` crea; la plantilla no trae datos de nadie.
        general = GenDocumentoImportarSerializer()
        if self.action == 'importar':
            general.tipos_permitidos = tipos_documento_permitidos(self.request.user, 'crear')
        if valor in (None, ''):
            return general
        try:
            documento_tipo = GenDocumentoTipo.objects.get(pk=int(valor))
        except (TypeError, ValueError):
            raise ValidationError({'detail': '`documento_tipo_id` debe ser un entero.'})
        except GenDocumentoTipo.DoesNotExist:
            raise ValidationError({'detail': f'No existe el tipo de documento {valor}.'})
        clase = IMPORTAR_POR_CLASE.get(documento_tipo.documento_clase_id)
        if clase is None:
            return general
        if self.action == 'importar':
            exigir_documento_tipo(self.request.user, 'crear', documento_tipo.pk)
        return clase(documento_tipo)

    @extend_schema(
        summary='Descargar plantilla de importación de documentos',
        description=(
            'Con `documento_tipo_id` devuelve la plantilla de ese tipo si tiene una '
            'propia (hoy los saldos iniciales, tipos 18 y 19); si no, o sin el '
            'parámetro, la general.'
        ),
        parameters=[OpenApiParameter('documento_tipo_id', int, description='Tipo de documento')],
    )
    @action(detail=False, methods=['get'], url_path='importar-ejemplo')
    def importar_ejemplo(self, request):
        return super().importar_ejemplo(request)

    @extend_schema(
        summary='Importar documentos desde Excel',
        description=(
            'Recibe el .xlsx en `archivo` (multipart). Con `documento_tipo_id` usa la '
            'plantilla de ese tipo: los saldos iniciales (18 y 19) se crean ya '
            'aprobados, con su saldo pendiente. Procesamiento todo-o-nada.'
        ),
        request={'multipart/form-data': inline_serializer(
            name='DocumentoImportarRequest',
            fields={
                'archivo': serializers.FileField(help_text='Archivo .xlsx'),
                'documento_tipo_id': serializers.IntegerField(required=False),
            },
        )},
    )
    @action(
        detail=False, methods=['post'],
        parser_classes=[MultiPartParser],
        throttle_classes=[ImportarUsuarioTenantThrottle],
    )
    def importar(self, request):
        return super().importar(request)

    def get_queryset_excel(self):
        serializer = self.get_serializer_exportar()
        return self.get_queryset().select_related(*serializer.select_related_excel)

    def perform_create(self, serializer):
        exigir_documento_tipo(
            self.request.user, 'crear', serializer.validated_data['documento_tipo'].pk,
        )
        serializer.save()

    def perform_update(self, serializer):
        # Cambiarle el tipo es crear uno de ese otro tipo.
        tipo = serializer.validated_data.get('documento_tipo')
        if tipo is not None and tipo.pk != serializer.instance.documento_tipo_id:
            exigir_documento_tipo(self.request.user, 'crear', tipo.pk)
        serializer.save()

    def update(self, request, *args, **kwargs):
        instancia = self.get_object()
        exigir_documento_tipo(request.user, 'editar', instancia.documento_tipo_id)
        if not instancia.es_mutable():
            raise ValidationError('El documento no es modificable.')
        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        with transaction.atomic():
            try:
                documento = GenDocumento.objects.select_for_update().get(pk=kwargs['pk'])
            except GenDocumento.DoesNotExist:
                raise NotFound('Documento no encontrado.')
            exigir_documento_tipo(request.user, 'eliminar', documento.documento_tipo_id)
            if not documento.es_mutable():
                raise ValidationError('El documento no es modificable.')
            # Una nómina electrónica (desaprobada y sin enviar) suelta sus nóminas
            # para que se puedan volver a generar; sin esto su FK `PROTECT` impide
            # el borrado.
            if documento.documento_tipo.documento_clase_id == documento_servicio.DOCUMENTO_CLASE_NOMINA_ELECTRONICA:
                GenDocumento.objects.filter(documento_referencia=documento).update(documento_referencia=None)
            documento.documentos_detalles_documento_rel.all().delete()
            # Un documento modificable puede tener pagos registrados, y la FK los
            # protege: sin esto el borrado falla con `ProtectedError`.
            documento.documentos_pagos_documento.all().delete()
            # Una compra de una factura recibida no toca rededoc al eliminarse: la
            # marca de compra se quita a mano (`documento-desvincular-compra/`).
            documento.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        operation_id='general_documento_con_impuestos',
        summary='Documento con sus impuestos',
        description=(
            'Lo mismo que `GET /documento/{id}/` más `documento_impuestos`: un renglón '
            'por impuesto con la suma de `base`, `total` y `total_operado` de todas las '
            'líneas. Primero los impuestos que se cobran y después las retenciones.'
        ),
        responses=GenDocumentoConImpuestosSerializer,
    )
    @action(detail=True, methods=['get'])
    def detalle(self, request, pk=None):
        documento = self.get_object()
        return Response(GenDocumentoConImpuestosSerializer(documento).data)

    def _queryset_imprimir(self, request):
        filtros = request.data.get('filtros') or []
        if not filtros:
            raise ValidationError('Debe enviar al menos un filtro para imprimir.')
        campos_filtrables = self._config_lista('campos_filtrables', set())
        qs = self.get_queryset().select_related(
            # `cuenta_banco__cuenta` y el documento afectado los lee el formato
            # del egreso y del pago; sin esto serían una consulta por línea impresa.
            'documento_tipo', 'contacto', 'cuenta_banco__cuenta',
            # Lo que lee la factura de venta: su resolución, cómo se paga y los
            # datos del adquiriente.
            'resolucion', 'metodo_pago', 'plazo_pago', 'cuenta_banco__cuenta_banco_tipo',
            'contacto__identificacion', 'contacto__ciudad',
            # Las notas: la factura que corrigen y por qué.
            'documento_referencia__resolucion', 'documento_concepto_correccion',
        ).prefetch_related(
            'documentos_detalles_documento_rel__item',
            'documentos_detalles_documento_rel__cuenta',
            'documentos_detalles_documento_rel__contacto',
            'documentos_detalles_documento_rel__documento_afectado',
            # El tiquete POS pone, junto a cada ítem, los impuestos que lleva.
            'documentos_detalles_documento_rel__documentos_impuestos_documento_detalle_rel__impuesto',
        )
        qs = aplicar_filtros(qs, filtros, campos_filtrables)
        if qs.count() > 50:
            raise ValidationError(
                'No se pueden imprimir más de 50 documentos a la vez. Afine los filtros.'
            )
        return qs

    @extend_schema(
        summary='Generar la nómina electrónica de un mes',
        description=(
            'Con `documento_tipo` 15 (NOMINA ELECTRONICA) crea, por empleado, la '
            'nómina electrónica del `anio`/`mes` con sus nóminas aprobadas que no se '
            'han reportado, aprobada y numerada (ver '
            '`humano.servicios.nomina_electronica`). Todo o nada: si a un empleado le '
            'falta algo, `errores` dice a quién y no se crea ninguna.\n\n'
            'Se puede generar varias veces en el mismo mes (nómina por quincena): cada '
            'vez crea otra electrónica por empleado con las nóminas nuevas, con las '
            'mismas fechas del mes, y las ya generadas no se tocan.\n\n'
            'Hoy solo genera nómina electrónica; las plantillas recurrentes van por '
            '`documento/generar-recurrente/`.\n\n'
            'Responde `{"generados": <n>, "ids": [...]}`.'
        ),
        request=_PERIODO_TIPO,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'])
    def generar(self, request):
        documento_tipo = request.data.get('documento_tipo')
        anio, mes = request.data.get('anio'), request.data.get('mes')
        if documento_tipo in (None, '') or anio in (None, '') or mes in (None, ''):
            raise ValidationError({'detail': 'Los campos documento_tipo, anio y mes son requeridos.'})
        if str(documento_tipo) != str(nomina_electronica_servicio.DOCUMENTO_TIPO_NOMINA_ELECTRONICA):
            raise ValidationError({'detail': (
                'Solo se genera la nómina electrónica. Para las plantillas recurrentes use '
                'documento/generar-recurrente/.'
            )})
        exigir_documento_tipo(request.user, 'crear', nomina_electronica_servicio.DOCUMENTO_TIPO_NOMINA_ELECTRONICA)
        try:
            generados = nomina_electronica_servicio.generar(anio, mes)
        except nomina_electronica_servicio.NominaElectronicaError as e:
            return Response({'detail': e.detail, 'errores': e.errores}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {'generados': len(generados), 'ids': [d.id for d in generados]},
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        summary='Desgenerar la nómina electrónica de un mes',
        description=(
            'Con `documento_tipo` 15 borra las nóminas electrónicas del `anio`/`mes` '
            'que no se han enviado y libera sus nóminas para volver a generar. Las '
            'enviadas se quedan: lo que las corrige es una nota de ajuste.\n\n'
            'Responde `{"eliminados": <n>, "enviados": <n>}`.'
        ),
        request=_PERIODO_TIPO,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'])
    def desgenerar(self, request):
        documento_tipo = request.data.get('documento_tipo')
        anio, mes = request.data.get('anio'), request.data.get('mes')
        if documento_tipo in (None, '') or anio in (None, '') or mes in (None, ''):
            raise ValidationError({'detail': 'Los campos documento_tipo, anio y mes son requeridos.'})
        if str(documento_tipo) != str(nomina_electronica_servicio.DOCUMENTO_TIPO_NOMINA_ELECTRONICA):
            raise ValidationError({'detail': 'Solo se desgenera la nómina electrónica.'})
        exigir_documento_tipo(request.user, 'eliminar', nomina_electronica_servicio.DOCUMENTO_TIPO_NOMINA_ELECTRONICA)
        try:
            resultado = nomina_electronica_servicio.desgenerar(anio, mes)
        except nomina_electronica_servicio.NominaElectronicaError as e:
            raise ValidationError({'detail': e.detail})
        return Response(resultado)

    @extend_schema(
        summary='Generar documentos desde plantillas recurrentes',
        description=(
            'Genera un documento nuevo del `documento_tipo_destino` indicado desde cada '
            'plantilla recurrente, para el periodo `anio`/`mes`.\n\n'
            'Las plantillas se eligen con `documento_tipo_origen` (todas las de ese '
            'tipo), con `documento_ids`, o con los dos a la vez, donde los ids acotan '
            'la selección del tipo. Hay que mandar al menos uno de los dos.\n\n'
            '- **16 y 32** (factura de venta y de compra recurrente): se copian enteras '
            'con sus detalles e impuestos. Se emiten **con fecha de hoy** y vencen a los '
            'días del plazo de pago del origen.\n'
            '- **34** (contrato de servicio): los detalles se recortan a la ventana del '
            'periodo y se les recalculan horas, diurnas, nocturnas y días contra el '
            'calendario real con sus festivos.\n\n'
            '`validar_fechas` es requerido. Con `true` solo se toman las plantillas con '
            'fecha hasta el último día del periodo, y cada una que genera avanza su fecha '
            'al primer día del mes siguiente: volver a generar el mismo periodo no la toma '
            'otra vez. Con `false` se generan todas las plantillas seleccionadas sin mirar '
            'su fecha, y la fecha no se mueve; el contrato igual se recorta al periodo.\n\n'
            'El documento nuevo nace sin numerar y sin aprobar, y no apunta a la '
            'plantilla: ni `documento_referencia` en el encabezado ni '
            '`documento_detalle_afectado` en los detalles. Es una sola transacción: '
            'si un documento falla, no se crea ninguno.\n\n'
            'Responde `{"generados": <n>}` con la cantidad creada.'
        ),
        request=GenDocumentoGenerarRecurrenteSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='generar-recurrente')
    def generar_recurrente(self, request):
        serializer = GenDocumentoGenerarRecurrenteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        datos = serializer.validated_data
        tipo_origen = datos.get('documento_tipo_origen')
        exigir_documento_tipo(request.user, 'crear', datos['documento_tipo_destino'].pk)
        if tipo_origen:
            exigir_documento_tipo(request.user, 'leer', tipo_origen.pk)
        exigir_documentos(request.user, 'leer', datos.get('documento_ids') or [])
        generados = documento_servicio.generar_recurrente(
            documento_tipo_destino_id=datos['documento_tipo_destino'].pk,
            anio=datos['anio'],
            mes=datos['mes'],
            validar_fechas=datos['validar_fechas'],
            documento_ids=datos.get('documento_ids'),
            documento_tipo_origen_id=tipo_origen.pk if tipo_origen else None,
        )
        return Response({'generados': len(generados)}, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary='Documentos que puede referenciar una nota',
        description=(
            'Documentos aprobados y no anulados de un contacto y una clase, para el '
            'selector de `documento_referencia` de una nota crédito o débito. '
            'Del más reciente al más antiguo.'
        ),
        parameters=_SELECCIONAR_REFERENCIA_PARAMS,
        responses=GenDocumentoReferenciaSeleccionarSerializer(many=True),
    )
    @action(
        detail=False, methods=['get'], url_path='seleccionar-referencia',
        pagination_class=SeleccionarPaginacion,
    )
    def seleccionar_referencia(self, request):
        parametros = {}
        for parametro in ('contacto_id', 'documento_clase_id'):
            valor = request.query_params.get(parametro, '').strip()
            if not valor:
                raise ValidationError({'detail': f'El parámetro {parametro} es obligatorio.'})
            try:
                parametros[parametro] = int(valor)
            except ValueError:
                raise ValidationError({'detail': f'El parámetro {parametro} debe ser un número entero.'})

        qs = filtrar_documentos(GenDocumento.objects.all(), request.user).select_related(
            'documento_tipo', 'resolucion',
        ).filter(
            contacto_id=parametros['contacto_id'],
            documento_tipo__documento_clase_id=parametros['documento_clase_id'],
            estado_aprobado=True,
            estado_anulado=False,
        ).order_by('-fecha', '-numero', '-id')

        documento_tipo_id = request.query_params.get('documento_tipo_id', '').strip()
        if documento_tipo_id:
            try:
                qs = qs.filter(documento_tipo_id=int(documento_tipo_id))
            except ValueError:
                raise ValidationError({'detail': 'El parámetro documento_tipo_id debe ser un número entero.'})
        if request.query_params.get('con_pendiente', '').lower() == 'true':
            qs = qs.filter(pendiente__gt=0)
        if request.query_params.get('electronico', '').lower() == 'true':
            qs = qs.filter(estado_electronico=True)

        search = request.query_params.get('search', '').strip()
        if search:
            if not search.isdigit():
                raise ValidationError({'detail': 'El parámetro search debe ser un número.'})
            qs = qs.annotate(numero_texto=Cast('numero', CharField())).filter(
                numero_texto__startswith=search,
            )

        pagina = self.paginate_queryset(qs)
        serializer = GenDocumentoReferenciaSeleccionarSerializer(pagina, many=True)
        return self.get_paginated_response(serializer.data)

    @action(detail=False, methods=['post'])
    def aprobar(self, request):
        serializer = DocumentoAccionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        exigir_documentos(request.user, 'aprobar', [serializer.validated_data['id']])
        documento = documento_servicio.aprobar(serializer.validated_data['id'])
        salida = GenDocumentoSerializer(documento)
        return Response(salida.data, status=status.HTTP_200_OK)

    @extend_schema(request=DocumentoAccionRequestSerializer, responses=GenDocumentoSerializer)
    @action(detail=False, methods=['post'])
    def desaprobar(self, request):
        serializer = DocumentoAccionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        exigir_documentos(request.user, 'anular', [serializer.validated_data['id']])
        documento = documento_servicio.desaprobar(serializer.validated_data['id'])
        salida = GenDocumentoSerializer(documento)
        return Response(salida.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Anular un documento',
        description=(
            'Deja un documento aprobado sin valor: revierte lo que hizo la aprobación '
            '(cartera, afectaciones, nota crédito e inventario) y pone en cero los '
            'valores del documento, sus detalles y sus impuestos. Conserva el número '
            'y el aprobado.\n\n'
            'No se anula un documento sin aprobar, ya anulado, contabilizado (hay que '
            'descontabilizarlo primero), enviado electrónicamente, ni uno que otro '
            'documento vigente esté afectando. Tampoco si revertir su inventario deja '
            'en negativo un item que no lo admite, ni si es de un turno de caja cerrado: '
            'ese se corrige con una devolución POS o una nota de ajuste POS.\n\n'
            'Responde el documento anulado.'
        ),
        request=DocumentoAccionRequestSerializer,
        responses=GenDocumentoSerializer,
    )
    @action(detail=False, methods=['post'])
    def anular(self, request):
        serializer = DocumentoAccionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        exigir_documentos(request.user, 'anular', [serializer.validated_data['id']])
        documento = documento_servicio.anular(serializer.validated_data['id'])
        salida = GenDocumentoSerializer(documento)
        return Response(salida.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Corregir los datos electrónicos de un documento',
        description=(
            'Cambia el `numero`, la `resolucion`, la `fecha`, la `fecha_vence` o el '
            '`documento_concepto_correccion` de un documento, aunque esté aprobado. '
            'Solo se cambia lo que se envíe, y hay que enviar al menos uno.\n\n'
            'No se corrige un documento contabilizado ni ya enviado '
            'electrónicamente. De un documento anulado solo se corrige la `fecha`, '
            'y `fecha_contable` queda igual a ella; no se revisan resolución ni '
            'vencimiento. El número tiene que caer en el rango de la resolución '
            'que quede y no repetirse en otro documento del mismo tipo y resolución; '
            'en la factura de venta la fecha tiene que estar dentro de la vigencia. '
            'La fecha de vencimiento no puede ser anterior a la fecha. El concepto de '
            'corrección tiene que ser de la clase del documento, y la nota crédito '
            'no puede quedar sin él (`null` lo quita en los demás).\n\n'
            'El consecutivo del tipo de documento no se mueve. `fecha_contable` sigue '
            'a `fecha` si venían iguales.\n\n'
            'Responde el documento actualizado; un rechazo responde 400 con el motivo '
            'en `detail`.'
        ),
        request=DocumentoActualizarElectronicoRequestSerializer,
        responses=GenDocumentoSerializer,
    )
    @action(detail=False, methods=['post'], url_path='actualizar-electronico')
    def actualizar_electronico(self, request):
        serializer = DocumentoActualizarElectronicoRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        exigir_documentos(request.user, 'editar', [serializer.validated_data['id']])
        datos = dict(serializer.validated_data)
        documento_id = datos.pop('id')
        if not datos:
            return Response(
                {'detail': 'Debe enviar numero, resolucion, fecha, fecha_vence o '
                           'documento_concepto_correccion.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        documento = documento_servicio.actualizar_electronico(documento_id, datos)
        salida = GenDocumentoSerializer(self._documentos().get(pk=documento.pk))
        return Response(salida.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Corregir los datos contables de un documento',
        description=(
            'Cambia la `sede` del documento y, de los detalles que se envíen en '
            '`detalles`, el `centro_costo`, el `contacto` y la `base`, aunque el '
            'documento esté aprobado o ya enviado electrónicamente. Hay que enviar '
            '`sede`, `detalles` o los dos; `sede`, `centro_costo` y `contacto` '
            'aceptan `null` para quitar el valor. Solo se cambia lo que venga en '
            'cada detalle.\n\n'
            '`contacto` y `base` solo se corrigen en una línea de cuenta '
            '(`tipo_registro` C) o de nómina (N), y siguiendo a su cuenta —en nómina, '
            'la del concepto para el tipo de costo del contrato—: si la cuenta los '
            'exige no pueden quedar vacíos, y si no los exige no se aceptan. El '
            '`centro_costo` no se corrige en nómina ni seguridad social (N, S): sale '
            'del contrato.\n\n'
            'No se corrige un documento anulado ni contabilizado: hay que '
            'descontabilizarlo primero.\n\n'
            'Responde el documento actualizado. Si algún detalle no pertenece al '
            'documento o no se puede corregir, no se cambia nada y responde 400 con '
            '`detail` y, en `errores`, la posición, el id y el motivo de cada uno.'
        ),
        request=DocumentoActualizarContabilidadRequestSerializer,
        responses=GenDocumentoSerializer,
    )
    @action(detail=False, methods=['post'], url_path='actualizar-contabilidad')
    def actualizar_contabilidad(self, request):
        serializer = DocumentoActualizarContabilidadRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        datos = dict(serializer.validated_data)
        documento_id = datos.pop('id')
        # También quien contabiliza: corrige lo contable sin poder editar el documento.
        if not (
            request.user.is_superuser
            or tiene_permiso(request.user.pk, 'contabilidad', 'P', 'contabilizar')
        ):
            exigir_documentos(request.user, 'editar', [documento_id])
        if 'sede' not in datos and not datos.get('detalles'):
            return Response(
                {'detail': 'Debe enviar sede o detalles.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            documento = documento_servicio.actualizar_contabilidad(documento_id, datos)
        except documento_servicio.DetallesInvalidos as e:
            return Response(
                {'detail': str(e), 'errores': e.errores},
                status=status.HTTP_400_BAD_REQUEST,
            )
        salida = GenDocumentoSerializer(self._documentos().get(pk=documento.pk))
        return Response(salida.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Cargar la depreciación del periodo',
        description=(
            'Carga en un documento de depreciación (tipo 23) una línea por cada activo '
            'que todavía tenga saldo por depreciar en el mes de la fecha del documento.\n\n'
            'El mes es comercial, de 30 días: el activo que estuvo el mes completo '
            'deprecia su cuota entera, y el que se activó o se dio de baja dentro del mes '
            'deprecia la parte proporcional a los días que estuvo. Ningún activo deprecia '
            'más que el saldo que le queda.\n\n'
            'El documento tiene que estar modificable y **sin detalles**: el cargue no '
            'descuenta el saldo del activo, así que recargar sobre un documento ya cargado '
            'depreciaría el mismo periodo dos veces. Para volver a cargar hay que borrar '
            'primero los detalles.\n\n'
            'Responde el documento con su `total` ya actualizado.'
        ),
        request=DocumentoAccionRequestSerializer,
        responses=GenDocumentoSerializer,
    )
    @action(detail=False, methods=['post'], url_path='cargar-activo')
    def cargar_activo(self, request):
        serializer = DocumentoAccionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        exigir_documentos(request.user, 'editar', [serializer.validated_data['id']])
        documento = depreciacion_servicio.cargar_activos(serializer.validated_data['id'])
        salida = GenDocumentoSerializer(documento)
        return Response(salida.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Contabilizar documentos',
        description=(
            'Genera los movimientos contables de cada documento aprobado y lo marca '
            'como contabilizado. El lote va en una sola transacción: si un documento '
            'falla, no queda ninguno contabilizado.'
        ),
        request=DocumentoIdsRequestSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'])
    def contabilizar(self, request):
        serializer = DocumentoIdsRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cantidad = contabilizar_servicio.contabilizar(serializer.validated_data['ids'])
        return Response({'contabilizados': cantidad}, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Descontabilizar documentos',
        description=(
            'Borra los movimientos contables de cada documento y le quita el '
            'contabilizado. Mismo criterio de transacción que `contabilizar`.'
        ),
        request=DocumentoIdsRequestSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'])
    def descontabilizar(self, request):
        serializer = DocumentoIdsRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cantidad = contabilizar_servicio.descontabilizar(serializer.validated_data['ids'])
        return Response({'descontabilizados': cantidad}, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Emitir documentos electrónicos',
        description=(
            'Crea cada documento en el servicio de facturación electrónica. Cada '
            'uno va por su cuenta: el que no pasa las validaciones, o el que el '
            'servicio rechaza, no detiene a los demás. Responde 200 con `emitidos` y '
            '`con_error`, los ids de cada grupo.\n\n'
            'Los motivos no vienen en la respuesta: el documento queda con '
            '`estado_electronico_error` y sus errores se leen en '
            '`documento-electronico-error/lista/`, filtrando por `documento_id`. Cada '
            'intento reemplaza los errores del anterior. Un documento que ya estaba '
            'enviado se salta.\n\n'
            'Solo responde error lo que no es de ningún documento: 400 si la empresa '
            'no ha terminado el asistente o no tiene emisor, 404 si un id no existe y '
            '502 si el servicio no responde.'
        ),
        request=DocumentoIdsRequestSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'])
    def emitir(self, request):
        serializer = DocumentoIdsRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        exigir_documentos(request.user, 'aprobar', serializer.validated_data['ids'])
        try:
            datos = factura_electronica_servicio.emitir(serializer.validated_data['ids'])
        except factura_electronica_servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)
        return Response(datos, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Notificar documentos electrónicos',
        description=(
            'Le entrega cada documento a su adquiriente: genera la representación '
            'gráfica y se la manda al servicio de facturación electrónica, que arma '
            'el zip con el documento validado y lo envía por correo.\n\n'
            'Solo se notifican documentos que la DIAN ya validó. Uno ya notificado '
            'se puede volver a notificar, para reenviarlo. Antes de enviar el '
            'primero se valida el lote completo; si uno no cumple, no se envía '
            'ninguno.\n\n'
            'El envío no es atómico: si el servicio rechaza un documento, los '
            'anteriores ya quedaron notificados, y el error los lista en `notificados`.'
        ),
        request=DocumentoIdsRequestSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'])
    def notificar(self, request):
        serializer = DocumentoIdsRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        exigir_documentos(request.user, 'aprobar', serializer.validated_data['ids'])
        try:
            notificados = factura_electronica_servicio.notificar(serializer.validated_data['ids'])
        except factura_electronica_servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)
        return Response({'notificados': notificados}, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Registro de envíos de un documento electrónico',
        description=(
            'El registro de los correos con que se le entregó el documento a su '
            'adquiriente, consultado en el servicio de correo. Responde `log`.\n\n'
            'Solo para documentos ya notificados: uno que no lo esté responde 400.'
        ),
        request=DocumentoAccionRequestSerializer,
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['post'], url_path='electronico-log')
    def electronico_log(self, request):
        serializer = DocumentoAccionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        exigir_documentos(request.user, 'leer', [serializer.validated_data['id']])
        try:
            log = factura_electronica_servicio.electronico_log(serializer.validated_data['id'])
        except factura_electronica_servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)
        return Response({'log': log}, status=status.HTTP_200_OK)

    @extend_schema(
        summary='Descargar el XML de un documento electrónico',
        description=(
            'El XML firmado del documento, descargado del servicio de facturación '
            'electrónica. Responde el archivo, con el prefijo y el número del '
            'documento como nombre.\n\n'
            'Solo para documentos ya enviados electrónicamente: uno que no lo esté, '
            'o cuyo XML todavía no esté firmado, responde 400 con el motivo en '
            '`detail`. Si el servicio no responde, 502.'
        ),
        request=DocumentoAccionRequestSerializer,
        responses={(200, 'application/xml'): OpenApiTypes.BINARY},
    )
    @action(detail=False, methods=['post'], url_path='electronico-xml')
    def electronico_xml(self, request):
        serializer = DocumentoAccionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        exigir_documentos(request.user, 'leer', [serializer.validated_data['id']])
        try:
            contenido, nombre = factura_electronica_servicio.electronico_xml(
                serializer.validated_data['id'],
            )
        except factura_electronica_servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)
        response = HttpResponse(contenido, content_type='application/xml')
        response['Content-Disposition'] = f'attachment; filename="{nombre}"'
        return response

    @extend_schema(
        summary='Eventos RADIAN de una factura emitida según la DIAN',
        description=(
            'Lo que el adquiriente registró sobre la factura —030 acuse, 031 reclamo, 032 '
            'recibo del bien o servicio, 033 aceptación expresa, 034 tácita—, consultado en '
            'la DIAN en el momento por el CUFE. No guarda nada. Responde `{es_valido, '
            'codigo_estado, descripcion, errores, eventos: [{codigo, descripcion}]}`.\n\n'
            'Solo para facturas electrónicas de venta ya enviadas: otro documento, o uno sin '
            'enviar, responde 400. También 400 si aún no tiene CUFE o el emisor no tiene un '
            'certificado utilizable; 502 si la DIAN no responde.'
        ),
        parameters=[DocumentoAccionRequestSerializer],
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['get'], url_path='electronico-evento-radian')
    def electronico_evento_radian(self, request):
        serializer = DocumentoAccionRequestSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        exigir_documentos(request.user, 'leer', [serializer.validated_data['id']])
        try:
            datos = factura_electronica_servicio.electronico_evento_radian(serializer.validated_data['id'])
        except factura_electronica_servicio.ErrorFacturaElectronica as e:
            return Response(e.cuerpo, status=e.status)
        return Response(datos, status=status.HTTP_200_OK)

    @extend_schema(request=BusquedaRequest, responses={(200, 'application/pdf'): OpenApiTypes.BINARY})
    @action(detail=False, methods=['post'])
    def imprimir(self, request):
        contenido, nombre = documento_imprimir.imprimir(self._queryset_imprimir(request))
        response = HttpResponse(contenido, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{nombre}"'
        return response

    @extend_schema(request=BusquedaRequest, responses={(200, 'application/zip'): OpenApiTypes.BINARY})
    @action(detail=False, methods=['post'], url_path='imprimir-zip')
    def imprimir_zip(self, request):
        contenido, nombre = documento_imprimir.imprimir_zip(self._queryset_imprimir(request))
        response = HttpResponse(contenido, content_type='application/zip')
        response['Content-Disposition'] = f'attachment; filename="{nombre}"'
        return response

    @extend_schema(
        parameters=[
            OpenApiParameter('fecha_desde', OpenApiTypes.DATE, description='Fecha desde (AAAA-MM-DD)'),
            OpenApiParameter('fecha_hasta', OpenApiTypes.DATE, description='Fecha hasta (AAAA-MM-DD)'),
        ],
        responses=OpenApiTypes.OBJECT,
    )
    @action(detail=False, methods=['get'], url_path='analitica-horas')
    def analitica_horas(self, request):
        exigir_documento_tipo(request.user, 'leer', 35)
        # Recuerda: en el modelo `horas` = planeado y `horas_programadas` = ejecutado.
        # Validación de parámetros inline.
        fecha_desde = None
        fecha_hasta = None
        valor = request.query_params.get('fecha_desde')
        if valor:
            try:
                fecha_desde = datetime.strptime(valor.strip(), '%Y-%m-%d').date()
            except ValueError:
                raise ValidationError({'fecha_desde': 'Formato inválido, use AAAA-MM-DD.'})
        valor = request.query_params.get('fecha_hasta')
        if valor:
            try:
                fecha_hasta = datetime.strptime(valor.strip(), '%Y-%m-%d').date()
            except ValueError:
                raise ValidationError({'fecha_hasta': 'Formato inválido, use AAAA-MM-DD.'})
        if fecha_desde and fecha_hasta and fecha_desde > fecha_hasta:
            raise ValidationError({'fecha_desde': 'No puede ser mayor que fecha_hasta.'})

        # Solo documentos tipo 35 y válidos (aprobados y no anulados).
        qs = GenDocumento.objects.filter(
            documento_tipo_id=35, estado_aprobado=True, estado_anulado=False
        )
        if fecha_desde:
            qs = qs.filter(fecha__gte=fecha_desde)
        if fecha_hasta:
            qs = qs.filter(fecha__lte=fecha_hasta)

        # Una sola query: suma por mes en la BD.
        filas = (
            qs.annotate(periodo=TruncMonth('fecha'))
            .values('periodo')
            .annotate(
                planeadas=Sum('horas'),
                ejecutadas=Sum('horas_programadas'),
                planeadas_diurnas=Sum('horas_diurnas'),
                ejecutadas_diurnas=Sum('horas_diurnas_programadas'),
                planeadas_nocturnas=Sum('horas_nocturnas'),
                ejecutadas_nocturnas=Sum('horas_nocturnas_programadas'),
            )
            .order_by('periodo')
        )

        cero = Decimal('0')

        def cumplimiento(ejecutadas, planeadas):
            if not planeadas:
                return None
            return round(float(ejecutadas / planeadas * 100), 1)

        serie = []
        tot_plan = tot_ejec = cero
        tot_plan_diu = tot_ejec_diu = cero
        tot_plan_noc = tot_ejec_noc = cero
        for fila in filas:
            planeadas = fila['planeadas'] or cero
            ejecutadas = fila['ejecutadas'] or cero
            tot_plan += planeadas
            tot_ejec += ejecutadas
            tot_plan_diu += fila['planeadas_diurnas'] or cero
            tot_ejec_diu += fila['ejecutadas_diurnas'] or cero
            tot_plan_noc += fila['planeadas_nocturnas'] or cero
            tot_ejec_noc += fila['ejecutadas_nocturnas'] or cero
            serie.append({
                'periodo': fila['periodo'].strftime('%Y-%m'),
                'planeadas': planeadas,
                'ejecutadas': ejecutadas,
                'cumplimiento': cumplimiento(ejecutadas, planeadas),
            })

        resumen = {
            'horas_planeadas': tot_plan,
            'horas_ejecutadas': tot_ejec,
            'cumplimiento': cumplimiento(tot_ejec, tot_plan),
            'desviacion': tot_ejec - tot_plan,
            'diurnas': {'planeadas': tot_plan_diu, 'ejecutadas': tot_ejec_diu},
            'nocturnas': {'planeadas': tot_plan_noc, 'ejecutadas': tot_ejec_noc},
        }

        return Response({
            'resumen': resumen,
            'serie': serie,
            'agrupado_por': 'mes',
        })
