import hashlib
import json
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from .models import (
    OrdemServico,
    Auditoria,
    Localizacao,
    Foto,
    Conferencia,
    Assinatura,
    Status,
    StatusAtividadeTecnica,
    STATUS_ENCERRADOS_OS,
    STATUS_BLOQUEIO_ENCERRAMENTO,
    AtendimentoOS,
    HistoricoStatusOS,
)
from platform_core.access import require_erp, has_erp_access, effective_role
from platform_core.context import current_organization


def validar_pode_encerrar(ordem):
    """Regra 7: bloqueia encerramento automático/definitivo com pendências de peça, reparo ou devolução."""
    if ordem.necessidades_pecas.filter(resolvida_em__isnull=True).exists():
        raise ValidationError('Não é possível encerrar a OS enquanto houver peças necessárias pendentes.')
    if ordem.equipamento_retirado and not ordem.equipamento_devolvido:
        raise ValidationError('Não é possível encerrar a OS com equipamento retirado sem termo de devolução assinado.')
    if ordem.aguardando_devolucao:
        raise ValidationError('Não é possível encerrar a OS enquanto o equipamento estiver aguardando devolução.')
    if ordem.possui_pendencia_reparo:
        raise ValidationError('Não é possível encerrar a OS enquanto houver pendência de reparo em aberto.')
    if ordem.status in STATUS_BLOQUEIO_ENCERRAMENTO:
        raise ValidationError(f'Não é possível encerrar a OS no status "{ordem.get_status_display()}". Regularize as pendências antes de encerrar.')


def sincronizar_condicao_equipamento(ordem, condicao):
    """Atualiza condição operacional do equipamento sem confundir com o status da OS/visita."""
    if not condicao or not ordem.equipamento_id:
        return
    if condicao in ('OK', 'RESTRICAO', 'INOPERANTE', 'DESATIVADO') and ordem.equipamento.situacao_operacional != condicao:
        eq = ordem.equipamento
        eq.situacao_operacional = condicao
        eq.save(update_fields=['situacao_operacional'])


def registrar_historico_status(
    ordem,
    user,
    *,
    status_os_anterior='',
    status_os_novo='',
    status_atividade_anterior='',
    status_atividade_novo='',
    condicao_equipamento_anterior='',
    condicao_equipamento_novo='',
    origem='WEB',
    observacoes='',
    atendimento=None,
    dados_extras=None,
):
    from contas.models import Tecnico
    tech = getattr(ordem, 'tecnico', None)
    if user and getattr(user, 'is_tecnico', False):
        user_tech = Tecnico.objects.filter(usuario=user, organization_id=ordem.organization_id).first()
        if user_tech:
            tech = user_tech
    return HistoricoStatusOS.objects.create(
        ordem=ordem,
        atendimento=atendimento,
        usuario=user,
        tecnico=tech,
        status_os_anterior=status_os_anterior or '',
        status_os_novo=status_os_novo or ordem.status,
        status_atividade_anterior=status_atividade_anterior or '',
        status_atividade_novo=status_atividade_novo or ordem.status_atividade,
        condicao_equipamento_anterior=condicao_equipamento_anterior or '',
        condicao_equipamento_novo=condicao_equipamento_novo or ordem.condicao_equipamento,
        origem=origem,
        observacoes=(observacoes or '').strip(),
        dados_extras=dados_extras or {},
    )


def gestor(user):
    return has_erp_access(user) and effective_role(user) in ['ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA']


def autorizar(user, ordem=None, administrativo=False):
    require_erp(user)
    if ordem and ordem.organization_id != current_organization().pk:
        raise PermissionDenied('OS de outra organização.')
    if gestor(user):
        return
    if not administrativo and user.is_authenticated and user.is_active and user.is_tecnico and ordem and ((ordem.tecnico_id and ordem.tecnico.usuario_id == user.pk) or ordem.auxiliares.filter(usuario=user, ativo=True).exists()):
        from operacao.contract_workday import check
        from operacao.field_travel import conferir_unidade
        conferir_unidade(user, ordem)
        check(user, ordem)
        return
    raise PermissionDenied('Você não tem autorização para esta OS.')


def visiveis(user, destinos=False):
    qs = OrdemServico.objects.select_related('cliente', 'unidade', 'equipamento', 'tecnico')
    if not has_erp_access(user):
        return qs.none()
    if gestor(user):
        return qs
    if user.is_authenticated and user.is_active and user.is_tecnico:
        rows = qs.filter(Q(tecnico__usuario=user) | Q(auxiliares__usuario=user, auxiliares__ativo=True)).distinct()
        if destinos:
            return rows
        from operacao.contract_workday import blocked
        from operacao.field_travel import filtrar_ordens
        rows = filtrar_ordens(user, rows)
        return rows.exclude(pk__in=[row.pk for row in rows if blocked(user, row)])
    return qs.none()


def auditar(ordem, user, acao, alteracoes=None, justificativa=''):
    from platform_core.contingency import journey_suspended
    if journey_suspended():
        alteracoes = {**(alteracoes or {}), 'modo_operacional': 'CONTINGENCIA_JORNADA_CONTRATUAL'}
    row = Auditoria.objects.create(ordem=ordem, usuario=user, acao=acao, alteracoes=alteracoes or {}, justificativa=justificativa)
    from operacao.notifications import event
    event(user, acao, ordem)
    from operacao.services import sincronizar_chamado
    sincronizar_chamado(user, ordem)
    return row


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def datahora(value):
    return timezone.localtime(value).isoformat() if value else ''


def endereco(obj):
    return ', '.join(str(v).strip() for v in [obj.endereco, obj.numero, getattr(obj, 'bairro', ''), obj.cidade, obj.uf] if str(v).strip()) or 'Endereço não informado'


def geo_data(geo):
    if not geo:
        return {'resultado': 'Não registrada', 'latitude': '', 'longitude': '', 'precisao': '', 'data': '', 'usuario': '', 'mapa': ''}
    return {'resultado': geo.get_resultado_display(), 'latitude': str(geo.latitude) if geo.latitude is not None else '', 'longitude': str(geo.longitude) if geo.longitude is not None else '', 'precisao': str(geo.precisao) if geo.precisao is not None else '', 'data': datahora(geo.registrado_em), 'usuario': str(geo.usuario), 'mapa': geo.mapa_url}


def snapshot(ordem, final=None):
    ordem.validate_tenant()
    cliente, unidade, equipamento, tecnico = ordem.cliente, ordem.unidade, ordem.equipamento, ordem.tecnico
    inicio = ordem.localizacoes.filter(ciclo=ordem.ciclo, evento='INICIO').first()
    dados = {
        'organization': {'id': str(ordem.organization.public_id), 'nome': ordem.organization.display_name, 'razao_social': ordem.organization.razao_social, 'cnpj': ordem.organization.cnpj_formatado, 'email': ordem.organization.email, 'telefone': ordem.organization.telefone, 'details': ordem.organization.document_details, 'logo_key': ordem.organization.logo_key},
        'numero': ordem.numero, 'codigo': str(ordem.codigo), 'ciclo': ordem.ciclo, 'pdf_modelo': 2,
        'status': 'Finalizada' if final else ordem.get_status_display(),
        'status_atividade': ordem.get_status_atividade_display(),
        'condicao_equipamento': ordem.condicao_equipamento_efetiva_display,
        'equipamento_retirado': bool(ordem.equipamento_retirado),
        'equipamento_devolvido': bool(ordem.equipamento_devolvido),
        'setor': (equipamento.setor if equipamento else '') or (unidade.setor if unidade else ''),
        'responsavel': unidade.responsavel_local if unidade and unidade.responsavel_local else cliente.responsavel,
        'condicao_final': ordem.get_condicao_final_display() if ordem.condicao_final else 'Não registrada no atendimento',
        'pendencias': '\n'.join(filter(None,[ordem.pendencias_tecnicas]+[f"{r['item']}: {r.get('observacao', '')}" for r in ordem.checklist if not r.get('concluido')])),
        'duracao_tecnica': str(final.registrado_em - ordem.inicio) if final and ordem.inicio else str(ordem.conclusao - ordem.inicio) if ordem.conclusao and ordem.inicio else '',
        'cliente_id': cliente.pk, 'cliente': str(cliente), 'documento': cliente.cpf_cnpj,
        'cliente_endereco': endereco(cliente),
        'cliente_telefone': cliente.telefone, 'cliente_email': cliente.email,
        'unidade_id': unidade.pk if unidade else None, 'unidade': str(unidade) if unidade else 'Sem unidade',
        'local': endereco(unidade) if unidade else endereco(cliente),
        'equipamento_id': equipamento.pk if equipamento else None,
        'equipamento': equipamento.nome if equipamento else 'Atendimento sem equipamento vinculado',
        'patrimonio': (equipamento.patrimonio or equipamento.codigo_interno) if equipamento else '',
        'serie': equipamento.numero_serie if equipamento else '',
        'fabricante': equipamento.fabricante if equipamento else '',
        'modelo': equipamento.modelo if equipamento else '',
        'equipamento_vinculo_pendente': bool(ordem.equipamento_vinculo_pendente),
        'tecnico_id': tecnico.pk if tecnico else None, 'tecnico': tecnico.nome if tecnico else 'Não atribuído', 'registro_profissional': tecnico.registro_profissional if tecnico else '',
        'tipo': ordem.get_tipo_atendimento_display(), 'defeito': ordem.defeito,
        'diagnostico': ordem.diagnostico, 'servico_executado': ordem.servico_executado,
        'pecas': ordem.pecas, 'observacoes': ordem.observacoes, 'abertura': datahora(ordem.abertura),
        'inicio': datahora(ordem.inicio), 'conclusao': datahora(final.registrado_em if final else ordem.conclusao),
        'localizacao_inicio': geo_data(inicio), 'localizacao_final': geo_data(final),
        'fotos': [{'id': f.pk, 'descricao': f.descricao, 'sha256': f.sha256, 'data': datahora(f.criado_em), 'usuario': str(f.usuario)} for f in ordem.fotos.order_by('pk')],
    }
    from gestao.services import pecas_snapshot
    stock = pecas_snapshot(ordem)
    if stock:
        dados['pecas_estoque'] = [{k:item[k] for k in ['sku','descricao','tipo','quantidade','variacao','movimentacao']} | {'lotes':[{k:lot[k] for k in ['numero','quantidade']} for lot in item['lotes']]} for item in stock]
        dados['pecas'] = '\n'.join(filter(None, [ordem.pecas] + [f"{item['tipo']}: {item['sku']} · {item['descricao']} · {item['quantidade']}" for item in stock]))
    if ordem.contrato_id:
        dados['contrato'] = ordem.contrato.numero
    if ordem.prioridade and ordem.prioridade != 'NORMAL':
        dados['prioridade'] = ordem.get_prioridade_display()
    if ordem.checklist:
        import copy
        dados['checklist'] = copy.deepcopy(ordem.checklist)
    for name in ['causa_provavel', 'solucao', 'recomendacoes', 'materiais']:
        if getattr(ordem, name):
            dados[name] = getattr(ordem, name)
    team = list(ordem.auxiliares.values_list('nome', flat=True))
    if team:
        dados['auxiliares'] = team
    categories = dict(ordem.fotos.values_list('pk', 'categoria'))
    for photo in dados['fotos']:
        if categories.get(photo['id']):
            photo['categoria'] = dict(Foto._meta.get_field('categoria').choices)[categories[photo['id']]]
    return dados


def salvar_transicao(ordem):
    ordem._transicao_autorizada = True
    try:
        ordem.save()
    finally:
        ordem._transicao_autorizada = False


def salvar_equipe(user, ordem, technicians):
    from .models import TecnicoAuxiliar
    autorizar(user, ordem, administrativo=True)
    wanted = {tech.pk for tech in technicians}
    for link in ordem.vinculos_auxiliares.all():
        if link.tecnico_id not in wanted:
            link.delete()
    for tech in technicians:
        TecnicoAuxiliar.objects.get_or_create(ordem=ordem, tecnico=tech)


def aplicar_modelo_checklist(ordem):
    import copy
    if not ordem.modelo_checklist_id:
        return
    model = ordem.modelo_checklist
    equipment = ordem.equipamento
    if not model.ativo:
        raise ValidationError('Modelo de checklist inativo.')
    if equipment:
        if any(expected and str(actual).casefold() != str(expected).casefold() for expected, actual in [(model.categoria_id, equipment.categoria_id), (model.tipo_equipamento, equipment.tipo), (model.fabricante, equipment.fabricante), (model.modelo, equipment.modelo), (model.tipo_servico, ordem.tipo_atendimento)]):
            raise ValidationError('Modelo de checklist não se aplica ao equipamento/serviço.')
    elif model.tipo_servico and model.tipo_servico.casefold() != str(ordem.tipo_atendimento).casefold():
        raise ValidationError('Modelo de checklist não se aplica ao tipo de serviço.')
    # Execução tem sua própria cópia; editar o modelo jamais reescreve respostas.
    if not ordem.checklist:
        ordem.checklist = copy.deepcopy(model.itens)
        for item in ordem.checklist:
            item['concluido'] = False
            item.pop('resposta', None)
        ordem.save()


@transaction.atomic
def criar(user, form):
    from operacao.technician_access import (
        authorized_equipments_queryset,
        autorizar_cliente_unidade_tecnico,
        has_disabled_technician_profile,
        resolve_field_technician_profile,
        technician_scope,
    )
    from platform_core.access import effective_role, require_erp
    require_erp(user)
    is_tech = not gestor(user) and effective_role(user) == 'TECNICO'
    if not gestor(user):
        if not is_tech:
            raise PermissionDenied('Você não tem autorização para abrir Ordem de Serviço.')
        if not technician_scope(user)['client_ids'] or has_disabled_technician_profile(user):
            raise PermissionDenied('Técnico sem cliente ou contrato autorizado para abrir OS em campo.')
    from platform_core.saas_services import verificar_limite
    verificar_limite(current_organization(), 'ordens_mes')
    from operacao.planning_services import lock_planning, validate_conflicts
    lock_planning()
    ordem = form.save(commit=False)
    aux_list = list(form.cleaned_data.get('auxiliares', []))
    if is_tech:
        from operacao.field_travel import conferir_unidade, vincular_destino
        conferir_unidade(user, ordem)
        autorizar_cliente_unidade_tecnico(
            user,
            cliente_id=ordem.cliente_id,
            unidade_id=ordem.unidade_id,
            contrato_id=ordem.contrato_id,
        )
        if ordem.equipamento_id and not authorized_equipments_queryset(
            user, cliente_id=ordem.cliente_id, unidade_id=ordem.unidade_id, include_unlinked=True
        ).filter(pk=ordem.equipamento_id).exists():
            raise PermissionDenied('Equipamento fora do escopo autorizado para este técnico.')
        tech_profile = resolve_field_technician_profile(user, create_if_missing=True)
        if not tech_profile:
            raise PermissionDenied('Técnico ativo necessário para abrir Ordem de Serviço em campo.')
        ordem.tecnico = tech_profile
        aux_list = []
    if ordem.contrato_id and getattr(ordem.contrato, 'sla_horas', None):
        ordem.contrato_sla_horas = ordem.contrato.sla_horas
        if not ordem.prazo:
            ordem.prazo = timezone.now() + timezone.timedelta(hours=ordem.contrato.sla_horas)
    validate_conflicts(user, ordem, auxiliary_ids=[tech.pk for tech in aux_list])
    ordem.save()
    if is_tech:
        vincular_destino(user, ordem)
    if aux_list or not is_tech:
        salvar_equipe(user, ordem, aux_list)
    aplicar_modelo_checklist(ordem)
    registrar_historico_status(
        ordem,
        user,
        status_os_anterior='',
        status_os_novo=ordem.status,
        status_atividade_anterior='',
        status_atividade_novo=ordem.status_atividade,
        condicao_equipamento_novo=ordem.condicao_equipamento or ordem.condicao_final,
        origem='PWA' if is_tech else 'WEB',
        observacoes='Abertura da Ordem de Serviço em campo.' if is_tech else 'Abertura da Ordem de Serviço.',
    )
    auditar(ordem, user, 'CRIACAO', snapshot(ordem))
    return ordem


@transaction.atomic
def regularizar_vinculo_equipamento_os(user, ordem_id, *, equipamento_id=None, unidade_id=None, vincular_na_unidade=True):
    """Permite regularizar posteriormente o vínculo entre OS, unidade e equipamento."""
    from equipamentos.models import Equipamento
    from clientes.models import Unidade
    from operacao.contract_governance_models import EventoFluxoContratual

    ordem = OrdemServico.objects.select_for_update().get(pk=ordem_id)
    autorizar(user, ordem)
    if ordem.status in ['FINALIZADA', 'APROVADA', 'FATURADA', 'CANCELADA']:
        raise ValidationError('OS encerrada exige reabertura antes de regularizar cadastro.')

    old_eq, old_un = ordem.equipamento_id, ordem.unidade_id
    if unidade_id:
        ordem.unidade = Unidade.objects.get(pk=unidade_id, cliente=ordem.cliente)
    if equipamento_id:
        eq = Equipamento.objects.get(pk=equipamento_id, cliente=ordem.cliente)
        if vincular_na_unidade and ordem.unidade_id and not eq.unidade_id:
            eq.unidade = ordem.unidade
            eq.save()
        ordem.equipamento = eq
    elif vincular_na_unidade and ordem.equipamento_id and ordem.unidade_id and not ordem.equipamento.unidade_id:
        eq = ordem.equipamento
        eq.unidade = ordem.unidade
        eq.save()
    ordem.revisao += 1
    ordem.save()
    auditar(ordem, user, 'VINCULO_REGULARIZADO', {'equipamento': {'anterior': old_eq, 'posterior': ordem.equipamento_id}, 'unidade': {'anterior': old_un, 'posterior': ordem.unidade_id}})
    if ordem.contrato_id:
        EventoFluxoContratual.objects.create(
            ordem=ordem,
            contrato=ordem.contrato,
            usuario=user,
            papel=effective_role(user),
            acao='VINCULO_REGULARIZADO',
            status_anterior=ordem.status,
            status_posterior=ordem.status,
            observacao=f'Vínculo regularizado (Unidade #{ordem.unidade_id} / Equipamento #{ordem.equipamento_id}).',
        )
    return ordem


@transaction.atomic
def editar(user, pk, data):
    from .forms import OrdemForm
    from operacao.planning_services import lock_planning, validate_conflicts
    lock_planning()
    ordem = OrdemServico.objects.select_for_update().get(pk=pk)
    schedule_before=(ordem.tecnico_id,ordem.agendada_para,ordem.agendada_ate)
    autorizar(user, ordem)
    from operacao.contract_workday import link_order
    if not gestor(user) or ordem.status == Status.EXECUCAO:
        link_order(user, ordem)
    if ordem.status in ['FINALIZADA', 'APROVADA', 'FATURADA', 'CANCELADA']:
        raise ValidationError('Reabra a OS antes de editar.')
    form = OrdemForm(data, instance=ordem, operacional=not gestor(user))
    before = snapshot(ordem)
    if not form.is_valid():
        return ordem, form
    if form.cleaned_data['revisao'] != ordem.revisao:
        raise ValidationError('A OS mudou em outra sessão. Recarregue antes de editar.')
    if gestor(user):
        validate_conflicts(user,ordem, auxiliary_ids=[tech.pk for tech in form.cleaned_data.get('auxiliares', [])])
    cond_antes = before.get('condicao_equipamento', '')
    cond_final_antes = ordem.condicao_final
    ordem.revisao += 1
    form.save()
    if not ordem.condicao_equipamento and ordem.condicao_final:
        ordem.condicao_equipamento = ordem.condicao_final
        ordem.save(update_fields=['condicao_equipamento'])
    if ordem.condicao_equipamento and ordem.condicao_equipamento != cond_antes:
        sincronizar_condicao_equipamento(ordem, ordem.condicao_equipamento)
        registrar_historico_status(
            ordem,
            user,
            status_os_anterior=ordem.status,
            status_os_novo=ordem.status,
            status_atividade_anterior=ordem.status_atividade,
            status_atividade_novo=ordem.status_atividade,
            condicao_equipamento_anterior=cond_antes,
            condicao_equipamento_novo=ordem.condicao_equipamento,
            origem='PWA_TECNICO' if effective_role(user) == 'TECNICO' else 'WEB',
            observacoes='Atualização da condição operacional do equipamento no atendimento.',
        )
    elif cond_final_antes != ordem.condicao_final and ordem.condicao_final:
        sincronizar_condicao_equipamento(ordem, ordem.condicao_final)
    if 'auxiliares' in form.cleaned_data:
        salvar_equipe(user, ordem, form.cleaned_data['auxiliares'])
    aplicar_modelo_checklist(ordem)
    after = snapshot(ordem)
    changes = {k: {'anterior': before.get(k), 'posterior': after.get(k)} for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
    if schedule_before != (ordem.tecnico_id,ordem.agendada_para,ordem.agendada_ate):
        changes['agenda']={'anterior':[str(value) for value in schedule_before],'posterior':[str(value) for value in (ordem.tecnico_id,ordem.agendada_para,ordem.agendada_ate)]}
    auditar(ordem, user, 'ALTERACAO_APOS_REABERTURA' if ordem.ciclo > 1 else 'ALTERACAO', changes)
    return ordem, None


def registrar_geo(ordem, user, evento, data):
    geo = Localizacao.objects.create(ordem=ordem, usuario=user, ciclo=ordem.ciclo, evento=evento, **data)
    auditar(ordem, user, 'GEOLOCALIZACAO_' + evento, geo_data(geo))
    return geo


@transaction.atomic
def iniciar(user, pk, data, *, origem='WEB', observacoes=''):
    ordem = OrdemServico.objects.select_for_update().get(pk=pk)
    autorizar(user, ordem)
    from operacao.contract_workday import link_order
    link_order(user, ordem)
    allowed_start = [
        Status.ABERTA,
        Status.AUTORIZADA,
        Status.AGENDADA,
        Status.DESLOCAMENTO,
        Status.ATIVIDADE_CONCLUIDA,
        Status.AG_PECA,
        Status.AG_APROVACAO,
        Status.AG_CLIENTE,
        Status.EQ_RETIRADO,
        Status.EM_BANCADA,
        Status.AG_DEVOLUCAO,
        Status.EQ_DEVOLVIDO,
        Status.SEM_REPARO,
    ]
    if ordem.status not in allowed_start:
        raise ValidationError('Somente uma OS em aberto ou pendente pode iniciar/retomar atendimento.')
    if not ordem.tecnico_id:
        raise ValidationError('Atribua um técnico antes de iniciar o atendimento.')
    from operacao.field_travel import vincular_destino
    vincular_destino(user, ordem, iniciar_atendimento=True)
    old = ordem.status
    old_atividade = ordem.status_atividade
    if not ordem.inicio:
        ordem.inicio = timezone.now()
    ordem.status = Status.EXECUCAO
    ordem.status_atividade = StatusAtividadeTecnica.EM_ATENDIMENTO
    ordem.revisao += 1
    if not Localizacao.objects.filter(ordem=ordem, ciclo=ordem.ciclo, evento='INICIO').exists():
        registrar_geo(ordem, user, 'INICIO', data)
    active_visit = ordem.atendimentos.exclude(status_atividade__in=[StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA, StatusAtividadeTecnica.CANCELADA]).order_by('-sequencia').first()
    if not active_visit:
        next_seq = (ordem.atendimentos.order_by('-sequencia').values_list('sequencia', flat=True).first() or 0) + 1
        active_visit = AtendimentoOS.objects.create(
            organization=ordem.organization,
            ordem=ordem,
            sequencia=next_seq,
            ciclo=ordem.ciclo,
            tecnico=ordem.tecnico,
            usuario_responsavel=user,
            tipo_visita='RETORNO' if next_seq > 1 else 'CAMPO',
            status_atividade=StatusAtividadeTecnica.EM_ATENDIMENTO,
            condicao_equipamento_momento=ordem.condicao_equipamento,
            status_os_resultante=Status.EXECUCAO,
            observacoes=observacoes or ('Novo atendimento iniciado.' if next_seq > 1 else 'Atendimento iniciado em campo.'),
            geo_resultado=data.get('resultado', ''),
            latitude=data.get('latitude'),
            longitude=data.get('longitude'),
            precisao=data.get('precisao'),
        )
    else:
        active_visit.status_atividade = StatusAtividadeTecnica.EM_ATENDIMENTO
        active_visit.status_os_resultante = Status.EXECUCAO
        active_visit.save(update_fields=['status_atividade', 'status_os_resultante'])
    salvar_transicao(ordem)
    registrar_historico_status(
        ordem,
        user,
        status_os_anterior=old,
        status_os_novo=Status.EXECUCAO,
        status_atividade_anterior=old_atividade,
        status_atividade_novo=StatusAtividadeTecnica.EM_ATENDIMENTO,
        condicao_equipamento_anterior=ordem.condicao_equipamento,
        condicao_equipamento_novo=ordem.condicao_equipamento,
        origem='PWA_TECNICO' if effective_role(user) == 'TECNICO' else origem,
        observacoes=observacoes or 'Atendimento técnico iniciado.',
        atendimento=active_visit,
    )
    auditar(ordem, user, 'INICIO', {'inicio': datahora(ordem.inicio), 'status': {'anterior': old, 'posterior': Status.EXECUCAO}, 'visita': active_visit.sequencia}, observacoes)
    return ordem


@transaction.atomic
def adicionar_foto(user, pk, data):
    ordem = OrdemServico.objects.select_for_update().get(pk=pk)
    autorizar(user, ordem)
    from operacao.contract_workday import link_order
    link_order(user, ordem)
    if ordem.status in STATUS_ENCERRADOS_OS:
        raise ValidationError('OS encerrada não permite anexar novas fotos.')
    arquivo = data['arquivo']
    from platform_core.saas_services import verificar_limite
    verificar_limite(ordem.organization, 'armazenamento_mb', incremento=arquivo.size)
    raw = arquivo.read()
    arquivo.seek(0)
    foto = Foto.objects.create(ordem=ordem, usuario=user, arquivo=arquivo, descricao=data['descricao'], categoria=data.get('categoria', ''), sha256=hashlib.sha256(raw).hexdigest())
    ordem.revisao += 1
    ordem.save()
    auditar(ordem, user, 'FOTO_ADICIONADA', {'foto': foto.pk, 'sha256': foto.sha256})
    return foto


@transaction.atomic
def preparar(user, pk, data):
    ordem = OrdemServico.objects.select_for_update().get(pk=pk)
    autorizar(user, ordem)
    from operacao.contract_workday import link_order
    link_order(user, ordem)
    validar_pode_encerrar(ordem)
    allowed_prepare = [Status.EXECUCAO, Status.ATIVIDADE_CONCLUIDA, Status.EQ_DEVOLVIDO, Status.SEM_REPARO]
    if ordem.status not in allowed_prepare or not ordem.diagnostico.strip() or not ordem.servico_executado.strip():
        raise ValidationError('Registre diagnóstico e serviço executado sem pendências abertas antes da conferência.')
    from operacao.services import validar_respostas_checklist
    validar_respostas_checklist(ordem)
    if any(row.get('obrigatorio') and not row.get('concluido') for row in ordem.checklist):
        raise ValidationError('Conclua os itens obrigatórios do checklist antes de assinar.')
    final = registrar_geo(ordem, user, 'FINAL', data)
    dados = snapshot(ordem, final)
    return Conferencia.objects.create(ordem=ordem, usuario=user, revisao=ordem.revisao, ciclo=ordem.ciclo, dados=dados, digest=digest(dados), localizacao_final=final, issuer=dados['organization'])


@transaction.atomic
def finalizar(user, pk, conferencia_id, data):
    import base64
    ordem = OrdemServico.objects.select_for_update().get(pk=pk)
    autorizar(user, ordem)
    from operacao.contract_workday import link_order
    link_order(user, ordem)
    validar_pode_encerrar(ordem)
    conferencia = Conferencia.objects.get(pk=conferencia_id, ordem=ordem, usuario=user)
    allowed_finish = [Status.EXECUCAO, Status.ATIVIDADE_CONCLUIDA, Status.EQ_DEVOLVIDO, Status.SEM_REPARO]
    if ordem.status not in allowed_finish or conferencia.ciclo != ordem.ciclo or conferencia.revisao != ordem.revisao:
        raise ValidationError('OS alterada ou finalizada. Faça uma nova conferência.')
    if timezone.now() - conferencia.criado_em > timezone.timedelta(minutes=30):
        raise ValidationError('Conferência expirada. Solicite novamente a localização e confira os dados.')
    if digest(snapshot(ordem, conferencia.localizacao_final)) != conferencia.digest:
        raise ValidationError('Os dados conferidos mudaram. Faça uma nova conferência.')
    tecnico_image=data.get('imagem_tecnico','')
    from operacao.contract_workday import config
    cfg=config(ordem)
    if cfg and cfg.exigir_inicio and not tecnico_image:
        raise ValidationError('Colete também a assinatura técnica para concluir a OS deste contrato.')
    if cfg and cfg.exigir_inicio and not (ordem.condicao_final or ordem.condicao_equipamento):
        raise ValidationError('Registre a condição final do equipamento antes de concluir esta OS contratual.')
    old_status = ordem.status
    old_atividade = ordem.status_atividade
    old_cond = ordem.condicao_equipamento
    if not ordem.condicao_equipamento and ordem.condicao_final:
        ordem.condicao_equipamento = ordem.condicao_final
    assinatura = Assinatura.objects.create(ordem=ordem, conferencia=conferencia, ciclo=ordem.ciclo, nome=data['nome'], cargo=data['cargo'], imagem=data['imagem'], imagem_sha256=hashlib.sha256(base64.b64decode(data['imagem'])).hexdigest(), usuario=user, imagem_tecnico=tecnico_image, imagem_tecnico_sha256=hashlib.sha256(base64.b64decode(tecnico_image)).hexdigest() if tecnico_image else '')
    ordem.conclusao = conferencia.localizacao_final.registrado_em
    ordem.status = Status.FINALIZADA
    ordem.status_atividade = StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA
    ordem.revisao += 1
    salvar_transicao(ordem)
    for atendimento in ordem.atendimentos.exclude(status_atividade__in=[StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA, StatusAtividadeTecnica.CANCELADA]):
        atendimento.status_atividade = StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA
        atendimento.concluido_em = atendimento.concluido_em or ordem.conclusao
        atendimento.status_os_resultante = Status.FINALIZADA
        atendimento.manter_os_aberta = False
        atendimento.save(update_fields=['status_atividade', 'concluido_em', 'status_os_resultante', 'manter_os_aberta'])
    if ordem.condicao_equipamento:
        sincronizar_condicao_equipamento(ordem, ordem.condicao_equipamento)
    registrar_historico_status(
        ordem,
        user,
        status_os_anterior=old_status,
        status_os_novo=Status.FINALIZADA,
        status_atividade_anterior=old_atividade,
        status_atividade_novo=StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA,
        condicao_equipamento_anterior=old_cond,
        condicao_equipamento_novo=ordem.condicao_equipamento,
        origem='PWA_TECNICO' if effective_role(user) == 'TECNICO' else 'WEB',
        observacoes=f'OS concluída e assinada por {data["nome"]} ({data["cargo"]}).',
    )
    auditar(ordem, user, 'ASSINATURA', {'assinatura': assinatura.pk, 'conferencia_sha256': conferencia.digest, 'imagem_sha256': assinatura.imagem_sha256})
    auditar(ordem, user, 'FINALIZACAO', {'status': {'anterior': old_status, 'posterior': Status.FINALIZADA}, 'conclusao': datahora(ordem.conclusao)})
    from gestao.services import gerar_da_os
    gerar_da_os(user, ordem)
    from operacao.models import PreventivaProgramada
    occurrence = PreventivaProgramada.objects.filter(ordem=ordem).first()
    if occurrence:
        plan = occurrence.plano
        completed = timezone.localdate(ordem.conclusao)
        if not plan.ultima_execucao or completed > plan.ultima_execucao:
            plan.ultima_execucao = completed
            plan.save()
    if ordem.equipamento_id and ordem.tipo_atendimento in ['PREVENTIVA', 'CALIBRACAO']:
        equipment = ordem.equipamento
        date = timezone.localdate(ordem.conclusao)
        field = 'data_ultima_preventiva' if ordem.tipo_atendimento == 'PREVENTIVA' else 'data_ultima_calibracao'
        if not getattr(equipment, field) or date > getattr(equipment, field):
            setattr(equipment, field, date)
            equipment.save()
    return assinatura


@transaction.atomic
def reabrir(user, pk, motivo):
    ordem = OrdemServico.objects.select_for_update().get(pk=pk)
    autorizar(user, ordem, administrativo=True)
    if ordem.status not in ['FINALIZADA', 'APROVADA', 'FATURADA']:
        raise ValidationError('Somente OS finalizada pode ser reaberta.')
    before = {'status': ordem.status, 'inicio': datahora(ordem.inicio), 'conclusao': datahora(ordem.conclusao), 'ciclo': ordem.ciclo}
    old_atividade = ordem.status_atividade
    ordem.status = Status.ABERTA
    ordem.status_atividade = StatusAtividadeTecnica.NAO_INICIADA
    ordem.inicio = ordem.conclusao = None
    ordem.ciclo += 1
    for row in ordem.checklist:
        row['concluido'] = False
        row.pop('resposta', None)
    ordem.revisao += 1
    salvar_transicao(ordem)
    registrar_historico_status(
        ordem,
        user,
        status_os_anterior=before['status'],
        status_os_novo=Status.ABERTA,
        status_atividade_anterior=old_atividade,
        status_atividade_novo=StatusAtividadeTecnica.NAO_INICIADA,
        condicao_equipamento_anterior=ordem.condicao_equipamento,
        condicao_equipamento_novo=ordem.condicao_equipamento,
        origem='WEB',
        observacoes=f'Reabertura da OS: {motivo}',
    )
    after = {'status': ordem.status, 'inicio': '', 'conclusao': '', 'ciclo': ordem.ciclo}
    auditar(ordem, user, 'REABERTURA', {k: {'anterior': before[k], 'posterior': after[k]} for k in before}, motivo)
    return ordem
