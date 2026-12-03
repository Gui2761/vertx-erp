"""Relatórios fiscais e exportação organizada para Contabilidade (ZIP XML/DANFSe + CSV)."""
from __future__ import annotations

import csv
import io
import zipfile
from decimal import Decimal
from typing import Any

from django.db.models import Sum

from fiscal.nfse.danfse import gerar_danfse_pdf
from fiscal.nfse.utils import montar_danfse_payload_de_doc
from operacao import models as m


def consultar_notas_contabilidade(
    org,
    *,
    inicio=None,
    fim=None,
    status: str = '',
    cliente_id: int | None = None,
    regime: str = '',
) -> dict[str, Any]:
    qs = (
        m.DocumentoFiscal.objects.filter(organization=org, tipo='NFSE')
        .select_related('cliente', 'estabelecimento', 'contrato', 'detalhesnfse', 'lancamento')
        .order_by('-criado_em', '-pk')
    )
    if inicio:
        qs = qs.filter(criado_em__date__gte=inicio)
    if fim:
        qs = qs.filter(criado_em__date__lte=fim)
    if status:
        qs = qs.filter(status=status)
    if cliente_id:
        qs = qs.filter(cliente_id=cliente_id)
    if regime:
        qs = qs.filter(detalhesnfse__regime_tributario=regime)

    notas = list(qs[:500])
    autorizadas = [n for n in notas if n.status == 'AUTORIZADA']
    canceladas = [n for n in notas if n.status == 'CANCELADA']
    rejeitadas = [n for n in notas if n.status == 'REJEITADA']

    def _sum_det(items, field):
        total = Decimal('0.00')
        for item in items:
            det = getattr(item, 'detalhesnfse', None)
            val = getattr(det, field, None) if det else None
            if val is not None:
                total += val
        return total

    resumo = {
        'qtd_total': len(notas),
        'qtd_autorizadas': len(autorizadas),
        'qtd_canceladas': len(canceladas),
        'qtd_rejeitadas': len(rejeitadas),
        'bruto_autorizado': sum((n.valor for n in autorizadas), Decimal('0.00')),
        'liquido_autorizado': sum(
            ((n.detalhesnfse.valor_liquido if getattr(n, 'detalhesnfse', None) and n.detalhesnfse.valor_liquido else n.valor) for n in autorizadas),
            Decimal('0.00'),
        ),
        'iss_apurado': _sum_det(autorizadas, 'iss_apurado'),
        'iss_retido': _sum_det(autorizadas, 'valor_iss_retido'),
        'irrf_retido': _sum_det(autorizadas, 'valor_irrf'),
        'inss_retido': _sum_det(autorizadas, 'valor_inss'),
        'pis_retido': _sum_det(autorizadas, 'valor_pis'),
        'cofins_retido': _sum_det(autorizadas, 'valor_cofins'),
        'csll_retido': _sum_det(autorizadas, 'valor_csll'),
        'ibs_calculado': _sum_det(autorizadas, 'valor_ibs'),
        'cbs_calculado': _sum_det(autorizadas, 'valor_cbs'),
        'total_retencoes': _sum_det(autorizadas, 'total_retencoes'),
    }
    return {'notas': notas, 'resumo': resumo}


def gerar_csv_contabilidade(notas: list[m.DocumentoFiscal]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=';')
    writer.writerow([
        'Numero', 'Serie', 'Status', 'Ambiente', 'Competencia', 'Emissao',
        'Tomador', 'CPF_CNPJ_Tomador', 'Contrato', 'Regime_Tributario',
        'Codigo_Servico', 'Municipio_IBGE', 'Valor_Bruto', 'Base_Calculo',
        'Aliquota_ISS', 'ISS_Apurado', 'ISS_Retido', 'IRRF', 'INSS',
        'PIS', 'COFINS', 'CSLL', 'IBS', 'CBS', 'Total_Retencoes',
        'Valor_Liquido', 'Chave_Acesso', 'Protocolo', 'Status_Financeiro',
    ])
    for n in notas:
        det = getattr(n, 'detalhesnfse', None)
        lanc = n.lancamento
        writer.writerow([
            n.numero or f'R-{n.pk}',
            n.serie or '',
            n.status,
            n.ambiente,
            det.competencia.isoformat() if det and det.competencia else '',
            n.criado_em.strftime('%Y-%m-%d %H:%M'),
            n.cliente.nome_razao_social if n.cliente else '',
            n.cliente.cpf_cnpj if n.cliente else '',
            n.contrato.numero if n.contrato else '',
            det.regime_tributario if det else '',
            det.codigo_tributacao_nacional or n.codigo_servico if det else n.codigo_servico,
            n.municipio or (det.municipio_incidencia if det else ''),
            f'{n.valor:.2f}',
            f'{(det.base_calculo if det else n.valor):.2f}',
            f'{(det.aliquota_iss if det else Decimal("0.00")):.2f}',
            f'{(det.iss_apurado if det else Decimal("0.00")):.2f}',
            f'{(det.valor_iss_retido if det else Decimal("0.00")):.2f}',
            f'{(det.valor_irrf if det else Decimal("0.00")):.2f}',
            f'{(det.valor_inss if det else Decimal("0.00")):.2f}',
            f'{(det.valor_pis if det else Decimal("0.00")):.2f}',
            f'{(det.valor_cofins if det else Decimal("0.00")):.2f}',
            f'{(det.valor_csll if det else Decimal("0.00")):.2f}',
            f'{(det.valor_ibs if det else Decimal("0.00")):.2f}',
            f'{(det.valor_cbs if det else Decimal("0.00")):.2f}',
            f'{(det.total_retencoes if det else Decimal("0.00")):.2f}',
            f'{(det.valor_liquido if det and det.valor_liquido else n.valor):.2f}',
            n.chave or '',
            n.protocolo or '',
            lanc.situacao if lanc else 'SEM_VINCULO',
        ])
    return ('\ufeff' + buf.getvalue()).encode('utf-8')


def exportar_zip_contabilidade(org, **filtros) -> bytes:
    """Empacota CSV gerencial + XML + DANFSe PDFs separados por status em um arquivo ZIP."""
    dados = consultar_notas_contabilidade(org, **filtros)
    notas = dados['notas']

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('resumo_contabil_nfse.csv', gerar_csv_contabilidade(notas))
        for n in notas:
            pasta = {'AUTORIZADA': 'Autorizadas', 'CANCELADA': 'Canceladas', 'SUBSTITUIDA': 'Substituidas', 'REJEITADA': 'Rejeitadas'}.get(n.status, 'Outros')
            slug = f'NFSe_{n.numero or n.pk}_{n.pk}'
            snap = n.snapshot_fiscal if isinstance(n.snapshot_fiscal, dict) else {}
            xml_txt = snap.get('xml_retorno') or snap.get('xml_assinado') or ''
            if xml_txt:
                zf.writestr(f'{pasta}/{slug}.xml', xml_txt.encode('utf-8') if isinstance(xml_txt, str) else xml_txt)
            if n.status in ('AUTORIZADA', 'CANCELADA', 'SUBSTITUIDA'):
                try:
                    payload = montar_danfse_payload_de_doc(n)
                    pdf_bytes = gerar_danfse_pdf(payload)
                    zf.writestr(f'{pasta}/{slug}_DANFSe.pdf', pdf_bytes)
                except Exception:
                    pass
    return zip_buf.getvalue()
