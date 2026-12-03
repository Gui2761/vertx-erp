"""Integração financeira entre NFS-e e Contas a Receber / Caixa (gestao.Lancamento e operacao.Pagamento)."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from gestao import models as g
from gestao.services import audit, write
from operacao import models as m


def _competencia_inicio(det) -> Any:
    comp = getattr(det, 'competencia', None) or timezone.localdate()
    return comp.replace(day=1)


def _vencimento_padrao(doc, det) -> Any:
    if det and det.lancamento_vencimento:
        return det.lancamento_vencimento
    comp = getattr(det, 'competencia', None) or timezone.localdate()
    if doc.contrato_id:
        dia = min(max(int(getattr(doc.contrato, 'dia_faturamento', 10) or 10), 1), 28)
        prox = (comp.replace(day=28) + timedelta(days=4)).replace(day=dia)
        return max(prox, timezone.localdate())
    return timezone.localdate() + timedelta(days=5)


@transaction.atomic
def vincular_ou_criar_recebivel_nfse(doc: m.DocumentoFiscal, user) -> g.Lancamento | None:
    """Cria ou vincula conta a receber após autorização oficial da NFS-e, respeitando valor líquido e origem."""
    if doc.tipo != 'NFSE' or doc.status != 'AUTORIZADA' or not doc.cliente_id:
        return doc.lancamento

    det = getattr(doc, 'detalhesnfse', None)
    val_bruto = det.valor_servicos if det and det.valor_servicos > 0 else doc.valor
    val_ret = det.total_retencoes if det else Decimal('0.00')
    val_liquido = det.valor_liquido if det and det.valor_liquido > 0 else max(Decimal('0.01'), val_bruto - val_ret)
    num_ref = str(doc.numero or doc.pk)

    if doc.lancamento_id:
        lanc = g.Lancamento.objects.select_for_update().get(pk=doc.lancamento_id)
        lanc.documento_fiscal_numero = num_ref
        lanc.valor_bruto_fiscal = val_bruto
        lanc.valor_retencoes_fiscal = val_ret
        if doc.conta_bancaria_id and not lanc.conta_bancaria_id:
            lanc.conta_bancaria = doc.conta_bancaria
        write(lanc)
        return lanc

    # Se substituir outra NFS-e cujo lançamento está pendente sem pagamentos, assume/vincula o título
    if doc.substitui_documento_id and doc.substitui_documento.lancamento_id:
        antigo = g.Lancamento.objects.select_for_update().get(pk=doc.substitui_documento.lancamento_id)
        if antigo.status in ('PENDENTE', 'VENCIDO') and not antigo.pagamentos.exists():
            antigo.valor = val_liquido
            antigo.valor_bruto_fiscal = val_bruto
            antigo.valor_retencoes_fiscal = val_ret
            antigo.documento_fiscal_numero = num_ref
            if doc.conta_bancaria_id:
                antigo.conta_bancaria = doc.conta_bancaria
            write(antigo)
            doc.lancamento = antigo
            write(doc)
            return antigo

    # Vincula ao lançamento existente do Contrato + Competência ou OS se já existir
    comp_mes = _competencia_inicio(det)
    existente = None
    if doc.contrato_id:
        existente = (
            g.Lancamento.objects.select_for_update()
            .filter(organization=doc.organization, tipo='RECEBER', contrato=doc.contrato, competencia=comp_mes)
            .exclude(status='CANCELADO')
            .first()
        )
    elif doc.ordem_id:
        existente = (
            g.Lancamento.objects.select_for_update()
            .filter(organization=doc.organization, tipo='RECEBER', ordem=doc.ordem)
            .exclude(status='CANCELADO')
            .first()
        )

    if existente is not None:
        existente.documento_fiscal_numero = num_ref
        existente.valor_bruto_fiscal = val_bruto
        existente.valor_retencoes_fiscal = val_ret
        if doc.conta_bancaria_id and not existente.conta_bancaria_id:
            existente.conta_bancaria = doc.conta_bancaria
        if existente.status in ('PENDENTE', 'VENCIDO') and not existente.pagamentos.exists():
            existente.observacoes = (
                f'{existente.observacoes}\nVinc. NFS-e nº {num_ref} (Bruto R$ {val_bruto:.2f} | Retenções R$ {val_ret:.2f} | Líq. R$ {val_liquido:.2f})'.strip()
            )
            if val_ret > 0 and existente.valor == val_bruto:
                existente.valor = val_liquido
        write(existente)
        doc.lancamento = existente
        write(doc)
        audit(user, 'FISCAL_NFSE_RECEBIVEL_VINCULADO', doc, {'lancamento': existente.pk, 'valor_liquido': str(val_liquido)})
        return existente

    # Novo lançamento financeiro exclusivo desta NFS-e
    categoria = g.CategoriaFinanceira.objects.filter(
        organization=doc.organization, natureza__in=('RECEITA', 'AMBAS'), ativo=True
    ).order_by('pk').first()

    use_contrato = bool(
        doc.contrato_id
        and not g.Lancamento.objects.filter(
            organization=doc.organization, tipo='RECEBER', contrato=doc.contrato, competencia=comp_mes
        ).exists()
    )
    use_ordem = bool(
        not use_contrato
        and doc.ordem_id
        and not g.Lancamento.objects.filter(
            organization=doc.organization, tipo='RECEBER', ordem=doc.ordem
        ).exists()
    )

    desc_base = f'NFS-e nº {num_ref} · {doc.cliente.nome_razao_social}'[:220]
    obs_fin = (
        f'Recebível gerado pela NFS-e nº {num_ref} | Regime: {getattr(det, "regime_financeiro", "COMPETENCIA")} | '
        f'Bruto: R$ {val_bruto:.2f} | Retenções: R$ {val_ret:.2f} | Líquido: R$ {val_liquido:.2f}.'
    )
    if doc.contrato_id:
        obs_fin += f' | Contrato {doc.contrato.numero} ({comp_mes:%m/%Y}).'

    lanc = g.Lancamento(
        organization=doc.organization,
        tipo='RECEBER',
        descricao=desc_base,
        cliente=doc.cliente,
        categoria=categoria,
        conta_bancaria=doc.conta_bancaria if doc.conta_bancaria_id else None,
        valor=val_liquido,
        valor_bruto_fiscal=val_bruto,
        valor_retencoes_fiscal=val_ret,
        documento_fiscal_numero=num_ref,
        data_emissao=timezone.localdate(),
        vencimento=_vencimento_padrao(doc, det),
        observacoes=obs_fin,
        contrato=doc.contrato if use_contrato else None,
        ordem=doc.ordem if use_ordem else None,
        competencia=comp_mes,
        criado_por=user,
    )
    lanc._service_write = True
    lanc.save()
    doc.lancamento = lanc
    write(doc)
    audit(user, 'FISCAL_NFSE_RECEBIVEL_CRIADO', doc, {'lancamento': lanc.pk, 'valor_liquido': str(val_liquido)})
    return lanc


@transaction.atomic
def tratar_cancelamento_financeiro_nfse(doc: m.DocumentoFiscal, user, *, regra: str | None = None, observacao: str = '') -> str:
    """Atualiza ou estorna lançamento financeiro vinculado ao cancelar/substituir NFS-e."""
    if not doc.lancamento_id:
        return 'SEM_LANCAMENTO'

    det = getattr(doc, 'detalhesnfse', None)
    regra_eff = regra or (det.regra_cancelamento_financeiro if det else 'BLOQUEAR_SE_PAGO')
    lanc = g.Lancamento.objects.select_for_update().get(pk=doc.lancamento_id)
    if lanc.status == 'CANCELADO':
        return 'JA_CANCELADO'

    outras_ativas = m.DocumentoFiscal.objects.filter(
        organization=doc.organization, lancamento=lanc, status='AUTORIZADA'
    ).exclude(pk=doc.pk).exists()
    if outras_ativas:
        return 'MANTIDO_OUTRA_NFSE_ATIVA'

    possui_baixa = lanc.pagamentos.exists() or lanc.status == 'LIQUIDADO'
    if possui_baixa:
        if regra_eff in ('BLOQUEAR_SE_PAGO', 'CANCELAR_SE_ABERTO'):
            raise ValidationError(
                'O título financeiro vinculado à NFS-e já possui recebimento/baixa registrada. '
                'Estorne os pagamentos no Financeiro ou selecione a opção "Manter histórico financeiro" antes de cancelar.'
            )
        lanc.observacoes = f'{lanc.observacoes}\n[ALERTA FISCAL] NFS-e {doc.numero} cancelada em {timezone.localdate():%d/%m/%Y}; baixa financeira mantida: {observacao}'.strip()
        write(lanc)
        audit(user, 'FISCAL_NFSE_FINANCEIRO_MANTIDO_PAGO', doc, {'lancamento': lanc.pk})
        return 'MANTIDO_COM_BAIXA'

    if regra_eff == 'MANTER_HISTORICO':
        lanc.observacoes = f'{lanc.observacoes}\n[FISCAL] NFS-e {doc.numero} cancelada ({observacao}); título mantido por decisão do usuário.'.strip()
        write(lanc)
        return 'MANTIDO_HISTORICO'

    lanc.status = 'CANCELADO'
    write(lanc)
    write(g.EventoFinanceiro(
        lancamento=lanc,
        tipo='CANCELAMENTO',
        valor=lanc.valor,
        data=timezone.localdate(),
        usuario=user,
        observacao=f'Cancelamento da NFS-e nº {doc.numero}: {observacao}'[:500],
    ))
    audit(user, 'FISCAL_NFSE_LANCAMENTO_CANCELADO', doc, {'lancamento': lanc.pk})
    return 'LANCAMENTO_CANCELADO'


@transaction.atomic
def registrar_recebimento_nfse(
    user,
    doc: m.DocumentoFiscal,
    *,
    valor: Decimal,
    data=None,
    conta_bancaria_id: int | None = None,
    desconto: Decimal = Decimal('0.00'),
    juros: Decimal = Decimal('0.00'),
    multa: Decimal = Decimal('0.00'),
    observacao: str = '',
    request_id=None,
):
    """Registra recebimento parcial ou integral vinculado à NFS-e pelo fluxo financeiro padrão."""
    from operacao.services import pagar

    if not doc.lancamento_id:
        if doc.status == 'AUTORIZADA':
            vincular_ou_criar_recebivel_nfse(doc, user)
        if not doc.lancamento_id:
            raise ValidationError('Esta NFS-e não possui lançamento financeiro vinculado.')

    dt = data or timezone.localdate()
    return pagar(
        user,
        doc.lancamento_id,
        valor,
        dt,
        observation=observacao or f'Recebimento NFS-e nº {doc.numero}',
        account_id=conta_bancaria_id or doc.conta_bancaria_id,
        request_id=request_id,
        desconto=desconto,
        juros=juros,
        multa=multa,
    )
