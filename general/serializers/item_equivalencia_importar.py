from rest_framework import serializers

from general.models import GenContacto, GenItem, GenItemEquivalencia


class GenItemEquivalenciaImportarSerializer(serializers.Serializer):
    """
    Define la estructura del Excel de importación de equivalencias de ítems y
    la lógica de creación bulk.

    El proveedor va por su NIT, que es lo que trae la factura, y el ítem por su
    id. Un NIT de varios proveedores es error de la fila: no se escoge uno.

    Contrato esperado por el mixin:
        model:                clase del modelo
        campos_excel:         tuple[tuple[campo, encabezado], ...]
        campos_requeridos:    set[str]
        procesar_lote(filas)  -> (creados: int, errores: list[{fila, mensaje}])
    """

    model = GenItemEquivalencia
    nombre_archivo = 'equivalencias_items'

    campos_excel = (
        ('contacto.numero_identificacion', 'NIT proveedor'),
        ('codigo', 'Código proveedor'),
        ('descripcion', 'Descripción'),
        ('item.id', 'Item'),
    )
    campos_requeridos = {'contacto.numero_identificacion', 'codigo', 'item.id'}

    LIMITE_ERRORES = 100
    BATCH_BULK_CREATE = 500

    def procesar_lote(self, filas_validas):
        """
        Procesa todas las filas válidas en bulk:
          1. Pre-carga proveedores (por NIT) e ítems en una query cada uno.
          2. Pre-carga los pares (proveedor, código) ya usados en BD.
          3. Valida cada fila contra mapas en memoria (sin BD).
          4. `bulk_create` al final si no hay errores.

        filas_validas: list[(idx, datos)]
        Retorna: (creados, errores)
        """
        if not filas_validas:
            return 0, []

        nits = {self._texto(datos.get('contacto.numero_identificacion')) for _, datos in filas_validas}
        proveedores = {}
        for contacto in GenContacto.objects.filter(numero_identificacion__in=nits, proveedor=True):
            proveedores.setdefault(contacto.numero_identificacion, []).append(contacto)

        ids_item = self._ids_int(filas_validas, 'item.id')
        mapa_item = {o.id: o for o in GenItem.objects.filter(id__in=ids_item)}

        ids_contacto = [c.id for lista in proveedores.values() for c in lista]
        existentes = set(
            GenItemEquivalencia.objects
            .filter(contacto_id__in=ids_contacto)
            .values_list('contacto_id', 'codigo')
        )

        errores = []
        nuevos = []

        for idx, datos in filas_validas:
            try:
                nit = self._texto(datos.get('contacto.numero_identificacion'))
                candidatos = proveedores.get(nit, [])
                if not candidatos:
                    raise ValueError(f'No hay un proveedor con NIT {nit}')
                if len(candidatos) > 1:
                    raise ValueError(f'Hay {len(candidatos)} proveedores con NIT {nit}')
                contacto = candidatos[0]

                item = self._fk_obligatorio(datos.get('item.id'), mapa_item, 'Item')
                if item.inactivo:
                    raise ValueError(f'El ítem {item.nombre} está inactivo')

                codigo = self._texto(datos.get('codigo'))
                if len(codigo) > 100:
                    raise ValueError('El código del proveedor tiene más de 100 caracteres')
                par = (contacto.id, codigo)
                if par in existentes:
                    raise ValueError(f'El proveedor ya tiene una equivalencia con el código {codigo}')
                existentes.add(par)

                descripcion = self._texto(datos.get('descripcion'))[:300] or None
                nuevos.append(GenItemEquivalencia(
                    contacto=contacto, item=item, codigo=codigo, descripcion=descripcion,
                ))
            except Exception as e:  # noqa: BLE001 — el error de la fila se reporta al usuario
                errores.append({'fila': idx, 'mensaje': str(e)})
                if len(errores) >= self.LIMITE_ERRORES:
                    break

        if errores:
            return 0, errores

        if nuevos:
            GenItemEquivalencia.objects.bulk_create(nuevos, batch_size=self.BATCH_BULK_CREATE)
        return len(nuevos), []

    # ---- helpers ----

    @staticmethod
    def _texto(v):
        if v is None:
            return ''
        # Un NIT o un código numérico llega del Excel como número: 900123456.0.
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        return str(v).strip()

    @staticmethod
    def _ids_int(filas_validas, campo):
        """Extrae el conjunto de ids enteros para `campo` (ignora vacíos e inválidos)."""
        ids = set()
        for _, datos in filas_validas:
            valor = datos.get(campo)
            if valor in (None, ''):
                continue
            try:
                ids.add(int(valor))
            except (TypeError, ValueError):
                pass  # tipos inválidos ya fueron filtrados en la fase 1
        return ids

    def _fk_obligatorio(self, valor, mapa, etiqueta):
        if valor in (None, ''):
            raise ValueError(f'{etiqueta} es obligatorio')
        try:
            pk = int(valor)
        except (TypeError, ValueError):
            raise ValueError(f'{etiqueta} debe ser un número (PK), recibido: "{valor}"')
        obj = mapa.get(pk)
        if obj is None:
            raise ValueError(f'{etiqueta} con id={pk} no existe')
        return obj
