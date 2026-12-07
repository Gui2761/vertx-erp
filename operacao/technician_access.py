"""Operational scope for the existing technician experience and memberships."""
from django.core.exceptions import PermissionDenied
from django.db.models import Exists, OuterRef, Q
from platform_core.access import effective_role, has_erp_access
from platform_core.context import current_organization


def calls_for(user):
    from .models import Chamado
    from ordens.services import visiveis
    return Chamado.objects.filter(
        Q(tecnico__usuario=user, tecnico__ativo=True, ordem__isnull=True) |
        Q(ordem__in=visiveis(user))
    ).distinct()


def _created_ids_by_user(user, label_prefix):
    from platform_core.models import PlatformAudit
    org = current_organization()
    if not org or not getattr(user, 'is_authenticated', False):
        return set()
    prefix = f'{label_prefix}:'
    raw_records = PlatformAudit.objects.filter(
        organization=org,
        user=user,
        action='CADASTRO_SALVO',
        record__startswith=prefix,
    ).values_list('record', flat=True)
    result = set()
    for val in raw_records:
        suffix = str(val)[len(prefix):]
        if suffix.isdigit():
            result.add(int(suffix))
    return result


def _executor_contract_bindings(user, org=None):
    """Vínculos ativos do usuário como Técnico Executor em contratos ativos da organização."""
    from .contract_governance_models import VinculoUsuarioContrato

    org = org or current_organization()
    if not org or not getattr(user, 'is_authenticated', False):
        return []
    return list(
        VinculoUsuarioContrato.objects.filter(
            organization=org,
            usuario=user,
            ativo=True,
            papel='TECNICO',
            contrato__organization=org,
            contrato__cliente__organization=org,
        )
        .exclude(contrato__status__in=['SUSPENSO', 'ENCERRADO'])
        .select_related('contrato', 'contrato__cliente')
        .prefetch_related('unidades')
    )


def has_disabled_technician_profile(user, org=None) -> bool:
    """Retorna True se o usuário possui ficha Técnica explícita e exclusivamente desativada na organização."""
    from contas.models import Tecnico

    org = org or current_organization()
    if not org or not getattr(user, 'is_authenticated', False):
        return False
    return (
        Tecnico.objects.filter(organization=org, usuario=user, ativo=False).exists()
        and not Tecnico.objects.filter(organization=org, usuario=user, ativo=True).exists()
    )


def resolve_field_technician_profile(user, *, create_if_missing: bool = False):
    """Resolve ficha Tecnico ativa na org atual (opcionalmente provisiona quando já há escopo contratual válido)."""
    from contas.models import Tecnico

    org = current_organization()
    if not org or not getattr(user, 'is_authenticated', False) or not user.is_active or effective_role(user) != 'TECNICO':
        return None
    tech = Tecnico.objects.filter(organization=org, usuario=user, ativo=True).first()
    if tech:
        return tech
    if has_disabled_technician_profile(user, org=org):
        return None
    if not create_if_missing:
        return None
    return Tecnico.objects.create(
        organization=org,
        usuario=user,
        nome=(user.get_full_name() or user.username or 'Técnico')[:150],
        email=(user.email or '')[:254],
        telefone=(getattr(user, 'telefone', '') or '')[:20],
        ativo=True,
    )


def pode_cadastrar_cliente_em_campo(user):
    from platform_core.feature_flags import feature_enabled

    org = current_organization()
    return bool(
        org
        and effective_role(user) == 'TECNICO'
        and has_erp_access(user, org, code='assistencia')
        and not has_disabled_technician_profile(user)
        and feature_enabled('os_cliente_basico_tecnico', user=user, organization=org)
    )


def technician_scope(user):
    """Escopo estrito do técnico: clientes, contratos, unidades e equipamentos sob sua atuação."""
    empty = {'client_ids': set(), 'contract_ids': set(), 'unit_ids': set(), 'equipment_ids': set()}
    org = current_organization()
    if (
        not org
        or not getattr(user, 'is_authenticated', False)
        or not user.is_active
        or effective_role(user) != 'TECNICO'
        or not has_erp_access(user, org, code='assistencia')
    ):
        return empty

    from gestao.models import AgendaPreventiva, Contrato
    from ordens.services import visiveis
    from .models import PreventivaProgramada

    os_qs = visiveis(user, destinos=True)
    call_qs = calls_for(user)
    plan_qs = PreventivaProgramada.objects.filter(plano__ativo=True, cancelada=False).filter(
        Q(plano__tecnico__usuario=user) | Q(plano__equipe__usuario=user, plano__equipe__ativo=True)
    ).distinct()
    agenda_qs = AgendaPreventiva.objects.filter(cancelada=False, tecnico__usuario=user).exclude(
        contrato__status__in=['SUSPENSO', 'ENCERRADO']
    )
    bindings = _executor_contract_bindings(user, org=org)
    binding_contract_ids = {b.contrato_id for b in bindings}
    binding_client_ids = {b.contrato.cliente_id for b in bindings}

    contract_ids = (
        {cid for cid in os_qs.values_list('contrato_id', flat=True) if cid}
        | {cid for cid in call_qs.values_list('contrato_id', flat=True) if cid}
        | {cid for cid in plan_qs.values_list('plano__contrato_id', flat=True) if cid}
        | {cid for cid in agenda_qs.values_list('contrato_id', flat=True) if cid}
        | binding_contract_ids
    )
    client_ids = (
        {cid for cid in os_qs.values_list('cliente_id', flat=True) if cid}
        | {cid for cid in call_qs.values_list('cliente_id', flat=True) if cid}
        | {cid for cid in plan_qs.values_list('plano__cliente_id', flat=True) if cid}
        | {cid for cid in agenda_qs.values_list('contrato__cliente_id', flat=True) if cid}
        | set(Contrato.objects.filter(pk__in=contract_ids, organization=org).values_list('cliente_id', flat=True))
        | binding_client_ids
        | _created_ids_by_user(user, 'clientes.Cliente')
    )
    unit_ids = (
        {uid for uid in os_qs.values_list('unidade_id', flat=True) if uid}
        | {uid for uid in call_qs.values_list('unidade_id', flat=True) if uid}
        | {uid for uid in plan_qs.values_list('plano__unidade_id', flat=True) if uid}
        | {uid for uid in plan_qs.values_list('equipamento__unidade_id', flat=True) if uid}
        | {uid for uid in agenda_qs.values_list('equipamento__unidade_id', flat=True) if uid}
    )
    equipment_ids = (
        {eid for eid in os_qs.values_list('equipamento_id', flat=True) if eid}
        | {eid for eid in call_qs.values_list('equipamento_id', flat=True) if eid}
        | {eid for eid in plan_qs.values_list('equipamento_id', flat=True) if eid}
        | {eid for eid in agenda_qs.values_list('equipamento_id', flat=True) if eid}
    )
    return {
        'client_ids': client_ids,
        'contract_ids': contract_ids,
        'unit_ids': unit_ids,
        'equipment_ids': equipment_ids,
    }


def _contract_units_map(contract_ids):
    from gestao.models import ContratoUnidade

    units_map = {}
    if not contract_ids:
        return units_map
    for ctr_id, uid in ContratoUnidade.objects.filter(contrato_id__in=contract_ids).values_list('contrato_id', 'unidade_id'):
        units_map.setdefault(ctr_id, set()).add(uid)
    return units_map


def authorized_contract_unit_ids(user, contrato_id):
    """Retorna conjunto de IDs de unidades autorizadas para o contrato ou None quando sem restrição específica."""
    from gestao.models import ContratoUnidade

    org = current_organization()
    if not org:
        return set()
    contract_units = set(ContratoUnidade.objects.filter(contrato_id=int(contrato_id)).values_list('unidade_id', flat=True))
    bindings = [b for b in _executor_contract_bindings(user, org=org) if b.contrato_id == int(contrato_id)]
    if bindings:
        allowed = set()
        for b in bindings:
            if b.todas_unidades:
                if not contract_units:
                    return None
                allowed |= contract_units
            else:
                explicit = {u.pk for u in b.unidades.all() if u.ativo and u.cliente_id == b.contrato.cliente_id}
                allowed |= (explicit & contract_units) if contract_units else explicit
        return allowed
    return contract_units if contract_units else None


def authorized_units_queryset(user, cliente_id=None):
    from clientes.models import Unidade
    from gestao.models import Contrato

    qs = Unidade.objects.filter(ativo=True)
    if effective_role(user) != 'TECNICO':
        return qs.filter(cliente_id=cliente_id) if cliente_id else qs

    org = current_organization()
    scope = technician_scope(user)
    if not org or not scope['client_ids']:
        return qs.none()
    if cliente_id is not None:
        if int(cliente_id) not in scope['client_ids']:
            return qs.none()
        qs = qs.filter(cliente_id=int(cliente_id))
    else:
        qs = qs.filter(cliente_id__in=scope['client_ids'])

    bindings = _executor_contract_bindings(user, org=org)
    binding_contract_ids = {b.contrato_id for b in bindings}
    binding_client_ids = {b.contrato.cliente_id for b in bindings}
    contract_units_map = _contract_units_map(scope['contract_ids'])

    allowed_client_wide_ids = set()
    allowed_unit_ids = set(scope['unit_ids']) | _created_ids_by_user(user, 'clientes.Unidade')

    for b in bindings:
        c_units = contract_units_map.get(b.contrato_id, set())
        if b.todas_unidades:
            if c_units:
                allowed_unit_ids |= c_units
            else:
                allowed_client_wide_ids.add(b.contrato.cliente_id)
        else:
            explicit = {u.pk for u in b.unidades.all() if u.ativo and u.cliente_id == b.contrato.cliente_id}
            if explicit:
                allowed_unit_ids |= (explicit & c_units) if c_units else explicit

    non_binding_contracts = Contrato.objects.filter(
        pk__in=(scope['contract_ids'] - binding_contract_ids), organization=org
    )
    unrestricted_legacy_clients = set()
    restricted_legacy_clients = set()
    for ctr in non_binding_contracts:
        c_units = contract_units_map.get(ctr.pk, set())
        if c_units:
            restricted_legacy_clients.add(ctr.cliente_id)
            allowed_unit_ids |= c_units
        else:
            unrestricted_legacy_clients.add(ctr.cliente_id)

    for cli_id in scope['client_ids'] - binding_client_ids:
        if cli_id in unrestricted_legacy_clients or cli_id not in restricted_legacy_clients:
            allowed_client_wide_ids.add(cli_id)

    return qs.filter(
        Q(cliente_id__in=allowed_client_wide_ids) | Q(pk__in=allowed_unit_ids)
    ).distinct()


def authorized_equipments_queryset(user, *, cliente_id=None, unidade_id=None, include_unlinked=True):
    from equipamentos.models import Equipamento

    qs = Equipamento.objects.all()
    if cliente_id is not None:
        qs = qs.filter(cliente_id=int(cliente_id))
    if effective_role(user) != 'TECNICO':
        if unidade_id is not None:
            unit_filter = Q(unidade_id=int(unidade_id))
            if include_unlinked:
                unit_filter |= Q(unidade__isnull=True)
            qs = qs.filter(unit_filter)
        return qs

    scope = technician_scope(user)
    allowed_units = set(authorized_units_queryset(user, cliente_id=cliente_id).values_list('pk', flat=True))
    base_filter = Q(pk__in=scope['equipment_ids']) | Q(
        cliente_id__in=scope['client_ids'],
        unidade_id__in=allowed_units,
    )
    if include_unlinked:
        base_filter |= Q(cliente_id__in=scope['client_ids'], unidade__isnull=True)
    qs = qs.filter(base_filter)
    if unidade_id is not None:
        if int(unidade_id) not in allowed_units:
            return qs.none()
        unit_filter = Q(unidade_id=int(unidade_id))
        if include_unlinked:
            unit_filter |= Q(unidade__isnull=True)
        qs = qs.filter(unit_filter)
    return qs.distinct()


def autorizar_cliente_unidade_tecnico(user, *, cliente_id, unidade_id=None, contrato_id=None):
    """Valida no servidor se cliente, contrato e UBS pertencem ao escopo do técnico."""
    scope = technician_scope(user)
    if not cliente_id or int(cliente_id) not in scope['client_ids']:
        raise PermissionDenied('Cliente fora do escopo autorizado para este técnico.')
    if contrato_id:
        from gestao.models import Contrato
        if int(contrato_id) not in scope['contract_ids'] or not Contrato.objects.filter(
            pk=int(contrato_id), cliente_id=int(cliente_id)
        ).exists():
            raise PermissionDenied('Contrato fora do escopo autorizado para este técnico.')
    if unidade_id:
        if not authorized_units_queryset(user, cliente_id=int(cliente_id)).filter(pk=int(unidade_id)).exists():
            raise PermissionDenied('Unidade/UBS fora do escopo autorizado para este técnico.')
        if contrato_id:
            contract_allowed = authorized_contract_unit_ids(user, int(contrato_id))
            if contract_allowed is not None:
                allowed_with_created = contract_allowed | _created_ids_by_user(user, 'clientes.Unidade') | scope['unit_ids']
                if int(unidade_id) not in allowed_with_created:
                    raise PermissionDenied('Unidade/UBS não liberada neste contrato para o técnico.')


def scoped_records(user, queryset, field):
    if effective_role(user) != 'TECNICO':
        return queryset
    scope = technician_scope(user)
    if field == 'cliente':
        return queryset.filter(pk__in=scope['client_ids']).distinct()
    if field == 'unidade':
        return queryset.filter(pk__in=authorized_units_queryset(user).values('pk')).distinct()
    if field == 'equipamento':
        return queryset.filter(pk__in=authorized_equipments_queryset(user, include_unlinked=True).values('pk')).distinct()
    from ordens.services import visiveis
    return queryset.filter(
        Q(pk__in=visiveis(user).values(field + '_id')) |
        Q(pk__in=calls_for(user).values(field + '_id'))
    ).distinct()


def route_allowed(match):
    """Deny administrative routes even if a capability override is granted."""
    if match is None:
        return True  # Unknown URLs retain the normal 404 response.
    namespace, name = match.namespace, match.url_name
    if namespace == 'ordens':
        return True  # Each operation additionally authorizes its OS and actor.
    if namespace == 'platform_core':
        return name in {'home', 'select_organization'}
    if namespace == 'contas':
        return name in {'login', 'logout'}
    if namespace == 'core':
        return name == 'painel'  # Redirected before administrative queries.
    if namespace == 'clientes':
        return name in {'cliente_list', 'cliente_detail', 'unidade_create'}
    if namespace == 'equipamentos':
        return name in {'equipamento_list', 'equipamento_detail', 'equipamento_qr', 'equipamento_create', 'unidades_por_cliente'}
    if namespace == 'gestao':
        if name == 'relatorio':
            return match.kwargs.get('key') in {
                'os_periodo', 'os_status', 'os_tecnico', 'os_cliente',
                'preventivas_realizadas', 'pecas_utilizadas',
            }  # Existing exports are scoped by the authorized OS queryset.
        return name in {'movimentar', 'planejamento'}
    if namespace == 'operacao':
        if name == 'tecnico_deslocamento_ubs':
            return True
        return name in {
            'tecnico', 'mobile_qr', 'contract_activity', 'calendario', 'planning_detail',
            'chamado_lista', 'chamado_detalhe', 'conhecimento_lista', 'conhecimento_detalhe',
            'conhecimento_novo', 'conhecimento_editar',
            'plano_lista', 'plano_detalhe', 'documento_lista', 'documento_detalhe',
            'documento_novo', 'documento_arquivo', 'notificacoes', 'notificacao_lida',
            'realtime_stream', 'realtime_updates', 'push_config', 'push_subscribe', 'push_unsubscribe',
            'os_acao', 'os_necessidade', 'necessidades', 'ponto_home', 'ponto_mirror', 'ponto_overtime',
            'manifest', 'worker', 'technician_manifest', 'technician_worker',
        }
    return name in {'health', 'legacy_media'}
