"""Views do módulo completo e guiado de NFS-e (Painel, Completa, Simplificada, Prévia, Contratos, Modelos, Tributação e Contabilidade)."""
from __future__ import annotations

import json
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from clientes.models import Cliente
from gestao import models as g
from gestao.permissions import allowed, require
from operacao import models as m
from ordens.models import OrdemServico
from platform_core.context import current_organization
from platform_core.models import FilialEmpresa
from fiscal.nfce.cert_vault import resolve_certificate_status
from fiscal.nfse.config_vault import get_nfse_config
from fiscal.nfse.contabilidade import (
    consultar_notas_contabilidade,
    exportar_zip_contabilidade,
    gerar_csv_contabilidade,
)
from fiscal.nfse.contratos import (
    listar_competencia_contratos,
    montar_dados_faturamento_contrato,
)
from fiscal.nfse.financeiro import registrar_recebimento_nfse
from fiscal.nfse.lookups import consultar_cep, consultar_cnpj
from fiscal.nfse.painel import obter_painel_fiscal_nfse
from fiscal.nfse.service import (
    cancelar_nfse_universal,
    clonar_ou_corrigir_nfse,
    confirmar_e_transmitir_nfse,
    consultar_nfse_universal,
    criar_ou_atualizar_rascunho_nfse,
    pre_validar_nfse,
    substituir_nfse_universal,
)
from fiscal.nfse.tax_engine import (
    calcular_tributos_nfse,
    formatar_dados_bancarios,
    resolver_perfil_prestador,
    snapshot_conta_bancaria,
)


def _estabelecimentos_org(org):
    estabs = list(FilialEmpresa.objects.filter(organization=org, ativo=True).order_by('nome'))
    if not estabs:
        estab = FilialEmpresa.objects.create(
            organization=org,
            codigo='MATRIZ',
            nome=getattr(org, 'nome_fantasia', None) or getattr(org, 'razao_social', None) or 'Matriz',
            cnpj=getattr(org, 'cnpj', None) or '',
            endereco=getattr(org, 'endereco', None) or '',
            ativo=True,
        )
        estabs = [estab]
    return estabs


def _parse_competencia_param(raw: str | None) -> date:
    if not raw:
        return timezone.localdate().replace(day=1)
    txt = str(raw).strip()
    if len(txt) == 7 and '-' in txt:
        txt = f'{txt}-01'
    try:
        return date.fromisoformat(txt[:10])
    except ValueError:
        return timezone.localdate().replace(day=1)


def _cliente_payload_dict(cli: Cliente, org) -> dict:
    pendentes = cli.campos_fiscais_nfse_pendentes()
    contratos = list(
        g.Contrato.objects.filter(organization=org, cliente=cli, status__in=('ATIVO', 'PROXIMO'))
        .values('pk', 'numero', 'valor', 'tipo', 'numero_pregao', 'numero_empenho', 'reter_iss', 'aliquota_iss_padrao', 'conta_bancaria_padrao_id')
    )
    ordens = [
        {
            'pk': o.pk,
            'numero': o.numero,
            'titulo': (o.defeito or '')[:80],
            'contrato_id': o.contrato_id,
        }
        for o in OrdemServico.objects.filter(
            organization=org,
            cliente=cli,
            status__in=('ATIVIDADE_CONCLUIDA', 'EQ_DEVOLVIDO', 'FINALIZADA', 'APROVADA'),
        ).order_by('-pk')[:30]
    ]
    return {
        'id': cli.pk,
        'tipo_pessoa': cli.tipo_pessoa,
        'cpf_cnpj': cli.cpf_cnpj,
        'nome_razao_social': cli.nome_razao_social,
        'nome_fantasia': cli.nome_fantasia,
        'inscricao_municipal': cli.inscricao_municipal,
        'inscricao_estadual': cli.inscricao_estadual,
        'indicador_ie': cli.indicador_ie or '9',
        'endereco': cli.endereco,
        'numero': cli.numero,
        'complemento': cli.complemento,
        'bairro': cli.bairro,
        'cep': cli.cep,
        'cidade': cli.cidade,
        'uf': cli.uf,
        'codigo_municipio': cli.codigo_municipio,
        'pais': cli.pais or 'Brasil',
        'codigo_pais': cli.codigo_pais or '1058',
        'telefone': cli.telefone,
        'email': cli.email_fiscal or cli.email,
        'orgao_publico': cli.orgao_publico,
        'reter_iss_padrao': cli.reter_iss_padrao,
        'reter_irrf_padrao': cli.reter_irrf_padrao,
        'reter_inss_padrao': cli.reter_inss_padrao,
        'reter_pis_cofins_csll_padrao': cli.reter_pis_cofins_csll_padrao,
        'cadastro_completo': len(pendentes) == 0,
        'campos_pendentes': [{'campo': c, 'rotulo': r} for c, r in pendentes],
        'contratos': contratos,
        'ordens': ordens,
    }


@login_required
@never_cache
def nfse_painel(request):
    require(request.user, 'fiscal_consultar')
    org = current_organization()
    estabs = _estabelecimentos_org(org)
    estab = estabs[0]

    inicio = _parse_competencia_param(request.GET.get('inicio')) if request.GET.get('inicio') else None
    fim_raw = request.GET.get('fim')
    fim = None
    if fim_raw:
        try:
            fim = date.fromisoformat(fim_raw[:10])
        except ValueError:
            fim = None

    contrato_id = int(request.GET['contrato']) if request.GET.get('contrato', '').isdigit() else None
    cliente_id = int(request.GET['cliente']) if request.GET.get('cliente', '').isdigit() else None
    ambiente = request.GET.get('ambiente', '').strip()

    painel = obter_painel_fiscal_nfse(org, inicio=inicio, fim=fim, ambiente=ambiente, contrato_id=contrato_id, cliente_id=cliente_id)
    cfg_nfse = get_nfse_config(org, filial=estab)
    cert_status = resolve_certificate_status(org)
    prestador = resolver_perfil_prestador(org, estab)

    return render(request, 'fiscal/nfse/painel.html', {
        **painel,
        'cfg_nfse': cfg_nfse,
        'cert_status': cert_status,
        'prestador': prestador,
        'clientes': Cliente.objects.filter(organization=org, ativo=True).order_by('nome_razao_social'),
        'contratos': g.Contrato.objects.filter(organization=org, status__in=('ATIVO', 'PROXIMO')).order_by('numero'),
        'filtro_ambiente': ambiente,
        'filtro_contrato': contrato_id or '',
        'filtro_cliente': cliente_id or '',
        'can_emit': allowed(request.user, 'fiscal_emitir'),
        'can_config': allowed(request.user, 'fiscal_configurar'),
    })


@login_required
@never_cache
def nfse_emissor(request, pk: int | None = None, *, force_simplificada: bool = False):
    require(request.user, 'fiscal_emitir')
    org = current_organization()
    estabs = _estabelecimentos_org(org)

    doc = None
    det = None
    if pk is not None:
        doc = get_object_or_404(
            m.DocumentoFiscal.objects.select_related('cliente', 'estabelecimento', 'contrato', 'conta_bancaria', 'detalhesnfse', 'substitui_documento'),
            pk=pk, organization=org, tipo='NFSE',
        )
        if doc.status != 'RASCUNHO':
            return redirect('operacao:nfse_previa', pk=doc.pk)
        det = getattr(doc, 'detalhesnfse', None)

    estab_sel = (doc.estabelecimento if doc and doc.estabelecimento_id else None) or estabs[0]
    if request.POST.get('estabelecimento_id', '').isdigit():
        estab_sel = FilialEmpresa.objects.filter(organization=org, pk=int(request.POST['estabelecimento_id'])).first() or estab_sel

    cfg_nfse = get_nfse_config(org, filial=estab_sel)
    prestador = resolver_perfil_prestador(org, estab_sel)
    clientes = list(Cliente.objects.filter(organization=org, ativo=True).order_by('nome_razao_social'))
    contratos = list(g.Contrato.objects.filter(organization=org, status__in=('ATIVO', 'PROXIMO')).select_related('cliente', 'conta_bancaria_padrao').order_by('numero'))
    contas = list(m.ContaBancaria.objects.filter(organization=org, ativo=True).order_by('nome'))
    modelos = list(m.ModeloNFSe.objects.filter(organization=org, ativo=True).select_related('cliente', 'contrato', 'regra_tributaria', 'conta_bancaria').order_by('nome'))
    regras = list(m.ConfiguracaoTributariaNFSe.objects.filter(organization=org, ativo=True).order_by('-padrao', 'nome'))

    # Resolver pré-preenchimentos via GET (cliente, contrato, modelo, ordens)
    cliente_sel = doc.cliente if doc else None
    contrato_sel = doc.contrato if doc else None
    modelo_sel = det.modelo_origem if det else None
    conta_sel = doc.conta_bancaria if doc else None

    if request.method == 'GET' and doc is None:
        if request.GET.get('modelo', '').isdigit():
            modelo_sel = m.ModeloNFSe.objects.filter(organization=org, pk=int(request.GET['modelo'])).first()
            if modelo_sel:
                cliente_sel = modelo_sel.cliente or cliente_sel
                contrato_sel = modelo_sel.contrato or contrato_sel
                conta_sel = modelo_sel.conta_bancaria or conta_sel
        if request.GET.get('contrato', '').isdigit():
            contrato_sel = g.Contrato.objects.filter(organization=org, pk=int(request.GET['contrato'])).select_related('cliente', 'conta_bancaria_padrao').first()
            if contrato_sel:
                cliente_sel = contrato_sel.cliente
                conta_sel = conta_sel or contrato_sel.conta_bancaria_padrao
        if request.GET.get('cliente', '').isdigit() and cliente_sel is None:
            cliente_sel = Cliente.objects.filter(organization=org, pk=int(request.GET['cliente'])).first()

    # Pré-preenchimento inicial do formulário
    iniciais: dict = {
        'competencia': timezone.localdate().strftime('%Y-%m-%d'),
        'periodo_inicio': timezone.localdate().replace(day=1).strftime('%Y-%m-%d'),
        'periodo_fim': timezone.localdate().strftime('%Y-%m-%d'),
        'codigo_tributacao_nacional': cfg_nfse.get('codigo_servico_padrao') or '01.07.01',
        'codigo_tributacao_municipal': cfg_nfse.get('codigo_tributacao_municipio') or '',
        'item_lc116': (cfg_nfse.get('codigo_servico_padrao') or '01.07')[:5],
        'codigo_nbs': '',
        'municipio_prestacao': prestador.get('codigo_ibge') or cfg_nfse.get('municipio_ibge') or '',
        'municipio_incidencia': prestador.get('codigo_ibge') or cfg_nfse.get('municipio_ibge') or '',
        'descricao': cfg_nfse.get('natureza_operacao_nfse') or 'Prestação de Serviços Técnicos Especializados',
        'valor_servicos': '0.00',
        'aliquota_iss': prestador.get('aliquota_iss_padrao') or cfg_nfse.get('aliquota_iss') or '0.00',
        'regime_tributario': prestador.get('regime_tributario') or 'SIMPLES_NACIONAL',
        'destino_dados_bancarios': 'COMPLEMENTARES',
        'ordens_selecionadas': [],
        'duplicatas_contrato': [],
    }

    if modelo_sel and doc is None:
        iniciais.update({
            'descricao': modelo_sel.descricao_padrao,
            'informacoes_complementares': modelo_sel.informacoes_complementares,
            'observacoes_gerais': modelo_sel.observacoes_gerais,
            'codigo_tributacao_nacional': modelo_sel.codigo_tributacao_nacional or iniciais['codigo_tributacao_nacional'],
            'codigo_tributacao_municipal': modelo_sel.codigo_tributacao_municipal or iniciais['codigo_tributacao_municipal'],
            'item_lc116': modelo_sel.item_lc116 or iniciais['item_lc116'],
            'codigo_nbs': modelo_sel.codigo_nbs or '',
            'municipio_incidencia': modelo_sel.municipio_incidencia or iniciais['municipio_incidencia'],
            'valor_servicos': f'{modelo_sel.valor_padrao:.2f}' if modelo_sel.valor_padrao else '0.00',
            'aliquota_iss': f'{modelo_sel.aliquota_iss:.2f}' if modelo_sel.aliquota_iss is not None else iniciais['aliquota_iss'],
            'iss_retido': modelo_sel.iss_retido,
            'incluir_dados_bancarios': modelo_sel.incluir_dados_bancarios,
            'destino_dados_bancarios': modelo_sel.destino_dados_bancarios or 'COMPLEMENTARES',
        })

    if contrato_sel and doc is None:
        comp_pref = _parse_competencia_param(request.GET.get('competencia'))
        ord_ids_get = [int(x) for x in request.GET.get('ordens', '').split(',') if x.strip().isdigit()]
        dados_ctr = montar_dados_faturamento_contrato(
            org,
            contrato_sel,
            competencia=comp_pref,
            tipo_faturamento=request.GET.get('tipo_faturamento', 'MENSAL'),
            ordens_ids=ord_ids_get or None,
        )
        iniciais.update({
            'competencia': dados_ctr['competencia'].strftime('%Y-%m-%d'),
            'periodo_inicio': dados_ctr['periodo_inicio'].strftime('%Y-%m-%d'),
            'periodo_fim': dados_ctr['periodo_fim'].strftime('%Y-%m-%d'),
            'valor_servicos': f"{dados_ctr['valor']:.2f}",
            'descricao': dados_ctr['descricao'],
            'iss_retido': bool(dados_ctr['iss_retido']),
            'aliquota_iss': f"{dados_ctr['aliquota_iss']:.2f}" if dados_ctr['aliquota_iss'] is not None else iniciais['aliquota_iss'],
            'ordens_selecionadas': [o.pk for o in dados_ctr['ordens']],
            'duplicatas_contrato': dados_ctr['duplicatas_existentes'],
            'numero_contrato_ref': dados_ctr['numero_contrato_ref'],
            'numero_pregao_ref': dados_ctr['numero_pregao_ref'],
            'numero_licitacao_ref': dados_ctr['numero_licitacao_ref'],
            'numero_empenho_ref': dados_ctr['numero_empenho_ref'],
            'processo_administrativo_ref': dados_ctr['processo_administrativo_ref'],
        })

    if doc and det:
        iniciais.update({
            'competencia': det.competencia.strftime('%Y-%m-%d') if det.competencia else iniciais['competencia'],
            'periodo_inicio': det.periodo_inicio.strftime('%Y-%m-%d') if det.periodo_inicio else '',
            'periodo_fim': det.periodo_fim.strftime('%Y-%m-%d') if det.periodo_fim else '',
            'codigo_tributacao_nacional': det.codigo_tributacao_nacional or doc.codigo_servico,
            'codigo_tributacao_municipal': det.codigo_tributacao_municipal,
            'item_lc116': det.item_lc116,
            'codigo_nbs': det.codigo_nbs,
            'cnae_servico': det.cnae_servico,
            'municipio_prestacao': det.municipio_prestacao or doc.municipio,
            'municipio_incidencia': det.municipio_incidencia or doc.municipio,
            'descricao': doc.descricao,
            'quantidade': f'{det.quantidade:.2f}',
            'informacoes_complementares': det.informacoes_complementares,
            'observacoes_gerais': det.observacoes_gerais,
            'tipo_faturamento_contrato': det.tipo_faturamento_contrato,
            'numero_contrato_ref': det.numero_contrato_ref,
            'numero_pregao_ref': det.numero_pregao_ref,
            'numero_licitacao_ref': det.numero_licitacao_ref,
            'numero_empenho_ref': det.numero_empenho_ref,
            'processo_administrativo_ref': det.processo_administrativo_ref,
            'horas_tecnicas': str(det.horas_tecnicas or ''),
            'medicao_referencia': det.medicao_referencia,
            'incluir_dados_bancarios': det.incluir_dados_bancarios,
            'destino_dados_bancarios': det.destino_dados_bancarios,
            'regime_tributario': det.regime_tributario,
            'valor_servicos': f'{(det.valor_servicos or doc.valor):.2f}',
            'desconto_condicionado': f'{det.desconto_condicionado:.2f}',
            'desconto_incondicionado': f'{det.desconto_incondicionado:.2f}',
            'deducoes': f'{det.deducoes:.2f}',
            'aliquota_iss': f'{det.aliquota_iss:.2f}',
            'iss_retido': det.iss_retido,
            'valor_irrf': f'{det.valor_irrf:.2f}',
            'valor_inss': f'{det.valor_inss:.2f}',
            'valor_pis': f'{det.valor_pis:.2f}',
            'valor_cofins': f'{det.valor_cofins:.2f}',
            'valor_csll': f'{det.valor_csll:.2f}',
            'valor_ibs': f'{det.valor_ibs:.2f}',
            'valor_cbs': f'{det.valor_cbs:.2f}',
            'cst_ibscbs': det.cst_ibscbs,
            'classificacao_tributaria': det.classificacao_tributaria,
            'valor_liquido': f'{det.valor_liquido:.2f}',
            'total_retencoes': f'{det.total_retencoes:.2f}',
            'lancamento_vencimento': det.lancamento_vencimento.strftime('%Y-%m-%d') if det.lancamento_vencimento else '',
            'ordens_selecionadas': list(det.ordens_agrupadas.values_list('pk', flat=True)),
        })

    # Modo automático: Completo se novo cliente / cadastro incompleto ou solicitado explicitamente; Simplificado se cadastro completo
    modo_req = request.GET.get('modo', '').upper()
    if modo_req == 'COMPLETA':
        modo_tela = 'COMPLETA'
    elif modo_req == 'SIMPLIFICADA' or force_simplificada:
        modo_tela = 'SIMPLIFICADA' if (cliente_sel is None or cliente_sel.cadastro_fiscal_nfse_completo) else 'COMPLETA'
    elif doc and det:
        modo_tela = det.modo_tela or ('SIMPLIFICADA' if (cliente_sel and cliente_sel.cadastro_fiscal_nfse_completo) else 'COMPLETA')
    elif cliente_sel is not None:
        modo_tela = 'SIMPLIFICADA' if cliente_sel.cadastro_fiscal_nfse_completo else 'COMPLETA'
    else:
        modo_tela = 'COMPLETA'

    if request.method == 'POST':
        acao = request.POST.get('acao', 'avancar_previa')
        cli_id = request.POST.get('cliente_id', '').strip()
        cliente_post = Cliente.objects.filter(organization=org, pk=int(cli_id)).first() if cli_id.isdigit() else None
        ctr_id = request.POST.get('contrato_id', '').strip()
        contrato_post = g.Contrato.objects.filter(organization=org, pk=int(ctr_id)).first() if ctr_id.isdigit() else None
        conta_id = request.POST.get('conta_bancaria_id', '').strip()
        conta_post = m.ContaBancaria.objects.filter(organization=org, pk=int(conta_id)).first() if conta_id.isdigit() else None
        mod_id = request.POST.get('modelo_id', '').strip()
        modelo_post = m.ModeloNFSe.objects.filter(organization=org, pk=int(mod_id)).first() if mod_id.isdigit() else None
        reg_id = request.POST.get('regra_tributaria_id', '').strip()
        regra_post = m.ConfiguracaoTributariaNFSe.objects.filter(organization=org, pk=int(reg_id)).first() if reg_id.isdigit() else None

        dados_tomador = {
            'cpf_cnpj': request.POST.get('tomador_cpf_cnpj', ''),
            'nome_razao_social': request.POST.get('tomador_nome_razao_social', ''),
            'nome_fantasia': request.POST.get('tomador_nome_fantasia', ''),
            'inscricao_municipal': request.POST.get('tomador_inscricao_municipal', ''),
            'inscricao_estadual': request.POST.get('tomador_inscricao_estadual', ''),
            'indicador_ie': request.POST.get('tomador_indicador_ie', '9'),
            'endereco': request.POST.get('tomador_endereco', ''),
            'numero': request.POST.get('tomador_numero', ''),
            'complemento': request.POST.get('tomador_complemento', ''),
            'bairro': request.POST.get('tomador_bairro', ''),
            'cep': request.POST.get('tomador_cep', ''),
            'cidade': request.POST.get('tomador_cidade', ''),
            'uf': request.POST.get('tomador_uf', ''),
            'codigo_municipio': request.POST.get('tomador_codigo_municipio', ''),
            'pais': request.POST.get('tomador_pais', 'Brasil'),
            'codigo_pais': request.POST.get('tomador_codigo_pais', '1058'),
            'telefone': request.POST.get('tomador_telefone', ''),
            'email': request.POST.get('tomador_email', ''),
            'orgao_publico': request.POST.get('tomador_orgao_publico') == '1',
        }
        # Em modo simplificado com cliente completo selecionado, se campos do tomador vierem vazios não sobrescreve
        if not any(v for k, v in dados_tomador.items() if k not in ('indicador_ie', 'pais', 'codigo_pais', 'orgao_publico')):
            dados_tomador = None

        dados_servico = {
            'competencia': request.POST.get('competencia', ''),
            'periodo_inicio': request.POST.get('periodo_inicio', ''),
            'periodo_fim': request.POST.get('periodo_fim', ''),
            'codigo_tributacao_nacional': request.POST.get('codigo_tributacao_nacional', ''),
            'codigo_tributacao_municipal': request.POST.get('codigo_tributacao_municipal', ''),
            'item_lc116': request.POST.get('item_lc116', ''),
            'codigo_nbs': request.POST.get('codigo_nbs', ''),
            'cnae_servico': request.POST.get('cnae_servico', ''),
            'municipio_prestacao': request.POST.get('municipio_prestacao', ''),
            'municipio_incidencia': request.POST.get('municipio_incidencia', ''),
            'descricao': request.POST.get('descricao', ''),
            'quantidade': request.POST.get('quantidade', '1'),
            'informacoes_complementares': request.POST.get('informacoes_complementares', ''),
            'observacoes_gerais': request.POST.get('observacoes_gerais', ''),
            'tipo_faturamento_contrato': request.POST.get('tipo_faturamento_contrato', 'AVULSO'),
            'numero_contrato_ref': request.POST.get('numero_contrato_ref', ''),
            'numero_pregao_ref': request.POST.get('numero_pregao_ref', ''),
            'numero_licitacao_ref': request.POST.get('numero_licitacao_ref', ''),
            'numero_empenho_ref': request.POST.get('numero_empenho_ref', ''),
            'processo_administrativo_ref': request.POST.get('processo_administrativo_ref', ''),
            'horas_tecnicas': request.POST.get('horas_tecnicas', ''),
            'medicao_referencia': request.POST.get('medicao_referencia', ''),
            'lancamento_vencimento': request.POST.get('lancamento_vencimento', ''),
            'regime_financeiro': request.POST.get('regime_financeiro', 'COMPETENCIA'),
            'regra_cancelamento_financeiro': request.POST.get('regra_cancelamento_financeiro', 'BLOQUEAR_SE_PAGO'),
        }
        dados_tributos = {
            'regime_tributario': request.POST.get('regime_tributario', prestador.get('regime_tributario', 'SIMPLES_NACIONAL')),
            'valor_servicos': request.POST.get('valor_servicos', '0.00'),
            'desconto_condicionado': request.POST.get('desconto_condicionado', '0.00'),
            'desconto_incondicionado': request.POST.get('desconto_incondicionado', '0.00'),
            'deducoes': request.POST.get('deducoes', '0.00'),
            'aliquota_iss': request.POST.get('aliquota_iss', ''),
            'iss_retido': request.POST.get('iss_retido') == '1',
            'valor_irrf_manual': request.POST.get('valor_irrf') if request.POST.get('valor_irrf', '') != '' else None,
            'valor_inss_manual': request.POST.get('valor_inss') if request.POST.get('valor_inss', '') != '' else None,
            'valor_pis_manual': request.POST.get('valor_pis') if request.POST.get('valor_pis', '') != '' else None,
            'valor_cofins_manual': request.POST.get('valor_cofins') if request.POST.get('valor_cofins', '') != '' else None,
            'valor_csll_manual': request.POST.get('valor_csll') if request.POST.get('valor_csll', '') != '' else None,
            'aplicar_ibscbs': request.POST.get('aplicar_ibscbs', '1') == '1',
            'aliquota_ibs': request.POST.get('aliquota_ibs', ''),
            'aliquota_cbs': request.POST.get('aliquota_cbs', ''),
            'cst_ibscbs': request.POST.get('cst_ibscbs', ''),
            'classificacao_tributaria': request.POST.get('classificacao_tributaria', ''),
        }
        dados_bancarios_manual = {
            'banco': request.POST.get('banco_nome', ''),
            'codigo_banco': request.POST.get('banco_codigo', ''),
            'agencia': request.POST.get('banco_agencia', ''),
            'numero': request.POST.get('banco_conta', ''),
            'tipo_conta_bancaria': request.POST.get('banco_tipo', 'CORRENTE'),
            'titular': request.POST.get('banco_titular', ''),
            'cpf_cnpj_titular': request.POST.get('banco_documento', ''),
            'chave_pix': request.POST.get('banco_pix', ''),
        }
        if not any(dados_bancarios_manual.values()):
            dados_bancarios_manual = None

        ordens_post = [int(x) for x in request.POST.getlist('ordens_ids') if str(x).isdigit()]
        try:
            if acao == 'salvar_modelo':
                nome_mod = (request.POST.get('modelo_nome') or f'Modelo {cliente_post or "NFS-e"}').strip()
                mod = m.ModeloNFSe.objects.create(
                    organization=org,
                    nome=nome_mod[:150],
                    cliente=cliente_post,
                    contrato=contrato_post,
                    regra_tributaria=regra_post,
                    conta_bancaria=conta_post,
                    codigo_tributacao_nacional=dados_servico['codigo_tributacao_nacional'],
                    codigo_tributacao_municipal=dados_servico['codigo_tributacao_municipal'],
                    item_lc116=dados_servico['item_lc116'],
                    codigo_nbs=dados_servico['codigo_nbs'],
                    municipio_incidencia=dados_servico['municipio_incidencia'],
                    valor_padrao=Decimal(str(dados_tributos['valor_servicos'] or '0').replace(',', '.')) if dados_tributos['valor_servicos'] else None,
                    descricao_padrao=dados_servico['descricao'],
                    informacoes_complementares=dados_servico['informacoes_complementares'],
                    observacoes_gerais=dados_servico['observacoes_gerais'],
                    aliquota_iss=Decimal(str(dados_tributos['aliquota_iss'] or '0').replace(',', '.')) if dados_tributos['aliquota_iss'] else None,
                    iss_retido=dados_tributos['iss_retido'],
                    incluir_dados_bancarios=request.POST.get('incluir_dados_bancarios') == '1',
                    destino_dados_bancarios=request.POST.get('destino_dados_bancarios', 'DESCRICAO'),
                    criado_por=request.user,
                )
                messages.success(request, f'Modelo "{mod.nome}" salvo com sucesso.')
                return redirect('operacao:nfse_nova')

            doc_salvo, erros_val, avisos = criar_ou_atualizar_rascunho_nfse(
                request.user,
                estab_sel,
                documento=doc,
                cliente=cliente_post,
                dados_tomador=dados_tomador,
                atualizar_cliente_permanente=request.POST.get('atualizar_cliente_permanente') == '1',
                contrato=contrato_post,
                ordens_ids=ordens_post,
                conta_bancaria=conta_post,
                incluir_dados_bancarios=request.POST.get('incluir_dados_bancarios') == '1',
                destino_dados_bancarios=request.POST.get('destino_dados_bancarios', 'COMPLEMENTARES'),
                dados_bancarios_manual=dados_bancarios_manual,
                modelo=modelo_post,
                regra_tributaria=regra_post,
                dados_servico=dados_servico,
                dados_tributos=dados_tributos,
                modo_tela=request.POST.get('modo_tela') or modo_tela,
                ambiente_override=request.POST.get('ambiente_override') or None,
            )
            for av in avisos:
                messages.warning(request, av)
            if acao == 'avancar_previa':
                if erros_val:
                    for e in erros_val:
                        messages.error(request, e)
                    return redirect('operacao:nfse_editar', pk=doc_salvo.pk)
                return redirect('operacao:nfse_previa', pk=doc_salvo.pk)
            messages.success(request, f'Rascunho #{doc_salvo.pk} salvo sem transmissão fiscal.')
            return redirect('operacao:nfse_editar', pk=doc_salvo.pk)
        except (ValidationError, InvalidOperation, ValueError) as exc:
            msg = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
            messages.error(request, msg)

    toma_form = (det.tomador_snapshot if det and det.tomador_snapshot else None) or {
        'cpf_cnpj': getattr(cliente_sel, 'cpf_cnpj', '') if cliente_sel else '',
        'nome_razao_social': getattr(cliente_sel, 'nome_razao_social', '') if cliente_sel else '',
        'nome_fantasia': getattr(cliente_sel, 'nome_fantasia', '') if cliente_sel else '',
        'inscricao_municipal': getattr(cliente_sel, 'inscricao_municipal', '') if cliente_sel else '',
        'inscricao_estadual': getattr(cliente_sel, 'inscricao_estadual', '') if cliente_sel else '',
        'telefone': getattr(cliente_sel, 'telefone', '') if cliente_sel else '',
        'email': (getattr(cliente_sel, 'email_fiscal', '') or getattr(cliente_sel, 'email', '')) if cliente_sel else '',
        'cep': getattr(cliente_sel, 'cep', '') if cliente_sel else '',
        'endereco': getattr(cliente_sel, 'endereco', '') if cliente_sel else '',
        'numero': getattr(cliente_sel, 'numero', '') if cliente_sel else '',
        'complemento': getattr(cliente_sel, 'complemento', '') if cliente_sel else '',
        'bairro': getattr(cliente_sel, 'bairro', '') if cliente_sel else '',
        'cidade': getattr(cliente_sel, 'cidade', '') if cliente_sel else '',
        'uf': getattr(cliente_sel, 'uf', '') if cliente_sel else '',
        'codigo_municipio': getattr(cliente_sel, 'codigo_municipio', '') if cliente_sel else '',
        'pais': getattr(cliente_sel, 'pais', 'Brasil') if cliente_sel else 'Brasil',
        'orgao_publico': getattr(cliente_sel, 'orgao_publico', False) if cliente_sel else False,
    }

    return render(request, 'fiscal/nfse/emitir.html', {
        'doc': doc,
        'det': det,
        'estabelecimentos': estabs,
        'estab_sel': estab_sel,
        'prestador': prestador,
        'cfg_nfse': cfg_nfse,
        'clientes': clientes,
        'cliente_sel': cliente_sel,
        'tomador_form': toma_form,
        'cliente_pendentes': cliente_sel.campos_fiscais_nfse_pendentes() if cliente_sel else [],
        'contratos': contratos,
        'contrato_sel': contrato_sel,
        'contas': contas,
        'conta_sel': conta_sel,
        'modelos': modelos,
        'modelo_sel': modelo_sel,
        'regras': regras,
        'modo_tela': modo_tela,
        'iniciais': iniciais,
    })


@login_required
@never_cache
def nfse_previa(request, pk: int):
    require(request.user, 'fiscal_consultar')
    org = current_organization()
    doc = get_object_or_404(
        m.DocumentoFiscal.objects.select_related('cliente', 'estabelecimento', 'contrato', 'conta_bancaria', 'detalhesnfse', 'lancamento', 'substitui_documento'),
        pk=pk, organization=org, tipo='NFSE',
    )
    det = getattr(doc, 'detalhesnfse', None)
    erros_val, avisos = pre_validar_nfse(doc) if doc.status == 'RASCUNHO' else ([], [])
    prest = (det.prestador_snapshot if det and det.prestador_snapshot else None) or resolver_perfil_prestador(org, doc.estabelecimento)
    toma = (det.tomador_snapshot if det and det.tomador_snapshot else None) or {}
    ordens = list(det.ordens_agrupadas.all()) if det else []
    eventos = list(doc.eventos_fiscais.select_related('usuario').order_by('-pk')[:20])

    if request.method == 'POST':
        acao = request.POST.get('acao', 'transmitir')
        if acao == 'transmitir':
            require(request.user, 'fiscal_emitir')
            confirmado = request.POST.get('confirmado') == '1'
            req_raw = request.POST.get('request_id', '')
            try:
                req_uid = uuid.UUID(req_raw) if req_raw else None
            except ValueError:
                req_uid = None
            try:
                res = confirmar_e_transmitir_nfse(
                    request.user,
                    doc.pk,
                    confirmado=confirmado,
                    request_id=req_uid,
                )
                messages.success(
                    request,
                    f"NFS-e #{res.get('numero') or doc.pk} transmitida com sucesso! Status: {res['status']} · Chave: {res.get('chave') or '-'}",
                )
                return redirect('operacao:nfse_previa', pk=doc.pk)
            except ValidationError as exc:
                msg = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
                messages.error(request, msg)
                return redirect('operacao:nfse_previa', pk=doc.pk)
        elif acao == 'substituir':
            just = request.POST.get('justificativa', '').strip()
            try:
                res = substituir_nfse_universal(request.user, doc.substitui_documento_id, doc.pk, just)
                messages.success(request, f"NFS-e substituta #{res.get('numero')} autorizada e nota anterior marcada como SUBSTITUÍDA.")
                return redirect('operacao:nfse_previa', pk=doc.pk)
            except ValidationError as exc:
                messages.error(request, '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))
                return redirect('operacao:nfse_previa', pk=doc.pk)

    return render(request, 'fiscal/nfse/previa.html', {
        'doc': doc,
        'det': det,
        'prestador': prest,
        'tomador': toma,
        'ordens': ordens,
        'eventos': eventos,
        'erros_val': erros_val,
        'avisos': avisos,
        'request_id': str(uuid.uuid4()),
        'texto_bancario': formatar_dados_bancarios(det.dados_bancarios_snapshot if det else None),
        'can_emit': allowed(request.user, 'fiscal_emitir'),
        'can_cancel': allowed(request.user, 'fiscal_cancelar'),
    })


@login_required
@never_cache
def nfse_notas(request):
    require(request.user, 'fiscal_consultar')
    org = current_organization()
    status_f = request.GET.get('status', '').upper().strip()
    busca = request.GET.get('q', '').strip()
    contrato_id = request.GET.get('contrato', '').strip()

    qs = (
        m.DocumentoFiscal.objects.filter(organization=org, tipo='NFSE')
        .select_related('cliente', 'contrato', 'detalhesnfse', 'lancamento')
        .order_by('-pk')
    )
    if status_f == 'CANCELADA':
        qs = qs.filter(status__in=('CANCELADA', 'SUBSTITUIDA'))
    elif status_f:
        qs = qs.filter(status=status_f)
    if contrato_id.isdigit():
        qs = qs.filter(contrato_id=int(contrato_id))
    if busca:
        qs = qs.filter(
            Q(numero__icontains=busca)
            | Q(chave__icontains=busca)
            | Q(cliente__nome_razao_social__icontains=busca)
            | Q(cliente__cpf_cnpj__icontains=busca)
            | Q(descricao__icontains=busca)
        )

    notas = list(qs[:200])
    titles = {
        'AUTORIZADA': 'Notas Fiscais Emitidas (Autorizadas)',
        'RASCUNHO': 'Rascunhos de NFS-e Salvos',
        'REJEITADA': 'Notas Rejeitadas (Correção & Reenvio)',
        'CANCELADA': 'Notas Canceladas e Substituídas',
    }
    return render(request, 'fiscal/nfse/notas.html', {
        'notas': notas,
        'titulo_pagina': titles.get(status_f, 'Todas as Notas Fiscais de Serviço (NFS-e)'),
        'status_filtro': status_f,
        'busca': busca,
        'contas': m.ContaBancaria.objects.filter(organization=org, ativo=True).order_by('nome'),
        'can_emit': allowed(request.user, 'fiscal_emitir'),
        'can_cancel': allowed(request.user, 'fiscal_cancelar'),
    })


@login_required
def nfse_corrigir(request, pk: int):
    require(request.user, 'fiscal_emitir')
    org = current_organization()
    orig = get_object_or_404(m.DocumentoFiscal, pk=pk, organization=org, tipo='NFSE')
    substituir = request.GET.get('substituir') == '1' or (orig.status == 'AUTORIZADA')
    novo = clonar_ou_corrigir_nfse(request.user, orig, substituir=substituir)
    if substituir:
        messages.info(request, f'Rascunho #{novo.pk} preparado para SUBSTITUIR a NFS-e #{orig.numero or orig.pk}. Confira os dados e confirme na prévia.')
    else:
        messages.info(request, f'Rascunho #{novo.pk} gerado a partir da nota #{orig.numero or orig.pk} para correção e reenvio.')
    return redirect('operacao:nfse_editar', pk=novo.pk)


@login_required
def nfse_acao(request, pk: int, action: str):
    org = current_organization()
    doc = get_object_or_404(m.DocumentoFiscal, pk=pk, organization=org, tipo='NFSE')
    if request.method != 'POST':
        return redirect('operacao:nfse_previa', pk=doc.pk)
    try:
        if action == 'consultar':
            res = consultar_nfse_universal(request.user, doc.pk)
            messages.info(request, f"Status atualizado junto à SEFIN/Gateway: {res.get('status')} (Chave {res.get('chave') or '-'}).")
        elif action == 'cancelar':
            justificativa = request.POST.get('justificativa', '')
            regra = request.POST.get('regra_financeira') or None
            res = cancelar_nfse_universal(request.user, doc.pk, justificativa, regra_financeira=regra)
            messages.success(request, f"NFS-e #{doc.numero or doc.pk} cancelada com sucesso. Financeiro: {res.get('financeiro')}.")
        elif action == 'receber':
            val = Decimal(str(request.POST.get('valor_recebido', '0')).replace(',', '.')).quantize(Decimal('0.01'))
            dt_raw = request.POST.get('data_recebimento')
            dt = date.fromisoformat(dt_raw[:10]) if dt_raw else timezone.localdate()
            conta_id = int(request.POST['conta_id']) if request.POST.get('conta_id', '').isdigit() else None
            registrar_recebimento_nfse(
                request.user,
                doc,
                valor=val,
                data=dt,
                conta_bancaria_id=conta_id,
                observacao=request.POST.get('observacao', ''),
            )
            messages.success(request, f'Recebimento de R$ {val:.2f} registrado na NFS-e #{doc.numero or doc.pk}.')
    except (ValidationError, InvalidOperation, ValueError) as exc:
        messages.error(request, '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))
    return redirect(request.POST.get('next') or 'operacao:nfse_previa', pk=doc.pk) if not request.POST.get('next') else redirect(request.POST['next'])


@login_required
@never_cache
def nfse_contratos(request):
    require(request.user, 'fiscal_consultar')
    org = current_organization()
    comp = _parse_competencia_param(request.GET.get('competencia'))
    painel = listar_competencia_contratos(org, comp)
    return render(request, 'fiscal/nfse/contratos.html', {
        **painel,
        'competencia_iso': comp.strftime('%Y-%m'),
        'can_emit': allowed(request.user, 'fiscal_emitir'),
    })


@login_required
@never_cache
def nfse_modelos(request):
    require(request.user, 'fiscal_consultar')
    org = current_organization()
    if request.method == 'POST':
        require(request.user, 'fiscal_emitir')
        acao = request.POST.get('acao', 'salvar')
        if acao == 'alternar' and request.POST.get('pk', '').isdigit():
            mod = get_object_or_404(m.ModeloNFSe, pk=int(request.POST['pk']), organization=org)
            mod.ativo = not mod.ativo
            mod.save()
            messages.success(request, f'Modelo "{mod.nome}" {"ativado" if mod.ativo else "inativado"}.')
            return redirect('operacao:nfse_modelos')
        try:
            cli_id = request.POST.get('cliente_id')
            ctr_id = request.POST.get('contrato_id')
            reg_id = request.POST.get('regra_tributaria_id')
            cnt_id = request.POST.get('conta_bancaria_id')
            m.ModeloNFSe.objects.create(
                organization=org,
                nome=(request.POST.get('nome') or '').strip()[:150],
                cliente=Cliente.objects.filter(organization=org, pk=int(cli_id)).first() if cli_id and cli_id.isdigit() else None,
                contrato=g.Contrato.objects.filter(organization=org, pk=int(ctr_id)).first() if ctr_id and ctr_id.isdigit() else None,
                regra_tributaria=m.ConfiguracaoTributariaNFSe.objects.filter(organization=org, pk=int(reg_id)).first() if reg_id and reg_id.isdigit() else None,
                conta_bancaria=m.ContaBancaria.objects.filter(organization=org, pk=int(cnt_id)).first() if cnt_id and cnt_id.isdigit() else None,
                codigo_tributacao_nacional=request.POST.get('codigo_tributacao_nacional', '').strip(),
                codigo_tributacao_municipal=request.POST.get('codigo_tributacao_municipal', '').strip(),
                item_lc116=request.POST.get('item_lc116', '').strip(),
                codigo_nbs=request.POST.get('codigo_nbs', '').strip(),
                valor_padrao=Decimal(str(request.POST.get('valor_padrao')).replace(',', '.')) if request.POST.get('valor_padrao') else None,
                descricao_padrao=request.POST.get('descricao_padrao', '').strip() or 'Prestação de Serviços',
                informacoes_complementares=request.POST.get('informacoes_complementares', '').strip(),
                aliquota_iss=Decimal(str(request.POST.get('aliquota_iss')).replace(',', '.')) if request.POST.get('aliquota_iss') else None,
                iss_retido=request.POST.get('iss_retido') == '1',
                incluir_dados_bancarios=request.POST.get('incluir_dados_bancarios') == '1',
                destino_dados_bancarios=request.POST.get('destino_dados_bancarios', 'DESCRICAO'),
                criado_por=request.user,
            )
            messages.success(request, 'Modelo de emissão recorrente salvo.')
            return redirect('operacao:nfse_modelos')
        except (ValidationError, InvalidOperation, ValueError) as exc:
            messages.error(request, '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))

    return render(request, 'fiscal/nfse/modelos.html', {
        'modelos': m.ModeloNFSe.objects.filter(organization=org).select_related('cliente', 'contrato', 'regra_tributaria', 'conta_bancaria').order_by('-ativo', 'nome'),
        'clientes': Cliente.objects.filter(organization=org, ativo=True).order_by('nome_razao_social'),
        'contratos': g.Contrato.objects.filter(organization=org, status__in=('ATIVO', 'PROXIMO')).order_by('numero'),
        'regras': m.ConfiguracaoTributariaNFSe.objects.filter(organization=org, ativo=True),
        'contas': m.ContaBancaria.objects.filter(organization=org, ativo=True),
        'can_emit': allowed(request.user, 'fiscal_emitir'),
    })


@login_required
@never_cache
def nfse_tributacao(request):
    require(request.user, 'fiscal_consultar')
    org = current_organization()
    estabs = _estabelecimentos_org(org)
    if request.method == 'POST':
        require(request.user, 'fiscal_configurar')
        acao = request.POST.get('acao', 'salvar')
        if acao == 'padrao' and request.POST.get('pk', '').isdigit():
            m.ConfiguracaoTributariaNFSe.objects.filter(organization=org).update(padrao=False)
            regra = get_object_or_404(m.ConfiguracaoTributariaNFSe, pk=int(request.POST['pk']), organization=org)
            regra.padrao = True
            regra.save()
            messages.success(request, f'Regra tributária "{regra.nome}" definida como padrão.')
            return redirect('operacao:nfse_tributacao')
        try:
            est_id = request.POST.get('estabelecimento_id')
            est_obj = FilialEmpresa.objects.filter(organization=org, pk=int(est_id)).first() if est_id and est_id.isdigit() else None
            eh_padrao = request.POST.get('padrao') == '1'
            if eh_padrao:
                m.ConfiguracaoTributariaNFSe.objects.filter(organization=org).update(padrao=False)
            m.ConfiguracaoTributariaNFSe.objects.create(
                organization=org,
                estabelecimento=est_obj,
                nome=(request.POST.get('nome') or 'Regra Tributária').strip()[:120],
                padrao=eh_padrao,
                regime_tributario=request.POST.get('regime_tributario', 'SIMPLES_NACIONAL'),
                enquadramento_simples=request.POST.get('enquadramento_simples', '').strip(),
                cnae=request.POST.get('cnae', '').strip(),
                codigo_tributacao_nacional=request.POST.get('codigo_tributacao_nacional', '').strip(),
                codigo_tributacao_municipal=request.POST.get('codigo_tributacao_municipal', '').strip(),
                item_lc116=request.POST.get('item_lc116', '').strip(),
                codigo_nbs=request.POST.get('codigo_nbs', '').strip(),
                tipo_operacao=request.POST.get('tipo_operacao', 'GERAL'),
                aliquota_iss=Decimal(str(request.POST.get('aliquota_iss') or '0').replace(',', '.')),
                iss_retido_padrao=request.POST.get('iss_retido_padrao') == '1',
                reter_iss_orgao_publico=request.POST.get('reter_iss_orgao_publico') == '1',
                aliquota_irrf=Decimal(str(request.POST.get('aliquota_irrf') or '0').replace(',', '.')),
                aliquota_inss=Decimal(str(request.POST.get('aliquota_inss') or '0').replace(',', '.')),
                aliquota_pis=Decimal(str(request.POST.get('aliquota_pis') or '0').replace(',', '.')),
                aliquota_cofins=Decimal(str(request.POST.get('aliquota_cofins') or '0').replace(',', '.')),
                aliquota_csll=Decimal(str(request.POST.get('aliquota_csll') or '0').replace(',', '.')),
                aplicar_ibscbs_reforma=request.POST.get('aplicar_ibscbs_reforma') == '1',
                aliquota_ibs=Decimal(str(request.POST.get('aliquota_ibs') or '0.10').replace(',', '.')),
                aliquota_cbs=Decimal(str(request.POST.get('aliquota_cbs') or '0.90').replace(',', '.')),
                cst_ibscbs=request.POST.get('cst_ibscbs', '000').strip(),
                classificacao_tributaria=request.POST.get('classificacao_tributaria', '000001').strip(),
            )
            messages.success(request, 'Configuração tributária cadastrada.')
            return redirect('operacao:nfse_tributacao')
        except (ValidationError, InvalidOperation, ValueError) as exc:
            messages.error(request, '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))

    return render(request, 'fiscal/nfse/regras_tributarias.html', {
        'regras': m.ConfiguracaoTributariaNFSe.objects.filter(organization=org).select_related('estabelecimento').order_by('-padrao', 'nome'),
        'estabelecimentos': estabs,
        'can_config': allowed(request.user, 'fiscal_configurar'),
    })


@login_required
@never_cache
def nfse_contabilidade(request):
    require(request.user, 'fiscal_consultar')
    org = current_organization()
    inicio = None
    fim = None
    if request.GET.get('inicio'):
        try:
            inicio = date.fromisoformat(request.GET['inicio'][:10])
        except ValueError:
            pass
    if request.GET.get('fim'):
        try:
            fim = date.fromisoformat(request.GET['fim'][:10])
        except ValueError:
            pass
    status_f = request.GET.get('status', '').strip()
    regime_f = request.GET.get('regime', '').strip()
    cli_id = int(request.GET['cliente']) if request.GET.get('cliente', '').isdigit() else None

    if request.GET.get('formato') == 'csv':
        dados = consultar_notas_contabilidade(org, inicio=inicio, fim=fim, status=status_f, cliente_id=cli_id, regime=regime_f)
        resp = HttpResponse(gerar_csv_contabilidade(dados['notas']), content_type='text/csv; charset=utf-8')
        resp['Content-Disposition'] = 'attachment; filename="vertyx_nfse_contabilidade.csv"'
        return resp
    if request.GET.get('formato') == 'zip':
        zbytes = exportar_zip_contabilidade(org, inicio=inicio, fim=fim, status=status_f, cliente_id=cli_id, regime=regime_f)
        resp = HttpResponse(zbytes, content_type='application/zip')
        resp['Content-Disposition'] = 'attachment; filename="vertyx_pacote_contabil_nfse.zip"'
        return resp

    dados = consultar_notas_contabilidade(org, inicio=inicio, fim=fim, status=status_f, cliente_id=cli_id, regime=regime_f)
    return render(request, 'fiscal/nfse/contabilidade.html', {
        **dados,
        'clientes': Cliente.objects.filter(organization=org, ativo=True).order_by('nome_razao_social'),
        'inicio': inicio.isoformat() if inicio else '',
        'fim': fim.isoformat() if fim else '',
        'status_f': status_f,
        'regime_f': regime_f,
        'cliente_f': cli_id or '',
    })


@login_required
@require_GET
def nfse_api_cnpj(request):
    require(request.user, 'fiscal_consultar')
    try:
        data = consultar_cnpj(request.GET.get('cnpj', ''))
        return JsonResponse({'ok': True, 'dados': data})
    except ValidationError as exc:
        return JsonResponse({'ok': False, 'erro': '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)}, status=400)


@login_required
@require_GET
def nfse_api_cep(request):
    require(request.user, 'fiscal_consultar')
    try:
        data = consultar_cep(request.GET.get('cep', ''))
        return JsonResponse({'ok': True, 'dados': data})
    except ValidationError as exc:
        return JsonResponse({'ok': False, 'erro': '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)}, status=400)


@login_required
@require_GET
def nfse_api_cliente(request, pk: int):
    require(request.user, 'fiscal_consultar')
    org = current_organization()
    cli = get_object_or_404(Cliente, pk=pk, organization=org)
    return JsonResponse({'ok': True, 'cliente': _cliente_payload_dict(cli, org)})


@login_required
@require_GET
def nfse_api_contrato(request, pk: int):
    require(request.user, 'fiscal_consultar')
    org = current_organization()
    contrato = get_object_or_404(g.Contrato.objects.select_related('cliente', 'conta_bancaria_padrao'), pk=pk, organization=org)
    comp = _parse_competencia_param(request.GET.get('competencia'))
    ord_ids = [int(x) for x in request.GET.get('ordens', '').split(',') if x.strip().isdigit()]
    dados = montar_dados_faturamento_contrato(
        org,
        contrato,
        competencia=comp,
        tipo_faturamento=request.GET.get('tipo_faturamento', 'MENSAL'),
        ordens_ids=ord_ids or None,
    )
    ordens_disp = [
        {
            'pk': o.pk,
            'numero': o.numero,
            'titulo': (o.defeito or '')[:80],
            'status': o.status,
        }
        for o in OrdemServico.objects.filter(
            organization=org,
            cliente=contrato.cliente,
            status__in=('ATIVIDADE_CONCLUIDA', 'EQ_DEVOLVIDO', 'FINALIZADA', 'APROVADA'),
        )
        .filter(Q(contrato=contrato) | Q(contrato__isnull=True))
        .order_by('-pk')[:40]
    ]
    return JsonResponse({
        'ok': True,
        'contrato': {
            'id': contrato.pk,
            'numero': contrato.numero,
            'valor': f"{dados['valor']:.2f}",
            'descricao': dados['descricao'],
            'competencia': dados['competencia'].strftime('%Y-%m-%d'),
            'periodo_inicio': dados['periodo_inicio'].strftime('%Y-%m-%d'),
            'periodo_fim': dados['periodo_fim'].strftime('%Y-%m-%d'),
            'conta_bancaria_id': contrato.conta_bancaria_padrao_id,
            'iss_retido': bool(contrato.reter_iss),
            'aliquota_iss': f'{contrato.aliquota_iss_padrao:.2f}' if contrato.aliquota_iss_padrao is not None else '',
            'numero_pregao': contrato.numero_pregao,
            'numero_licitacao': contrato.numero_licitacao,
            'numero_empenho': contrato.numero_empenho,
            'processo_administrativo': contrato.processo_administrativo,
            'duplicatas': [
                {'id': d.pk, 'numero': d.numero or str(d.pk), 'status': d.status, 'valor': f'{d.valor:.2f}'}
                for d in dados['duplicatas_existentes']
            ],
            'ordens_disponiveis': ordens_disp,
        },
    })


@login_required
def nfse_api_calcular(request):
    require(request.user, 'fiscal_consultar')
    org = current_organization()
    estab = FilialEmpresa.objects.filter(organization=org, ativo=True).first()
    p = request.POST if request.method == 'POST' else request.GET
    cli = Cliente.objects.filter(organization=org, pk=int(p['cliente_id'])).first() if p.get('cliente_id', '').isdigit() else None
    ctr = g.Contrato.objects.filter(organization=org, pk=int(p['contrato_id'])).first() if p.get('contrato_id', '').isdigit() else None
    regra = m.ConfiguracaoTributariaNFSe.objects.filter(organization=org, pk=int(p['regra_tributaria_id'])).first() if p.get('regra_tributaria_id', '').isdigit() else None

    res = calcular_tributos_nfse(
        org=org,
        estabelecimento=estab,
        cliente=cli,
        contrato=ctr,
        regra=regra,
        regime_tributario=p.get('regime_tributario', ''),
        valor_servicos=p.get('valor_servicos', '0.00'),
        desconto_condicionado=p.get('desconto_condicionado', '0.00'),
        desconto_incondicionado=p.get('desconto_incondicionado', '0.00'),
        deducoes=p.get('deducoes', '0.00'),
        aliquota_iss=p.get('aliquota_iss') if p.get('aliquota_iss', '') != '' else None,
        iss_retido=(p.get('iss_retido') == '1') if 'iss_retido' in p else None,
        reter_irrf=(p.get('reter_irrf') == '1') if 'reter_irrf' in p else None,
        reter_inss=(p.get('reter_inss') == '1') if 'reter_inss' in p else None,
        reter_pis=(p.get('reter_pis') == '1') if 'reter_pis' in p else None,
        reter_cofins=(p.get('reter_cofins') == '1') if 'reter_cofins' in p else None,
        reter_csll=(p.get('reter_csll') == '1') if 'reter_csll' in p else None,
        valor_irrf_manual=p.get('valor_irrf') if p.get('valor_irrf', '') != '' else None,
        valor_inss_manual=p.get('valor_inss') if p.get('valor_inss', '') != '' else None,
        valor_pis_manual=p.get('valor_pis') if p.get('valor_pis', '') != '' else None,
        valor_cofins_manual=p.get('valor_cofins') if p.get('valor_cofins', '') != '' else None,
        valor_csll_manual=p.get('valor_csll') if p.get('valor_csll', '') != '' else None,
        aplicar_ibscbs=(p.get('aplicar_ibscbs', '1') == '1'),
        aliquota_ibs=p.get('aliquota_ibs') if p.get('aliquota_ibs', '') != '' else None,
        aliquota_cbs=p.get('aliquota_cbs') if p.get('aliquota_cbs', '') != '' else None,
    )
    out = {k: str(v) for k, v in res.items() if k != 'nota_json_rtc'}
    out['ok'] = True
    return JsonResponse(out)
