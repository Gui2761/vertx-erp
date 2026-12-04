from platform_core.access import has_erp_access, effective_role, require_erp

ROLES = {
    'estoque': ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'ESTOQUE', 'TECNICO'),
    'estoque_escrever': ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'ESTOQUE'),
    'compras': ('ADMIN', 'GESTOR', 'ESTOQUE', 'COMPRAS'),
    'orcamentos': ('ADMIN', 'GESTOR'),
    'contratos': ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA'),
    'planejamento': ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'TECNICO', 'PLANEJADOR', 'ATENDIMENTO'),
    'financeiro': ('ADMIN', 'GESTOR', 'FINANCEIRO', 'CONTABILIDADE'),
    'financeiro_escrever': ('ADMIN', 'GESTOR', 'FINANCEIRO'),
    'relatorios': ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'TECNICO', 'ESTOQUE', 'COMPRAS', 'FINANCEIRO', 'CONTABILIDADE'),
    'contrato_portal': ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'SECRETARIO_SAUDE', 'SUPERVISOR_CONTRATO', 'DIRETOR_HOSPITAL', 'GERENTE_UBS'),
    'contrato_dashboard': ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'SECRETARIO_SAUDE', 'SUPERVISOR_CONTRATO'),
    'contrato_supervisao': ('ADMIN', 'GESTOR', 'SUPERVISOR_CONTRATO'),
    'contrato_unidade_solicitar': ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'SUPERVISOR_CONTRATO', 'DIRETOR_HOSPITAL', 'GERENTE_UBS'),
    'contrato_escopo_gerenciar': ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'SUPERVISOR_CONTRATO'),
}


def allowed(user, permission):
    from platform_core.modules import has_capability, product_module_enabled, current_organization
    if not has_capability(user, permission, ROLES.get(permission, ())):
        return False
    if permission in {'financeiro', 'financeiro_escrever'}:
        org = current_organization()
        if org and not product_module_enabled(user, 'assistencia', 'financeiro_basico', org):
            return False
    return True


def require(user, permission):
    from platform_core.modules import require_capability
    return require_capability(user, permission, ROLES.get(permission,()))
