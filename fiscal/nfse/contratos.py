"""Integração de Faturamento de Contratos Públicos/Privados e Agrupamento de OS na NFS-e."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from django.db.models import Q
from django.utils import timezone

from gestao import models as g
from operacao import models as m
from ordens.models import OrdemServico


def competencia_bounds(competencia: date | None = None) -> tuple[date, date]:
    base = (competencia or timezone.localdate()).replace(day=1)
    fim = (base.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return base, fim


def listar_competencia_contratos(org, competencia: date | None = None) -> dict[str, Any]:
    """Painel gerencial de faturamento mensal dos contratos ativos com detecção de duplicidade."""
    comp_ini, comp_fim = competencia_bounds(competencia)
    contratos = list(
        g.Contrato.objects.filter(organization=org, status__in=('ATIVO', 'PROXIMO'))
        .select_related('cliente', 'conta_bancaria_padrao')
        .order_by('cliente__nome_razao_social', 'numero')
    )
    docs_comp = list(
        m.DocumentoFiscal.objects.filter(
            organization=org,
            tipo='NFSE',
            contrato__isnull=False,
            detalhesnfse__competencia__range=(comp_ini, comp_fim),
        )
        .select_related('detalhesnfse', 'lancamento')
        .order_by('-pk')
    )
    docs_by_contrato: dict[int, list[m.DocumentoFiscal]] = {}
    for d in docs_comp:
        docs_by_contrato.setdefault(d.contrato_id, []).append(d)

    itens = []
    tot_contratado = Decimal('0.00')
    tot_faturado = Decimal('0.00')
    tot_pendente = Decimal('0.00')

    for c in contratos:
        notas = docs_by_contrato.get(c.pk, [])
        autorizadas = [n for n in notas if n.status == 'AUTORIZADA']
        rascunhos = [n for n in notas if n.status in ('RASCUNHO', 'ENVIADA', 'PROCESSANDO')]
        valor_aut = sum((n.valor for n in autorizadas), Decimal('0.00'))
        saldo_pendente = max(Decimal('0.00'), c.valor - valor_aut)
        ordens_concluidas = OrdemServico.objects.filter(
            organization=org,
            contrato=c,
            status__in=('ATIVIDADE_CONCLUIDA', 'EQ_DEVOLVIDO', 'FINALIZADA', 'APROVADA'),
        ).count()
        tot_contratado += c.valor
        tot_faturado += valor_aut
        tot_pendente += saldo_pendente
        itens.append({
            'contrato': c,
            'notas': notas,
            'autorizadas': autorizadas,
            'rascunhos': rascunhos,
            'valor_faturado': valor_aut,
            'saldo_pendente': saldo_pendente,
            'ja_faturado': len(autorizadas) > 0,
            'ordens_disponiveis': ordens_concluidas,
            'competencia': comp_ini,
        })

    return {
        'competencia': comp_ini,
        'competencia_fim': comp_fim,
        'itens': itens,
        'total_contratado': tot_contratado,
        'total_faturado': tot_faturado,
        'total_pendente': tot_pendente,
        'contratos_faturados': sum(1 for i in itens if i['ja_faturado']),
        'contratos_pendentes': sum(1 for i in itens if not i['ja_faturado']),
    }


def verificar_duplicidade_contrato(org, contrato: g.Contrato | None, competencia: date, *, excluir_doc_id: int | None = None) -> list[m.DocumentoFiscal]:
    if not contrato or not competencia:
        return []
    comp_ini, comp_fim = competencia_bounds(competencia)
    qs = m.DocumentoFiscal.objects.filter(
        organization=org,
        tipo='NFSE',
        contrato=contrato,
        status__in=('AUTORIZADA', 'ENVIADA', 'PROCESSANDO'),
        detalhesnfse__competencia__range=(comp_ini, comp_fim),
    )
    if excluir_doc_id:
        qs = qs.exclude(pk=excluir_doc_id)
    return list(qs.order_by('-pk'))


def montar_dados_faturamento_contrato(
    org,
    contrato: g.Contrato,
    *,
    competencia: date | None = None,
    tipo_faturamento: str = 'MENSAL',
    ordens_ids: list[int] | None = None,
    horas_tecnicas: Decimal | None = None,
    medicao_referencia: str = '',
    valor_override: Decimal | None = None,
    periodo_inicio: date | None = None,
    periodo_fim: date | None = None,
) -> dict[str, Any]:
    """Recupera dados do contrato, pregão/empenho, medições e OS para preencher NFS-e."""
    comp_ini, comp_fim = competencia_bounds(competencia)
    p_ini = periodo_inicio or comp_ini
    p_fim = periodo_fim or comp_fim

    ordens = []
    if ordens_ids:
        ordens = list(
            OrdemServico.objects.filter(organization=org, cliente=contrato.cliente, pk__in=ordens_ids)
            .filter(Q(contrato=contrato) | Q(contrato__isnull=True))
            .select_related('equipamento', 'unidade')
            .order_by('pk')
        )

    valor_base = valor_override if valor_override is not None else contrato.valor
    if tipo_faturamento == 'PROPORCIONAL' and p_fim >= p_ini:
        dias_total = (comp_fim - comp_ini).days + 1
        dias_prop = (p_fim - p_ini).days + 1
        if dias_prop < dias_total and valor_override is None:
            valor_base = (contrato.valor * Decimal(dias_prop) / Decimal(dias_total)).quantize(Decimal('0.01'))
    elif tipo_faturamento == 'SERVICOS' and ordens and valor_override is None:
        soma_os = sum((o.valor_cobranca for o in ordens if getattr(o, 'valor_cobranca', None)), Decimal('0.00'))
        if soma_os > 0:
            valor_base = soma_os

    cabecalho_ref = []
    if contrato.numero_pregao:
        cabecalho_ref.append(f'Pregão nº {contrato.numero_pregao}')
    if contrato.numero_licitacao:
        cabecalho_ref.append(f'Licitação nº {contrato.numero_licitacao}')
    cabecalho_ref.append(f'Contrato nº {contrato.numero}')
    if contrato.processo_administrativo:
        cabecalho_ref.append(f'Processo nº {contrato.processo_administrativo}')
    if contrato.numero_empenho:
        cabecalho_ref.append(f'Empenho nº {contrato.numero_empenho}')

    linhas_desc = []
    if contrato.descricao_padrao_faturamento:
        linhas_desc.append(contrato.descricao_padrao_faturamento.strip())
    else:
        objeto_txt = (contrato.objeto or contrato.cobertura_servicos or contrato.tipo).strip()
        linhas_desc.append(f'Prestação de serviços referente ao {objeto_txt}.')

    linhas_desc.append(' | '.join(cabecalho_ref) + '.')
    linhas_desc.append(f'Competência: {comp_ini:%m/%Y} (Período de execução: {p_ini:%d/%m/%Y} a {p_fim:%d/%m/%Y}).')

    if medicao_referencia:
        linhas_desc.append(f'Medição: {medicao_referencia}.')
    if horas_tecnicas:
        linhas_desc.append(f'Total de horas técnicas apuradas: {horas_tecnicas}h.')
    if ordens:
        os_resumo = ', '.join(f'OS #{o.numero or o.pk}' for o in ordens[:25])
        if len(ordens) > 25:
            os_resumo += f' (+{len(ordens) - 25})'
        linhas_desc.append(f'Ordens de Serviço vinculadas: {os_resumo}.')

    duplicatas = verificar_duplicidade_contrato(org, contrato, comp_ini)
    return {
        'cliente': contrato.cliente,
        'contrato': contrato,
        'competencia': comp_ini,
        'periodo_inicio': p_ini,
        'periodo_fim': p_fim,
        'valor': valor_base,
        'descricao': '\n'.join(linhas_desc),
        'ordens': ordens,
        'conta_bancaria': contrato.conta_bancaria_padrao,
        'iss_retido': contrato.reter_iss,
        'aliquota_iss': contrato.aliquota_iss_padrao,
        'duplicatas_existentes': duplicatas,
        'numero_contrato_ref': contrato.numero,
        'numero_pregao_ref': contrato.numero_pregao,
        'numero_licitacao_ref': contrato.numero_licitacao,
        'numero_empenho_ref': contrato.numero_empenho,
        'processo_administrativo_ref': contrato.processo_administrativo,
    }
