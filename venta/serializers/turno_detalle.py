from rest_framework import serializers

from venta.models import VenTurnoDetalle


class VenTurnoDetalleListaSerializer(serializers.ModelSerializer):
    """El arqueo por cuenta de un turno cerrado, en `/venta/turno-detalle/`."""

    # Config consumida por FiltrosDinamicosMixin
    campos_filtrables = {'id', 'turno_id', 'cuenta_banco_id'}
    select_related_lista = ('cuenta_banco',)
    ordenamiento_default_lista = ('turno_id', 'id')

    cuenta_banco_nombre = serializers.CharField(source='cuenta_banco.nombre', read_only=True, allow_null=True)

    class Meta:
        model = VenTurnoDetalle
        fields = ['id', 'turno', 'cuenta_banco', 'cuenta_banco_nombre', 'esperado', 'contado', 'diferencia']
        read_only_fields = fields
