"""Operational scope for the existing technician experience and memberships."""
from django.core.exceptions import PermissionDenied
from django.db.models import Exists, OuterRef, Q
from platform_core.access import effective_role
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


def technician_scope(user):
    """Escopo estrito do técnico: clientes, contratos, unidades e equipamentos sob sua atuação."""
    empty = {'client_ids': set(), 'contract_ids': set(), 'unit_ids': set(), 'equipment_ids': set()}
    if not getattr(user, 'is_authenticated', False) or not user.is_active or effective_role(user) != 'TECNICO':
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

    contract_ids = (
        {cid for cid in os_qs.values_list('contrato_id', flat=True) if cid}
        | {cid for cid in call_qs.values_list('contrato_id', flat=True) if cid}
        | {cid for cid in plan_qs.values_list('plano__contrato_id', flat=True) if cid}
        | {cid for cid in agenda_qs.values_list('contrato_id', flat=True) if cid}
    )
    client_ids = (
        {cid for cid in os_qs.values_list('cliente_id', flat=True) if cid}
        | {cid for cid in call_qs.values_list('cliente_id', flat=True) if cid}
        | {cid for cid in plan_qs.values_list('plano__cliente_id', flat=True) if cid}
        | {cid for cid in agenda_qs.values_list('contrato__cliente_id', flat=True) if cid}
        | set(Contrato.objects.filter(pk__in=contract_ids).values_list('cliente_id', flat=True))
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


def authorized_units_queryset(user, cliente_id=None):
    from clientes.models import Unidade
    from gestao.models import Contrato, ContratoUnidade

    qs = Unidade.objects.filter(ativo=True)
    if effective_role(user) != 'TECNICO':
        return qs.filter(cliente_id=cliente_id) if cliente_id else qs

    scope = technician_scope(user)
    if not scope['client_ids']:
        return qs.none()
    if cliente_id is not None:
        if int(cliente_id) not in scope['client_ids']:
            return qs.none()
        qs = qs.filter(cliente_id=int(cliente_id))
    else:
        qs = qs.filter(cliente_id__in=scope['client_ids'])

    created_unit_ids = _created_ids_by_user(user, 'clientes.Unidade')
    # Clientes cujo acesso decorre apenas de contratos que restringem unidades explícitas:
    restricted_clients = set(
        Contrato.objects.filter(pk__in=scope['contract_ids'], unidades__isnull=False)
        .values_list('cliente_id', flat=True)
    )
    unrestricted_contract_clients = set(
        Contrato.objects.filter(pk__in=scope['contract_ids'])
        .annotate(_has_units=Exists(ContratoUnidade.objects.filter(contrato_id=OuterRef('pk'))))
        .filter(_has_units=False)
        .values_list('cliente_id', flat=True)
    )
    # Se o cliente não está restrito exclusivamente por contrato com lista explícita, permite todas unidades ativas do cliente autorizado;
    # nos restritos, libera as unidades do contrato + unidades já em OS/chamados + unidades recém-cadastradas pelo próprio técnico.
    explicitly_restricted = restricted_clients - unrestricted_contract_clients
    contract_unit_ids = set(
        ContratoUnidade.objects.filter(contrato_id__in=scope['contract_ids']).values_list('unidade_id', flat=True)
    )
    return qs.filter(
        ~Q(cliente_id__in=explicitly_restricted)
        | Q(pk__in=scope['unit_ids'] | contract_unit_ids | created_unit_ids)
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
