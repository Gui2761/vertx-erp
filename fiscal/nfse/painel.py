"""Indicadores (KPIs) e visão executiva do Painel Fiscal de NFS-e."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from django.utils import timezone

from gestao import models as g
from operacao import models as m


def obter_painel_fiscal_nfse(
    org,
    *,
    inicio=None,
    fim=None,
    ambiente: str = '',
    contrato_id: int | None = None,
    cliente_id: int | None = None,
) -> dict[str, Any]:
    hoje = timezone.localdate()
    dt_ini = inicio or hoje.replace(day=1)
    dt_fim = fim or hoje

    qs = (
        m.DocumentoFiscal.objects.filter(organization=org, tipo='NFSE', criado_em__date__range=(dt_ini, dt_fim))
        .select_related('cliente', 'contrato', 'detalhesnfse', 'lancamento')
        .order_by('-criado_em', '-pk')
    )
    if ambiente:
        qs = qs.filter(ambiente=ambiente)
    if contrato_id:
        qs = qs.filter(contrato_id=contrato_id)
    if cliente_id:
        qs = qs.filter(cliente_id=cliente_id)

    notas = list(qs)
    autorizadas = [n for n in notas if n.status == 'AUTORIZADA']
    rascunhos = [n for n in notas if n.status == 'RASCUNHO']
    pendentes_proc = [n for n in notas if n.status in ('ENVIADA', 'PROCESSANDO')]
    rejeitadas = [n for n in notas if n.status == 'REJEITADA']
    canceladas = [n for n in notas if n.status in ('CANCELADA', 'SUBSTITUIDA')]

    def _det_sum(items, field):
        tot = Decimal('0.00')
        for n in items:
            d = getattr(n, 'detalhesnfse', None)
            if d and getattr(d, field, None) is not None:
                tot += getattr(d, field)
        return tot

    faturamento_bruto = sum((n.valor for n in autorizadas), Decimal('0.00'))
    total_retencoes = _det_sum(autorizadas, 'total_retencoes')
    faturamento_liquido = sum(
        ((n.detalhesnfse.valor_liquido if getattr(n, 'detalhesnfse', None) and n.detalhesnfse.valor_liquido else n.valor) for n in autorizadas),
        Decimal('0.00'),
    )
    total_iss = _det_sum(autorizadas, 'iss_apurado')
    total_ibscbs = _det_sum(autorizadas, 'valor_ibs') + _det_sum(autorizadas, 'valor_cbs')
    total_impostos = total_iss + total_ibscbs

    notas_com_contrato = [n for n in autorizadas if n.contrato_id]
    faturamento_contratos = sum((n.valor for n in notas_com_contrato), Decimal('0.00'))

    recebimentos_abertos = Decimal('0.00')
    recebimentos_pagos = Decimal('0.00')
    qtd_aguardando_recebimento = 0
    seen_lanc = set()
    for n in autorizadas:
        lanc = n.lancamento
        if not lanc or lanc.pk in seen_lanc or lanc.status == 'CANCELADO':
            continue
        seen_lanc.add(lanc.pk)
        saldo = lanc.saldo
        pago = lanc.valor_pago
        recebimentos_abertos += saldo
        recebimentos_pagos += pago
        if saldo > 0:
            qtd_aguardando_recebimento += 1

    # Contratos ativos sem faturamento na competência atual
    comp_atual = hoje.replace(day=1)
    comp_prox = (comp_atual.replace(day=28) + timedelta(days=4)).replace(day=1)
    contratos_ativos = g.Contrato.objects.filter(organization=org, status__in=('ATIVO', 'PROXIMO')).count()
    contratos_faturados = (
        m.DocumentoFiscal.objects.filter(
            organization=org,
            tipo='NFSE',
            contrato__isnull=False,
            status='AUTORIZADA',
            detalhesnfse__competencia__gte=comp_atual,
            detalhesnfse__competencia__lt=comp_prox,
        )
        .values('contrato_id')
        .distinct()
        .count()
    )

    kpis = {
        'notas_emitidas': len(autorizadas),
        'faturamento_bruto': faturamento_bruto,
        'faturamento_liquido': faturamento_liquido,
        'total_impostos': total_impostos,
        'total_retencoes': total_retencoes,
        'notas_rascunho': len(rascunhos),
        'notas_pendentes': len(rascunhos) + len(pendentes_proc),
        'notas_rejeitadas': len(rejeitadas),
        'notas_canceladas': len(canceladas),
        'faturamento_contratos': faturamento_contratos,
        'contratos_ativos': contratos_ativos,
        'contratos_faturados_mes': contratos_faturados,
        'contratos_pendentes_mes': max(0, contratos_ativos - contratos_faturados),
        'qtd_aguardando_recebimento': qtd_aguardando_recebimento,
        'valor_aguardando_recebimento': recebimentos_abertos,
        'valor_recebido': recebimentos_pagos,
    }
    return {
        'inicio': dt_ini,
        'fim': dt_fim,
        'kpis': kpis,
        'ultimas_notas': notas[:12],
        'rascunhos_recentes': rascunhos[:8],
        'rejeitadas_recentes': rejeitadas[:8],
    }
