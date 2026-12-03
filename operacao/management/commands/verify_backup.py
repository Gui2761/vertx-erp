"""Verifica integridade, checksum SHA-256 e restaurabilidade de backups do VERTYX."""
from __future__ import annotations

import gzip
import hashlib
import json
import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = 'Valida integridade criptográfica e estrutural do último backup (local ou storage S3/R2).'

    def add_arguments(self, parser):
        parser.add_argument('--file', type=str, default='', help='Caminho de arquivo local .json.gz para validar.')
        parser.add_argument('--remote-key', type=str, default='', help='Chave no storage privado S3/R2 para validar.')
        parser.add_argument('--backup-dir', type=str, default='', help='Diretório padrão dos backups locais.')
        parser.add_argument('--min-records', type=int, default=1, help='Quantidade mínima esperada de registros.')

    def handle(self, *args, **options):
        filepath = (options['file'] or '').strip()
        remote_key = (options['remote_key'] or '').strip()
        backup_dir = (options['backup_dir'] or '').strip() or os.path.join(settings.BASE_DIR, 'backups')
        min_records = int(options['min_records'])

        raw_bytes: bytes | None = None
        expected_sha256 = ''
        source_label = ''

        if remote_key:
            from ordens.storage import private_storage
            if not private_storage.exists(remote_key):
                raise CommandError(f'Backup remoto não encontrado: {remote_key}')
            with private_storage.open(remote_key, 'rb') as stream:
                raw_bytes = stream.read()
            source_label = f'remote:{remote_key}'
            manifest_key = f'{remote_key}.sha256.json'
            if private_storage.exists(manifest_key):
                with private_storage.open(manifest_key, 'rb') as mstream:
                    manifest = json.loads(mstream.read().decode('utf-8'))
                    expected_sha256 = manifest.get('sha256', '')
        else:
            if not filepath:
                if not os.path.isdir(backup_dir):
                    raise CommandError(f'Diretório de backups inexistente: {backup_dir}')
                candidates = sorted(
                    f for f in os.listdir(backup_dir)
                    if f.startswith('backup_vertyx_') and f.endswith('.json.gz')
                )
                if not candidates:
                    raise CommandError('Nenhum arquivo backup_vertyx_*.json.gz encontrado.')
                filepath = os.path.join(backup_dir, candidates[-1])
            if not os.path.exists(filepath):
                raise CommandError(f'Arquivo de backup não encontrado: {filepath}')
            with open(filepath, 'rb') as stream:
                raw_bytes = stream.read()
            source_label = f'local:{filepath}'

        actual_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        if expected_sha256 and actual_sha256 != expected_sha256:
            raise CommandError(
                f'Checksum SHA-256 divergente em {source_label}: esperado {expected_sha256}, obtido {actual_sha256}.'
            )

        try:
            decompressed = gzip.decompress(raw_bytes).decode('utf-8')
            records = json.loads(decompressed)
        except Exception as exc:
            raise CommandError(f'Backup corrompido ou formato JSON/GZIP inválido ({source_label}): {exc}') from exc

        if not isinstance(records, list):
            raise CommandError(f'Estrutura de backup inválida em {source_label}: esperado array JSON.')
        if len(records) < min_records:
            raise CommandError(
                f'Backup {source_label} possui apenas {len(records)} registro(s), abaixo do mínimo {min_records}.'
            )

        models_seen = sorted({str(item.get('model') or '') for item in records if isinstance(item, dict) and item.get('model')})
        result = {
            'status': 'verified',
            'source': source_label,
            'sha256': actual_sha256,
            'size_bytes': len(raw_bytes),
            'records': len(records),
            'models_count': len(models_seen),
        }
        self.stdout.write(self.style.SUCCESS(json.dumps(result)))
        return json.dumps(result)
