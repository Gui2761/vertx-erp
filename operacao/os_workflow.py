"""Orquestração completa do fluxo de status das Ordens de Serviço (Web, PWA Técnico e Governança Contratual)."""
import base64
import hashlib
import json
import uuid
from decimal import Decimal
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.utils import timezone
from platform_core.access import effective_role, has_erp_access
from platform_core.context import current_organization
from ordens.models import (
    AtendimentoOS,
    CondicaoEquipamentoOS,
    Foto,
    HistoricoStatusOS,
    OrdemServico,
    STATUS_ENCERRADOS_OS,
    Status,
    StatusAtividadeTecnica,
    TermoEquipamentoOS,
)
from ordens.services import (
    auditar,
    autorizar as autorizar_os,
    gestor as eh_gestor_os,
    registrar_historico_status,
    salvar_transicao,
    sincronizar_condicao_equipamento,
    validar_pode_encerrar,
)
from ordens.storage import private_storage


ACTION_TO_STATUS = {
    'autorizar': Status.AUTORIZADA,
    'agendar': Status.AGENDADA,
    'deslocamento': Status.DESLOCAMENTO,
    'iniciar': Status.EXECUCAO,
    'retomar': Status.EXECUCAO,
    'aguardar_peca': Status.AG_PECA,
    'aguardar_autorizacao': Status.AG_APROVACAO,
    'aguardar_aprovacao': Status.AG_APROVACAO,
    'aguardar_cliente': Status.AG_CLIENTE,
    'retirar_equipamento': Status.EQ_RETIRADO,
    'enviar_bancada': Status.EM_BANCADA,
    'aguardar_devolucao': Status.AG_DEVOLUCAO,
    'concluir_atividade': Status.ATIVIDADE_CONCLUIDA,
    'devolver_equipamento': Status.EQ_DEVOLVIDO,
    'sem_reparo': Status.SEM_REPARO,
    'aprovar': Status.APROVADA,
    'faturar': Status.FATURADA,
    'cancelar': Status.CANCELADA,
}

ADMIN_ONLY_TARGET_STATUSES = {
    Status.AUTORIZADA,
    Status.AGENDADA,
    Status.APROVADA,
    Status.FATURADA,
    Status.CANCELADA,
}

STATUS_DEFAULT_ACTIVITY = {
    Status.ABERTA: StatusAtividadeTecnica.NAO_INICIADA,
    Status.AUTORIZADA: StatusAtividadeTecnica.NAO_INICIADA,
    Status.AGENDADA: StatusAtividadeTecnica.NAO_INICIADA,
    Status.DESLOCAMENTO: StatusAtividadeTecnica.EM_DESLOCAMENTO,
    Status.EXECUCAO: StatusAtividadeTecnica.EM_ATENDIMENTO,
    Status.AG_PECA: StatusAtividadeTecnica.PAUSADA,
    Status.AG_APROVACAO: StatusAtividadeTecnica.PAUSADA,
    Status.AG_CLIENTE: StatusAtividadeTecnica.PAUSADA,
    Status.EQ_RETIRADO: StatusAtividadeTecnica.PAUSADA,
    Status.EM_BANCADA: StatusAtividadeTecnica.EM_ATENDIMENTO,
    Status.AG_DEVOLUCAO: StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA,
    Status.ATIVIDADE_CONCLUIDA: StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA,
    Status.EQ_DEVOLVIDO: StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA,
    Status.SEM_REPARO: StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA,
    Status.AG_ACEITE_UNIDADE: StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA,
    Status.FINALIZADA: StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA,
    Status.APROVADA: StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA,
    Status.FATURADA: StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA,
    Status.CANCELADA: StatusAtividadeTecnica.CANCELADA,
}

TRANSITION_RULES = {
    Status.AUTORIZADA: {Status.ABERTA, Status.AGENDADA, Status.AG_APROVACAO},
    Status.AGENDADA: {Status.ABERTA, Status.AUTORIZADA},
    Status.DESLOCAMENTO: {
        Status.ABERTA, Status.AUTORIZADA, Status.AGENDADA,
        Status.AG_PECA, Status.AG_APROVACAO, Status.AG_CLIENTE, Status.ATIVIDADE_CONCLUIDA,
    },
    Status.EXECUCAO: {
        Status.ABERTA, Status.AUTORIZADA, Status.AGENDADA, Status.DESLOCAMENTO,
        Status.AG_PECA, Status.AG_APROVACAO, Status.AG_CLIENTE, Status.EQ_RETIRADO,
        Status.EM_BANCADA, Status.AG_DEVOLUCAO, Status.ATIVIDADE_CONCLUIDA,
        Status.EQ_DEVOLVIDO, Status.SEM_REPARO,
    },
    Status.AG_PECA: {
        Status.ABERTA, Status.AUTORIZADA, Status.AGENDADA, Status.DESLOCAMENTO,
        Status.EXECUCAO, Status.EQ_RETIRADO, Status.EM_BANCADA, Status.ATIVIDADE_CONCLUIDA,
    },
    Status.AG_APROVACAO: {
        Status.ABERTA, Status.AUTORIZADA, Status.AGENDADA, Status.DESLOCAMENTO,
        Status.EXECUCAO, Status.AG_PECA, Status.EQ_RETIRADO, Status.EM_BANCADA,
        Status.SEM_REPARO, Status.ATIVIDADE_CONCLUIDA,
    },
    Status.AG_CLIENTE: {
        Status.EXECUCAO, Status.DESLOCAMENTO, Status.AG_PECA, Status.AG_APROVACAO,
        Status.ATIVIDADE_CONCLUIDA,
    },
    Status.EQ_RETIRADO: {
        Status.ABERTA, Status.AUTORIZADA, Status.AGENDADA, Status.DESLOCAMENTO,
        Status.EXECUCAO, Status.AG_PECA, Status.AG_APROVACAO, Status.ATIVIDADE_CONCLUIDA,
    },
    Status.EM_BANCADA: {
        Status.EQ_RETIRADO, Status.EXECUCAO, Status.AG_PECA, Status.AG_APROVACAO,
        Status.ATIVIDADE_CONCLUIDA, Status.AG_DEVOLUCAO,
    },
    Status.AG_DEVOLUCAO: {
        Status.EQ_RETIRADO, Status.EM_BANCADA, Status.EXECUCAO,
        Status.AG_PECA, Status.AG_APROVACAO, Status.ATIVIDADE_CONCLUIDA, Status.SEM_REPARO,
    },
    Status.ATIVIDADE_CONCLUIDA: {
        Status.DESLOCAMENTO, Status.EXECUCAO, Status.AG_PECA, Status.AG_APROVACAO,
        Status.AG_CLIENTE, Status.EQ_RETIRADO, Status.EM_BANCADA, Status.AG_DEVOLUCAO,
        Status.EQ_DEVOLVIDO, Status.SEM_REPARO,
    },
    Status.EQ_DEVOLVIDO: {
        Status.EQ_RETIRADO, Status.EM_BANCADA, Status.AG_DEVOLUCAO, Status.AG_PECA,
        Status.AG_APROVACAO, Status.EXECUCAO, Status.ATIVIDADE_CONCLUIDA, Status.SEM_REPARO,
    },
    Status.SEM_REPARO: {
        Status.EXECUCAO, Status.EQ_RETIRADO, Status.EM_BANCADA, Status.AG_PECA,
        Status.AG_APROVACAO, Status.ATIVIDADE_CONCLUIDA, Status.AG_DEVOLUCAO, Status.EQ_DEVOLVIDO,
    },
    Status.APROVADA: {Status.FINALIZADA, Status.AG_ACEITE_UNIDADE},
    Status.FATURADA: {Status.APROVADA},
}

CONTRACT_NOTIFY_STATUSES = {
    Status.AUTORIZADA,
    Status.DESLOCAMENTO,
    Status.EXECUCAO,
    Status.AG_PECA,
    Status.AG_APROVACAO,
    Status.EQ_RETIRADO,
    Status.EM_BANCADA,
    Status.AG_DEVOLUCAO,
    Status.ATIVIDADE_CONCLUIDA,
    Status.EQ_DEVOLVIDO,
    Status.SEM_REPARO,
    Status.AG_ACEITE_UNIDADE,
    Status.FINALIZADA,
    Status.CANCELADA,
}


def _digest_json(data):
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
    ).hexdigest()


def _origem_por_usuario(user, origem=''):
    if origem in ('WEB', 'PWA_TECNICO', 'PORTAL_CONTRATO', 'SISTEMA'):
        return origem
    role = effective_role(user)
    if role == 'TECNICO':
        return 'PWA_TECNICO'
    if role in ('SECRETARIO_SAUDE', 'SUPERVISOR_CONTRATO', 'DIRETOR_HOSPITAL', 'GERENTE_UBS'):
        return 'PORTAL_CONTRATO'
    return 'WEB'


def _pode_autorizar_os_contratante(user, ordem):
    role = effective_role(user)
    if role not in ('SUPERVISOR_CONTRATO', 'DIRETOR_HOSPITAL', 'GERENTE_UBS', 'SECRETARIO_SAUDE'):
        return False
    if not ordem.contrato_id:
        return False
    from .contract_governance import scoped_orders
    return scoped_orders(user).filter(pk=ordem.pk).exists()


def _aplicar_efeitos_custodia_equipamento(ordem):
    """Sincroniza apenas flags seguras de custódia com Equipamento vinculado."""
    if not ordem.equipamento_id:
        return
    eq = ordem.equipamento
    changed = False
    if ordem.equipamento_retirado and not ordem.equipamento_devolvido:
        if eq.situacao_cadastro != 'MANUTENCAO':
            eq.situacao_cadastro = 'MANUTENCAO'
            changed = True
    elif ordem.status == Status.AG_PECA:
        if eq.situacao_cadastro != 'AG_PECA':
            eq.situacao_cadastro = 'AG_PECA'
            changed = True
    elif ordem.equipamento_devolvido or ordem.status in (Status.EQ_DEVOLVIDO, Status.FINALIZADA, Status.APROVADA):
        if eq.situacao_cadastro in ('MANUTENCAO', 'AG_PECA'):
            eq.situacao_cadastro = 'ATIVO'
            changed = True
    if ordem.condicao_equipamento in ('OK', 'RESTRICAO', 'INOPERANTE', 'DESATIVADO'):
        if eq.situacao_operacional != ordem.condicao_equipamento:
            eq.situacao_operacional = ordem.condicao_equipamento
            changed = True
    if changed:
        eq.save(update_fields=['situacao_cadastro', 'situacao_operacional'])


def notificar_mudanca_status_os(
    ordem,
    historico,
    actor=None,
    *,
    titulo=None,
    extra_msg='',
    event_type='os.status_alterado',
    include_stock=False,
):
    """Notifica gestores da assistência, técnicos atribuídos e stakeholders contratuais (sanitizado)."""
    from .notifications import deliver
    from .contract_governance import notificar_usuarios_contrato

    status_lbl = ordem.get_status_display()
    atividade_lbl = ordem.get_status_atividade_display()
    cond_lbl = ordem.condicao_equipamento_efetiva_display
    title = titulo or f'{ordem.numero} · {status_lbl}'
    parts = [
        f'{ordem.cliente} ({ordem.unidade or "Sem unidade"})',
        f'Atividade: {atividade_lbl}',
        f'Equipamento: {cond_lbl}',
    ]
    if extra_msg:
        parts.append(extra_msg)
    elif historico and historico.observacoes:
        parts.append(historico.observacoes[:120])
    msg = ' · '.join(p for p in parts if p)
    key_base = f'os-status:{ordem.pk}:{historico.pk if historico else ordem.revisao}'

    roles = ['ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'PLANEJADOR', 'ATENDIMENTO']
    if include_stock or ordem.status == Status.AG_PECA:
        roles.append('ESTOQUE')

    assigned_user = ordem.tecnico.usuario if ordem.tecnico_id and ordem.tecnico.usuario_id else None
    deliver(
        key_base,
        title[:180],
        msg,
        roles,
        f'/ordens/{ordem.pk}/',
        assigned=assigned_user,
        event_type=event_type,
        ordem_id=ordem.pk,
        contrato_id=ordem.contrato_id,
        unidade_id=ordem.unidade_id,
        priority=ordem.prioridade or 'NORMAL',
    )
    for auxiliary in ordem.auxiliares.filter(ativo=True, usuario__isnull=False):
        if assigned_user and auxiliary.usuario_id == assigned_user.pk:
            continue
        deliver(
            f'{key_base}:aux:{auxiliary.usuario_id}',
            title[:180],
            msg,
            [],
            f'/ordens/{ordem.pk}/',
            assigned=auxiliary.usuario,
            event_type=event_type,
            ordem_id=ordem.pk,
            contrato_id=ordem.contrato_id,
            unidade_id=ordem.unidade_id,
            priority=ordem.prioridade or 'NORMAL',
        )

    if ordem.contrato_id and ordem.status in CONTRACT_NOTIFY_STATUSES:
        call = getattr(ordem, 'chamado', None)
        if not call:
            from .models import Chamado
            call = Chamado.objects.filter(ordem_id=ordem.pk).first()
        portal_link = f'/contrato-portal/chamados/{call.pk}/' if call else '/contrato-portal/'
        contrato_msg = f'OS {ordem.numero} atualizada para "{status_lbl}" · Condição do equipamento: {cond_lbl}.'
        if ordem.previsao_atendimento and ordem.status == Status.AG_PECA:
            contrato_msg += f' Previsão de atendimento: {ordem.previsao_atendimento.strftime("%d/%m/%Y")}.'
        notificar_usuarios_contrato(
            ordem.contrato,
            chave=f'ctr-{key_base}',
            titulo=f'Atualização {ordem.numero} · {status_lbl}',
            mensagem=contrato_msg,
            link=portal_link,
            papeis_destino=('DIRETOR_HOSPITAL', 'GERENTE_UBS', 'SUPERVISOR_CONTRATO', 'SECRETARIO_SAUDE'),
            unidade_id=ordem.unidade_id,
            chamado_id=call.pk if call else None,
            ordem_id=ordem.pk,
            event_type=event_type,
            priority=ordem.prioridade or 'NORMAL',
        )


def _registrar_evento_contrato_se_houver(user, ordem, old_status, new_status, obs):
    if not ordem.contrato_id or not user:
        return
    from .contract_governance import _registrar_evento_contratual
    from .models import Chamado
    call = Chamado.objects.filter(ordem_id=ordem.pk).first()
    _registrar_evento_contratual(
        user,
        f'STATUS_{new_status}',
        chamado=call,
        ordem=ordem,
        status_anterior=old_status,
        status_posterior=new_status,
        observacao=obs or f'Alteração de status para {ordem.get_status_display()}.',
    )


def _obter_ou_criar_atendimento_ativo(ordem, user, *, tipo_visita='CAMPO', observacoes=''):
    active = (
        ordem.atendimentos.exclude(
            status_atividade__in=[StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA, StatusAtividadeTecnica.CANCELADA]
        )
        .order_by('-sequencia')
        .first()
    )
    if active:
        return active
    seq = (ordem.atendimentos.order_by('-sequencia').values_list('sequencia', flat=True).first() or 0) + 1
    return AtendimentoOS.objects.create(
        organization=ordem.organization,
        ordem=ordem,
        sequencia=seq,
        ciclo=ordem.ciclo,
        tecnico=ordem.tecnico,
        usuario_responsavel=user,
        tipo_visita=tipo_visita,
        status_atividade=StatusAtividadeTecnica.EM_ATENDIMENTO,
        condicao_equipamento_momento=ordem.condicao_equipamento,
        status_os_resultante=ordem.status,
        observacoes=observacoes,
    )


def _validate_authorization_for_transition(user, order, target, action=None):
    role = effective_role(user)
    if target == Status.AUTORIZADA and order.status in (Status.ABERTA, Status.AG_APROVACAO) and _pode_autorizar_os_contratante(user, order):
        return
    administrativo = target in ADMIN_ONLY_TARGET_STATUSES
    autorizar_os(user, order, administrativo=administrativo)
    if target in (Status.DESLOCAMENTO, Status.EXECUCAO, Status.AG_PECA, Status.AG_APROVACAO, Status.AG_CLIENTE, Status.EM_BANCADA, Status.ATIVIDADE_CONCLUIDA) or action in (
        'deslocamento', 'aguardar_peca', 'aguardar_autorizacao', 'aguardar_aprovacao', 'aguardar_cliente', 'retomar',
    ):
        from .contract_workday import link_order
        if role == 'TECNICO' or (order.tecnico_id and order.status == Status.EXECUCAO):
            link_order(user, order)


@transaction.atomic
def transicionar_status(
    user,
    pk,
    *,
    target_status=None,
    action=None,
    observacoes='',
    condicao_equipamento=None,
    status_atividade=None,
    origem='',
    possui_pendencia_reparo=None,
    previsao_atendimento=None,
    exigir_observacao=False,
    allow_term_bypass=False,
    exigir_justificativa_cancelamento=True,
    notificar=True,
):
    """Transiciona status da OS com separação entre OS, atividade técnica e condição do equipamento."""
    import gestao.models as g
    import gestao.services as gs
    import operacao.models as m

    order = OrdemServico.objects.select_for_update().get(pk=pk)
    target = target_status or ACTION_TO_STATUS.get(action or '')
    if not target or target not in Status.values:
        raise ValidationError('Status de destino inválido.')

    _validate_authorization_for_transition(user, order, target, action=action)

    old_status = order.status
    old_atividade = order.status_atividade
    old_cond = order.condicao_equipamento
    obs_clean = (observacoes or '').strip()

    if exigir_observacao and not obs_clean:
        raise ValidationError('Informe as observações desta alteração de status.')
    if old_status in STATUS_ENCERRADOS_OS and target != Status.ABERTA and old_status not in TRANSITION_RULES.get(target, ()):
        raise ValidationError('OS encerrada não aceita alteração de status; utilize a reabertura auditada.')

    if target == Status.CANCELADA:
        if old_status == Status.CANCELADA or (exigir_justificativa_cancelamento and not obs_clean):
            raise ValidationError('Cancelamento exige justificativa e OS não cancelada.')
        if m.DocumentoFiscal.objects.filter(ordem=order, status='AUTORIZADA').exists():
            raise ValidationError('Regularize a nota fiscal no provedor antes de cancelar.')
        from gestao.financial_origin import origin_query
        for entry in g.Lancamento.objects.select_for_update(of=('self',)).filter(origin_query(ordem=order)).order_by('pk'):
            if entry.status == 'LIQUIDADO' or entry.pagamentos.exists():
                raise ValidationError('OS tem recebimento; regularize o financeiro antes de cancelar.')
            if entry.status != 'CANCELADO':
                gs.cancelar_lancamento(user, entry.pk, obs_clean or 'Cancelamento de OS')
        from .stock import release
        for reservation in order.reservas_estoque.filter(status='ATIVA').order_by('peca_id', 'pk'):
            release(user, reservation.pk, obs_clean or 'Cancelamento de OS')
    elif target == old_status:
        if not obs_clean and not condicao_equipamento and not status_atividade:
            raise ValidationError('Informe uma alteração ou observação para registrar no histórico.')
    else:
        allowed_sources = TRANSITION_RULES.get(target)
        if allowed_sources is not None and old_status not in allowed_sources:
            raise ValidationError(f'Transição de "{order.get_status_display()}" para "{dict(Status.choices)[target]}" não permitida.')
        if target == Status.AGENDADA and not order.agendada_para:
            raise ValidationError('Informe a data/hora agendada ao editar a OS.')
        if target == Status.FATURADA and not order.lancamentos.exists() and not g.Orcamento.objects.filter(ordem_convertida=order, lancamentos__isnull=False).exists():
            raise ValidationError('OS sem conta a receber não pode ser faturada.')
        if target == Status.EQ_RETIRADO and not allow_term_bypass and not order.termos_equipamento.filter(tipo='RETIRADA').exists():
            raise ValidationError('Na retirada do equipamento, emita o Termo de Retirada em PDF assinado pelo responsável da unidade.')
        if target == Status.EQ_DEVOLVIDO and not allow_term_bypass and not order.termos_equipamento.filter(tipo='ENTREGA').exists():
            raise ValidationError('Na devolução do equipamento, emita o Termo de Entrega assinado pelo responsável da unidade.')
        if target == Status.FINALIZADA:
            validar_pode_encerrar(order)
            raise ValidationError('Use a conferência com assinatura do responsável para concluir definitivamente a OS.')
        if target == Status.SEM_REPARO and len(obs_clean) < 3:
            raise ValidationError('Informe o laudo/observação justificando a impossibilidade de reparo.')

    new_atividade = status_atividade or STATUS_DEFAULT_ACTIVITY.get(target, order.status_atividade)
    new_cond = condicao_equipamento or order.condicao_equipamento
    if target == Status.SEM_REPARO and not new_cond:
        new_cond = CondicaoEquipamentoOS.INOPERANTE

    # Atualiza custódia sem perder rastreabilidade em transições intermediárias (ex.: bancada -> aguardar peças).
    if target == Status.EQ_RETIRADO:
        order.equipamento_retirado = True
        order.equipamento_devolvido = False
        order.aguardando_devolucao = False
    elif target == Status.EM_BANCADA:
        order.equipamento_retirado = True
        order.em_manutencao_bancada = True
        order.equipamento_devolvido = False
        order.aguardando_devolucao = False
    elif target == Status.AG_DEVOLUCAO:
        order.em_manutencao_bancada = False
        order.aguardando_devolucao = True
    elif target == Status.EQ_DEVOLVIDO:
        order.equipamento_retirado = False
        order.em_manutencao_bancada = False
        order.aguardando_devolucao = False
        order.equipamento_devolvido = True
    elif target == Status.SEM_REPARO:
        order.em_manutencao_bancada = False
        if order.equipamento_retirado and not order.equipamento_devolvido:
            order.aguardando_devolucao = True

    if possui_pendencia_reparo is not None:
        order.possui_pendencia_reparo = bool(possui_pendencia_reparo)
    if previsao_atendimento is not None:
        order.previsao_atendimento = previsao_atendimento

    order.status = target
    order.status_atividade = new_atividade
    order.condicao_equipamento = new_cond
    order.revisao += 1
    salvar_transicao(order)

    _aplicar_efeitos_custodia_equipamento(order)

    active_visit = None
    if target == Status.EXECUCAO:
        from .field_travel import vincular_destino
        vincular_destino(user, order, iniciar_atendimento=True)
    if target in (Status.DESLOCAMENTO, Status.EXECUCAO, Status.EM_BANCADA):
        visit_type = 'DESLOCAMENTO' if target == Status.DESLOCAMENTO else ('BANCADA' if target == Status.EM_BANCADA else 'CAMPO')
        active_visit = _obter_ou_criar_atendimento_ativo(order, user, tipo_visita=visit_type, observacoes=obs_clean)
        active_visit.status_atividade = new_atividade
        active_visit.condicao_equipamento_momento = new_cond
        active_visit.status_os_resultante = target
        active_visit.save(update_fields=['status_atividade', 'condicao_equipamento_momento', 'status_os_resultante'])
    elif target == Status.ATIVIDADE_CONCLUIDA or new_atividade == StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA:
        active_visit = order.atendimentos.exclude(
            status_atividade__in=[StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA, StatusAtividadeTecnica.CANCELADA]
        ).order_by('-sequencia').first()
        if active_visit:
            active_visit.status_atividade = StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA
            active_visit.concluido_em = active_visit.concluido_em or timezone.now()
            active_visit.condicao_equipamento_momento = new_cond
            active_visit.status_os_resultante = target
            if obs_clean and not active_visit.observacoes:
                active_visit.observacoes = obs_clean
            active_visit.save()

    resolved_origin = _origem_por_usuario(user, origem)
    hist = registrar_historico_status(
        order,
        user,
        status_os_anterior=old_status,
        status_os_novo=target,
        status_atividade_anterior=old_atividade,
        status_atividade_novo=new_atividade,
        condicao_equipamento_anterior=old_cond,
        condicao_equipamento_novo=new_cond,
        origem=resolved_origin,
        observacoes=obs_clean or f'Status atualizado para {order.get_status_display()}.',
        atendimento=active_visit,
    )
    auditar(
        order,
        user,
        'STATUS_' + target,
        {
            'status': {'anterior': old_status, 'posterior': target},
            'status_atividade': {'anterior': old_atividade, 'posterior': new_atividade},
            'condicao_equipamento': {'anterior': old_cond, 'posterior': new_cond},
        },
        obs_clean,
    )
    _registrar_evento_contrato_se_houver(user, order, old_status, target, obs_clean)
    if notificar:
        notificar_mudanca_status_os(order, hist, actor=user)
    return order


@transaction.atomic
def iniciar_nova_visita(
    user,
    pk,
    *,
    tipo_visita='RETORNO',
    tecnico_id=None,
    condicao_equipamento='',
    observacoes='',
    origem='',
    geo=None,
):
    """Regra 6: inicia um novo atendimento/visita dentro da mesma OS preservando histórico anterior."""
    order = OrdemServico.objects.select_for_update().get(pk=pk)
    autorizar_os(user, order)
    if order.status in STATUS_ENCERRADOS_OS:
        raise ValidationError('OS encerrada não aceita novas visitas; reabra a OS antes.')
    obs_clean = (observacoes or '').strip()
    if len(obs_clean) < 3:
        raise ValidationError('Descreva o objetivo do novo atendimento / visita.')

    if tecnico_id and eh_gestor_os(user):
        from contas.models import Tecnico
        tech = Tecnico.objects.get(pk=tecnico_id, ativo=True)
        order.tecnico = tech
    if not order.tecnico_id and tipo_visita != 'BANCADA':
        raise ValidationError('Atribua um técnico antes de iniciar nova visita.')

    from .contract_workday import link_order
    if effective_role(user) == 'TECNICO':
        link_order(user, order)

    if tipo_visita not in ('DESLOCAMENTO', 'BANCADA'):
        from .field_travel import vincular_destino
        vincular_destino(user, order, iniciar_atendimento=True)

    # Encerra eventual visita aberta anterior como atividade concluída sem perder os dados.
    now = timezone.now()
    for prev in order.atendimentos.exclude(status_atividade__in=[StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA, StatusAtividadeTecnica.CANCELADA]):
        prev.status_atividade = StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA
        prev.concluido_em = prev.concluido_em or now
        prev.save(update_fields=['status_atividade', 'concluido_em'])

    old_status = order.status
    old_atividade = order.status_atividade
    old_cond = order.condicao_equipamento
    if tipo_visita == 'DESLOCAMENTO':
        target_status = Status.DESLOCAMENTO
        target_atividade = StatusAtividadeTecnica.EM_DESLOCAMENTO
    elif tipo_visita == 'BANCADA':
        target_status = Status.EM_BANCADA
        target_atividade = StatusAtividadeTecnica.EM_ATENDIMENTO
        order.equipamento_retirado = True
        order.em_manutencao_bancada = True
        order.equipamento_devolvido = False
        order.aguardando_devolucao = False
    else:
        target_status = Status.EXECUCAO
        target_atividade = StatusAtividadeTecnica.EM_ATENDIMENTO

    if not order.inicio:
        order.inicio = now
    if condicao_equipamento:
        order.condicao_equipamento = condicao_equipamento
    order.status = target_status
    order.status_atividade = target_atividade
    order.revisao += 1
    salvar_transicao(order)
    _aplicar_efeitos_custodia_equipamento(order)

    seq = (order.atendimentos.order_by('-sequencia').values_list('sequencia', flat=True).first() or 0) + 1
    geo = geo or {}
    visita = AtendimentoOS.objects.create(
        organization=order.organization,
        ordem=order,
        sequencia=seq,
        ciclo=order.ciclo,
        tecnico=order.tecnico,
        usuario_responsavel=user,
        tipo_visita=tipo_visita,
        status_atividade=target_atividade,
        condicao_equipamento_momento=order.condicao_equipamento,
        status_os_resultante=target_status,
        iniciado_em=now,
        observacoes=obs_clean,
        geo_resultado=geo.get('resultado', ''),
        latitude=geo.get('latitude'),
        longitude=geo.get('longitude'),
        precisao=geo.get('precisao'),
    )
    hist = registrar_historico_status(
        order,
        user,
        status_os_anterior=old_status,
        status_os_novo=target_status,
        status_atividade_anterior=old_atividade,
        status_atividade_novo=target_atividade,
        condicao_equipamento_anterior=old_cond,
        condicao_equipamento_novo=order.condicao_equipamento,
        origem=_origem_por_usuario(user, origem),
        observacoes=f'Visita #{seq} ({visita.get_tipo_visita_display()}): {obs_clean}',
        atendimento=visita,
    )
    auditar(
        order,
        user,
        'VISITA_INICIADA',
        {'visita': seq, 'tipo_visita': tipo_visita, 'status': {'anterior': old_status, 'posterior': target_status}},
        obs_clean,
    )
    _registrar_evento_contrato_se_houver(user, order, old_status, target_status, obs_clean)
    notificar_mudanca_status_os(order, hist, actor=user, titulo=f'{order.numero} · Visita #{seq} iniciada')
    return visita


@transaction.atomic
def concluir_atividade_tecnica(
    user,
    pk,
    *,
    condicao_equipamento,
    status_os_destino=Status.ATIVIDADE_CONCLUIDA,
    possui_pendencia_reparo=False,
    diagnostico='',
    servico_executado='',
    pendencias='',
    deslocamento_km=None,
    observacoes='',
    origem='',
):
    """Regra 5 & 7: conclui a atividade do técnico sem encerrar definitivamente a OS."""
    order = OrdemServico.objects.select_for_update().get(pk=pk)
    autorizar_os(user, order)
    if order.status in STATUS_ENCERRADOS_OS:
        raise ValidationError('OS já está encerrada.')
    obs_clean = (observacoes or '').strip()
    if len(obs_clean) < 3:
        raise ValidationError('Informe as observações para registrar a conclusão da atividade.')

    if status_os_destino in STATUS_ENCERRADOS_OS:
        raise ValidationError('A conclusão da atividade técnica mantém a OS aberta; use a conferência com assinatura final quando não houver pendências.')

    # Regra 7: preserva bloqueios físicos/peças se o destino informado tentar ignorá-los.
    tem_peca_aberta = order.necessidades_pecas.filter(resolvida_em__isnull=True).exists()
    target = status_os_destino or Status.ATIVIDADE_CONCLUIDA
    if order.equipamento_retirado and not order.equipamento_devolvido and target == Status.ATIVIDADE_CONCLUIDA:
        target = Status.AG_DEVOLUCAO if not (order.em_manutencao_bancada or tem_peca_aberta) else (Status.AG_PECA if tem_peca_aberta else order.status)
    elif tem_peca_aberta and target == Status.ATIVIDADE_CONCLUIDA:
        target = Status.AG_PECA

    old_status = order.status
    old_atividade = order.status_atividade
    old_cond = order.condicao_equipamento

    now = timezone.now()
    visita = _obter_ou_criar_atendimento_ativo(order, user, tipo_visita='BANCADA' if order.em_manutencao_bancada else 'CAMPO')
    visita.status_atividade = StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA
    visita.concluido_em = now
    visita.condicao_equipamento_momento = condicao_equipamento
    visita.status_os_resultante = target
    visita.diagnostico_visita = (diagnostico or '').strip()
    visita.servico_executado_visita = (servico_executado or '').strip()
    visita.pendencias_identificadas = (pendencias or '').strip()
    visita.resumo_atividade = (servico_executado or '').strip()
    visita.observacoes = obs_clean
    visita.manter_os_aberta = True
    if deslocamento_km is not None:
        visita.deslocamento_km = Decimal(deslocamento_km)
        order.deslocamento_km = (order.deslocamento_km or Decimal('0')) + Decimal(deslocamento_km)
    visita.save()

    if diagnostico and not order.diagnostico:
        order.diagnostico = diagnostico.strip()
    if servico_executado:
        if order.servico_executado:
            if servico_executado.strip() not in order.servico_executado:
                order.servico_executado = f'{order.servico_executado}\n[Visita #{visita.sequencia}] {servico_executado.strip()}'
        else:
            order.servico_executado = servico_executado.strip()
    if pendencias:
        if order.pendencias_tecnicas:
            if pendencias.strip() not in order.pendencias_tecnicas:
                order.pendencias_tecnicas = f'{order.pendencias_tecnicas}\n[Visita #{visita.sequencia}] {pendencias.strip()}'
        else:
            order.pendencias_tecnicas = pendencias.strip()

    order.status = target
    order.status_atividade = StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA
    order.condicao_equipamento = condicao_equipamento
    order.possui_pendencia_reparo = bool(possui_pendencia_reparo or target in (Status.AG_PECA, Status.AG_APROVACAO, Status.EM_BANCADA, Status.EQ_RETIRADO, Status.AG_DEVOLUCAO))
    if target == Status.AG_DEVOLUCAO:
        order.aguardando_devolucao = True
        order.em_manutencao_bancada = False
    elif target == Status.EM_BANCADA:
        order.em_manutencao_bancada = True
    elif target == Status.SEM_REPARO and order.equipamento_retirado and not order.equipamento_devolvido:
        order.aguardando_devolucao = True

    order.revisao += 1
    salvar_transicao(order)
    _aplicar_efeitos_custodia_equipamento(order)

    hist = registrar_historico_status(
        order,
        user,
        status_os_anterior=old_status,
        status_os_novo=target,
        status_atividade_anterior=old_atividade,
        status_atividade_novo=StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA,
        condicao_equipamento_anterior=old_cond,
        condicao_equipamento_novo=condicao_equipamento,
        origem=_origem_por_usuario(user, origem),
        observacoes=f'Atividade técnica concluída (Visita #{visita.sequencia}; OS permanece em "{order.get_status_display()}"): {obs_clean}',
        atendimento=visita,
    )
    auditar(
        order,
        user,
        'ATIVIDADE_CONCLUIDA',
        {
            'visita': visita.sequencia,
            'status': {'anterior': old_status, 'posterior': target},
            'status_atividade': {'anterior': old_atividade, 'posterior': StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA},
            'condicao_equipamento': {'anterior': old_cond, 'posterior': condicao_equipamento},
        },
        obs_clean,
    )
    _registrar_evento_contrato_se_houver(user, order, old_status, target, obs_clean)
    notificar_mudanca_status_os(order, hist, actor=user, titulo=f'{order.numero} · Atividade técnica concluída ({order.get_status_display()})')
    return visita


@transaction.atomic
def emitir_termo_equipamento(user, pk, tipo, cleaned_data, *, origem=''):
    """Regras 2 & 3: gera Termo de Retirada ou Termo de Entrega/Devolução assinado em PDF e atualiza custódia."""
    if tipo not in ('RETIRADA', 'ENTREGA'):
        raise ValidationError('Tipo de termo inválido.')
    order = OrdemServico.objects.select_for_update().get(pk=pk)
    autorizar_os(user, order)
    if effective_role(user) == 'TECNICO':
        from .contract_workday import link_order
        link_order(user, order)
    if order.status in STATUS_ENCERRADOS_OS:
        raise ValidationError('OS encerrada não permite emitir termos de custódia.')

    # Salva eventual nova foto anexada diretamente no ato da retirada/devolução.
    fotos_ids = [int(fid) for fid in cleaned_data.get('fotos_selecionadas', []) if str(fid).isdigit()]
    nova_foto = cleaned_data.get('nova_foto')
    if nova_foto:
        from platform_core.saas_services import verificar_limite
        verificar_limite(order.organization, 'armazenamento_mb', incremento=nova_foto.size)
        raw_foto = nova_foto.read()
        nova_foto.seek(0)
        cat_foto = 'ANTES' if tipo == 'RETIRADA' else 'DEPOIS'
        foto_obj = Foto.objects.create(
            ordem=order,
            usuario=user,
            arquivo=nova_foto,
            descricao=(cleaned_data.get('nova_foto_descricao') or ('Registro na retirada do equipamento' if tipo == 'RETIRADA' else 'Registro na devolução do equipamento')).strip(),
            categoria=cat_foto,
            sha256=hashlib.sha256(raw_foto).hexdigest(),
        )
        fotos_ids.append(foto_obj.pk)

    fotos_qs = list(order.fotos.filter(pk__in=fotos_ids).order_by('pk'))
    fotos_snapshot = [
        {
            'id': f.pk,
            'descricao': f.descricao,
            'categoria': f.get_categoria_display() if f.categoria else 'Geral',
            'sha256': f.sha256,
            'data': timezone.localtime(f.criado_em).isoformat(),
        }
        for f in fotos_qs
    ]

    sig_resp = cleaned_data['assinatura_responsavel']
    if ',' in sig_resp:
        sig_resp = sig_resp.split(',', 1)[1]
    sig_tec = cleaned_data.get('assinatura_tecnico', '') or ''
    if ',' in sig_tec:
        sig_tec = sig_tec.split(',', 1)[1]
    from .contract_workday import config
    cfg = config(order)
    if cfg and cfg.exigir_inicio and not sig_tec:
        raise ValidationError('Este contrato exige também a assinatura do técnico no termo de equipamento.')

    retirada_origem = None
    if tipo == 'ENTREGA':
        retirada_origem = order.termos_equipamento.filter(tipo='RETIRADA').order_by('-pk').first()

    seq_termo = order.termos_equipamento.count() + 1
    prefixo = 'RET' if tipo == 'RETIRADA' else 'ENT'
    numero_termo = f'{prefixo}-{order.numero}-{seq_termo:02d}'
    now = timezone.now()
    cond_eq = cleaned_data.get('condicao_equipamento') or order.condicao_equipamento
    unidade_obj = order.unidade
    local_txt = f'{unidade_obj.endereco}, {unidade_obj.cidade}/{unidade_obj.uf}' if unidade_obj and unidade_obj.cidade else (order.cliente.cidade or '-')

    snapshot_dados = {
        'organization': {
            'id': str(order.organization.public_id),
            'nome': order.organization.display_name,
            'razao_social': order.organization.razao_social,
            'cnpj': order.organization.cnpj_formatado,
            'email': order.organization.email,
            'telefone': order.organization.telefone,
            'logo_key': order.organization.logo_key,
        },
        'numero_termo': numero_termo,
        'tipo': tipo,
        'ordem_id': order.pk,
        'ordem_numero': order.numero,
        'emitido_em': timezone.localtime(now).isoformat(),
        'cliente': str(order.cliente),
        'unidade': str(order.unidade) if order.unidade else 'Sem unidade vinculada',
        'contrato': order.contrato.numero if order.contrato_id else '',
        'local': local_txt,
        'tecnico': order.tecnico.nome if order.tecnico_id else str(user),
        'usuario_registro': str(user),
        'equipamento_nome': cleaned_data['equipamento_nome'],
        'patrimonio': cleaned_data.get('patrimonio', ''),
        'numero_serie': cleaned_data.get('numero_serie', ''),
        'marca_modelo': cleaned_data.get('marca_modelo', ''),
        'acessorios': cleaned_data.get('acessorios', ''),
        'estado_geral': cleaned_data.get('estado_geral', 'BOM'),
        'estado_geral_display': dict(TermoEquipamentoOS.ESTADOS_GERAIS).get(cleaned_data.get('estado_geral', 'BOM'), 'Bom'),
        'estado_conservacao': cleaned_data['estado_conservacao'],
        'condicao_equipamento': cond_eq,
        'condicao_equipamento_display': dict(CondicaoEquipamentoOS.choices).get(cond_eq, 'Não avaliada'),
        'destino_manutencao': cleaned_data.get('destino_manutencao', ''),
        'motivo_ou_observacoes': cleaned_data.get('motivo_ou_observacoes', ''),
        'fotos': fotos_snapshot,
        'responsavel_nome': cleaned_data['responsavel_nome'],
        'responsavel_cargo': cleaned_data.get('responsavel_cargo', ''),
        'responsavel_documento': cleaned_data.get('responsavel_documento', ''),
        'termo_retirada_numero': retirada_origem.numero_termo if retirada_origem else '',
        'termo_retirada_acessorios': retirada_origem.acessorios if retirada_origem else '',
    }
    snap_hash = _digest_json(snapshot_dados)

    active_visit = _obter_ou_criar_atendimento_ativo(
        order,
        user,
        tipo_visita='RETIRADA' if tipo == 'RETIRADA' else 'DEVOLUCAO',
        observacoes=cleaned_data.get('motivo_ou_observacoes', ''),
    )

    termo = TermoEquipamentoOS(
        ordem=order,
        atendimento=active_visit,
        termo_retirada_origem=retirada_origem,
        tipo=tipo,
        codigo_termo=uuid.uuid4(),
        numero_termo=numero_termo,
        emitido_em=now,
        usuario_registro=user,
        tecnico=order.tecnico,
        equipamento=order.equipamento,
        equipamento_nome=cleaned_data['equipamento_nome'],
        patrimonio=cleaned_data.get('patrimonio', ''),
        numero_serie=cleaned_data.get('numero_serie', ''),
        marca_modelo=cleaned_data.get('marca_modelo', ''),
        acessorios=cleaned_data.get('acessorios', ''),
        estado_geral=cleaned_data.get('estado_geral', 'BOM'),
        estado_conservacao=cleaned_data['estado_conservacao'],
        condicao_equipamento=cond_eq,
        destino_manutencao=cleaned_data.get('destino_manutencao', ''),
        motivo_ou_observacoes=cleaned_data.get('motivo_ou_observacoes', ''),
        fotos_ids=[f.pk for f in fotos_qs],
        responsavel_nome=cleaned_data['responsavel_nome'],
        responsavel_cargo=cleaned_data.get('responsavel_cargo', ''),
        responsavel_documento=cleaned_data.get('responsavel_documento', ''),
        assinatura_responsavel=sig_resp,
        assinatura_responsavel_sha256=hashlib.sha256(base64.b64decode(sig_resp)).hexdigest(),
        assinatura_tecnico=sig_tec,
        assinatura_tecnico_sha256=hashlib.sha256(base64.b64decode(sig_tec)).hexdigest() if sig_tec else '',
        snapshot_dados=snapshot_dados,
        snapshot_sha256=snap_hash,
    )

    from ordens.termo_pdf import render_termo_bytes
    from platform_core.uploads import UploadsDisabled
    pdf_bytes = render_termo_bytes(termo)
    pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()
    termo.pdf_sha256 = pdf_hash
    saved_key = None
    try:
        saved_key = private_storage.save(
            f'organizations/{order.organization.public_id}/assistencia/ordens/{order.codigo}/termos/{termo.codigo_termo}.pdf',
            ContentFile(pdf_bytes),
        )
        termo.arquivo_pdf.name = saved_key
    except UploadsDisabled:
        saved_key = None

    try:
        termo.save()
    except Exception:
        if saved_key:
            private_storage.delete(saved_key)
        raise

    target_status = Status.EQ_RETIRADO if tipo == 'RETIRADA' else Status.EQ_DEVOLVIDO
    concluir_visita = bool(cleaned_data.get('concluir_atividade_apos_termo', True))
    target_atividade = StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA if concluir_visita else StatusAtividadeTecnica.PAUSADA

    old_status = order.status
    old_atividade = order.status_atividade
    old_cond = order.condicao_equipamento

    if tipo == 'RETIRADA':
        order.equipamento_retirado = True
        order.equipamento_devolvido = False
        order.aguardando_devolucao = False
        order.possui_pendencia_reparo = True
    else:
        order.equipamento_retirado = False
        order.em_manutencao_bancada = False
        order.aguardando_devolucao = False
        order.equipamento_devolvido = True
        if not order.necessidades_pecas.filter(resolvida_em__isnull=True).exists() and not order.status == Status.SEM_REPARO:
            order.possui_pendencia_reparo = False

    order.status = target_status
    order.status_atividade = target_atividade
    if cond_eq:
        order.condicao_equipamento = cond_eq
    order.revisao += 1
    salvar_transicao(order)
    _aplicar_efeitos_custodia_equipamento(order)

    if concluir_visita:
        active_visit.status_atividade = StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA
        active_visit.concluido_em = now
        active_visit.condicao_equipamento_momento = cond_eq
        active_visit.status_os_resultante = target_status
        active_visit.resumo_atividade = f'{termo.get_tipo_display()} emitido ({termo.numero_termo}).'
        active_visit.save()

    obs_termo = f'{termo.numero_termo} assinado por {termo.responsavel_nome}. {termo.motivo_ou_observacoes}'.strip()
    hist = registrar_historico_status(
        order,
        user,
        status_os_anterior=old_status,
        status_os_novo=target_status,
        status_atividade_anterior=old_atividade,
        status_atividade_novo=target_atividade,
        condicao_equipamento_anterior=old_cond,
        condicao_equipamento_novo=order.condicao_equipamento,
        origem=_origem_por_usuario(user, origem),
        observacoes=obs_termo,
        atendimento=active_visit,
        dados_extras={'termo_id': termo.pk, 'numero_termo': termo.numero_termo, 'tipo': termo.tipo},
    )
    auditar(
        order,
        user,
        f'TERMO_{tipo}',
        {'termo': termo.pk, 'numero_termo': termo.numero_termo, 'status': {'anterior': old_status, 'posterior': target_status}},
        obs_termo,
    )
    _registrar_evento_contrato_se_houver(user, order, old_status, target_status, obs_termo)
    notificar_mudanca_status_os(
        order,
        hist,
        actor=user,
        titulo=f'{order.numero} · {termo.get_tipo_display()} emitido',
        extra_msg=f'Termo {termo.numero_termo} · Responsável: {termo.responsavel_nome}',
        event_type='os.termo_emitido',
    )
    return termo


def gerar_termo_pdf(termo):
    """Lê o PDF imutável emitido ou regenera determinístico validando o hash SHA-256."""
    from ordens.termo_pdf import render_termo_bytes
    termo.validate_tenant()
    if termo.arquivo_pdf and termo.arquivo_pdf.name:
        try:
            with termo.arquivo_pdf.open('rb') as fh:
                content = fh.read()
            if termo.pdf_sha256 and hashlib.sha256(content).hexdigest() != termo.pdf_sha256:
                raise ValidationError('PDF do termo não corresponde ao hash armazenado.')
            return content
        except FileNotFoundError:
            pass
    content = render_termo_bytes(termo)
    if termo.pdf_sha256 and hashlib.sha256(content).hexdigest() != termo.pdf_sha256:
        raise ValidationError('Integridade do termo PDF divergente.')
    return content


def historico_cronologico_os(ordem, *, incluir_auditoria_legado=True):
    """Regra 9: consolida linha do tempo cronológica unificada de status, visitas, termos e auditoria."""
    timeline = []
    status_labels = dict(Status.choices)
    atividade_labels = dict(StatusAtividadeTecnica.choices)
    cond_labels = dict(CondicaoEquipamentoOS.choices)

    hist_rows = list(ordem.historico_status.select_related('usuario', 'tecnico', 'atendimento').order_by('registrado_em', 'pk'))
    for item in hist_rows:
        timeline.append({
            'tipo': 'STATUS',
            'data': item.registrado_em,
            'usuario': str(item.usuario),
            'origem': item.get_origem_display(),
            'titulo': f'{status_labels.get(item.status_os_anterior, item.status_os_anterior) or "Início"} → {status_labels.get(item.status_os_novo, item.status_os_novo)}',
            'status_os': status_labels.get(item.status_os_novo, item.status_os_novo),
            'status_atividade': atividade_labels.get(item.status_atividade_novo, item.status_atividade_novo),
            'condicao_equipamento': cond_labels.get(item.condicao_equipamento_novo, item.condicao_equipamento_novo or '-'),
            'observacoes': item.observacoes,
            'visita_seq': item.atendimento.sequencia if item.atendimento_id else None,
            'termo_id': (item.dados_extras or {}).get('termo_id'),
        })

    if incluir_auditoria_legado:
        for ev in ordem.historico.select_related('usuario').order_by('data', 'pk'):
            if ev.acao.startswith('STATUS_') or ev.acao in ('CRIACAO', 'INICIO', 'FINALIZACAO', 'REABERTURA', 'VISITA_INICIADA', 'ATIVIDADE_CONCLUIDA', 'TERMO_RETIRADA', 'TERMO_ENTREGA'):
                if hist_rows:
                    continue  # Já coberto com riqueza de detalhes pelo HistoricoStatusOS.
            timeline.append({
                'tipo': 'AUDITORIA',
                'data': ev.data,
                'usuario': str(ev.usuario),
                'origem': 'Registro auditado',
                'titulo': ev.acao.replace('_', ' ').title(),
                'status_os': '',
                'status_atividade': '',
                'condicao_equipamento': '',
                'observacoes': ev.justificativa,
                'visita_seq': None,
                'termo_id': None,
            })

    timeline.sort(key=lambda r: r['data'])
    return timeline


def pendencia_pecas_q():
    """Predicado canônico de OS com pendência real de peças em aberto (sem falsos positivos de LEFT JOIN)."""
    from .models import NecessidadePecaOS
    open_need = Exists(
        NecessidadePecaOS.objects.filter(ordem_id=OuterRef('pk'), resolvida_em__isnull=True)
    )
    any_need = Exists(NecessidadePecaOS.objects.filter(ordem_id=OuterRef('pk')))
    return open_need | (Q(status=Status.AG_PECA) & ~any_need)


def filtrar_os_aguardando_pecas(queryset):
    """Retorna somente OS em aberto cuja pendência de peças esteja efetivamente ativa."""
    return queryset.exclude(status__in=STATUS_ENCERRADOS_OS).filter(pendencia_pecas_q())


def indicadores_custodia_os(queryset):
    """Regra 12: indicadores consolidados de equipamentos retirados, aguardando peças, em manutenção e aguardando devolução."""
    active_qs = queryset.exclude(status=Status.CANCELADA)
    agg = active_qs.aggregate(
        equipamentos_retirados=Count(
            'pk',
            filter=Q(equipamento_retirado=True, equipamento_devolvido=False) | Q(status=Status.EQ_RETIRADO),
            distinct=True,
        ),
        em_manutencao=Count(
            'pk',
            filter=Q(status__in=[Status.EXECUCAO, Status.EM_BANCADA]),
            distinct=True,
        ),
        em_bancada=Count(
            'pk',
            filter=Q(status=Status.EM_BANCADA) | Q(em_manutencao_bancada=True),
            distinct=True,
        ),
        aguardando_devolucao=Count(
            'pk',
            filter=Q(status=Status.AG_DEVOLUCAO) | (Q(aguardando_devolucao=True) & Q(equipamento_devolvido=False)),
            distinct=True,
        ),
        sem_reparo=Count('pk', filter=Q(status=Status.SEM_REPARO), distinct=True),
        aguardando_autorizacao=Count('pk', filter=Q(status=Status.AG_APROVACAO), distinct=True),
    )
    res = {k: (v or 0) for k, v in agg.items()}
    res['aguardando_pecas'] = filtrar_os_aguardando_pecas(queryset).values('pk').distinct().count()
    return res
