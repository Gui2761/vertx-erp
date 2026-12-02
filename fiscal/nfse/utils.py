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

    mun_cod = digits(
        doc.municipio
        or (getattr(det, 'municipio_incidencia', '') if det else '')
        or (getattr(perfil, 'municipio_ibge', '') if perfil else '')
    )
    mun_label = f'{mun_cod} - {municipio_nome}'.strip(' -') if municipio_nome else (mun_cod or 'Brasil')
    im_prest = (
        inscricao_municipal
        or (getattr(estab, 'inscricao_municipal', '') if estab else '')
        or getattr(org, 'inscricao_municipal', '')
        or '-'
    )
    val_serv = Decimal(str(doc.valor or '0.00')).quantize(Decimal('0.01'))
    aliq = Decimal(str(aliquota_iss or '0.00')).quantize(Decimal('0.01'))
    val_iss = (val_serv * (aliq / Decimal('100.00'))).quantize(Decimal('0.01'))

    comp = getattr(det, 'competencia', None) if det else None
    dt_emissao = doc.autorizado_em or doc.criado_em or timezone.now()
    dt_local = timezone.localtime(dt_emissao) if timezone.is_aware(dt_emissao) else dt_emissao

    end_tom = '-'
    if cli:
        partes = [getattr(cli, 'endereco', '') or '', getattr(cli, 'numero', '') or '']
        if getattr(cli, 'cidade', ''):
            partes.append(f"{cli.cidade}/{getattr(cli, 'uf', '') or ''}".strip('/'))
        end_tom = ', '.join(p for p in partes if p) or '-'

    return {
        'chave_acesso': chave_acesso or doc.chave or f'{mun_cod or "0000000"}{doc.pk:0>35}',
        'numero_nfse': str(numero_nfse or doc.numero or doc.pk or 1),
        'data_emissao': dt_local.strftime('%d/%m/%Y %H:%M'),
        'competencia': comp.isoformat() if comp else timezone.localdate().isoformat(),
        'prestador': {
            'razao_social': (getattr(org, 'razao_social', '') or getattr(estab, 'nome', '') or 'Prestador').upper(),
            'cnpj': (getattr(estab, 'cnpj', '') if estab else '') or getattr(org, 'cnpj', '') or '',
            'municipio': mun_label,
            'im': im_prest,
        },
        'tomador': {
            'razao_social_nome': getattr(cli, 'nome_razao_social', '') if cli else 'Consumidor / Tomador',
            'cnpj_cpf': getattr(cli, 'cpf_cnpj', '') if cli else '-',
            'endereco': end_tom,
            'email': (getattr(cli, 'email', '') if cli else '') or '-',
        },
        'servico': {
            'discriminacao': doc.descricao or 'Prestação de serviço',
            'codigo_tributacao': doc.codigo_servico or (getattr(det, 'codigo_servico', '') if det else '') or '01.07',
        },
        'valores': {
            'valor_servicos': f'{val_serv:.2f}',
            'valor_deducoes': '0.00',
            'base_calculo': f'{val_serv:.2f}',
            'aliquota': f'{aliq:.2f}',
            'valor_iss': f'{val_iss:.2f}',
            'valor_liquido': f'{val_serv:.2f}',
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
    """Anexa XML e DANFSE PDF como `Documento` vinculado ao `DocumentoFiscal` sem duplicar se vazio."""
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
