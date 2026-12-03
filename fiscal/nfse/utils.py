"""Utilitários compartilhados entre os motores NFS-e (ADN Nacional, Gateway Multi-Município e Contingência)."""
from __future__ import annotations

import hashlib
import re
from decimal import Decimal
from typing import Any

from django.core.files.base import ContentFile
from django.utils import timezone

from operacao import models as m


def digits(value: Any) -> str:
    return re.sub(r'\D', '', str(value or ''))


def format_lc116_codigo(raw: str) -> tuple[str, str]:
    """Normaliza código de serviço em (cTribNac 6 dígitos, itemListaServico pontuado AA.BB)."""
    d = digits(raw)
    if len(d) >= 4:
        dotted = f'{d[:2]}.{d[2:4]}'
    else:
        dotted = str(raw or '01.07').strip()
    ctrib = d.ljust(6, '0')[:6] if d else '010701'
    return ctrib, dotted


def montar_danfse_payload_de_doc(
    doc: m.DocumentoFiscal,
    *,
    chave_acesso: str = '',
    numero_nfse: str = '',
    aliquota_iss: Decimal = Decimal('5.00'),
    municipio_nome: str = '',
    inscricao_municipal: str = '',
) -> dict[str, Any]:
    """Monta dicionário canônico aninhado exigido por `fiscal.nfse.danfse.gerar_danfse_pdf`."""
    org = doc.organization
    estab = doc.estabelecimento
    perfil = getattr(estab, 'perfil_fiscal', None) if estab else None
    cli = doc.cliente
    det = getattr(doc, 'detalhesnfse', None)
    prest_snap = (det.prestador_snapshot or {}) if det else {}
    toma_snap = (det.tomador_snapshot or {}) if det else {}
    banc_snap = (det.dados_bancarios_snapshot or {}) if det else {}

    mun_cod = digits(
        doc.municipio
        or (getattr(det, 'municipio_incidencia', '') if det else '')
        or prest_snap.get('codigo_ibge', '')
        or (getattr(perfil, 'municipio_ibge', '') if perfil else '')
    )
    mun_nome = municipio_nome or (getattr(det, 'nome_municipio_incidencia', '') if det else '') or prest_snap.get('municipio', '') or getattr(org, 'cidade', '') or ''
    mun_label = f'{mun_cod} - {mun_nome}'.strip(' -') if mun_nome else (mun_cod or 'Brasil')
    im_prest = (
        inscricao_municipal
        or prest_snap.get('inscricao_municipal', '')
        or (getattr(estab, 'inscricao_municipal', '') if estab else '')
        or getattr(org, 'inscricao_municipal', '')
        or '-'
    )
    val_serv = Decimal(str((det.valor_servicos if det and det.valor_servicos else doc.valor) or '0.00')).quantize(Decimal('0.01'))
    val_ded = Decimal(str((det.deducoes if det else '0.00') or '0.00')).quantize(Decimal('0.01'))
    val_desc_incond = Decimal(str((det.desconto_incondicionado if det else '0.00') or '0.00')).quantize(Decimal('0.01'))
    val_desc_cond = Decimal(str((det.desconto_condicionado if det else '0.00') or '0.00')).quantize(Decimal('0.01'))
    base_calc = Decimal(str((det.base_calculo if det and det.base_calculo else max(Decimal('0.00'), val_serv - val_ded - val_desc_incond)) or '0.00')).quantize(Decimal('0.01'))
    aliq = Decimal(str((det.aliquota_iss if det and det.aliquota_iss else aliquota_iss) or '0.00')).quantize(Decimal('0.01'))
    val_iss = Decimal(str((det.iss_apurado if det and det.iss_apurado else (base_calc * (aliq / Decimal('100.00'))).quantize(Decimal('0.01'))) or '0.00')).quantize(Decimal('0.01'))
    iss_ret = bool(det.iss_retido) if det else False
    val_iss_ret = Decimal(str((det.valor_iss_retido if det else ('0.00' if not iss_ret else val_iss)) or '0.00')).quantize(Decimal('0.01'))
    val_irrf = Decimal(str((det.valor_irrf if det else '0.00') or '0.00')).quantize(Decimal('0.01'))
    val_inss = Decimal(str((det.valor_inss if det else '0.00') or '0.00')).quantize(Decimal('0.01'))
    val_pis = Decimal(str((det.valor_pis if det else '0.00') or '0.00')).quantize(Decimal('0.01'))
    val_cofins = Decimal(str((det.valor_cofins if det else '0.00') or '0.00')).quantize(Decimal('0.01'))
    val_csll = Decimal(str((det.valor_csll if det else '0.00') or '0.00')).quantize(Decimal('0.01'))
    val_ibs = Decimal(str((det.valor_ibs if det else '0.00') or '0.00')).quantize(Decimal('0.01'))
    val_cbs = Decimal(str((det.valor_cbs if det else '0.00') or '0.00')).quantize(Decimal('0.01'))
    tot_ret = Decimal(str((det.total_retencoes if det else (val_iss_ret + val_irrf + val_inss + val_pis + val_cofins + val_csll)) or '0.00')).quantize(Decimal('0.01'))
    if det and det.valor_liquido and det.valor_liquido > 0:
        val_liq = Decimal(str(det.valor_liquido)).quantize(Decimal('0.01'))
    else:
        val_liq = max(Decimal('0.00'), val_serv - val_desc_incond - tot_ret).quantize(Decimal('0.01'))

    comp = getattr(det, 'competencia', None) if det else None
    dt_emissao = doc.data_emissao_informada or doc.autorizado_em or doc.criado_em or timezone.now()
    dt_local = timezone.localtime(dt_emissao) if timezone.is_aware(dt_emissao) else dt_emissao

    tom_nome = toma_snap.get('nome_razao_social') or (getattr(cli, 'nome_razao_social', '') if cli else '') or 'Consumidor / Tomador'
    tom_doc = toma_snap.get('cpf_cnpj') or (getattr(cli, 'cpf_cnpj', '') if cli else '') or '-'
    tom_email = toma_snap.get('email') or (getattr(cli, 'email_fiscal', '') if cli else '') or (getattr(cli, 'email', '') if cli else '') or '-'
    tom_fone = toma_snap.get('telefone') or (getattr(cli, 'telefone', '') if cli else '') or ''
    tom_im = toma_snap.get('inscricao_municipal') or (getattr(cli, 'inscricao_municipal', '') if cli else '') or ''

    end_parts = [
        toma_snap.get('endereco') or (getattr(cli, 'endereco', '') if cli else ''),
        toma_snap.get('numero') or (getattr(cli, 'numero', '') if cli else ''),
        toma_snap.get('complemento') or (getattr(cli, 'complemento', '') if cli else ''),
        toma_snap.get('bairro') or (getattr(cli, 'bairro', '') if cli else ''),
    ]
    tom_cid = toma_snap.get('cidade') or (getattr(cli, 'cidade', '') if cli else '')
    tom_uf = toma_snap.get('uf') or (getattr(cli, 'uf', '') if cli else '')
    tom_cep = toma_snap.get('cep') or (getattr(cli, 'cep', '') if cli else '')
    if tom_cid:
        end_parts.append(f'{tom_cid}/{tom_uf}'.strip('/'))
    if tom_cep:
        end_parts.append(f'CEP {tom_cep}')
    end_tom = ', '.join(p for p in end_parts if p) or '-'

    periodo_str = ''
    if det and det.periodo_inicio and det.periodo_fim:
        periodo_str = f'{det.periodo_inicio:%d/%m/%Y} a {det.periodo_fim:%d/%m/%Y}'

    return {
        'status': doc.status,
        'ambiente': doc.ambiente,
        'pre_visualizacao': doc.status in ('RASCUNHO', 'REJEITADA'),
        'chave_acesso': chave_acesso or doc.chave or f'{mun_cod or "0000000"}{doc.pk:0>35}',
        'numero_nfse': str(numero_nfse or doc.numero or (f'RASC-{doc.pk}' if doc.status == 'RASCUNHO' else doc.pk)),
        'protocolo': doc.protocolo or '',
        'data_emissao': dt_local.strftime('%d/%m/%Y %H:%M'),
        'competencia': comp.strftime('%d/%m/%Y') if comp else timezone.localdate().strftime('%d/%m/%Y'),
        'periodo_execucao': periodo_str,
        'prestador': {
            'razao_social': (prest_snap.get('razao_social') or getattr(org, 'razao_social', '') or getattr(estab, 'nome', '') or 'Prestador').upper(),
            'nome_fantasia': prest_snap.get('nome_fantasia') or getattr(estab, 'nome', '') or '',
            'cnpj': prest_snap.get('cnpj') or (getattr(estab, 'cnpj', '') if estab else '') or getattr(org, 'cnpj', '') or '',
            'municipio': mun_label,
            'im': im_prest,
            'endereco': f"{prest_snap.get('logradouro', '')} {prest_snap.get('numero', '')} {prest_snap.get('bairro', '')}".strip(),
            'telefone': prest_snap.get('telefone') or getattr(org, 'telefone', '') or '',
            'email': prest_snap.get('email') or getattr(org, 'email', '') or '',
            'regime_tributario': (getattr(det, 'regime_tributario', '') if det else '') or prest_snap.get('regime_tributario', ''),
        },
        'tomador': {
            'razao_social_nome': tom_nome,
            'cnpj_cpf': tom_doc,
            'inscricao_municipal': tom_im,
            'endereco': end_tom,
            'email': tom_email,
            'telefone': tom_fone,
        },
        'servico': {
            'discriminacao': doc.descricao or 'Prestação de serviço',
            'codigo_tributacao': (getattr(det, 'codigo_tributacao_nacional', '') if det else '') or doc.codigo_servico or (getattr(det, 'codigo_servico', '') if det else '') or '01.07',
            'codigo_tributacao_municipal': getattr(det, 'codigo_tributacao_municipal', '') if det else '',
            'item_lc116': getattr(det, 'item_lc116', '') if det else '',
            'codigo_nbs': getattr(det, 'codigo_nbs', '') if det else '',
            'informacoes_complementares': getattr(det, 'informacoes_complementares', '') if det else '',
            'observacoes_gerais': getattr(det, 'observacoes_gerais', '') if det else '',
            'contrato_numero': getattr(det, 'numero_contrato_ref', '') if det else '',
            'pregao': getattr(det, 'numero_pregao_ref', '') if det else '',
            'empenho': getattr(det, 'numero_empenho_ref', '') if det else '',
        },
        'dados_bancarios': banc_snap if (det and det.incluir_dados_bancarios) else {},
        'valores': {
            'valor_servicos': f'{val_serv:.2f}',
            'valor_deducoes': f'{val_ded:.2f}',
            'desconto_incondicionado': f'{val_desc_incond:.2f}',
            'desconto_condicionado': f'{val_desc_cond:.2f}',
            'base_calculo': f'{base_calc:.2f}',
            'aliquota': f'{aliq:.2f}',
            'valor_iss': f'{val_iss:.2f}',
            'iss_retido': iss_ret,
            'valor_iss_retido': f'{val_iss_ret:.2f}',
            'valor_irrf': f'{val_irrf:.2f}',
            'valor_inss': f'{val_inss:.2f}',
            'valor_pis': f'{val_pis:.2f}',
            'valor_cofins': f'{val_cofins:.2f}',
            'valor_csll': f'{val_csll:.2f}',
            'valor_ibs': f'{val_ibs:.2f}',
            'valor_cbs': f'{val_cbs:.2f}',
            'total_retencoes': f'{tot_ret:.2f}',
            'valor_liquido': f'{val_liq:.2f}',
        },
    }


def anexar_artefatos_nfse(
    doc: m.DocumentoFiscal,
    user,
    *,
    xml_bytes: bytes = b'',
    pdf_bytes: bytes = b'',
    prefixo_titulo: str = 'NFS-e',
) -> None:
    """Anexa XML e DANFSE PDF como `Documento` vinculado ao `DocumentoFiscal` substituindo PDF obsoleto."""
    if not user or not doc.pk:
        return
    num = doc.numero or doc.pk
    if xml_bytes:
        m.Documento.objects.create(
            titulo=f'{prefixo_titulo} {num} · XML',
            tipo='FISCAL_XML',
            arquivo=ContentFile(xml_bytes, name=f'nfse_{num}.xml'),
            cliente=doc.cliente,
            fiscal=doc,
            sha256=hashlib.sha256(xml_bytes).hexdigest(),
            enviado_por=user,
            disponivel_portal=True,
        )
    if pdf_bytes and pdf_bytes.startswith(b'%PDF-'):
        m.Documento.objects.filter(fiscal=doc, tipo='FISCAL_PDF').delete()
        m.Documento.objects.create(
            titulo=f'{prefixo_titulo} {num} · DANFSE PDF',
            tipo='FISCAL_PDF',
            arquivo=ContentFile(pdf_bytes, name=f'danfse_{num}.pdf'),
            cliente=doc.cliente,
            fiscal=doc,
            sha256=hashlib.sha256(pdf_bytes).hexdigest(),
            enviado_por=user,
            disponivel_portal=True,
        )
