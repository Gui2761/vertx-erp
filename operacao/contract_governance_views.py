"""Views e endpoints genéricos multi-tenant para Governança de Contratos (Prefeituras / Unidades / Assistência)."""
from __future__ import annotations

import csv

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from contas.models import Tecnico
from equipamentos.models import CategoriaEquipamento, Equipamento
from gestao.permissions import require
from operacao.contract_governance import (
    UNIT_REQUEST_ROLES,
    abrir_chamado_unidade,
    aceitar_unidade,
    autorizar_cadastro_equipamento,
    autorizar_os_contratante,
    calcular_metricas_sla,
    conceder_vinculo_contrato,
    decidir_chamado_supervisor,
    despachar_assistencia,
    indicadores_secretario,
    is_contracting_role,
    is_contractor_manager,
    reenviar_chamado_unidade,
    revogar_vinculo_contrato,
    scoped_calls,
    scoped_contracts,
    scoped_equipments,
    scoped_orders,
    scoped_units,
)
from operacao.contract_governance_models import PAPEIS_CONTRATO, VinculoUsuarioContrato
from ordens.models import Assinatura, Foto, TermoEquipamentoOS
from ordens.reports import gerar_pdf
from ordens.services import regularizar_vinculo_equipamento_os
from platform_core.access import effective_role
from platform_core.models import OrganizationMembership


@login_required
@never_cache
def contrato_portal(request):
    require(request.user, 'contrato_portal')
    role = effective_role(request.user)
    contratos = list(scoped_contracts(request.user))
    unidades = list(scoped_units(request.user))
    calls = list(scoped_calls(request.user).order_by('-criado_em')[:100])
    contrato_filtro = request.GET.get('contrato')
    if contrato_filtro and contrato_filtro.isdigit():
        calls = [c for c in calls if c.contrato_id == int(contrato_filtro)]
    status_filtro = request.GET.get('status')
    if status_filtro:
        calls = [c for c in calls if c.status == status_filtro]

    calls_enriched = [{'chamado': c, 'sla': calcular_metricas_sla(c)} for c in calls]
    return render(request, 'operacao/contrato_portal.html', {
        'role': role,
        'contratos': contratos,
        'unidades': unidades,
        'calls_enriched': calls_enriched,
        'is_contracting': is_contracting_role(request.user),
        'is_contractor': is_contractor_manager(request.user),
        'can_request': role in UNIT_REQUEST_ROLES or role in ('SUPERVISOR_CONTRATO', 'ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA'),
        'can_dashboard': role in ('SECRETARIO_SAUDE', 'SUPERVISOR_CONTRATO', 'ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA'),
        'can_scope': role in ('SUPERVISOR_CONTRATO', 'ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA'),
    })


@login_required
@never_cache
def contrato_dashboard(request, exportar_csv: bool = False):
    require(request.user, 'contrato_dashboard')
    contrato_id = int(request.GET['contrato']) if request.GET.get('contrato', '').isdigit() else None
    metrics = indicadores_secretario(request.user, contrato_id=contrato_id)
    contratos = list(scoped_contracts(request.user))
    calls = list(scoped_calls(request.user).order_by('-criado_em')[:100])
    if contrato_id:
        calls = [c for c in calls if c.contrato_id == contrato_id]

    if exportar_csv:
        response = HttpResponse(content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = 'attachment; filename="indicadores_contratos_sla.csv"'
        writer = csv.writer(response)
        writer.writerow(['Chamado', 'Contrato', 'Unidade', 'Equipamento', 'Status', 'SLA (h)', 'Decorrido Líquido (h)', 'Situação SLA', 'Aceito Por'])
        for c in calls:
            sla = calcular_metricas_sla(c)
            writer.writerow([
                c.numero,
                c.contrato.numero if c.contrato_id else '',
                c.unidade.nome if c.unidade_id else '',
                c.equipamento.nome if c.equipamento_id else 'Sem vínculo',
                c.get_status_display(),
                sla['sla_horas'] or '',
                sla['decorrido_horas'],
                sla['status_sla'],
                c.aceite_nome or '',
            ])
        return response

    return render(request, 'operacao/contrato_dashboard_secretario.html', {
        'metrics': metrics,
        'contratos': contratos,
        'contrato_id': contrato_id,
        'calls_enriched': [{'chamado': c, 'sla': calcular_metricas_sla(c)} for c in calls[:25]],
    })


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def contrato_chamado_novo(request):
    require(request.user, 'contrato_unidade_solicitar')
    contratos = list(scoped_contracts(request.user))
    unidades = list(scoped_units(request.user))
    equipamentos = list(scoped_equipments(request.user, include_unlinked=True))
    categorias = list(CategoriaEquipamento.objects.all())

    if request.method == 'POST':
        try:
            contrato_id = int(request.POST['contrato_id'])
            unidade_id = int(request.POST['unidade_id'])
            eq_raw = (request.POST.get('equipamento_id') or '').strip()
            eq_id = int(eq_raw) if eq_raw else None
            chamado = abrir_chamado_unidade(
                request.user,
                contrato_id=contrato_id,
                unidade_id=unidade_id,
                equipamento_id=eq_id,
                titulo=request.POST.get('titulo', ''),
                descricao=request.POST.get('descricao', ''),
                prioridade=request.POST.get('prioridade', 'NORMAL'),
                tipo=request.POST.get('tipo', 'CORRETIVA'),
            )
            messages.success(request, f'Solicitação {chamado.numero} aberta e encaminhada conforme fluxo do contrato.')
            return redirect('operacao:contrato_chamado_detalhe', pk=chamado.pk)
        except (ValidationError, PermissionDenied, KeyError, ValueError) as exc:
            msg = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
            messages.error(request, msg or 'Erro ao abrir chamado.')

    opcoes_json = {
        'contratos': [{'id': c.pk, 'numero': f'{c.numero} · {c.cliente}', 'cliente_id': c.cliente_id, 'unidades': list(c.unidades.values_list('pk', flat=True))} for c in contratos],
        'unidades': [{'id': u.pk, 'nome': f'{u.nome} ({u.get_tipo_display()})', 'cliente_id': u.cliente_id} for u in unidades],
        'equipamentos': [{'id': e.pk, 'nome': e.nome, 'cliente_id': e.cliente_id, 'unidade_id': e.unidade_id} for e in equipamentos],
    }
    return render(request, 'operacao/contrato_chamado_novo.html', {
        'contratos': contratos,
        'unidades': unidades,
        'categorias': categorias,
        'opcoes_json': opcoes_json,
    })


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def contrato_chamado_detalhe(request, pk):
    require(request.user, 'contrato_portal')
    chamado = get_object_or_404(scoped_calls(request.user), pk=pk)
    role = effective_role(request.user)

    if request.method == 'POST':
        acao = request.POST.get('acao', '').strip()
        try:
            if acao in ('aprovar', 'devolver', 'rejeitar'):
                decidir_chamado_supervisor(request.user, chamado.pk, acao, request.POST.get('motivo', ''))
                messages.success(request, f'Decisão registrada no chamado {chamado.numero}.')
            elif acao == 'reenviar':
                eq_raw = (request.POST.get('equipamento_id') or '').strip()
                reenviar_chamado_unidade(
                    request.user,
                    chamado.pk,
                    titulo=request.POST.get('titulo', ''),
                    descricao=request.POST.get('descricao', ''),
                    equipamento_id=int(eq_raw) if eq_raw else None,
                )
                messages.success(request, f'Chamado {chamado.numero} reenviado para o Supervisor do Contrato.')
            elif acao == 'despachar':
                tech_id = int(request.POST['tecnico_id'])
                ag_para = request.POST.get('agendada_para') or None
                ag_ate = request.POST.get('agendada_ate') or None
                ordem = despachar_assistencia(
                    request.user,
                    chamado.pk,
                    tecnico_id=tech_id,
                    agendada_para=ag_para,
                    agendada_ate=ag_ate,
                    prioridade=request.POST.get('prioridade', ''),
                )
                messages.success(request, f'Ordem de Serviço {ordem.numero} gerada e atribuída ao técnico.')
            elif acao in ('aceitar', 'contestar'):
                aceitar_unidade(
                    request.user,
                    chamado.pk,
                    decisao=acao,
                    nome_responsavel=request.POST.get('nome_responsavel', ''),
                    cargo_responsavel=request.POST.get('cargo_responsavel', ''),
                    observacao=request.POST.get('observacao', ''),
                )
                messages.success(request, 'Decisão de aceite da unidade registrada com selo eletrônico.')
            elif acao == 'regularizar_vinculo' and chamado.ordem_id:
                eq_raw = request.POST.get('equipamento_id')
                un_raw = request.POST.get('unidade_id')
                regularizar_vinculo_equipamento_os(
                    request.user,
                    chamado.ordem_id,
                    equipamento_id=int(eq_raw) if eq_raw else None,
                    unidade_id=int(un_raw) if un_raw else None,
                    vincular_na_unidade=True,
                )
                messages.success(request, 'Vínculo Equipamento ↔ Unidade regularizado com sucesso.')
            elif acao == 'autorizar_os' and chamado.ordem_id:
                autorizar_os_contratante(
                    request.user,
                    chamado.pk,
                    observacao=request.POST.get('observacao', ''),
                )
                messages.success(request, f'OS {chamado.ordem.numero} autorizada para atendimento.')
            return redirect('operacao:contrato_chamado_detalhe', pk=chamado.pk)
        except (ValidationError, PermissionDenied, ValueError, KeyError) as exc:
            msg = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
            messages.error(request, msg)

    sla = calcular_metricas_sla(chamado)
    eventos = list(chamado.eventos_contratuais.select_related('usuario').order_by('pk'))
    # Nunca expõe catálogo de técnicos para perfis da prefeitura!
    tecnicos_disponiveis = list(Tecnico.objects.filter(ativo=True).order_by('nome')) if is_contractor_manager(request.user) else []
    assinaturas = list(chamado.ordem.assinaturas.select_related('conferencia').order_by('-ciclo')) if chamado.ordem_id else []
    fotos = list(chamado.ordem.fotos.all()) if chamado.ordem_id else []
    termos = list(chamado.ordem.termos_equipamento.all()) if chamado.ordem_id else []
    from operacao.os_workflow import historico_cronologico_os
    timeline_os = historico_cronologico_os(chamado.ordem) if chamado.ordem_id else []
    pecas_pendentes = list(chamado.ordem.necessidades_pecas.select_related('peca').filter(resolvida_em__isnull=True)) if chamado.ordem_id else []
    eq_opcoes = list(scoped_equipments(request.user, include_unlinked=True).filter(cliente_id=chamado.cliente_id))

    return render(request, 'operacao/contrato_chamado_detalhe.html', {
        'chamado': chamado,
        'sla': sla,
        'eventos': eventos,
        'role': role,
        'tecnicos_disponiveis': tecnicos_disponiveis,
        'assinaturas': assinaturas,
        'fotos': fotos,
        'termos': termos,
        'timeline_os': timeline_os,
        'pecas_pendentes': pecas_pendentes,
        'eq_opcoes': eq_opcoes,
        'can_supervise': role in ('SUPERVISOR_CONTRATO', 'ADMIN', 'GESTOR') and chamado.status in ('EM_ANALISE_SUPERVISOR', 'ABERTO'),
        'can_dispatch': is_contractor_manager(request.user) and not chamado.ordem_id and chamado.status in ('APROVADO_CONTRATO', 'ABERTO', 'TRIAGEM'),
        'can_authorize_os': bool(chamado.ordem_id and chamado.ordem.status in ('ABERTA', 'AG_APROVACAO') and role in ('SUPERVISOR_CONTRATO', 'DIRETOR_HOSPITAL', 'GERENTE_UBS', 'SECRETARIO_SAUDE', 'ADMIN', 'GESTOR')),
        'can_accept': role in ('DIRETOR_HOSPITAL', 'GERENTE_UBS', 'SUPERVISOR_CONTRATO', 'ADMIN', 'GESTOR') and chamado.status == 'AG_ACEITE_UNIDADE',
        'can_resubmit': role in ('DIRETOR_HOSPITAL', 'GERENTE_UBS', 'SUPERVISOR_CONTRATO') and chamado.status == 'DEVOLVIDO_UNIDADE',
        'is_contractor': is_contractor_manager(request.user),
    })


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def contrato_equipamentos(request):
    require(request.user, 'contrato_portal')
    role = effective_role(request.user)
    can_create = role in ('DIRETOR_HOSPITAL', 'GERENTE_UBS', 'SUPERVISOR_CONTRATO', 'ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA')

    if request.method == 'POST':
        if not can_create:
            raise PermissionDenied('Seu perfil possui acesso somente leitura ao parque patrimonial.')
        try:
            unidade_id = int(request.POST['unidade_id']) if request.POST.get('unidade_id') else None
            contrato_id = int(request.POST['contrato_id'])
            contrato = get_object_or_404(scoped_contracts(request.user), pk=contrato_id)
            autorizar_cadastro_equipamento(request.user, cliente_id=contrato.cliente_id, unidade_id=unidade_id)
            if unidade_id and unidade_id not in {u.pk for u in scoped_units(request.user, contrato_id=contrato.pk)}:
                raise PermissionDenied('Unidade fora da sua responsabilidade contratual.')
            cat_id = request.POST.get('categoria_id')
            cat = get_object_or_404(CategoriaEquipamento, pk=cat_id) if cat_id else CategoriaEquipamento.objects.get_or_create(nome='Geral / Assistência Técnica')[0]
            eq = Equipamento.objects.create(
                cliente=contrato.cliente,
                unidade_id=unidade_id,
                categoria=cat,
                nome=(request.POST.get('nome') or '').strip()[:150],
                fabricante=(request.POST.get('fabricante') or '').strip()[:150],
                modelo=(request.POST.get('modelo') or '').strip()[:150],
                numero_serie=(request.POST.get('numero_serie') or '').strip()[:100],
                patrimonio=(request.POST.get('patrimonio') or '').strip()[:80],
            )
            messages.success(request, f'Equipamento {eq.nome} cadastrado com sucesso.')
            return redirect('operacao:contrato_equipamentos')
        except (ValidationError, PermissionDenied, KeyError, ValueError) as exc:
            msg = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
            messages.error(request, msg)

    equipamentos = list(scoped_equipments(request.user, include_unlinked=True)[:200])
    return render(request, 'operacao/contrato_equipamentos.html', {
        'equipamentos': equipamentos,
        'contratos': list(scoped_contracts(request.user)),
        'unidades': list(scoped_units(request.user)),
        'categorias': list(CategoriaEquipamento.objects.all()),
        'can_create': can_create,
    })


@login_required
def contrato_os_pdf(request, pk, assinatura_id):
    require(request.user, 'contrato_portal')
    ordem = get_object_or_404(scoped_orders(request.user), pk=pk)
    assinatura = get_object_or_404(Assinatura.objects.select_related('conferencia'), pk=assinatura_id, ordem=ordem)
    resp = HttpResponse(gerar_pdf(assinatura), content_type='application/pdf')
    resp['Content-Disposition'] = f'attachment; filename="{ordem.numero}.pdf"'
    resp['Cache-Control'] = 'private, no-store'
    return resp


@login_required
def contrato_os_foto(request, pk, foto_id):
    require(request.user, 'contrato_portal')
    ordem = get_object_or_404(scoped_orders(request.user), pk=pk)
    foto = get_object_or_404(Foto, pk=foto_id, ordem=ordem)
    resp = FileResponse(foto.arquivo.open('rb'), content_type='image/jpeg')
    resp['Cache-Control'] = 'private, no-store'
    return resp


@login_required
def contrato_os_termo_pdf(request, pk, termo_id):
    require(request.user, 'contrato_portal')
    ordem = get_object_or_404(scoped_orders(request.user), pk=pk)
    termo = get_object_or_404(TermoEquipamentoOS, pk=termo_id, ordem=ordem)
    from operacao.os_workflow import gerar_termo_pdf
    resp = HttpResponse(gerar_termo_pdf(termo), content_type='application/pdf')
    resp['Content-Disposition'] = f'attachment; filename="{termo.numero_termo}.pdf"'
    resp['Cache-Control'] = 'private, no-store'
    return resp


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def contrato_acessos(request):
    require(request.user, 'contrato_escopo_gerenciar')
    contratos = list(scoped_contracts(request.user))
    c_ids = [c.pk for c in contratos]

    if request.method == 'POST':
        acao = request.POST.get('acao', '')
        try:
            if acao == 'conceder':
                u_ids = [int(x) for x in request.POST.getlist('unidades_ids') if str(x).isdigit()]
                v = conceder_vinculo_contrato(
                    request.user,
                    usuario_id=int(request.POST['usuario_id']),
                    contrato_id=int(request.POST['contrato_id']),
                    papel=request.POST['papel'],
                    unidades_ids=u_ids,
                    todas_unidades=request.POST.get('todas_unidades') == '1',
                )
                messages.success(request, f'Acesso contratual concedido: {v}.')
            elif acao == 'revogar':
                v = revogar_vinculo_contrato(
                    request.user,
                    int(request.POST['vinculo_id']),
                    motivo=request.POST.get('motivo', 'Substituição de servidor / gestor'),
                )
                messages.warning(request, f'Acesso revogado imediatamente para {v.usuario}.')
            return redirect('operacao:contrato_acessos')
        except (ValidationError, PermissionDenied, ValueError, KeyError) as exc:
            msg = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
            messages.error(request, msg)

    vinculos = list(
        VinculoUsuarioContrato.objects.filter(contrato_id__in=c_ids)
        .select_related('usuario', 'contrato', 'revogado_por')
        .prefetch_related('unidades')
        .order_by('-ativo', 'contrato__numero', 'papel')
    )
    membros = list(
        OrganizationMembership.objects.filter(organization=request.organization, status='ATIVO')
        .select_related('user')
        .order_by('user__username')
    )
    unidades = list(scoped_units(request.user))

    return render(request, 'operacao/contrato_escopo.html', {
        'vinculos': vinculos,
        'contratos': contratos,
        'membros': membros,
        'unidades': unidades,
        'papeis': PAPEIS_CONTRATO,
    })
