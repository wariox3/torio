import json
from pathlib import Path

from django.apps import apps
from django.core.management.base import BaseCommand

_BASE = Path(__file__).resolve().parent.parent.parent.parent
CATALOGOS_DIRS = [
    _BASE / 'contenedor' / 'catalogos',
    _BASE / 'seguridad' / 'catalogos',
]


class Command(BaseCommand):
    help = 'Carga datos del schema público desde los catalogos/ de contenedor y seguridad (idempotente)'

    def handle(self, *_args, **_options):
        # Los archivos se cargan por nombre: un catálogo que apunta a otro por FK lleva
        # un número mayor (`11_pendiente_tipo` → `10_aplicacion`).
        archivos = sorted(
            archivo for d in CATALOGOS_DIRS for archivo in d.glob('*.json')
        )
        if not archivos:
            self.stdout.write(self.style.WARNING('No se encontraron archivos JSON en catalogos/'))
        for archivo in archivos:
            self._cargar(archivo)

    def _cargar(self, archivo: Path):
        contenido = json.loads(archivo.read_text(encoding='utf-8'))
        modelo = apps.get_model(contenido['model'])
        datos = contenido['data']
        creados = actualizados = 0
        for item in datos:
            pk = item.pop('id')
            _, nuevo = modelo.objects.update_or_create(id=pk, defaults=item)
            if nuevo:
                creados += 1
            else:
                actualizados += 1
        self.stdout.write(f'{archivo.name} ({contenido["model"]}) — creados: {creados}, actualizados: {actualizados}')
