import copy
import hashlib
import uuid
from decimal import Decimal, ROUND_HALF_UP
from dateutil.relativedelta import relativedelta
from django.core.exceptions import ValidationError, PermissionDenied
from django.db import transaction, IntegrityError
from django.db.models import Sum
from django.utils import timezone
from contas.models import Tecnico
from ordens.models import OrdemServico, Status
from ordens import services as os_services
from gestao import models as g, services as gs
from gestao.permissions import require
from . import models as m

def positive(value):
    amount = Decimal(value)
    if not amount.is_finite() or amount <= 0 or amount.as_tuple().exponent < -2:
        raise ValidationError('Informe valor positivo com até dois decimais.')
    return amount


@transaction.atomic
def salvar_chamado(user, form, request_id=None, portal=False):
    from .planning_services import lock_planning, validate_call_conflicts
    from .permissions import portal_clients
    lock_planning()
    call = form.save(commit=False)
    if portal:
        if call.cliente_id not in portal_clients(user):
            raise PermissionDenied('Cliente não autorizado.')
        call.origem = 'PORTAL'
        call.prioridade_solicitada = call.prioridade
        call.prioridade = 'NORMAL'
    else:
        require(user, 'contratos')
        call.origem = call.origem or 'INTERNO'
    previous = m.Chamado.objects.filter(request_id=request_id).first() if request_id and not call.pk else None
    if previous:
        if (previous.cliente_id, previous.unidade_id, previous.equipamento_id, previous.titulo, previous.descricao, previous.criado_por_id) != (call.cliente_id, call.unidade_id, call.equipamento_id, call.titulo, call.descricao, user.pk):
            raise ValidationError('Identificador de chamado já utilizado com outros dados.')
        return previous
    if call.pk and call.ordem_id:
        raise ValidationError('Chamado convertido deve ser acompanhado pela OS.')
    validate_call_conflicts(user, call)
    call.criado_por = user if not call.pk else call.criado_por
    call.request_id = request_id if not call.pk else call.request_id
    if call.contrato_id and not call.sla_horas:
        call.sla_horas = call.contrato.sla_horas
        if call.sla_horas and not call.prazo:
            call.prazo = (call.criado_em or timezone.now()) + timezone.timedelta(hours=call.sla_horas)
    call.save()
    upload = form.cleaned_data.get('anexo')
    if upload:
        from platform_core.saas_services import verificar_limite
        verificar_limite(call.organization, 'armazenamento_mb', incremento=upload.size, erp_code='assistencia')
        raw = upload.read(); upload.seek(0)
        document = m.Documento(titulo=f'Anexo {call.numero}', tipo='IMAGEM' if upload.name.lower().endswith(('.jpg', '.jpeg', '.png', '.webp')) else 'PDF', categoria='TECNICO', arquivo=upload, cliente=call.cliente, unidade=call.unidade, equipamento=call.equipamento, chamado=call, enviado_por=user, disponivel_portal=portal, sha256=hashlib.sha256(raw).hexdigest())
        document.save()
        gs.audit(user, 'CHAMADO_ANEXO', document, {'chamado': call.pk, 'sha256': document.sha256})
    gs.audit(user, 'CHAMADO_SALVO', call, {'origem': call.origem, 'prazo': str(call.prazo or '')})
    from .notifications import deliver
    deliver(
        f'chamado-novo:{call.pk}',
        f'Novo chamado técnico · {call.numero}',
        f'{call.titulo} ({call.unidade or call.cliente})',
        ['ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'PLANEJADOR', 'ATENDIMENTO'],
        f'/chamados/{call.pk}/',
        call.tecnico.usuario if call.tecnico_id and call.tecnico.usuario_id else None,
        event_type='chamado.criado',
        chamado_id=call.pk,
        contrato_id=call.contrato_id,
        unidade_id=call.unidade_id,
        priority=call.prioridade,
    )
    return call


@transaction.atomic
def chamado_status(user, pk, target, reason=''):
    require(user, 'contratos')
    from .planning_services import lock_planning, validate_call_conflicts
    lock_planning()
    call = m.Chamado.objects.select_for_update().get(pk=pk)
    if call.ordem_id:
        raise ValidationError('Altere o atendimento pela OS vinculada.')
    allowed = {'ABERTO': ['TRIAGEM', 'CANCELADO'], 'TRIAGEM': ['AG_AGENDAMENTO', 'AGENDADO', 'CANCELADO'], 'AG_AGENDAMENTO': ['TRIAGEM', 'AGENDADO', 'CANCELADO'], 'AGENDADO': ['TRIAGEM', 'AG_AGENDAMENTO', 'CANCELADO']}
    if target == call.status:
        return call
    if target not in allowed.get(call.status, []):
        raise ValidationError('Transição de chamado inválida.')
    if target == 'AGENDADO' and (not call.tecnico_id or not call.agendada_para):
        raise ValidationError('Agendamento exige técnico e horário.')
    if target == 'CANCELADO' and not reason.strip():
        raise ValidationError('Informe o motivo do cancelamento.')
    old = call.status
    call.status = target
    validate_call_conflicts(user, call)
    gs.write(call)
    gs.audit(user, 'CHAMADO_STATUS', call, {'anterior': old, 'posterior': target, 'motivo': reason})
    return call


def sincronizar_chamado(user, order):
    call = m.Chamado.objects.filter(ordem=order).first()
    if not call:
        return
    mapping = {
        'ABERTA': 'CONVERTIDO',
        'AUTORIZADA': 'AUTORIZADO',
        'AGENDADA': 'AGENDADO',
        'DESLOCAMENTO': 'EM_DESLOCAMENTO',
        'EXECUCAO': 'EM_ATENDIMENTO',
        'AG_PECA': 'AG_PECA',
        'AG_CLIENTE': 'AG_CLIENTE',
        'AG_APROVACAO': 'AG_APROVACAO',
        'EQ_RETIRADO': 'EQ_RETIRADO',
        'EM_BANCADA': 'EM_BANCADA',
        'AG_DEVOLUCAO': 'AG_DEVOLUCAO',
        'ATIVIDADE_CONCLUIDA': 'ATIVIDADE_CONCLUIDA',
        'EQ_DEVOLVIDO': 'EQ_DEVOLVIDO',
        'SEM_REPARO': 'SEM_REPARO',
        'AG_ACEITE_UNIDADE': 'AG_ACEITE_UNIDADE',
        'FINALIZADA': 'CONCLUIDO',
        'APROVADA': 'ACEITO_FINALIZADO' if call.aceito_em else 'CONCLUIDO',
        'FATURADA': 'CONCLUIDO',
        'CANCELADA': 'CANCELADO',
    }
    target = mapping[order.status]

    from operacao.contract_governance import _atualizar_pausa_sla, _registrar_evento_contratual, notificar_usuarios_contrato
    from operacao.contract_governance_models import VinculoUsuarioContrato

    if order.status == 'FINALIZADA' and call.contrato_id:
        has_unit_workflow = VinculoUsuarioContrato.objects.filter(
            contrato_id=call.contrato_id,
            ativo=True,
            papel__in=('DIRETOR_HOSPITAL', 'GERENTE_UBS', 'SUPERVISOR_CONTRATO'),
        ).exists()
        if has_unit_workflow or call.supervisor_responsavel_id:
            target = 'AG_ACEITE_UNIDADE'

    if call.status != target:
        old = call.status
        _atualizar_pausa_sla(call, old, target)
        call.status = target
        call.equipamento = order.equipamento
        call.equipamento_vinculo_pendente = order.equipamento_vinculo_pendente
        gs.write(call)
        gs.audit(user, 'CHAMADO_ATENDIMENTO', call, {'os': order.pk, 'anterior': old, 'posterior': target})
        if target == 'AG_ACEITE_UNIDADE' and user:
            _registrar_evento_contratual(
                user,
                'EXECUCAO_CONCLUIDA',
                chamado=call,
                ordem=order,
                status_anterior=old,
                status_posterior=target,
                observacao=f'Execução técnica concluída na {order.numero}; aguardando aceite da unidade.',
            )
            notificar_usuarios_contrato(
                call.contrato,
                chave=f'ctr-chamado:{call.pk}:aceite-pendente',
                titulo=f'Aguardando Aceite da Unidade · {call.numero}',
                mensagem=f'{order.numero} concluída pelo técnico; realize o aceite eletrônico.',
                link=f'/contrato-portal/chamados/{call.pk}/',
                papeis_destino=('DIRETOR_HOSPITAL', 'GERENTE_UBS', 'SUPERVISOR_CONTRATO', 'SECRETARIO_SAUDE'),
                unidade_id=call.unidade_id,
                chamado_id=call.pk,
                ordem_id=order.pk,
                event_type='chamado.aguardando_aceite',
                priority=call.prioridade,
            )


def validar_respostas_checklist(order, required=True):
    m.checklist_valido(order.checklist)
    for item in order.checklist:
        if not item.get('tipo'):
            continue
        answer = item.get('resposta')
        answered = answer is not None and answer != ''
        if item.get('tipo') == 'FOTO' and answered and not order.fotos.filter(pk=answer).exists():
            raise ValidationError('Foto do checklist não pertence a esta OS.')
        if item.get('concluido') != answered:
            raise ValidationError('Estado da resposta inconsistente.')
        if required and item.get('obrigatorio') and not answered:
            raise ValidationError('Responda todos os itens obrigatórios do checklist.')


@transaction.atomic
def necessidade_peca(user, pk, form):
    order = OrdemServico.objects.select_for_update().get(pk=pk)
    os_services.autorizar(user, order)
    from .contract_workday import link_order
    link_order(user, order)
    if order.status in m.ENCERRADAS:
        raise ValidationError('OS encerrada não aceita necessidade de peça.')
    need = form.save(commit=False)
    old = m.NecessidadePecaOS.objects.filter(ordem=order, peca=need.peca, deposito=need.deposito, resolvida_em__isnull=True).first()
    if old:
        if (
            old.quantidade != need.quantidade
            or old.urgencia != need.urgencia
            or old.observacoes != need.observacoes
            or old.previsao_atendimento != need.previsao_atendimento
        ):
            raise ValidationError('Necessidade já aberta com outros dados; regularize a ocorrência existente.')
        return old
    need.ordem, need.usuario = order, user
    gs.write(need)
    gs.audit(
        user,
        'OS_PECA_NECESSARIA',
        need,
        {
            'os': order.pk,
            'peca': need.peca_id,
            'quantidade': str(need.quantidade),
            'urgencia': need.urgencia,
            'previsao_atendimento': need.previsao_atendimento.isoformat() if need.previsao_atendimento else '',
        },
    )
    if need.previsao_atendimento:
        order.previsao_atendimento = need.previsao_atendimento
        os_services.salvar_transicao(order)
    from .os_workflow import transicionar_status
    previsao_txt = f' · Previsão: {need.previsao_atendimento.strftime("%d/%m/%Y")}' if need.previsao_atendimento else ''
    obs_peca = f'Peça necessária: {need.peca} ({need.quantidade}){previsao_txt}. {need.observacoes}'.strip()
    if order.status in ('ABERTA', 'AUTORIZADA', 'AGENDADA', 'DESLOCAMENTO', 'EXECUCAO', 'EM_BANCADA', 'EQ_RETIRADO', 'ATIVIDADE_CONCLUIDA'):
        transicionar_status(
            user,
            pk,
            target_status='AG_PECA',
            observacoes=obs_peca,
            previsao_atendimento=need.previsao_atendimento,
            exigir_observacao=False,
            notificar=True,
        )
    from .notifications import deliver
    deliver(
        f'peca-necessaria:{need.pk}',
        'Peça necessária para atendimento',
        f'{order.numero} · {need.peca} · {need.quantidade}{previsao_txt}',
        ['ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'ESTOQUE'],
        '/estoque/necessidades/',
        event_type='os.peca_solicitada',
        ordem_id=order.pk,
        contrato_id=order.contrato_id,
        unidade_id=order.unidade_id,
        priority=need.urgencia,
    )
    return need


@transaction.atomic
def comprar_necessidade(user, pk):
    require(user, 'estoque_escrever')
    need = m.NecessidadePecaOS.objects.get(pk=pk)
    order = OrdemServico.objects.select_for_update().get(pk=need.ordem_id)
    need = m.NecessidadePecaOS.objects.select_for_update().get(pk=pk)
    if need.compra_id and need.compra.status != 'CANCELADA':
        return need.compra
    if need.resolvida_em or order.status in m.ENCERRADAS:
        raise ValidationError('Necessidade encerrada não gera compra.')
    from .stock import need_remaining, valid_lots, active_reservations, total
    g.Peca.objects.select_for_update().get(pk=need.peca_id)
    quantity = need_remaining(need)
    available = max(g.ZERO, total(valid_lots(need.peca, need.deposito)) - total(active_reservations(need.peca, need.deposito)))
    pending = sum((item.quantidade_pendente for item in m.ItemCompra.objects.filter(peca=need.peca, compra__deposito=need.deposito, compra__status__in=['APROVADA', 'PEDIDO']).select_related('compra')), g.ZERO)
    quantity = max(g.ZERO, quantity - available - pending)
    if not quantity:
        raise ValidationError('Necessidade atendida, reservada ou coberta por estoque válido / compra aprovada pendente. Reserve o saldo ou acompanhe o recebimento.')
    purchase = m.Compra.objects.create(
        deposito=need.deposito,
        fornecedor=need.peca.fornecedor,
        necessidade=f'Peça para {order.numero}: {need.observacoes}',
        vencimento=timezone.localdate(),
        previsao_recebimento=need.previsao_atendimento,
        criado_por=user,
    )
    m.ItemCompra.objects.create(compra=purchase, peca=need.peca, quantidade=quantity, custo_unitario=need.peca.custo_aquisicao)
    need.compra = purchase
    gs.write(need)
    gs.audit(user, 'OS_PECA_COMPRA_SOLICITADA', need, {'compra': purchase.pk, 'quantidade': str(quantity)})
    from .notifications import deliver
    assigned_user = order.tecnico.usuario if order.tecnico_id and order.tecnico.usuario_id else None
    deliver(
        f'peca-compra:{need.pk}:{purchase.pk}',
        f'Compra gerada para peça da {order.numero}',
        f'{need.peca} · {quantity} un. · Compra #{purchase.pk}',
        ['ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'ESTOQUE', 'COMPRAS'],
        f'/ordens/{order.pk}/',
        assigned=assigned_user,
        event_type='os.status_alterado',
        ordem_id=order.pk,
        contrato_id=order.contrato_id,
        unidade_id=order.unidade_id,
    )
    return purchase


@transaction.atomic
def resolver_necessidade(user, pk, reason):
    require(user, 'estoque_escrever')
    need = m.NecessidadePecaOS.objects.get(pk=pk)
    OrdemServico.objects.select_for_update().get(pk=need.ordem_id)
    need = m.NecessidadePecaOS.objects.select_for_update().get(pk=pk)
    if not reason.strip():
        raise ValidationError('Informe o motivo da resolução; esta ação não movimenta estoque.')
    if not need.resolvida_em:
        need.resolvida_em = timezone.now()
        gs.write(need)
        gs.audit(user, 'OS_PECA_NECESSIDADE_RESOLVIDA', need, {'motivo': reason, 'os': need.ordem_id})
        for notice in m.Notificacao.objects.filter(chave=f'peca-necessaria:{need.pk}', resolvida_em__isnull=True):
            notice.resolvida_em = need.resolvida_em
            notice.save()
    return need

@transaction.atomic
def saldo_deposito(part):
    """Aloca o saldo legado sem gerar consumo/entrada fictícios."""
    principal, _ = m.Deposito.objects.get_or_create(nome='Principal')
    saldo = m.SaldoDeposito.objects.filter(deposito=principal, peca=part).first()
    if saldo is None:
        other = m.SaldoDeposito.objects.filter(peca=part).aggregate(total=Sum('quantidade'))['total'] or g.ZERO
        saldo = gs.write(m.SaldoDeposito(deposito=principal, peca=part, quantidade=part.quantidade_atual - other))
    return principal

def saldo_movimentar(part, delta, origem=None, destino=None, transferencia=False, quantidade=None):
    default = saldo_deposito(part)
    source = m.Deposito.objects.get(pk=origem, ativo=True) if origem else default
    target = m.Deposito.objects.get(pk=destino, ativo=True) if destino else default
    if transferencia:
        if not origem or not destino or source.pk == target.pk:
            raise ValidationError('Transferência exige dois depósitos ativos diferentes.')
        changes = [(source, -quantidade), (target, quantidade)]
    else:
        selected = source if delta < 0 else target
        changes = [(selected, delta)]
    for deposit, change in sorted(changes, key=lambda item: item[0].pk):
        balance = m.SaldoDeposito.objects.select_for_update().filter(deposito=deposit, peca=part).first()
        if not balance:
            balance = gs.write(m.SaldoDeposito(deposito=deposit, peca=part))
        if balance.quantidade + change < 0:
            raise ValidationError('Saldo insuficiente no depósito de origem.')
        balance.quantidade += change
        gs.write(balance)
    return (source if delta < 0 or transferencia else None, target if delta >= 0 or transferencia else None)

@transaction.atomic
def chamado_os(user, pk, tecnico_id):
    require(user, 'contratos')
    from .planning_services import lock_planning, validate_conflicts
    lock_planning()
    call = m.Chamado.objects.select_for_update().get(pk=pk)
    if call.ordem_id:
        return call.ordem
    if call.status not in ['ABERTO', 'TRIAGEM', 'AG_AGENDAMENTO', 'AGENDADO', 'APROVADO_CONTRATO']:
        raise ValidationError('Chamado precisa estar aberto, em triagem ou aprovado para gerar OS.')
    tech = Tecnico.objects.get(pk=tecnico_id, ativo=True) if tecnico_id else None
    order = OrdemServico(cliente=call.cliente, unidade=call.unidade, equipamento=call.equipamento, tecnico=tech, contrato=call.contrato, contrato_sla_horas=call.sla_horas, prioridade=call.prioridade, tipo_atendimento=call.tipo or 'CORRETIVA', defeito=call.descricao, prazo=call.prazo, agendada_para=call.agendada_para, agendada_ate=call.agendada_ate, status='AGENDADA' if call.agendada_para else 'ABERTA')
    validate_conflicts(user, order, exclude_call_id=call.pk)
    order.save()
    os_services.auditar(order, user, 'CRIACAO', os_services.snapshot(order))
    call.ordem, call.status = order, 'CONVERTIDO'
    gs.write(call)
    gs.audit(user, 'CHAMADO_CONVERTIDO', call, {'ordem': order.pk})
    return order

def datas_plano(plan):
    days = {'DIARIO': 1, 'SEMANAL': 7, 'QUINZENAL': 15, 'PERSONALIZADA': plan.intervalo_dias}
    months = {'MENSAL': 1, 'BIMESTRAL': 2, 'TRIMESTRAL': 3, 'QUADRIMESTRAL': 4, 'SEMESTRAL': 6, 'ANUAL': 12}
    for index in range(1201):
        date = plan.inicio + (timezone.timedelta(days=index * days[plan.periodicidade]) if plan.periodicidade in days else relativedelta(months=index * months[plan.periodicidade]))
        if date > plan.fim:
            return
        if index == 1200:
            raise ValidationError('Divida planos com mais de 1200 ocorrências por equipamento.')
        yield date

@transaction.atomic
def salvar_plano(user, form):
    require(user, 'contratos')
    plan = form.save(commit=False)
    plan.save()
    wanted = {x.pk for x in form.cleaned_data['equipamentos']}
    for link in plan.planoequipamento_set.all():
        if link.equipamento_id not in wanted:
            if plan.ocorrencias.filter(equipamento_id=link.equipamento_id).exists():
                raise ValidationError('Equipamento com agenda gerada deve ser preservado; desative o plano.')
            link.delete()
    for equipment in form.cleaned_data['equipamentos']:
        m.PlanoEquipamento.objects.get_or_create(plano=plan, equipamento=equipment)
    wanted_team = {tech.pk for tech in form.cleaned_data.get('equipe', [])}
    for link in plan.planotecnico_set.all():
        if link.tecnico_id not in wanted_team:
            link.delete()
    for tech in form.cleaned_data.get('equipe', []):
        m.PlanoTecnico.objects.get_or_create(plano=plan, tecnico=tech)
    gerar_plano(user, plan.pk)
    gs.audit(user, 'PLANO_SALVO', plan)
    return plan

@transaction.atomic
def gerar_plano(user, pk):
    require(user, 'contratos')
    plan = m.PlanoPreventivo.objects.select_for_update().get(pk=pk)
    if not plan.ativo:
        return
    dates = list(datas_plano(plan))
    if len(dates) * plan.equipamentos.count() > 10000:
        raise ValidationError('Divida planos com mais de 10.000 ocorrências.')
    for equipment in plan.equipamentos.all():
        for date in dates:
            m.PreventivaProgramada.objects.get_or_create(plano=plan, equipamento=equipment, data=date)

@transaction.atomic
def preventiva_os(user, pk, tecnico_id):
    require(user, 'contratos')
    from .planning_services import lock_planning, validate_conflicts
    lock_planning()
    item = m.PreventivaProgramada.objects.select_for_update().get(pk=pk)
    if item.ordem_id:
        return item.ordem
    if item.situacao == 'CANCELADA':
        raise ValidationError('Plano/ocorrência desativados.')
    tech = Tecnico.objects.get(pk=tecnico_id, ativo=True)
    equipment, plan = item.equipamento, item.plano
    checklist = copy.deepcopy(plan.checklist.itens) if plan.checklist_id else []
    for row in checklist:
        row['concluido'] = False
        row.pop('resposta', None)
    order = OrdemServico(cliente=equipment.cliente, unidade=equipment.unidade, equipamento=equipment, tecnico=tech, contrato=plan.contrato, tipo_atendimento=plan.tipo_manutencao or 'PREVENTIVA', defeito=f'Plano {plan.nome} · {item.data:%d/%m/%Y}', agendada_para=timezone.make_aware(timezone.datetime.combine(item.data, timezone.datetime.min.time()).replace(hour=8)), checklist=checklist, modelo_checklist=plan.checklist, observacoes=plan.observacoes)
    validate_conflicts(user, order, auxiliary_ids=list(plan.equipe.exclude(pk=tech.pk).values_list('pk', flat=True)))
    order.save()
    os_services.salvar_equipe(user, order, plan.equipe.exclude(pk=tech.pk))
    os_services.auditar(order, user, 'CRIACAO', os_services.snapshot(order))
    item.ordem = order
    item.save()
    gs.audit(user, 'PREVENTIVA_OS_GERADA', item, {'ordem': order.pk})
    return order

@transaction.atomic
def checklist_salvar(user, pk, concluded, observations, answers=None):
    order = OrdemServico.objects.select_for_update().get(pk=pk)
    os_services.autorizar(user, order)
    from .contract_workday import link_order
    link_order(user, order)
    if order.status in m.ENCERRADAS:
        raise ValidationError('Atendimento encerrado é imutável.')
    old = copy.deepcopy(order.checklist)
    for index, row in enumerate(order.checklist):
        key = str(index)
        if row.get('tipo'):
            answer = (answers or {}).get(key)
            if row['tipo'] in ['BOOLEANO', 'CONFORMIDADE']:
                if answer in ['true', 'false']:
                    answer = answer == 'true'
            if row['tipo'] == 'FOTO' and answer not in [None, '']:
                try:
                    answer = int(answer)
                except (ValueError, TypeError):
                    raise ValidationError('Foto inválida.')
            row['resposta'] = answer
            row['concluido'] = answer is not None and answer != ''
        else:
            row['concluido'] = key in concluded
        row['observacao'] = observations.get(str(index), '')[:1000]
    validar_respostas_checklist(order, required=False)
    order.revisao += 1
    order.save()
    os_services.auditar(order, user, 'CHECKLIST', {'anterior': old, 'posterior': order.checklist})

@transaction.atomic
def transicao_os(user, pk, action, reason=''):
    from .os_workflow import transicionar_status
    return transicionar_status(
        user,
        pk,
        action=action,
        observacoes=reason,
        exigir_observacao=False,
        notificar=True,
    )

@transaction.atomic
def compra_acao(user, pk, action, quotation_id=None):
    from platform_core.modules import require_capability
    require_capability(user, 'compras')
    purchase = m.Compra.objects.select_for_update().get(pk=pk)
    if action == 'receber' and purchase.status == 'RECEBIDA':
        return purchase
    old = purchase.status
    if action == 'aprovar':
        if old != 'RASCUNHO' or not purchase.itens.exists() or purchase.total <= 0:
            raise ValidationError('Solicitação precisa de itens/valor e estar em rascunho.')
        if quotation_id:
            quotation = purchase.cotacoes.get(pk=quotation_id)
            if quotation.validade < timezone.localdate() or quotation.valor != purchase.total:
                raise ValidationError('Revise validade e preços dos itens para coincidir com a cotação escolhida.')
            purchase.fornecedor = quotation.fornecedor
        if not purchase.fornecedor_id:
            raise ValidationError('Selecione o fornecedor/cotação antes da aprovação.')
        purchase.status = 'APROVADA'
    elif action == 'pedir' and old == 'APROVADA':
        purchase.status = 'PEDIDO'
    elif action == 'receber' and old == 'PEDIDO':
        lines = [{'item_id': item.pk, 'quantidade': item.quantidade_pendente, 'lote': item.lote, 'fabricacao': item.fabricacao, 'validade': item.validade, 'documento': item.documento_entrada} for item in purchase.itens.select_related('peca').order_by('peca_id', 'pk') if item.quantidade_pendente]
        receber_compra(user, pk, lines, uuid.uuid5(uuid.NAMESPACE_URL, f'vertyx:compra:{purchase.organization_id}:{pk}:recebimento-integral'))
        return m.Compra.objects.get(pk=pk)
    elif action == 'cancelar' and old in ['RASCUNHO', 'APROVADA', 'PEDIDO']:
        if purchase.recebimentos.exists():
            raise ValidationError('Compra parcialmente recebida exige regularização do estoque; cancelamento não apaga recebimentos.')
        purchase.status = 'CANCELADA'
    else:
        raise ValidationError('Transição de compra inválida.')
    gs.write(purchase)
    gs.audit(user, 'COMPRA_' + purchase.status, purchase, {'status': {'anterior': old, 'posterior': purchase.status}})
    return purchase


@transaction.atomic
def receber_compra(user, pk, lines, request_id, deposito_id=None, recebido_em=None, documento=''):
    """Entrada incremental pelo estoque oficial; toda falha desfaz recebimento e lotes."""
    from .stock import amount
    from platform_core.modules import require_capability
    require_capability(user, 'compras')
    purchase = m.Compra.objects.select_for_update().get(pk=pk)
    depot = m.Deposito.objects.get(pk=deposito_id or purchase.deposito_id, ativo=True)
    token = uuid.UUID(str(request_id))
    if not lines or len(lines) > 500:
        raise ValidationError('Selecione até 500 itens para receber.')
    normalized = []
    seen = set()
    for data in lines:
        item_id = int(data['item_id'])
        if item_id in seen:
            raise ValidationError('Item repetido no mesmo recebimento.')
        seen.add(item_id)
        quantity = amount(data['quantidade'])
        normalized.append({'item_id': item_id, 'quantidade': str(quantity), 'lote': str(data.get('lote', '')),
                           'fabricacao': data.get('fabricacao').isoformat() if data.get('fabricacao') else None,
                           'validade': data.get('validade').isoformat() if data.get('validade') else None,
                           'documento': str(data.get('documento', documento))})
    normalized.sort(key=lambda line: line['item_id'])
    parameters = {'compra': pk, 'deposito': depot.pk, 'itens': normalized, 'documento': documento, 'data_informada': recebido_em.isoformat() if recebido_em else None}
    previous = m.RecebimentoCompra.objects.filter(request_id=token).first()
    if previous:
        if previous.parametros != parameters:
            raise ValidationError('Identificador de recebimento já utilizado com outros dados.')
        return previous
    if purchase.status != 'PEDIDO':
        raise ValidationError('Somente pedidos podem receber mercadoria.')
    when = recebido_em or timezone.now()
    if when > timezone.now() or when < purchase.criado_em:
        raise ValidationError('Data do recebimento fora do período da compra.')
    items = list(purchase.itens.filter(pk__in=seen).select_related('peca', 'compra').order_by('peca_id', 'pk'))
    if len(items) != len(seen):
        raise ValidationError('Item não pertence a esta compra.')
    # Ordem estável dos locks entre compras diferentes que recebem vários produtos.
    list(g.Peca.objects.select_for_update().filter(pk__in={item.peca_id for item in items}).order_by('pk'))
    try:
        with transaction.atomic():
            receipt = gs.write(m.RecebimentoCompra(compra=purchase, deposito=depot, request_id=token, recebido_em=when, usuario=user, documento=documento, parametros=parameters))
    except (IntegrityError, ValidationError):
        previous = m.RecebimentoCompra.objects.filter(request_id=token).first()
        if previous and previous.parametros == parameters:
            return previous
        raise ValidationError('Identificador de recebimento disputado; nenhuma entrada foi realizada.') from None
    by_id = {line['item_id']: line for line in normalized}
    from datetime import date
    for item in items:
        line = by_id[item.pk]
        quantity = Decimal(line['quantidade'])
        if quantity > item.quantidade_pendente:
            raise ValidationError('Quantidade excede o saldo pendente do item.')
        manufacture = date.fromisoformat(line['fabricacao']) if line['fabricacao'] else None
        expiration = date.fromisoformat(line['validade']) if line['validade'] else None
        if expiration and expiration < timezone.localdate(when):
            raise ValidationError('Não é permitido receber produto já vencido.')
        from .purchase_scope import _execution
        with _execution(user,purchase,depot,item,quantity):
            movement = gs.movimentar(user, item.peca_id, 'ENTRADA', quantity, f'Recebimento {purchase} · {receipt.pk}', destino_id=depot.pk,
                lote_data={'numero': line['lote'], 'fabricacao': manufacture, 'validade': expiration, 'documento_entrada': line['documento'], 'item_compra': item, 'fornecedor': purchase.fornecedor, 'custo_unitario': item.custo_unitario})
        gs.write(m.ItemRecebimentoCompra(recebimento=receipt, item=item, movimentacao=movement, quantidade=quantity, custo_unitario=item.custo_unitario, lote=line['lote'], fabricacao=manufacture, validade=expiration))
    complete = all(item.quantidade_pendente == 0 for item in purchase.itens.select_related('compra'))
    if complete:
        if not purchase.conta_id:
            purchase.conta = gs.write(g.Lancamento(tipo='PAGAR', descricao=str(purchase), fornecedor=purchase.fornecedor, valor=purchase.total, vencimento=purchase.vencimento, criado_por=user))
        purchase.status = 'RECEBIDA'
        gs.write(purchase)
    gs.audit(user, 'COMPRA_RECEBIMENTO', receipt, {'compra': pk, 'itens': normalized, 'concluida': complete, 'conta': purchase.conta_id})
    from .notifications import deliver
    deliver(f'compra-recebida:{receipt.pk}', 'Compra recebida' if complete else 'Recebimento parcial de compra', str(purchase), ['ADMIN', 'GESTOR', 'ESTOQUE'], f'/compras/{pk}/')
    for need in m.NecessidadePecaOS.objects.filter(compra=purchase, resolvida_em__isnull=True).select_related('ordem__tecnico__usuario', 'peca'):
        ord_obj = need.ordem
        assigned_user = ord_obj.tecnico.usuario if ord_obj.tecnico_id and ord_obj.tecnico.usuario_id else None
        deliver(
            f'peca-recebida:{need.pk}:{receipt.pk}',
            f'Peça recebida para {ord_obj.numero}',
            f'{need.peca} disponível no estoque após recebimento da compra #{purchase.pk}.',
            ['ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'ESTOQUE'],
            f'/ordens/{ord_obj.pk}/',
            assigned=assigned_user,
            event_type='os.status_alterado',
            ordem_id=ord_obj.pk,
            contrato_id=ord_obj.contrato_id,
            unidade_id=ord_obj.unidade_id,
        )
    return receipt

@transaction.atomic
def venda_confirmar(user, pk):
    require(user, 'contratos')
    sale = m.Venda.objects.select_for_update().get(pk=pk)
    if sale.status == 'CONFIRMADA':
        return sale
    if sale.status != 'RASCUNHO' or not sale.itens.exists() or sale.total <= 0:
        raise ValidationError('Venda exige itens, total positivo e rascunho.')
    from platform_core.saas_services import verificar_limite
    verificar_limite(sale.organization, 'vendas_mes', erp_code='assistencia')
    for item in sale.itens.select_related('peca').order_by('peca_id'):
        movement = gs.movimentar(user, item.peca_id, 'SAIDA', item.quantidade, str(sale), origem_id=sale.deposito_id, venda_id=sale.pk)
        item.custo_total = movement.valor_custo
        item.custo_unitario = (item.custo_total / item.quantidade).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
        item.save()
    sale.conta = gs.write(g.Lancamento(tipo='RECEBER', descricao=str(sale), cliente=sale.cliente, valor=sale.total, vencimento=sale.vencimento, criado_por=user))
    sale.status = 'CONFIRMADA'
    gs.write(sale)
    gs.audit(user, 'VENDA_CONFIRMADA', sale, {'total': str(sale.total), 'lancamento': sale.conta_id})
    return sale

@transaction.atomic
def caixa(user, conta_id, tipo, valor, date, description, reference=None, *, origem='MANUAL', categoria=None, centro_custo=None, lancamento=None, conta_contraparte=None, documento_ref=''):
    from .commerce_scope import _authorized
    if not _authorized(user,'cash',account_id=conta_id):
        require(user, 'financeiro_escrever')
    account = m.ContaBancaria.objects.select_for_update().get(pk=conta_id, ativo=True)
    amount = positive(valor)
    if tipo not in ['ENTRADA', 'SAIDA'] or date > timezone.localdate() or not description.strip():
        raise ValidationError('Tipo/data/descrição inválidos.')
    ref = reference or uuid.uuid4()
    existing = account.movimentos.filter(referencia=ref).first()
    if existing:
        if (existing.tipo, existing.valor, existing.data, existing.descricao) != (tipo, amount, date, description):
            raise ValidationError('Identificador de caixa já utilizado com outros dados.')
        return existing
    if tipo == 'SAIDA' and not account.permite_saldo_negativo and amount > account.saldo:
        raise ValidationError('Saldo bancário insuficiente; limite negativo não habilitado.')
    movement = gs.write(m.MovimentoCaixa(conta=account, tipo=tipo, valor=amount, data=date, descricao=description, referencia=ref, usuario=user, origem=origem, categoria=categoria, centro_custo=centro_custo, lancamento=lancamento, conta_contraparte=conta_contraparte, documento_ref=documento_ref[:150]))
    gs.audit(user, 'CAIXA_MOVIMENTADO', movement, {'tipo': tipo, 'valor': str(amount)})
    return movement

@transaction.atomic
def transferir_banco(user, origem, destino, amount, date, reference):
    require(user, 'financeiro_escrever')
    if origem == destino:
        raise ValidationError('Contas de origem/destino devem ser diferentes.')
    list(m.ContaBancaria.objects.select_for_update().filter(pk__in=[origem, destino]).order_by('pk'))
    caixa(user, origem, 'SAIDA', amount, date, 'Transferência entre contas', reference, origem='TRANSFERENCIA', conta_contraparte=m.ContaBancaria.objects.get(pk=destino))
    caixa(user, destino, 'ENTRADA', amount, date, 'Transferência entre contas', reference, origem='TRANSFERENCIA', conta_contraparte=m.ContaBancaria.objects.get(pk=origem))

@transaction.atomic
def pagar(user, pk, amount, date, observation='', account_id=None, request_id=None, *, desconto=0, juros=0, multa=0):
    from .commerce_scope import _authorized
    if not _authorized(user,'payment',entry_id=pk):
        require(user, 'financeiro_escrever')
    entry = g.Lancamento.objects.select_for_update().get(pk=pk)
    token = request_id or uuid.uuid4()
    amount = positive(amount)
    discount, interest, fine = (Decimal(value or 0).quantize(Decimal('.01')) for value in (desconto, juros, multa))
    if min(discount, interest, fine) < 0:
        raise ValidationError('Desconto, juros e multa não podem ser negativos.')
    previous = m.Pagamento.objects.filter(request_id=token).first()
    if previous:
        if (previous.lancamento_id, previous.valor, previous.data, previous.conta_id, previous.desconto, previous.juros, previous.multa) != (pk, amount, date, account_id, discount, interest, fine):
            raise ValidationError('Identificador de pagamento já usado com outros dados.')
        return previous
    saldo_ajustado = entry.saldo + interest + fine - discount
    if saldo_ajustado < 0 or entry.status not in ['PENDENTE', 'VENCIDO'] or amount > saldo_ajustado or date > timezone.localdate() or date < entry.data_emissao:
        raise ValidationError('Revise estado, saldo pendente e data do pagamento.')
    try:
        with transaction.atomic():
            if account_id:
                account = m.ContaBancaria.objects.get(pk=account_id, ativo=True)
                caixa(user, account.pk, 'ENTRADA' if entry.tipo == 'RECEBER' else 'SAIDA', amount, date, entry.descricao, token, origem='LANCAMENTO', categoria=entry.categoria, centro_custo=entry.centro_custo, lancamento=entry, documento_ref=str(entry.pk))
            else:
                account = None
            payment = gs.write(m.Pagamento(lancamento=entry, valor=amount, desconto=discount, juros=interest, multa=fine, data=date, conta=account, usuario=user, observacoes=observation, request_id=token))
    except IntegrityError:
        previous = m.Pagamento.objects.filter(request_id=token).first()
        if previous and (previous.lancamento_id, previous.valor, previous.data, previous.conta_id, previous.desconto, previous.juros, previous.multa) == (pk, amount, date, account_id, discount, interest, fine):
            return previous
        raise ValidationError('Identificador de pagamento disputado por outra operação; nenhuma baixa foi realizada.') from None
    gs.write(g.EventoFinanceiro(lancamento=entry, tipo='LIQUIDACAO', valor=amount, data=date, usuario=user, observacao=observation))
    if entry.saldo == 0:
        entry.status, entry.data_liquidacao = 'LIQUIDADO', date
        gs.write(entry)
    gs.audit(user, 'LANCAMENTO_LIQUIDADO' if entry.status == 'LIQUIDADO' else 'PAGAMENTO_PARCIAL', entry, {'valor': str(amount), 'desconto': str(discount), 'juros': str(interest), 'multa': str(fine), 'saldo': str(entry.saldo), 'data': date.isoformat(), 'pagamento':payment.pk, 'request_id':str(token), 'conta':account_id, 'controle_caixa':'BANCARIZADO' if account_id else 'NAO_BANCARIZADO', 'origem_raiz':entry.raiz_financeira.pk})
    return payment

@transaction.atomic
def parcelar(user, pk, quantity, first_date):
    require(user, 'financeiro_escrever')
    entry = g.Lancamento.objects.select_for_update().get(pk=pk)
    if entry.parcelas.exists():
        existing = list(entry.parcelas.select_related('lancamento').order_by('numero'))
        if len(existing) != quantity or existing[0].lancamento.vencimento != first_date:
            raise ValidationError('Lançamento já parcelado com quantidade/data diferentes.')
        return existing
    if entry.status != 'PENDENTE' or entry.pagamentos.exists() or not 2 <= quantity <= 60:
        raise ValidationError('Parcelamento exige conta pendente sem pagamentos e 2 a 60 parcelas.')
    cents = int(entry.valor * 100)
    base, remainder = divmod(cents, quantity)
    portion = Decimal(base) / 100
    if portion < Decimal('.01'):
        raise ValidationError('Valor insuficiente para a quantidade de parcelas.')
    result = []
    for index in range(quantity):
        amount = portion + (Decimal('.01') if index < remainder else g.ZERO)
        part = gs.write(g.Lancamento(tipo=entry.tipo, descricao=f'{entry.descricao} · {index + 1}/{quantity}', cliente=entry.cliente, fornecedor=entry.fornecedor, categoria=entry.categoria, centro_custo=entry.centro_custo, forma_pagamento=entry.forma_pagamento, valor=amount, data_emissao=entry.data_emissao, competencia=entry.competencia, origem_raiz=entry.raiz_financeira, vencimento=first_date + relativedelta(months=index), criado_por=user))
        result.append(m.Parcela.objects.create(origem=entry, lancamento=part, numero=index + 1))
    gs.cancelar_lancamento(user, entry.pk, 'Substituído por parcelas vinculadas, sem baixa de caixa.')
    gs.audit(user, 'LANCAMENTO_PARCELADO', entry, {'parcelas': quantity, 'valor': str(entry.valor)})
    return result

@transaction.atomic
def conciliar(user, pk, movement_id):
    require(user, 'financeiro_escrever')
    row = m.ExtratoBancario.objects.select_for_update().get(pk=pk)
    if row.ignorado:
        raise ValidationError('Um lançamento ignorado não pode ser conciliado.')
    movement = m.MovimentoCaixa.objects.get(pk=movement_id, conta=row.conta)
    expected = movement.valor if movement.tipo == 'ENTRADA' else -movement.valor
    if row.movimento_id or expected != row.valor or movement.data != row.data:
        raise ValidationError('Extrato já conciliado ou valor/data divergentes.')
    row.movimento = movement
    row.save()
    gs.audit(user, 'EXTRATO_CONCILIADO', row, {'movimento': movement.pk})

@transaction.atomic
def conciliar_criar_movimento(user, pk):
    require(user, 'financeiro_escrever')
    row = m.ExtratoBancario.objects.select_for_update().select_related('conta').get(pk=pk)
    if row.movimento_id or row.ignorado:
        raise ValidationError('Extrato já processado ou ignorado.')
    if row.data > timezone.localdate():
        raise ValidationError('Movimento com data futura exige revisão antes de afetar o saldo.')
    reference = uuid.uuid5(uuid.NAMESPACE_URL, f'vertyx-extrato:{row.organization_id}:{row.conta_id}:{row.identificador}')
    movement = caixa(user, row.conta_id, 'ENTRADA' if row.valor > 0 else 'SAIDA', abs(row.valor), row.data, row.descricao, reference, origem='CONCILIACAO', documento_ref=row.identificador)
    row.movimento = movement
    row.save()
    gs.audit(user, 'EXTRATO_MOVIMENTO_CRIADO', row, {'movimento': movement.pk, 'valor': str(row.valor)})
    return movement

@transaction.atomic
def ignorar_extrato(user, pk, motivo=''):
    require(user, 'financeiro_escrever')
    row = m.ExtratoBancario.objects.select_for_update().get(pk=pk)
    if row.movimento_id:
        raise ValidationError('Extrato já conciliado não pode ser ignorado.')
    if row.ignorado:
        return row
    row.ignorado, row.ignorado_em, row.ignorado_por = True, timezone.now(), user
    row.save()
    gs.audit(user, 'EXTRATO_IGNORADO', row, {'motivo': motivo.strip()[:500]})
    return row

@transaction.atomic
def importar_extrato(user, account_id, upload):
    require(user, 'financeiro_escrever')
    account = m.ContaBancaria.objects.get(pk=account_id, ativo=True)
    from .finance_import import parse_statement
    try:
        rows = parse_statement(upload)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValidationError(str(exc)) from None
    created, skipped = 0, 0
    for item in rows:
        if m.ExtratoBancario.objects.filter(conta=account, identificador=item['identificador']).exists():
            skipped += 1
            continue
        try:
            with transaction.atomic():
                row = m.ExtratoBancario(conta=account, **item)
                row.save()
        except IntegrityError:
            skipped += 1
            continue
        created += 1
    gs.audit(user, 'EXTRATO_IMPORTADO', account, {'criados': created, 'duplicados': skipped, 'formato': upload.name.rsplit('.', 1)[-1].lower()})
    return {'criados': created, 'duplicados': skipped, 'total': len(rows)}

@transaction.atomic
def documento_salvar(user, form):
    from .permissions import document_allowed
    document = form.save(commit=False)
    document.enviado_por = user
    document.clean()
    if not document_allowed(user, document, writing=True):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied('Documento fora da função/OS atribuída.')
    from platform_core.saas_services import verificar_limite
    verificar_limite(document.organization, 'armazenamento_mb', incremento=document.arquivo.size, erp_code='assistencia')
    document.sha256 = hashlib.sha256(document.arquivo.read()).hexdigest()
    document.arquivo.seek(0)
    document.save()
    gs.audit(user, 'DOCUMENTO_ENVIADO', document, {'sha256': document.sha256})
    return document
