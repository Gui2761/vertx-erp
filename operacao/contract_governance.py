"""Motor de Governança Contratual Multi-Tenant: Escopo, SLA, Fluxo 6 Etapas e Aceite Eletrônico."""
from __future__ import annotations

import hashlib
from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from clientes.models import Cliente, Unidade
from contas.models import Tecnico
from equipamentos.models import CategoriaEquipamento, Equipamento, SituacaoOperacional
from gestao import models as g, services as gs
from operacao.contract_governance_models import EventoFluxoContratual, VinculoUsuarioContrato
from operacao.models import Chamado, Documento, Notificacao
from ordens.models import OrdemServico, Status as OSStatus
from platform_core.access import effective_role, has_erp_access
from platform_core.context import current_organization, get_org_cache_dict


CONTRACTING_ROLES = ('SECRETARIO_SAUDE', 'SUPERVISOR_CONTRATO', 'DIRETOR_HOSPITAL', 'GERENTE_UBS')
UNIT_REQUEST_ROLES = ('DIRETOR_HOSPITAL', 'GERENTE_UBS')
CONTRACTOR_MANAGER_ROLES = ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA')

PAUSE_CALL_STATUSES = {'DEVOLVIDO_UNIDADE', 'AG_PECA', 'AG_CLIENTE', 'AG_APROVACAO'}
CLOSED_CALL_STATUSES = {'REJEITADO_CONTRATO', 'ACEITO_FINALIZADO', 'CONCLUIDO', 'CANCELADO'}


def is_contracting_role(user) -> bool:
    return has_erp_access(user) and effective_role(user) in CONTRACTING_ROLES


def is_contractor_manager(user) -> bool:
    return has_erp_access(user) and effective_role(user) in CONTRACTOR_MANAGER_ROLES


def user_bindings(user, *, active_only: bool = True):
    qs = VinculoUsuarioContrato.objects.select_related('contrato', 'contrato__cliente').prefetch_related('unidades')
    if active_only:
        qs = qs.filter(ativo=True)
    return qs.filter(usuario=user)


def allowed_contract_ids(user) -> set[int]:
    if not has_erp_access(user):
        return set()
    if is_contractor_manager(user):
        return set(g.Contrato.objects.values_list('pk', flat=True))
    if is_contracting_role(user):
        return set(user_bindings(user).values_list('contrato_id', flat=True))
    return set()


def allowed_unit_ids(user, contrato_id: int | None = None) -> set[int]:
    if not has_erp_access(user):
        return set()
    if is_contractor_manager(user):
        if contrato_id:
            contract = g.Contrato.objects.filter(pk=contrato_id).first()
            if not contract:
                return set()
            explicit = set(contract.unidades.values_list('pk', flat=True))
            return explicit or set(Unidade.objects.filter(cliente_id=contract.cliente_id, ativo=True).values_list('pk', flat=True))
        return set(Unidade.objects.filter(ativo=True).values_list('pk', flat=True))

    if not is_contracting_role(user):
        return set()

    role = effective_role(user)
    bindings = user_bindings(user)
    if contrato_id is not None:
        bindings = bindings.filter(contrato_id=contrato_id)

    unit_ids: set[int] = set()
    for b in bindings:
        c = b.contrato
        explicit = set(b.unidades.values_list('pk', flat=True))
        if b.todas_unidades or (role in ('SECRETARIO_SAUDE', 'SUPERVISOR_CONTRATO') and not explicit):
            c_units = set(c.unidades.values_list('pk', flat=True))
            if not c_units:
                c_units = set(Unidade.objects.filter(cliente_id=c.cliente_id, ativo=True).values_list('pk', flat=True))
            unit_ids |= c_units
        else:
            unit_ids |= explicit

    # Diretor de Hospital / Gerente de UBS só operam unidades permitidas pelo vínculo ativo
    if role == 'GERENTE_UBS':
        filtered = set(Unidade.objects.filter(pk__in=unit_ids).exclude(tipo='HOSPITAL').values_list('pk', flat=True))
        return filtered if filtered else unit_ids
    return unit_ids


def scoped_contracts(user):
    cids = allowed_contract_ids(user)
    return g.Contrato.objects.filter(pk__in=cids).select_related('cliente').order_by('numero')


def scoped_units(user, contrato_id: int | None = None):
    uids = allowed_unit_ids(user, contrato_id=contrato_id)
    return Unidade.objects.filter(pk__in=uids, ativo=True).select_related('cliente').order_by('nome')


def scoped_equipments(user, *, include_unlinked: bool = True, unidade_id: int | None = None):
    if is_contractor_manager(user):
        qs = Equipamento.objects.select_related('cliente', 'unidade', 'categoria')
        if unidade_id:
            if include_unlinked:
                return qs.filter(Q(unidade_id=unidade_id) | Q(unidade__isnull=True))
            return qs.filter(unidade_id=unidade_id)
        return qs

    if not is_contracting_role(user):
        return Equipamento.objects.none()

    c_qs = scoped_contracts(user)
    cliente_ids = set(c_qs.values_list('cliente_id', flat=True))
    uids = allowed_unit_ids(user)
    if not uids and not cliente_ids:
        return Equipamento.objects.none()

    qs = Equipamento.objects.select_related('cliente', 'unidade', 'categoria').filter(cliente_id__in=cliente_ids)
    if unidade_id:
        if unidade_id not in uids:
            return Equipamento.objects.none()
        if include_unlinked:
            return qs.filter(Q(unidade_id=unidade_id) | Q(unidade__isnull=True))
        return qs.filter(unidade_id=unidade_id)

    if include_unlinked:
        return qs.filter(Q(unidade_id__in=uids) | Q(unidade__isnull=True))
    return qs.filter(unidade_id__in=uids)


def scoped_calls(user):
    if is_contractor_manager(user):
        return Chamado.objects.select_related('cliente', 'unidade', 'equipamento', 'contrato', 'ordem', 'criado_por')
    if not is_contracting_role(user):
        return Chamado.objects.none()
    cids = allowed_contract_ids(user)
    uids = allowed_unit_ids(user)
    if not cids:
        return Chamado.objects.none()
    qs = Chamado.objects.select_related('cliente', 'unidade', 'equipamento', 'contrato', 'ordem', 'criado_por').filter(contrato_id__in=cids)
    role = effective_role(user)
    if role in UNIT_REQUEST_ROLES or uids:
        qs = qs.filter(Q(unidade_id__in=uids) | Q(criado_por=user, unidade__isnull=True))
    return qs


def scoped_orders(user):
    if is_contractor_manager(user):
        return OrdemServico.objects.select_related('cliente', 'unidade', 'equipamento', 'contrato', 'tecnico')
    if not is_contracting_role(user):
        return OrdemServico.objects.none()
    cids = allowed_contract_ids(user)
    uids = allowed_unit_ids(user)
    if not cids:
        return OrdemServico.objects.none()
    qs = OrdemServico.objects.select_related('cliente', 'unidade', 'equipamento', 'contrato').filter(contrato_id__in=cids)
    if effective_role(user) in UNIT_REQUEST_ROLES:
        qs = qs.filter(unidade_id__in=uids)
    elif uids:
        qs = qs.filter(Q(unidade_id__in=uids) | Q(unidade__isnull=True))
    return qs


def autorizar_contrato_e_unidade(user, contrato_id: int | None, unidade_id: int | None) -> tuple[g.Contrato, Unidade | None]:
    if not has_erp_access(user):
        raise PermissionDenied('Acesso ao módulo não autorizado.')
    if not contrato_id:
        raise ValidationError('Selecione o contrato vinculado à solicitação.')

    if is_contractor_manager(user):
        contrato = g.Contrato.objects.filter(pk=contrato_id).first()
        if not contrato:
            raise PermissionDenied('Contrato não encontrado nesta organização.')
        unidade = Unidade.objects.filter(pk=unidade_id, cliente=contrato.cliente).first() if unidade_id else None
        if unidade_id and not unidade:
            raise PermissionDenied('Unidade não pertence ao cliente do contrato.')
        return contrato, unidade

    if not is_contracting_role(user):
        raise PermissionDenied('Perfil sem acesso contratual.')

    cids = allowed_contract_ids(user)
    if int(contrato_id) not in cids:
        raise PermissionDenied('Contrato fora da sua área autorizada.')
    contrato = g.Contrato.objects.get(pk=contrato_id)

    uids = allowed_unit_ids(user, contrato_id=contrato.pk)
    if unidade_id:
        if int(unidade_id) not in uids:
            raise PermissionDenied('Unidade de saúde fora da sua responsabilidade contratual.')
        unidade = Unidade.objects.get(pk=unidade_id, cliente=contrato.cliente)
    else:
        unidade = None
        if effective_role(user) in UNIT_REQUEST_ROLES:
            raise ValidationError('Selecione a unidade de saúde (Hospital/UBS) do atendimento.')
    return contrato, unidade


def autorizar_cadastro_equipamento(user, *, cliente_id: int, unidade_id: int | None = None) -> None:
    if is_contractor_manager(user):
        return
    if effective_role(user) == 'TECNICO':
        from operacao.technician_access import autorizar_cliente_unidade_tecnico
        autorizar_cliente_unidade_tecnico(user, cliente_id=cliente_id, unidade_id=unidade_id)
        return
    if effective_role(user) in ('DIRETOR_HOSPITAL', 'GERENTE_UBS', 'SUPERVISOR_CONTRATO'):
        cids = allowed_contract_ids(user)
        if not g.Contrato.objects.filter(pk__in=cids, cliente_id=cliente_id).exists():
            raise PermissionDenied('Cliente fora dos contratos sob sua responsabilidade.')
        if unidade_id and int(unidade_id) not in allowed_unit_ids(user):
            raise PermissionDenied('Unidade fora da sua responsabilidade.')
        return
    raise PermissionDenied('Perfil sem permissão para cadastrar equipamentos.')


def _registrar_evento_contratual(
    user,
    acao: str,
    *,
    chamado: Chamado | None = None,
    ordem: OrdemServico | None = None,
    contrato: g.Contrato | None = None,
    status_anterior: str = '',
    status_posterior: str = '',
    observacao: str = '',
    assinatura_hash: str = '',
) -> EventoFluxoContratual:
    return EventoFluxoContratual.objects.create(
        chamado=chamado,
        ordem=ordem,
        contrato=contrato or (chamado.contrato if chamado else None) or (ordem.contrato if ordem else None),
        usuario=user,
        papel=effective_role(user),
        acao=acao,
        status_anterior=status_anterior,
        status_posterior=status_posterior,
        observacao=observacao.strip(),
        assinatura_hash=assinatura_hash,
    )


def notificar_usuarios_contrato(
    contrato: g.Contrato | None,
    *,
    chave: str,
    titulo: str,
    mensagem: str,
    link: str,
    papeis_destino: tuple[str, ...],
    unidade_id: int | None = None,
    incluir_gestores_contratada: bool = False,
    chamado_id: int | None = None,
    ordem_id: int | None = None,
    event_type: str = 'chamado.atualizado',
    priority: str = 'NORMAL',
) -> None:
    """Envia notificação in-app e evento em tempo real estritamente para usuários autorizados."""
    org = current_organization()
    if not org:
        return
    recipients: dict[int, Any] = {}

    if contrato:
        bindings = VinculoUsuarioContrato.objects.filter(
            contrato=contrato,
            ativo=True,
            papel__in=papeis_destino,
            usuario__is_active=True,
        ).select_related('usuario').prefetch_related('unidades')
        for b in bindings:
            if unidade_id and not b.todas_unidades and b.unidades.exists():
                if not b.unidades.filter(pk=unidade_id).exists():
                    continue
            recipients[b.usuario_id] = b.usuario

    if incluir_gestores_contratada:
        from platform_core.models import OrganizationMembership
        for mem in OrganizationMembership.objects.filter(
            organization=org,
            status='ATIVO',
            user__is_active=True,
            role__in=CONTRACTOR_MANAGER_ROLES,
            erp_accesses__erp__code='assistencia',
            erp_accesses__enabled=True,
        ).select_related('user'):
            recipients[mem.user_id] = mem.user

    for uid, usr in recipients.items():
        Notificacao.objects.update_or_create(
            usuario=usr,
            chave=chave,
            defaults={'titulo': titulo[:180], 'mensagem': mensagem, 'link': link},
        )

    from operacao.realtime import emit_realtime_event
    emit_realtime_event(
        organization=org,
        dedup_key=f'ctr:{chave}',
        event_type=event_type,
        title=titulo[:180],
        message=mensagem,
        link=link,
        ordem_id=ordem_id,
        chamado_id=chamado_id,
        contrato_id=contrato.pk if contrato else None,
        unidade_id=unidade_id,
        target_user_ids=sorted(recipients.keys()),
        target_roles=list(papeis_destino) + (list(CONTRACTOR_MANAGER_ROLES) if incluir_gestores_contratada else []),
        priority=priority,
    )


def _atualizar_pausa_sla(obj, antigo_status: str, novo_status: str) -> None:
    """Pausa ou retoma relógio de SLA acumulando segundos pausados fora do controle da contratada."""
    agora = timezone.now()
    estava_pausado = antigo_status in PAUSE_CALL_STATUSES or bool(obj.sla_pausado_em)
    deve_pausar = novo_status in PAUSE_CALL_STATUSES

    if not estava_pausado and deve_pausar:
        obj.sla_pausado_em = agora
    elif estava_pausado and not deve_pausar and obj.sla_pausado_em:
        delta = max(0, int((agora - obj.sla_pausado_em).total_seconds()))
        obj.sla_pausado_segundos = (obj.sla_pausado_segundos or 0) + delta
        obj.sla_pausado_em = None
        if getattr(obj, 'prazo', None):
            obj.prazo = obj.prazo + timezone.timedelta(seconds=delta)


def calcular_metricas_sla(chamado: Chamado) -> dict[str, Any]:
    """Calcula SLA descontando pausas contratuais."""
    agora = timezone.now()
    pausa_atual = 0
    if chamado.sla_pausado_em and chamado.status not in CLOSED_CALL_STATUSES:
        pausa_atual = max(0, int((agora - chamado.sla_pausado_em).total_seconds()))
    total_pausado = (chamado.sla_pausado_segundos or 0) + pausa_atual
    ref_fim = chamado.aceito_em or (
        chamado.ordem.conclusao if chamado.ordem_id and chamado.ordem.conclusao else agora
    )
    decorrido_bruto = max(0, int((ref_fim - chamado.criado_em).total_seconds())) if chamado.criado_em else 0
    decorrido_liquido_h = round(max(0, decorrido_bruto - total_pausado) / 3600, 1)

    em_atraso = False
    status_sla = 'SEM_PRAZO'
    if chamado.status in PAUSE_CALL_STATUSES:
        status_sla = 'PAUSADO'
    elif chamado.prazo:
        if chamado.status in CLOSED_CALL_STATUSES:
            em_atraso = ref_fim > chamado.prazo
            status_sla = 'VIOLADO' if em_atraso else 'CUMPRIDO'
        else:
            em_atraso = agora > chamado.prazo
            restante_h = (chamado.prazo - agora).total_seconds() / 3600
            status_sla = 'VIOLADO' if em_atraso else ('EM_RISCO' if restante_h <= 4 else 'NO_PRAZO')

    return {
        'sla_horas': chamado.sla_horas,
        'decorrido_horas': decorrido_liquido_h,
        'pausado_horas': round(total_pausado / 3600, 1),
        'em_atraso': em_atraso,
        'status_sla': status_sla,
    }


@transaction.atomic
def abrir_chamado_unidade(
    user,
    *,
    contrato_id: int,
    unidade_id: int,
    titulo: str,
    descricao: str,
    equipamento_id: int | None = None,
    prioridade: str = 'NORMAL',
    tipo: str = 'CORRETIVA',
) -> Chamado:
    """Etapa 1: Diretor de Hospital / Gerente de UBS abre chamado (com ou sem equipamento pré-vinculado)."""
    contrato, unidade = autorizar_contrato_e_unidade(user, contrato_id, unidade_id)
    role = effective_role(user)
    if role not in ('DIRETOR_HOSPITAL', 'GERENTE_UBS', 'SUPERVISOR_CONTRATO', 'ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA'):
        raise PermissionDenied('Perfil sem permissão para abrir chamado pela unidade.')

    equipamento = None
    if equipamento_id:
        equipamento = Equipamento.objects.get(pk=equipamento_id, cliente=contrato.cliente)
        if equipamento.unidade_id and unidade and equipamento.unidade_id != unidade.pk:
            raise ValidationError('Este equipamento está vinculado a outra unidade.')

    vinc_pendente = bool(unidade and (not equipamento or not equipamento.unidade_id))
    # Solicitação de Diretor/Gerente segue obrigatoriamente ao Supervisor do Contrato
    status_inicial = 'EM_ANALISE_SUPERVISOR' if role in UNIT_REQUEST_ROLES else 'APROVADO_CONTRATO'

    agora = timezone.now()
    prazo = (agora + timezone.timedelta(hours=contrato.sla_horas)) if contrato.sla_horas else None

    chamado = Chamado(
        cliente=contrato.cliente,
        unidade=unidade,
        equipamento=equipamento,
        contrato=contrato,
        titulo=titulo.strip()[:180],
        descricao=descricao.strip(),
        prioridade=prioridade or 'NORMAL',
        prioridade_solicitada=prioridade or 'NORMAL',
        solicitante=user.get_full_name() or user.username,
        email=getattr(user, 'email', '') or '',
        origem='PORTAL',
        tipo=tipo or 'CORRETIVA',
        sla_horas=contrato.sla_horas,
        prazo=prazo,
        equipamento_vinculo_pendente=vinc_pendente,
        status=status_inicial,
        criado_por=user,
    )
    chamado.save()
    _registrar_evento_contratual(
        user,
        'ABERTURA',
        chamado=chamado,
        contrato=contrato,
        status_anterior='',
        status_posterior=status_inicial,
        observacao=f'Solicitação aberta pela unidade {unidade or "-"}.',
    )
    gs.audit(user, 'CHAMADO_UNIDADE_ABERTO', chamado, {'status': status_inicial, 'unidade': unidade.pk if unidade else None, 'equipamento_pendente': vinc_pendente})

    if status_inicial == 'EM_ANALISE_SUPERVISOR':
        notificar_usuarios_contrato(
            contrato,
            chave=f'ctr-chamado:{chamado.pk}:analise',
            titulo=f'Novo chamado para análise · {chamado.numero}',
            mensagem=f'{chamado.titulo} ({unidade or contrato.numero})',
            link=f'/contrato-portal/chamados/{chamado.pk}/',
            papeis_destino=('SUPERVISOR_CONTRATO', 'SECRETARIO_SAUDE'),
            unidade_id=unidade.pk if unidade else None,
            chamado_id=chamado.pk,
            event_type='chamado.criado',
            priority=chamado.prioridade,
        )
    else:
        notificar_usuarios_contrato(
            contrato,
            chave=f'ctr-chamado:{chamado.pk}:aprovado',
            titulo=f'Chamado pronto para assistência · {chamado.numero}',
            mensagem=chamado.titulo,
            link=f'/chamados/{chamado.pk}/',
            papeis_destino=('GERENTE_ASSISTENCIA', 'PLANEJADOR', 'ATENDIMENTO'),
            unidade_id=unidade.pk if unidade else None,
            incluir_gestores_contratada=True,
            chamado_id=chamado.pk,
            event_type='chamado.liberado',
            priority=chamado.prioridade,
        )
    return chamado


@transaction.atomic
def reenviar_chamado_unidade(user, chamado_id: int, *, titulo: str = '', descricao: str = '', equipamento_id: int | None = None) -> Chamado:
    """Reenvia chamado devolvido pela supervisão após complemento da unidade."""
    chamado = Chamado.objects.select_for_update().get(pk=chamado_id)
    autorizar_contrato_e_unidade(user, chamado.contrato_id, chamado.unidade_id)
    if chamado.status != 'DEVOLVIDO_UNIDADE':
        raise ValidationError('Apenas chamados devolvidos podem ser reenviados pela unidade.')

    old_status = chamado.status
    if titulo.strip():
        chamado.titulo = titulo.strip()[:180]
    if descricao.strip():
        chamado.descricao = descricao.strip()
    if equipamento_id is not None:
        eq = Equipamento.objects.get(pk=equipamento_id, cliente=chamado.cliente) if equipamento_id else None
        chamado.equipamento = eq
        chamado.equipamento_vinculo_pendente = bool(chamado.unidade_id and (not eq or not eq.unidade_id))

    chamado.status = 'EM_ANALISE_SUPERVISOR'
    _atualizar_pausa_sla(chamado, old_status, chamado.status)
    chamado._service_write = True
    chamado.save()

    _registrar_evento_contratual(
        user,
        'ENVIADO_SUPERVISOR',
        chamado=chamado,
        status_anterior=old_status,
        status_posterior=chamado.status,
        observacao='Chamado complementado e reenviado ao Supervisor do Contrato.',
    )
    notificar_usuarios_contrato(
        chamado.contrato,
        chave=f'ctr-chamado:{chamado.pk}:reenvio:{chamado.pk}',
        titulo=f'Chamado reenviado para análise · {chamado.numero}',
        mensagem=chamado.titulo,
        link=f'/contrato-portal/chamados/{chamado.pk}/',
        papeis_destino=('SUPERVISOR_CONTRATO',),
        unidade_id=chamado.unidade_id,
        chamado_id=chamado.pk,
        event_type='chamado.reenviado',
        priority=chamado.prioridade,
    )
    return chamado


@transaction.atomic
def decidir_chamado_supervisor(user, chamado_id: int, acao: str, motivo: str = '') -> Chamado:
    """Etapa 2: Supervisor do Contrato analisa, aprova/encaminha, devolve à unidade ou rejeita."""
    role = effective_role(user)
    if role not in ('SUPERVISOR_CONTRATO', 'ADMIN', 'GESTOR'):
        raise PermissionDenied('Apenas Supervisor do Contrato ou Gestor autorizado pode tomar decisão contratual.')

    chamado = Chamado.objects.select_for_update(of=('self',)).select_related('contrato', 'unidade').get(pk=chamado_id)
    if role == 'SUPERVISOR_CONTRATO':
        autorizar_contrato_e_unidade(user, chamado.contrato_id, chamado.unidade_id)

    if chamado.status not in ('EM_ANALISE_SUPERVISOR', 'ABERTO', 'DEVOLVIDO_UNIDADE'):
        raise ValidationError('Este chamado já avançou no fluxo contratual.')

    old_status = chamado.status
    motivo_txt = motivo.strip()
    if acao == 'aprovar':
        novo_status = 'APROVADO_CONTRATO'
        ev_acao = 'APROVADO_SUPERVISOR'
    elif acao == 'devolver':
        if not motivo_txt:
            raise ValidationError('Informe o motivo ao devolver o chamado para a unidade.')
        novo_status = 'DEVOLVIDO_UNIDADE'
        ev_acao = 'DEVOLVIDO_UNIDADE'
    elif acao == 'rejeitar':
        if not motivo_txt:
            raise ValidationError('Informe a justificativa ao rejeitar o chamado.')
        novo_status = 'REJEITADO_CONTRATO'
        ev_acao = 'REJEITADO_SUPERVISOR'
    else:
        raise ValidationError('Decisão inválida para supervisão.')

    chamado.status = novo_status
    chamado.supervisor_responsavel = user
    chamado.analisado_em = timezone.now()
    chamado.motivo_decisao = motivo_txt
    _atualizar_pausa_sla(chamado, old_status, novo_status)
    chamado._service_write = True
    chamado.save()

    _registrar_evento_contratual(
        user,
        ev_acao,
        chamado=chamado,
        status_anterior=old_status,
        status_posterior=novo_status,
        observacao=motivo_txt or 'Aprovado e encaminhado para a assistência técnica.',
    )
    gs.audit(user, f'CHAMADO_{ev_acao}', chamado, {'anterior': old_status, 'posterior': novo_status, 'motivo': motivo_txt[:200]})

    if novo_status == 'APROVADO_CONTRATO':
        notificar_usuarios_contrato(
            chamado.contrato,
            chave=f'ctr-chamado:{chamado.pk}:assistencia',
            titulo=f'Chamado aprovado para assistência · {chamado.numero}',
            mensagem=f'{chamado.titulo} ({chamado.unidade or chamado.cliente})',
            link=f'/chamados/{chamado.pk}/',
            papeis_destino=('GERENTE_ASSISTENCIA', 'PLANEJADOR', 'ATENDIMENTO', 'SECRETARIO_SAUDE'),
            unidade_id=chamado.unidade_id,
            incluir_gestores_contratada=True,
            chamado_id=chamado.pk,
            event_type='chamado.liberado',
            priority=chamado.prioridade,
        )
    else:
        notificar_usuarios_contrato(
            chamado.contrato,
            chave=f'ctr-chamado:{chamado.pk}:{novo_status.lower()}',
            titulo=f'Chamado {chamado.get_status_display()} · {chamado.numero}',
            mensagem=motivo_txt or chamado.titulo,
            link=f'/contrato-portal/chamados/{chamado.pk}/',
            papeis_destino=('DIRETOR_HOSPITAL', 'GERENTE_UBS', 'SECRETARIO_SAUDE'),
            unidade_id=chamado.unidade_id,
            chamado_id=chamado.pk,
            event_type='chamado.devolvido' if novo_status == 'DEVOLVIDO_UNIDADE' else 'chamado.rejeitado',
            priority=chamado.prioridade,
        )
    return chamado


@transaction.atomic
def despachar_assistencia(
    user,
    chamado_id: int,
    *,
    tecnico_id: int,
    agendada_para=None,
    agendada_ate=None,
    prioridade: str = '',
) -> OrdemServico:
    """Etapa 3: Gerente da Assistência planeja, designa técnico e abre a OS mantendo SLA e vínculo opcional."""
    if not is_contractor_manager(user):
        raise PermissionDenied('Apenas Gerente da Assistência Técnica ou Gestor pode designar técnico e gerar OS.')

    from operacao.planning_services import lock_planning, validate_conflicts
    from ordens import services as os_services

    lock_planning()
    chamado = Chamado.objects.select_for_update(of=('self',)).select_related('contrato', 'unidade', 'equipamento', 'cliente').get(pk=chamado_id)
    if chamado.ordem_id:
        return chamado.ordem
    if chamado.status not in ('APROVADO_CONTRATO', 'ABERTO', 'TRIAGEM', 'AG_AGENDAMENTO', 'AGENDADO'):
        raise ValidationError('O chamado precisa estar aprovado pelo Supervisor do Contrato ou aberto para gerar OS.')

    tech = Tecnico.objects.get(pk=tecnico_id, ativo=True)
    ordem = OrdemServico(
        cliente=chamado.cliente,
        unidade=chamado.unidade,
        equipamento=chamado.equipamento,
        equipamento_vinculo_pendente=chamado.equipamento_vinculo_pendente,
        tecnico=tech,
        contrato=chamado.contrato,
        contrato_sla_horas=chamado.sla_horas,
        prioridade=prioridade or chamado.prioridade,
        tipo_atendimento=chamado.tipo or 'CORRETIVA',
        defeito=chamado.descricao or chamado.titulo,
        prazo=chamado.prazo,
        agendada_para=agendada_para or chamado.agendada_para,
        agendada_ate=agendada_ate or chamado.agendada_ate,
        status='AGENDADA' if (agendada_para or chamado.agendada_para) else ('AUTORIZADA' if chamado.status == 'APROVADO_CONTRATO' else 'ABERTA'),
    )
    validate_conflicts(user, ordem, exclude_call_id=chamado.pk)
    ordem.save()
    os_services.registrar_historico_status(
        ordem,
        user,
        status_os_anterior='',
        status_os_novo=ordem.status,
        status_atividade_anterior='',
        status_atividade_novo=ordem.status_atividade,
        condicao_equipamento_novo=ordem.condicao_equipamento,
        origem='WEB',
        observacoes=f'OS gerada a partir do chamado {chamado.numero} para {tech.nome}.',
    )
    os_services.auditar(ordem, user, 'CRIACAO', os_services.snapshot(ordem))

    old_status = chamado.status
    chamado.ordem = ordem
    chamado.tecnico = tech
    chamado.status = 'CONVERTIDO'
    chamado._service_write = True
    chamado.save()

    _registrar_evento_contratual(
        user,
        'ATRIBUIDO_TECNICO',
        chamado=chamado,
        ordem=ordem,
        status_anterior=old_status,
        status_posterior='CONVERTIDO',
        observacao=f'Designado para {tech.nome} · OS {ordem.numero}.',
    )
    notificar_usuarios_contrato(
        chamado.contrato,
        chave=f'ctr-os:{ordem.pk}:atribuida',
        titulo=f'OS {ordem.numero} atribuída à assistência técnica',
        mensagem=f'{chamado.titulo} · Unidade {chamado.unidade or "-"}',
        link=f'/contrato-portal/chamados/{chamado.pk}/',
        papeis_destino=('DIRETOR_HOSPITAL', 'GERENTE_UBS', 'SUPERVISOR_CONTRATO'),
        unidade_id=chamado.unidade_id,
        chamado_id=chamado.pk,
        ordem_id=ordem.pk,
        event_type='os.atribuida',
        priority=ordem.prioridade,
    )
    return ordem


@transaction.atomic
def aceitar_unidade(
    user,
    chamado_id: int,
    *,
    decisao: str,
    nome_responsavel: str = '',
    cargo_responsavel: str = '',
    observacao: str = '',
) -> Chamado:
    """Etapa 5 e 6: Diretor do Hospital / Gerente da UBS registra aceite eletrônico ou devolve execução."""
    role = effective_role(user)
    if role not in ('DIRETOR_HOSPITAL', 'GERENTE_UBS', 'SUPERVISOR_CONTRATO', 'ADMIN', 'GESTOR'):
        raise PermissionDenied('Apenas Diretor do Hospital, Gerente da UBS ou Supervisor autorizado pode efetuar o aceite da unidade.')

    chamado = Chamado.objects.select_for_update(of=('self',)).select_related('ordem', 'contrato', 'unidade').get(pk=chamado_id)
    if role in CONTRACTING_ROLES:
        autorizar_contrato_e_unidade(user, chamado.contrato_id, chamado.unidade_id)

    if chamado.status not in ('AG_ACEITE_UNIDADE', 'CONCLUIDO') and not (chamado.ordem_id and chamado.ordem.status == OSStatus.FINALIZADA):
        raise ValidationError('A OS precisa ter sua execução técnica finalizada antes do aceite da unidade.')

    old_status = chamado.status
    obs_txt = observacao.strip()
    if decisao == 'aceitar':
        agora = timezone.now()
        nome = (nome_responsavel or user.get_full_name() or user.username).strip()[:150]
        cargo = (cargo_responsavel or role).strip()[:100]
        payload = f'{chamado.organization_id}:{chamado.pk}:{chamado.ordem_id}:{user.pk}:{agora.isoformat()}:{obs_txt}'
        selo = hashlib.sha256(payload.encode('utf-8')).hexdigest()

        chamado.status = 'ACEITO_FINALIZADO'
        chamado.aceito_por = user
        chamado.aceito_em = agora
        chamado.aceite_nome = nome
        chamado.aceite_cargo = cargo
        chamado.aceite_observacao = obs_txt
        chamado.aceite_hash = selo
        _atualizar_pausa_sla(chamado, old_status, chamado.status)
        chamado._service_write = True
        chamado.save()

        if chamado.ordem_id and chamado.ordem.status in (OSStatus.FINALIZADA, OSStatus.AG_ACEITE_UNIDADE):
            from ordens.services import salvar_transicao
            ord_obj = OrdemServico.objects.select_for_update().get(pk=chamado.ordem_id)
            ord_old = ord_obj.status
            ord_obj.status = OSStatus.APROVADA
            ord_obj.aceito_por = user
            ord_obj.aceito_em = agora
            ord_obj.aceite_observacao = obs_txt
            ord_obj.revisao += 1
            salvar_transicao(ord_obj)

        _registrar_evento_contratual(
            user,
            'ACEITE_UNIDADE',
            chamado=chamado,
            ordem=chamado.ordem,
            status_anterior=old_status,
            status_posterior='ACEITO_FINALIZADO',
            observacao=f'Aceite eletrônico por {nome} ({cargo}). {obs_txt}'.strip(),
            assinatura_hash=selo,
        )
        notificar_usuarios_contrato(
            chamado.contrato,
            chave=f'ctr-chamado:{chamado.pk}:aceito',
            titulo=f'Aceite eletrônico confirmado · {chamado.numero}',
            mensagem=f'Concluído com aceite de {nome}.',
            link=f'/contrato-portal/chamados/{chamado.pk}/',
            papeis_destino=('SUPERVISOR_CONTRATO', 'SECRETARIO_SAUDE', 'GERENTE_ASSISTENCIA'),
            unidade_id=chamado.unidade_id,
            incluir_gestores_contratada=True,
            chamado_id=chamado.pk,
            ordem_id=chamado.ordem_id,
            event_type='chamado.aceito',
            priority=chamado.prioridade,
        )
        return chamado

    if decisao == 'contestar':
        if not obs_txt:
            raise ValidationError('Descreva o motivo ao contestar/devolver o serviço executado.')
        chamado.status = 'EM_ATENDIMENTO'
        chamado._service_write = True
        chamado.save()
        if chamado.ordem_id and chamado.ordem.status in (OSStatus.FINALIZADA, OSStatus.AG_ACEITE_UNIDADE):
            from ordens.services import reabrir
            reabrir(user if is_contractor_manager(user) else chamado.ordem.tecnico.usuario if chamado.ordem.tecnico_id else user, chamado.ordem_id, obs_txt) if is_contractor_manager(user) else None
        _registrar_evento_contratual(
            user,
            'CONTESTACAO_UNIDADE',
            chamado=chamado,
            ordem=chamado.ordem,
            status_anterior=old_status,
            status_posterior=chamado.status,
            observacao=obs_txt,
        )
        notificar_usuarios_contrato(
            chamado.contrato,
            chave=f'ctr-chamado:{chamado.pk}:contestado',
            titulo=f'Serviço contestado pela unidade · {chamado.numero}',
            mensagem=obs_txt,
            link=f'/chamados/{chamado.pk}/',
            papeis_destino=('GERENTE_ASSISTENCIA', 'SUPERVISOR_CONTRATO', 'SECRETARIO_SAUDE'),
            unidade_id=chamado.unidade_id,
            incluir_gestores_contratada=True,
            chamado_id=chamado.pk,
            ordem_id=chamado.ordem_id,
            event_type='chamado.contestado',
            priority='ALTA',
        )
        return chamado

    raise ValidationError('Decisão de aceite inválida.')


@transaction.atomic
def conceder_vinculo_contrato(
    user,
    *,
    usuario_id: int,
    contrato_id: int,
    papel: str,
    unidades_ids: list[int] | None = None,
    todas_unidades: bool = False,
) -> VinculoUsuarioContrato:
    """Vincula usuário autorizado a contrato e unidades (múltiplos usuários e unidades por contrato)."""
    from gestao.permissions import require
    require(user, 'contrato_escopo_gerenciar')
    if effective_role(user) == 'SUPERVISOR_CONTRATO' and int(contrato_id) not in allowed_contract_ids(user):
        raise PermissionDenied('Supervisor só pode gerenciar acessos dos contratos sob sua responsabilidade.')

    contrato = g.Contrato.objects.get(pk=contrato_id)
    vinculo, created = VinculoUsuarioContrato.objects.get_or_create(
        usuario_id=usuario_id,
        contrato=contrato,
        papel=papel,
        defaults={'todas_unidades': bool(todas_unidades), 'ativo': True},
    )
    if not created:
        vinculo.ativo = True
        vinculo.todas_unidades = bool(todas_unidades)
        vinculo.revogado_em = None
        vinculo.revogado_por = None
        vinculo.motivo_revogacao = ''
        vinculo.save()
    if unidades_ids is not None:
        valid_units = list(Unidade.objects.filter(pk__in=unidades_ids, cliente=contrato.cliente))
        vinculo.unidades.set(valid_units)

    org = current_organization()
    cache = get_org_cache_dict(org)
    if cache is not None:
        cache.clear()
    _registrar_evento_contratual(
        user,
        'ACESSO_CONCEDIDO',
        contrato=contrato,
        observacao=f'Vínculo {vinculo.get_papel_display()} ativado para usuário #{usuario_id}.',
    )
    return vinculo


@transaction.atomic
def revogar_vinculo_contrato(user, vinculo_id: int, motivo: str = 'Substituição / desligamento de servidor') -> VinculoUsuarioContrato:
    """Revogação imediata de acesso de usuário substituído no contrato."""
    from gestao.permissions import require
    require(user, 'contrato_escopo_gerenciar')
    vinculo = VinculoUsuarioContrato.objects.select_for_update(of=('self',)).select_related('contrato').get(pk=vinculo_id)
    if effective_role(user) == 'SUPERVISOR_CONTRATO' and vinculo.contrato_id not in allowed_contract_ids(user):
        raise PermissionDenied('Sem permissão para revogar vínculos de outro contrato.')

    vinculo.ativo = False
    vinculo.revogado_em = timezone.now()
    vinculo.revogado_por = user
    vinculo.motivo_revogacao = (motivo or 'Revogação imediata')[:255]
    vinculo.save()

    org = current_organization()
    cache = get_org_cache_dict(org)
    if cache is not None:
        cache.clear()
    _registrar_evento_contratual(
        user,
        'ACESSO_REVOGADO',
        contrato=vinculo.contrato,
        observacao=f'Acesso revogado para {vinculo.usuario} ({vinculo.get_papel_display()}): {vinculo.motivo_revogacao}',
    )
    return vinculo


def indicadores_secretario(user, contrato_id: int | None = None) -> dict[str, Any]:
    """Indicadores gerenciais de SLA, chamados pendentes e equipamentos parados por contrato/unidade."""
    contratos_qs = scoped_contracts(user)
    if contrato_id:
        contratos_qs = contratos_qs.filter(pk=contrato_id)
    calls = list(scoped_calls(user).filter(contrato__in=contratos_qs))
    eq_qs = scoped_equipments(user, include_unlinked=False)
    if contrato_id:
        uids = allowed_unit_ids(user, contrato_id=contrato_id)
        eq_qs = eq_qs.filter(unidade_id__in=uids)

    por_etapa = {
        'em_analise': 0,
        'devolvidos': 0,
        'aprovados_aguardando_assistencia': 0,
        'em_atendimento': 0,
        'aguardando_aceite': 0,
        'finalizados': 0,
        'rejeitados': 0,
    }
    sla_cumpridos = 0
    sla_total_avaliados = 0
    atrasados = 0
    for c in calls:
        sla = calcular_metricas_sla(c)
        if sla['status_sla'] in ('CUMPRIDO', 'VIOLADO', 'NO_PRAZO', 'EM_RISCO'):
            sla_total_avaliados += 1
        if sla['status_sla'] in ('CUMPRIDO', 'NO_PRAZO', 'EM_RISCO'):
            sla_cumpridos += 1
        if sla['em_atraso']:
            atrasados += 1
        if c.status == 'EM_ANALISE_SUPERVISOR':
            por_etapa['em_analise'] += 1
        elif c.status == 'DEVOLVIDO_UNIDADE':
            por_etapa['devolvidos'] += 1
        elif c.status == 'APROVADO_CONTRATO':
            por_etapa['aprovados_aguardando_assistencia'] += 1
        elif c.status in (
            'CONVERTIDO', 'AUTORIZADO', 'EM_DESLOCAMENTO', 'EM_ATENDIMENTO',
            'AG_PECA', 'AG_APROVACAO', 'AG_CLIENTE', 'AGENDADO',
            'EQ_RETIRADO', 'EM_BANCADA', 'AG_DEVOLUCAO', 'ATIVIDADE_CONCLUIDA',
            'EQ_DEVOLVIDO', 'SEM_REPARO',
        ):
            por_etapa['em_atendimento'] += 1
        elif c.status == 'AG_ACEITE_UNIDADE':
            por_etapa['aguardando_aceite'] += 1
        elif c.status in ('ACEITO_FINALIZADO', 'CONCLUIDO'):
            por_etapa['finalizados'] += 1
        elif c.status == 'REJEITADO_CONTRATO':
            por_etapa['rejeitados'] += 1

    eq_stats = eq_qs.aggregate(
        total=Count('pk'),
        inoperantes=Count('pk', filter=Q(situacao_operacional=SituacaoOperacional.INOPERANTE)),
        restricao=Count('pk', filter=Q(situacao_operacional=SituacaoOperacional.RESTRICAO)),
    )
    sla_pct = round((sla_cumpridos / sla_total_avaliados) * 100, 1) if sla_total_avaliados else 100.0

    from operacao.os_workflow import indicadores_custodia_os
    ordens_escopo = scoped_orders(user)
    if contrato_id:
        ordens_escopo = ordens_escopo.filter(contrato_id=contrato_id)
    custodia = indicadores_custodia_os(ordens_escopo)

    por_unidade = (
        scoped_units(user, contrato_id=contrato_id)
        .annotate(
            chamados_abertos=Count('chamado', filter=~Q(chamado__status__in=CLOSED_CALL_STATUSES), distinct=True),
            equip_parados=Count('equipamentos', filter=Q(equipamentos__situacao_operacional=SituacaoOperacional.INOPERANTE), distinct=True),
        )
        .order_by('-chamados_abertos', 'nome')
    )

    return {
        'total_contratos': contratos_qs.count(),
        'total_chamados': len(calls),
        'chamados_atrasados': atrasados,
        'sla_percentual': sla_pct,
        'por_etapa': por_etapa,
        'equipamentos_total': eq_stats['total'] or 0,
        'equipamentos_inoperantes': eq_stats['inoperantes'] or 0,
        'equipamentos_restricao': eq_stats['restricao'] or 0,
        'equipamentos_parados': (eq_stats['inoperantes'] or 0) + (eq_stats['restricao'] or 0),
        'custodia': custodia,
        'por_unidade': list(por_unidade),
    }


@transaction.atomic
def autorizar_os_contratante(user, chamado_id: int, *, observacao: str = ''):
    """Permite que perfil autorizado do contrato autorize OS em Aguardando autorização / Aberta."""
    chamado = Chamado.objects.select_for_update(of=('self',)).select_related('ordem', 'contrato', 'unidade').get(pk=chamado_id)
    if not chamado.ordem_id:
        raise ValidationError('Ainda não há Ordem de Serviço vinculada a este chamado.')
    if not scoped_calls(user).filter(pk=chamado.pk).exists():
        raise PermissionDenied('Sem permissão para autorizar este chamado contratual.')
    role = effective_role(user)
    if role not in ('SUPERVISOR_CONTRATO', 'DIRETOR_HOSPITAL', 'GERENTE_UBS', 'SECRETARIO_SAUDE', 'ADMIN', 'GESTOR'):
        raise PermissionDenied('Perfil sem competência para autorizar esta OS.')
    if chamado.ordem.status not in (OSStatus.ABERTA, OSStatus.AG_APROVACAO):
        raise ValidationError('A OS não está aguardando autorização neste momento.')
    from operacao.os_workflow import transicionar_status
    return transicionar_status(
        user,
        chamado.ordem_id,
        target_status=OSStatus.AUTORIZADA,
        observacoes=(observacao or 'OS autorizada pelo responsável do contrato no Portal Contratual.').strip(),
        origem='PORTAL_CONTRATO',
        exigir_observacao=False,
    )
