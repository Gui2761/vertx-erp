import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'tecnolmed.settings')
import django
django.setup()

from django.conf import settings
from django.urls import get_resolver, URLPattern, URLResolver
from django.template.loader import get_template
from django.template import Template, TemplateSyntaxError
from django.contrib import admin
from django.apps import apps
from pathlib import Path

def print_header(title):
    print("=" * 80)
    print(f" {title}")
    print("=" * 80)

def audit_templates():
    print_header("AUDITORIA 1: PARSING E SINTAXE DE TEMPLATES")
    template_dirs = [Path(settings.BASE_DIR) / 'templates']
    for app_config in apps.get_app_configs():
        if str(settings.BASE_DIR) in str(app_config.path):
            app_templates = Path(app_config.path) / 'templates'
            if app_templates.exists():
                template_dirs.append(app_templates)

    total_templates = 0
    errors = []

    for t_dir in template_dirs:
        for html_file in t_dir.rglob("*.html"):
            total_templates += 1
            rel_path = html_file.relative_to(settings.BASE_DIR)
            try:
                content = html_file.read_text(encoding='utf-8')
                # Testa se a sintaxe compila
                Template(content)
            except TemplateSyntaxError as e:
                errors.append(f"[ERRO DE SINTAXE] {rel_path}: {e}")
            except Exception as e:
                errors.append(f"[ERRO GERAL] {rel_path}: {e}")

    print(f"Templates verificados: {total_templates}")
    if errors:
        print(f"Falhas encontradas em templates ({len(errors)}):")
        for err in errors:
            print(f"  ❌ {err}")
    else:
        print("  ✅ Todos os templates compilam com sintaxe 100% válida!")
    return errors

def audit_urls_and_views():
    print_header("AUDITORIA 2: ROTAS URL E ASSINATURA DE VIEWS")
    resolver = get_resolver()
    url_count = 0
    errors = []

    def inspect_patterns(patterns, prefix=""):
        nonlocal url_count
        for item in patterns:
            if isinstance(item, URLResolver):
                inspect_patterns(item.url_patterns, prefix + str(item.pattern))
            elif isinstance(item, URLPattern):
                url_count += 1
                full_path = prefix + str(item.pattern)
                callback = item.callback
                if callback is None:
                    errors.append(f"[ROTA SEM VIEW] {full_path} (name={item.name})")
                    continue
                if not callable(callback):
                    errors.append(f"[VIEW NÃO INVOCÁVEL] {full_path} (name={item.name}): {callback}")
                    continue
                try:
                    sig = inspect.signature(callback)
                    # Verifica se o primeiro argumento aceita request
                    params = list(sig.parameters.keys())
                    if not params:
                        errors.append(f"[VIEW SEM ARGUMENTOS] {full_path} (name={item.name}): assinatura {sig}")
                except Exception as e:
                    # Alguns wrappers (decorators C ou functools parciais) podem não suportar signature
                    pass

    inspect_patterns(resolver.url_patterns)
    print(f"Rotas verificadas: {url_count}")
    if errors:
        print(f"Falhas encontradas em rotas ({len(errors)}):")
        for err in errors:
            print(f"  ❌ {err}")
    else:
        print("  ✅ Todas as rotas possuem views válidas e mapeadas!")
    return errors

def audit_django_admin():
    print_header("AUDITORIA 3: INTEGRIDADE DO DJANGO ADMIN (MODELADMIN)")
    admin_site = admin.site
    errors = []
    models_checked = 0

    for model, model_admin in admin_site._registry.items():
        models_checked += 1
        model_name = f"{model._meta.app_label}.{model.__name__}"
        opts = model._meta

        # Verifica list_display
        list_display = getattr(model_admin, 'list_display', ())
        for field_name in list_display:
            if field_name == '__str__':
                continue
            if hasattr(model_admin, field_name):
                continue
            if hasattr(model, field_name):
                continue
            try:
                opts.get_field(field_name)
            except Exception:
                errors.append(f"[ADMIN list_display INVÁLIDO] {model_name}: campo '{field_name}' não existe no modelo nem no ModelAdmin")

        # Verifica list_filter
        list_filter = getattr(model_admin, 'list_filter', ())
        for filter_item in list_filter:
            if callable(filter_item):
                continue
            if isinstance(filter_item, (tuple, list)):
                filter_name = filter_item[0]
            else:
                filter_name = filter_item
            # Lookups podem ter dunder
            base_field = filter_name.split('__')[0]
            try:
                opts.get_field(base_field)
            except Exception:
                errors.append(f"[ADMIN list_filter INVÁLIDO] {model_name}: campo base '{base_field}' de '{filter_name}' não existe")

        # Verifica search_fields
        search_fields = getattr(model_admin, 'search_fields', ())
        for search_field in search_fields:
            clean_field = search_field.lstrip('^=@')
            base_field = clean_field.split('__')[0]
            try:
                opts.get_field(base_field)
            except Exception:
                errors.append(f"[ADMIN search_fields INVÁLIDO] {model_name}: campo base '{base_field}' de '{search_field}' não existe")

    print(f"ModelAdmins verificados: {models_checked}")
    if errors:
        print(f"Falhas encontradas no Admin ({len(errors)}):")
        for err in errors:
            print(f"  ❌ {err}")
    else:
        print("  ✅ Todos os ModelAdmins estão perfeitamente sincronizados com seus modelos!")
    return errors

def audit_models_and_foreign_keys():
    print_header("AUDITORIA 4: INTEGRIDADE DE MODELOS E RELACIONAMENTOS")
    errors = []
    total_models = 0
    all_models = apps.get_models()

    for model in all_models:
        total_models += 1
        model_name = f"{model._meta.app_label}.{model.__name__}"
        for field in model._meta.get_fields():
            if field.is_relation and field.many_to_one:
                on_delete = getattr(field, 'on_delete', None) or getattr(field.remote_field, 'on_delete', None)
                if on_delete is None:
                    errors.append(f"[MODEL FK SEM ON_DELETE] {model_name}.{field.name}")
            # Verifica campos de data com auto_now e default conflitantes
            if getattr(field, 'auto_now', False) and getattr(field, 'auto_now_add', False):
                errors.append(f"[MODEL DATA CONFLITO] {model_name}.{field.name} possui auto_now e auto_now_add")

    print(f"Modelos verificados: {total_models}")
    if errors:
        print(f"Falhas encontradas em modelos ({len(errors)}):")
        for err in errors:
            print(f"  ❌ {err}")
    else:
        print("  ✅ Todos os modelos e relacionamentos estão íntegros!")
    return errors

def audit_static_references():
    print_header("AUDITORIA 5: ASSETS ESTÁTICOS REFERENCIADOS EM TEMPLATES")
    import re
    static_dirs = [Path(settings.BASE_DIR) / 'static']
    static_pattern = re.compile(r"""\{%\s*static\s+['"]([^'"]+)['"]\s*%\}""")
    errors = []
    references_checked = 0

    def file_exists_in_static(asset_path):
        for sdir in static_dirs:
            if (sdir / asset_path).exists():
                return True
        # Verifica nos apps do projeto
        for app_config in apps.get_app_configs():
            if str(settings.BASE_DIR) in str(app_config.path):
                app_static = Path(app_config.path) / 'static'
                if (app_static / asset_path).exists():
                    return True
        return False

    template_dirs = [Path(settings.BASE_DIR) / 'templates']
    for t_dir in template_dirs:
        for html_file in t_dir.rglob("*.html"):
            try:
                content = html_file.read_text(encoding='utf-8')
                matches = static_pattern.findall(content)
                for asset in matches:
                    references_checked += 1
                    # Ignora se tiver template tags dinâmicas dentro do nome do asset
                    if '{{' in asset or '{%' in asset:
                        continue
                    if not file_exists_in_static(asset):
                        rel_path = html_file.relative_to(settings.BASE_DIR)
                        errors.append(f"[STATIC NÃO ENCONTRADO] {rel_path} referencia '{asset}' inexistente no disco")
            except Exception:
                pass

    print(f"Referências estáticas analisadas: {references_checked}")
    if errors:
        print(f"Falhas encontradas em arquivos estáticos ({len(errors)}):")
        for err in errors[:20]:
            print(f"  ❌ {err}")
        if len(errors) > 20:
            print(f"  ... e mais {len(errors) - 20} arquivos.")
    else:
        print("  ✅ Todas as referências a arquivos estáticos existem no projeto!")
    return errors

if __name__ == '__main__':
    t_err = audit_templates()
    u_err = audit_urls_and_views()
    a_err = audit_django_admin()
    m_err = audit_models_and_foreign_keys()
    s_err = audit_static_references()

    total_issues = len(t_err) + len(u_err) + len(a_err) + len(m_err) + len(s_err)
    print_header("SUMÁRIO GERAL DA AUDITORIA DO VERTYX ERP")
    print(f"TOTAL DE INCONSISTÊNCIAS / PROBLEMAS DETECTADOS: {total_issues}")
    if total_issues > 0:
        sys.exit(1)
    else:
        print("🎉 PARABÉNS! NENHUM ERRO OU INCONSISTÊNCIA DETECTADO.")
        sys.exit(0)
