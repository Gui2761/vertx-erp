import gzip
import hashlib
import json
import os
import shutil
import subprocess
from datetime import datetime, timezone as dt_timezone
from io import StringIO

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError


def _backup_env_prefix() -> str:
    env_name = getattr(settings, 'VERTYX_ENV', 'producao') or 'producao'
    return f'backups/{env_name}'


def _remote_storage():
    from ordens.storage import private_storage
    from django.core.files.storage import FileSystemStorage
    try:
        backend = private_storage.backend
    except Exception:
        return None
    if isinstance(backend, FileSystemStorage):
        return None
    if type(backend).__name__ == 'DisabledStorage':
        return None
    return private_storage


class Command(BaseCommand):
    help = 'Gera backup integral comprimido (.json.gz + SHA-256) e envia ao storage privado off-site.'

    def add_arguments(self, parser):
        parser.add_argument('--retention', type=int, default=14, help='Quantidade máxima de backups mantidos (padrão: 14)')
        parser.add_argument('--output-dir', type=str, default='', help='Diretório personalizado para salvar os backups')
        parser.add_argument('--skip-remote', action='store_true', help='Não envia cópia para o storage privado S3/R2.')
        parser.add_argument('--pg-dump', action='store_true', help='Inclui dump binário nativo pg_dump quando disponível.')

    def handle(self, *args, **options):
        retention = int(options['retention'])
        custom_dir = options['output_dir']
        skip_remote = bool(options['skip_remote'])
        run_pg_dump = bool(options['pg_dump'])

        backup_dir = custom_dir if custom_dir else os.path.join(settings.BASE_DIR, 'backups')
        os.makedirs(backup_dir, exist_ok=True)

        env_name = getattr(settings, 'VERTYX_ENV', 'producao')
        timestamp = datetime.now(dt_timezone.utc).strftime('%Y%m%d_%H%M%S')
        filename = f'backup_vertyx_{env_name}_{timestamp}.json.gz'
        filepath = os.path.join(backup_dir, filename)

        self.stdout.write(f'Iniciando backup ({env_name}) em: {filename}...')

        try:
            buffer = StringIO()
            call_command(
                'dumpdata',
                natural_foreign=True,
                natural_primary=True,
                indent=2,
                exclude=['contenttypes', 'sessions', 'admin.logentry', 'auth.permission'],
                stdout=buffer,
            )

            data_bytes = buffer.getvalue().encode('utf-8')
            records_data = json.loads(data_bytes.decode('utf-8'))
            record_count = len(records_data) if isinstance(records_data, list) else 0

            with gzip.open(filepath, 'wb') as gz:
                gz.write(data_bytes)

            with open(filepath, 'rb') as rf:
                compressed_bytes = rf.read()
            sha256_hex = hashlib.sha256(compressed_bytes).hexdigest()
            file_size_kb = len(compressed_bytes) / 1024

            pg_dump_file = ''
            if run_pg_dump and shutil.which('pg_dump'):
                db_url = os.environ.get('DATABASE_URL', '').strip()
                if db_url.startswith(('postgres://', 'postgresql://')):
                    dump_name = f'backup_vertyx_{env_name}_{timestamp}.dump'
                    dump_path = os.path.join(backup_dir, dump_name)
                    subprocess.run(['pg_dump', '--format=custom', '--no-owner', '--file', dump_path, db_url], check=True)
                    pg_dump_file = dump_path

            remote_key = ''
            manifest_key = ''
            storage = None if skip_remote else _remote_storage()
            if storage is not None:
                prefix = _backup_env_prefix()
                remote_key = storage.save(f'{prefix}/{filename}', ContentFile(compressed_bytes))
                manifest_payload = json.dumps(
                    {
                        'env': env_name,
                        'filename': filename,
                        'remote_key': remote_key,
                        'sha256': sha256_hex,
                        'size_bytes': len(compressed_bytes),
                        'records': record_count,
                        'created_at': datetime.now(dt_timezone.utc).isoformat(),
                    },
                    indent=2,
                ).encode('utf-8')
                manifest_key = storage.save(f'{prefix}/{filename}.sha256.json', ContentFile(manifest_payload))
                if pg_dump_file and os.path.exists(pg_dump_file):
                    with open(pg_dump_file, 'rb') as df:
                        storage.save(f'{prefix}/{os.path.basename(pg_dump_file)}', ContentFile(df.read()))

            self.stdout.write(
                self.style.SUCCESS(
                    f'Backup gerado: {filename} ({file_size_kb:.1f} KB · {record_count} registros · SHA256={sha256_hex[:12]}...)'
                )
            )

            existing_backups = sorted(
                f for f in os.listdir(backup_dir)
                if f.startswith('backup_vertyx_') and f.endswith('.json.gz')
            )
            if len(existing_backups) > retention:
                for old_file in existing_backups[:-retention]:
                    try:
                        os.remove(os.path.join(backup_dir, old_file))
                    except OSError:
                        pass

            return json.dumps(
                {
                    'status': 'success',
                    'env': env_name,
                    'filename': filename,
                    'path': filepath,
                    'remote_key': remote_key,
                    'manifest_key': manifest_key,
                    'sha256': sha256_hex,
                    'records': record_count,
                    'size_kb': round(file_size_kb, 2),
                    'pg_dump_path': pg_dump_file,
                    'timestamp': timestamp,
                }
            )

        except Exception as exc:
            self.stderr.write(self.style.ERROR(f'Erro ao gerar backup: {exc}'))
            raise CommandError(str(exc))
