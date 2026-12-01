"""Views operacionais do VERTYX Market & Pricing."""
from __future__ import annotations

from decimal import Decimal
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from operacao import pricing_services as ps
from operacao.pricing_models import (
    CalculadoraHoraTecnica,
    CalculadoraPrecoProduto,
    CentroCustoRateio,
    PesquisaPrecoConcorrente,
    SimulacaoLanceEdital,
)
from platform_core.modules import has_capability, require_capability


def _require_leitura(request):
    require_capability(request.user, 'pricing_consultar')


def _require_escrita(request):
    require_capability(request.user, 'pricing_escrever')


def _base_context(request, aba_ativa: str) -> dict:
    return {
        'aba_pricing': aba_ativa,
        'pode_escrever': has_capability(request.user, 'pricing_escrever'),
        'hoje': timezone.localdate(),
    }


@login_required
def pricing_dashboard(request):
    _require_leitura(request)
    if request.method == 'POST':
        _require_escrita(request)
        acao = request.POST.get('acao')
        try:
            if acao == 'inicializar_centros':
                ps.inicializar_centros_custo_padrao(request.user)
                messages.success(request, 'Centros de custo Loja, Assistência e Compartilhado inicializados no ERP com sucesso.')
            elif acao == 'salvar_centro':
                cc_id = ps.parse_int_id(request.POST.get('centro_id'))
                cc = get_object_or_404(CentroCustoRateio, pk=cc_id, organization=request.organization)
                pct_raw = (request.POST.get('percentual_rateio') or '').strip()
                custo_raw = (request.POST.get('custo_fixo_mensal') or '').strip()
                if pct_raw != '':
                    cc.percentual_rateio = ps.parse_dec(pct_raw, str(cc.percentual_rateio))
                if custo_raw != '':
                    cc.custo_fixo_mensal = ps.parse_dec(custo_raw, str(cc.custo_fixo_mensal))
                cc.observacoes = (request.POST.get('observacoes') or '').strip()
                cc.full_clean()
                cc.save()
                ps.registrar_log_pricing(
                    request.user,
                    'CENTRO_CUSTO_ATUALIZADO',
                    f'Centro de custo {cc.nome} atualizado: {cc.percentual_rateio}% (R$ {cc.custo_fixo_mensal:,.2f})',
                )
                messages.success(request, f'✅ Centro de custo {cc.nome} salvo com sucesso (R$ {cc.custo_fixo_mensal:,.2f}/mês).')
        except ValidationError as exc:
            messages.error(request, '; '.join(exc.messages))
        except Exception as exc:
            messages.error(request, f'Erro ao processar: {exc}')
        return redirect('operacao:pricing_dashboard')

    ctx = _base_context(request, 'dashboard')
    ctx['kpis'] = ps.resumo_kpis_pricing()
    centros = list(CentroCustoRateio.objects.filter(organization=request.organization).order_by('codigo'))
    if not centros and ctx['pode_escrever']:
        centros = ps.inicializar_centros_custo_padrao(request.user)
    ctx['centros_custo'] = centros
    ctx['total_custos_fixos_erp'] = sum((c.custo_fixo_mensal for c in centros), Decimal('0.00'))
    ctx['produtos_recentes'] = CalculadoraPrecoProduto.objects.filter(organization=request.organization).select_related('peca')[:6]
    ctx['simulacoes_recentes'] = SimulacaoLanceEdital.objects.filter(organization=request.organization)[:5]
    ctx['pesquisas_recentes'] = PesquisaPrecoConcorrente.objects.filter(organization=request.organization)[:6]
    return render(request, 'comercial/pricing_dashboard.html', ctx)


@login_required
def pricing_produtos(request):
    from urllib.parse import urlencode
    from django.core.paginator import Paginator
    from django.urls import reverse
    from gestao.models import Peca
    from operacao.search_utils import filter_unaccent

    _require_leitura(request)
    if request.method == 'POST':
        _require_escrita(request)
        acao = request.POST.get('acao')
        return_q = (request.POST.get('return_q') or request.GET.get('q') or '').strip()
        return_page = (request.POST.get('return_page') or request.GET.get('page') or '').strip()
        try:
            if acao == 'salvar_produto':
                prod_id = ps.parse_int_id(request.POST.get('produto_id'))
                calc = ps.salvar_calculo_produto(request.user, request.POST, instance_id=prod_id)
                messages.success(
                    request,
                    f'✅ Precificação de "{calc.nome_produto}" salva! Custo Base: R$ {calc.custo_base:,.2f} · Break-even: R$ {calc.preco_equilibrio:,.2f} · Preço-Alvo: R$ {calc.preco_alvo:,.2f}.',
                )
            elif acao == 'importar_estoque':
                atualizar = request.POST.get('atualizar_custos') == '1'
                res = ps.importar_produtos_do_estoque(request.user, atualizar_custos_existentes=atualizar)
                messages.success(
                    request,
                    f'📦 Importação concluída! {res["importados"]} novo(s) produto(s) trazido(s) do Estoque, {res["vinculados"]} vinculado(s) e {res["ignorados"]} já existente(s) preservado(s) sem duplicidade.',
                )
            elif acao == 'coletar_mercado_regional':
                prod_id = ps.parse_int_id(request.POST.get('produto_id'))
                res = ps.coletar_referencias_regionais_produto(request.user, prod_id)
                if res['salvos'] > 0:
                    messages.success(request, f'🔎 Coleta regional concluída para "{res["produto"]}": {res["salvos"]} referência(s) registrada(s).')
                else:
                    messages.info(request, f'Nenhuma nova ata pública inédita encontrada para "{res["produto"]}". Você pode registrar cotação direta de concorrente.')
            elif acao == 'salvar_pesquisa':
                pesq = ps.salvar_pesquisa_concorrente(request.user, request.POST)
                messages.success(request, f'✅ Pesquisa de preço de {pesq.descricao_item} ({pesq.concorrente_fornecedor}) registrada.')
        except ValidationError as exc:
            messages.error(request, '; '.join(exc.messages))
        except Exception as exc:
            messages.error(request, f'Erro ao salvar: {exc}')

        base_url = reverse('operacao:pricing_produtos')
        qs_params = {k: v for k, v in (('q', return_q), ('page', return_page)) if v}
        return redirect(f'{base_url}?{urlencode(qs_params)}' if qs_params else base_url)

    ctx = _base_context(request, 'produtos')
    busca = (request.GET.get('q') or '').strip()
    qs = CalculadoraPrecoProduto.objects.filter(organization=request.organization).select_related('peca').prefetch_related('pesquisas_concorrentes')
    if busca:
        qs = filter_unaccent(qs, busca, ('nome_produto', 'sku_referencia', 'marca', 'modelo'))

    paginator = Paginator(qs, 50)
    page_obj = paginator.get_page(request.GET.get('page'))

    ctx['produtos'] = page_obj
    ctx['page_obj'] = page_obj
    ctx['total_precificados'] = paginator.count
    ctx['total_estoque_disponivel'] = Peca.objects.filter(organization=request.organization, ativo=True).count()
    ctx['busca'] = busca
    ctx['pesquisas'] = PesquisaPrecoConcorrente.objects.filter(organization=request.organization)[:15]
    return render(request, 'comercial/pricing_produtos.html', ctx)


@login_required
def pricing_hora_tecnica(request):
    _require_leitura(request)
    if request.method == 'POST':
        _require_escrita(request)
        acao = request.POST.get('acao')
        try:
            if acao == 'inicializar_especialidades':
                ps.inicializar_especialidades_padrao(request.user)
                messages.success(request, 'Especialidades técnicas da Engenharia Clínica inicializadas com sucesso.')
            elif acao == 'salvar_hora':
                hora_id = ps.parse_int_id(request.POST.get('hora_id'))
                hora = ps.salvar_calculo_hora_tecnica(request.user, request.POST, instance_id=hora_id)
                messages.success(request, f'✅ Hora técnica da especialidade {hora.especialidade} atualizada com sucesso.')
        except ValidationError as exc:
            messages.error(request, '; '.join(exc.messages))
        except Exception as exc:
            messages.error(request, f'Erro ao salvar: {exc}')
        return redirect('operacao:pricing_hora_tecnica')

    ctx = _base_context(request, 'hora_tecnica')
    especialidades = list(CalculadoraHoraTecnica.objects.filter(organization=request.organization))
    if not especialidades and ctx['pode_escrever']:
        especialidades = ps.inicializar_especialidades_padrao(request.user)
    ctx['especialidades'] = especialidades
    return render(request, 'comercial/pricing_hora_tecnica.html', ctx)


@login_required
def pricing_simulacoes(request):
    _require_leitura(request)
    if request.method == 'POST':
        _require_escrita(request)
        acao = request.POST.get('acao')
        try:
            if acao == 'salvar_simulacao':
                sim_id = ps.parse_int_id(request.POST.get('simulacao_id'))
                sim = ps.salvar_simulacao_lance(request.user, request.POST, instance_id=sim_id)
                if sim.lance_abaixo_do_piso:
                    messages.warning(
                        request,
                        f'ALERTA CRÍTICO: O lance de R$ {sim.lance_simulado_disputa:,.2f} está ABAIXO do piso sem lucro (R$ {sim.piso_sem_lucro:,.2f}). Operação gerará prejuízo!',
                    )
                else:
                    messages.success(request, f'Simulação de lance para {sim.titulo_edital} salva com sucesso.')
                return redirect('operacao:pricing_simulacao_detalhe', pk=sim.pk)
        except ValidationError as exc:
            messages.error(request, '; '.join(exc.messages))
        except Exception as exc:
            messages.error(request, f'Erro ao salvar: {exc}')
        return redirect('operacao:pricing_simulacoes')

    ctx = _base_context(request, 'simulacoes')
    ctx['simulacoes'] = SimulacaoLanceEdital.objects.filter(organization=request.organization)
    ctx['calculadoras_hora'] = CalculadoraHoraTecnica.objects.filter(organization=request.organization)
    return render(request, 'comercial/pricing_simulacoes.html', ctx)


@login_required
def pricing_simulacao_detalhe(request, pk: int):
    _require_leitura(request)
    sim = get_object_or_404(SimulacaoLanceEdital, pk=pk, organization=request.organization)
    if request.method == 'POST':
        _require_escrita(request)
        acao = request.POST.get('acao')
        try:
            if acao == 'atualizar_lance':
                lance_raw = (request.POST.get('lance_simulado_disputa') or '').strip()
                sim.lance_simulado_disputa = ps.parse_dec(lance_raw) if lance_raw else None
                sim.save()
                ps.registrar_log_pricing(
                    request.user,
                    'LANCE_DISPUTA_SIMULADO',
                    f'Novo lance simulado em {sim.titulo_edital}: R$ {(sim.lance_simulado_disputa or Decimal("0.00")):,.2f}',
                )
                if sim.lance_abaixo_do_piso:
                    messages.warning(request, f'ATENÇÃO: Lance abaixo do piso sustentável de R$ {sim.piso_sem_lucro:,.2f}!')
                else:
                    messages.success(request, 'Lance simulado registrado com sucesso.')
                return redirect('operacao:pricing_simulacao_detalhe', pk=sim.pk)
        except Exception as exc:
            messages.error(request, f'Erro ao atualizar lance: {exc}')

    ctx = _base_context(request, 'simulacoes')
    ctx['sim'] = sim
    ctx['lucro_lance_atual'] = sim.calcular_lucro_lance()
    ctx['calculadoras_hora'] = CalculadoraHoraTecnica.objects.filter(organization=request.organization)
    return render(request, 'comercial/pricing_simulacao_detalhe.html', ctx)
