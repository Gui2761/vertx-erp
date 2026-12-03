"""Valida migrations seguindo o padrão Expand and Contract antes de deploys Zero Downtime."""
from __future__ import annotations

import ast
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import migrations


@dataclass
class MigrationIssue:
    migration: str
    severity: str  # 'ERROR' | 'WARN'
    code: str
    message: str


DESTRUCTIVE_SQL_TOKENS = (
    'DROP TABLE',
    'DROP COLUMN',
    'TRUNCATE ',
    'ALTER TABLE ',
)

SAFE_MARKER = 'SAFE_CONTRACT_APPROVED'


def inspect_migration_source(source: str, label: str) -> list[MigrationIssue]:
    """Analisa código-fonte AST de uma migration para identificar riscos de quebra rolling/blue-green."""
    issues: list[MigrationIssue] = []
    if SAFE_MARKER in source:
        return issues

    upper_src = source.upper()
    if any(tok in upper_src for tok in ('DROP TABLE', 'DROP COLUMN', 'TRUNCATE ')):
        issues.append(
            MigrationIssue(
                migration=label,
                severity='ERROR',
                code='DESTRUCTIVE_SQL',
                message=(
                    f'SQL destrutivo detectado em {label} sem {SAFE_MARKER}. '
                    'Use padrão Expand and Contract antes de remover tabelas ou colunas.'
                ),
            )
        )

    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        issues.append(
            MigrationIssue(
                migration=label,
                severity='ERROR',
                code='SYNTAX_ERROR',
                message=f'Erro de sintaxe ao analisar {label}: {exc}',
            )
        )
        return issues

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func_name = ''
        if isinstance(node.func, ast.Attribute):
            func_name = node.func.attr
        elif isinstance(node.func, ast.Name):
            func_name = node.func.id

        if func_name in ('DeleteModel', 'RemoveField', 'RenameModel', 'RenameField'):
            issues.append(
                MigrationIssue(
                    migration=label,
                    severity='ERROR',
                    code=f'DESTRUCTIVE_{func_name.upper()}',
                    message=(
                        f'Operação {func_name} em {label} pode quebrar a versão ativa durante deploy '
                        f'Blue-Green/Rolling. Separe em fase Contract após drenagem e marque {SAFE_MARKER}.'
                    ),
                )
            )
        elif func_name == 'AddField':
            kw = {k.arg: k.value for k in node.keywords if k.arg}
            field_call = kw.get('field') or (node.args[2] if len(node.args) > 2 else None)
            if isinstance(field_call, ast.Call):
                f_kw = {k.arg: k.value for k in field_call.keywords if k.arg}
                null_node = f_kw.get('null')
                is_null = isinstance(null_node, ast.Constant) and null_node.value is True
                has_default = ('default' in f_kw) or ('db_default' in f_kw) or ('preserve_default' in f_kw)
                if not is_null and not has_default:
                    issues.append(
                        MigrationIssue(
                            migration=label,
                            severity='ERROR',
                            code='ADDFIELD_NOT_NULL_NO_DEFAULT',
                            message=(
                                f'AddField NOT NULL sem default/null=True em {label} causa falha nos '
                                'INSERTs da versão antiga durante transição sem downtime.'
                            ),
                        )
                    )
        elif func_name == 'AlterField':
            kw = {k.arg: k.value for k in node.keywords if k.arg}
            field_call = kw.get('field') or (node.args[2] if len(node.args) > 2 else None)
            if isinstance(field_call, ast.Call):
                f_kw = {k.arg: k.value for k in field_call.keywords if k.arg}
                null_node = f_kw.get('null')
                if isinstance(null_node, ast.Constant) and null_node.value is False:
                    issues.append(
                        MigrationIssue(
                            migration=label,
                            severity='ERROR',
                            code='ALTERFIELD_TIGHTEN_NOT_NULL',
                            message=(
                                f'AlterField para NOT NULL em {label} sem {SAFE_MARKER} pode bloquear '
                                'ou rejeitar gravações da versão anterior durante Rolling/Blue-Green.'
                            ),
                        )
                    )
    return issues


def inspect_migration_operations(ops: list[migrations.operations.base.Operation], label: str) -> list[MigrationIssue]:
    """Analisa operações em memória de uma migration Django."""
    issues: list[MigrationIssue] = []
    for op in ops:
        if isinstance(op, (migrations.DeleteModel, migrations.RemoveField, migrations.RenameModel, migrations.RenameField)):
            op_name = type(op).__name__
            issues.append(
                MigrationIssue(
                    migration=label,
                    severity='ERROR',
                    code=f'DESTRUCTIVE_{op_name.upper()}',
                    message=f'Operação {op_name} incompatível com coexistência de versões ({label}).',
                )
            )
        elif isinstance(op, migrations.AddField):
            field = op.field
            has_db_default = getattr(field, 'db_default', models_not_provided := object()) is not models_not_provided
            if not getattr(field, 'null', False) and not field.has_default() and not has_db_default:
                issues.append(
                    MigrationIssue(
                        migration=label,
                        severity='ERROR',
                        code='ADDFIELD_NOT_NULL_NO_DEFAULT',
                        message=f'AddField obrigatório sem default/null=True em {label}.',
                    )
                )
    return issues


class Command(BaseCommand):
    help = 'Verifica migrations contra regras Expand-and-Contract para deploy sem downtime.'

    def add_arguments(self, parser):
        parser.add_argument('--files', nargs='*', default=[], help='Arquivos específicos de migration para validar.')
        parser.add_argument('--git-base', type=str, default='', help='Ref git para validar migrations alteradas/criadas (ex: origin/main).')
        parser.add_argument('--warn-only', action='store_true', help='Não falha o comando mesmo se houver erros.')

    def handle(self, *args, **options):
        base_dir = Path(settings.BASE_DIR)
        files: list[Path] = [Path(f) for f in (options['files'] or [])]

        git_base = (options['git_base'] or '').strip()
        if git_base and not files:
            try:
                out = subprocess.check_output(
                    ['git', 'diff', '--name-only', '--diff-filter=AM', f'{git_base}...HEAD'],
                    cwd=str(base_dir),
                    text=True,
                )
                for line in out.splitlines():
                    norm = line.strip()
                    if '/migrations/' in norm and norm.endswith('.py') and not norm.endswith('__init__.py'):
                        files.append(base_dir / norm)
            except subprocess.SubprocessError:
                self.stdout.write(self.style.WARNING(f'Não foi possível comparar com {git_base}; verificando migrations locais pendentes.'))

        if not files:
            # Verifica migrations não aplicadas ou arquivos untracked/modificados no git local
            try:
                out = subprocess.check_output(
                    ['git', 'status', '--porcelain'],
                    cwd=str(base_dir),
                    text=True,
                )
                for line in out.splitlines():
                    path_str = line[3:].strip().split(' -> ')[-1]
                    if '/migrations/' in path_str and path_str.endswith('.py') and not path_str.endswith('__init__.py'):
                        files.append(base_dir / path_str)
            except subprocess.SubprocessError:
                pass

        all_issues: list[MigrationIssue] = []
        checked = 0
        for path in files:
            if not path.exists():
                continue
            checked += 1
            src = path.read_text(encoding='utf-8')
            rel = str(path.relative_to(base_dir)) if path.is_relative_to(base_dir) else str(path)
            all_issues.extend(inspect_migration_source(src, rel))

        errors = [i for i in all_issues if i.severity == 'ERROR']
        for issue in all_issues:
            self.stderr.write(self.style.ERROR(f'[{issue.code}] {issue.message}'))

        if errors and not options['warn_only']:
            raise CommandError(
                f'{len(errors)} violação(ões) Expand-and-Contract encontrada(s) em {checked} migration(s) analisada(s).'
            )
        self.stdout.write(self.style.SUCCESS(
            f'Expand-and-Contract OK: {checked} migration(s) analisada(s), {len(errors)} erro(s).'
        ))
