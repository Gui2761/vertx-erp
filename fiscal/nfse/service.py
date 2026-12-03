"""Orquestrador Unificado Multi-Tenant de NFS-e (SEFIN Nacional + Gateways Multi-Município).

Controla todo o ciclo de vida fiscal da NFS-e no VERTYX:
Rascunho -> Validação Prévia -> Pré-visualização ("Documento sem validade fiscal")
-> Confirmação Explícita -> Consulta de Idempotência / Transmissão -> Recebível Financeiro -> Cancelamento / Substituição.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from clientes.models import Cliente
from gestao.permissions import require
from gestao.services import audit, write
from operacao import models as m
from ordens.models import OrdemServico
from platform_core.context import current_organization
from platform_core.validators import normalize_cnpj, validate_cnpj
from fiscal.nfse.config_vault import get_nfse_config, resolve_tenant_nfse_secrets
from fiscal.nfse.contratos import verificar_duplicidade_contrato
from fiscal.nfse.danfse import gerar_danfse_pdf
from fiscal.nfse.financeiro import (
    tratar_cancelamento_financeiro_nfse,
    vincular_ou_criar_recebivel_nfse,
)
from fiscal.nfse.tax_engine import (
    anexar_bancarios_no_texto,
    calcular_tributos_nfse,
    formatar_dados_bancarios,
    resolver_perfil_prestador,
    snapshot_conta_bancaria,
)
from fiscal.nfse.utils import (
    anexar_artefatos_nfse,
    digits,
    montar_danfse_payload_de_doc,
)
from fiscal.tributaria import gerar_nota_json_rtc

ZERO = Decimal('0.00')
GATEWAY_MOTORS = ('NFSE_NUVEM_FISCAL', 'NFSE_FOCUS_NFE', 'NFSE_MUNICIPAL')


def _parse_date(val: Any, default: date | None = None) -> date | None:
    if isinstance(val, date) and not isinstance(val, datetime):
        return val
    if isinstance(val, datetime):
        return val.date()
    if not val:
        return default
    raw = str(val).strip()
    if len(raw) == 7 and '-' in raw:
        raw = f'{raw}-01'
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return default


def _parse_dec(val: Any, default: str = '0.00', q: str = '0.01') -> Decimal:
    if val in (None, ''):
        return Decimal(default).quantize(Decimal(q))
    raw = str(val).strip()
    if ',' in raw and '.' in raw:
        raw = raw.replace('.', '').replace(',', '.')
    elif ',' in raw:
        raw = raw.replace(',', '.')
    return Decimal(raw).quantize(Decimal(q))


def _garantir_contexto_nfse(
    org,
    estabelecimento,
    cfg_nfse: dict[str, Any],
    *,
    ambiente: str,
    motor: str,
    serie: str,
) -> tuple[m.ConfiguracaoFiscal, m.SerieFiscal]:
    effective_motor = 'NFSE_ADN' if (motor == 'NFSE_ADN_HOM' and ambiente != 'HOMOLOGACAO') else motor
    cfg_qs = m.ConfiguracaoFiscal.objects.filter(
        organization=org,
        estabelecimento=estabelecimento,
        tipo='NFSE',
        ambiente=ambiente,
    ).order_by('-versao')
    cfg_fiscal = cfg_qs.first()
    if cfg_fiscal is None:
        cfg_fiscal = m.ConfiguracaoFiscal(
            organization=org,
            estabelecimento=estabelecimento,
            tipo='NFSE',
            ambiente=ambiente,
            versao=1,
            motor=effective_motor,
            habilitada=True,
        )
        cfg_fiscal._service_write = True
        cfg_fiscal.save()
    elif cfg_fiscal.motor != effective_motor or not cfg_fiscal.habilitada:
        cfg_fiscal.motor = effective_motor
        cfg_fiscal.habilitada = True
        cfg_fiscal._service_write = True
        cfg_fiscal.save()

    serie_obj, _ = m.SerieFiscal.objects.get_or_create(
        organization=org,
        estabelecimento=estabelecimento,
        tipo='NFSE',
        ambiente=ambiente,
        serie=serie or '1',
        defaults={'proximo_numero': int(cfg_nfse.get('proximo_numero_dps') or 1)},
    )
    return cfg_fiscal, serie_obj


def _snapshot_tomador(cliente: Cliente | None, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    ov = overrides or {}
    return {
        'tipo_pessoa': str(ov.get('tipo_pessoa') or (cliente.tipo_pessoa if cliente else '') or ('PJ' if len(digits(ov.get('cpf_cnpj') or (cliente.cpf_cnpj if cliente else ''))) == 14 else 'PF')),
        'cpf_cnpj': str(ov.get('cpf_cnpj') if ov.get('cpf_cnpj') not in (None, '') else (cliente.cpf_cnpj if cliente else '')).strip(),
        'nome_razao_social': str(ov.get('nome_razao_social') if ov.get('nome_razao_social') not in (None, '') else (cliente.nome_razao_social if cliente else '')).strip(),
        'nome_fantasia': str(ov.get('nome_fantasia') if ov.get('nome_fantasia') is not None else (cliente.nome_fantasia if cliente else '')).strip(),
        'inscricao_municipal': str(ov.get('inscricao_municipal') if ov.get('inscricao_municipal') is not None else (cliente.inscricao_municipal if cliente else '')).strip(),
        'inscricao_estadual': str(ov.get('inscricao_estadual') if ov.get('inscricao_estadual') is not None else (cliente.inscricao_estadual if cliente else '')).strip(),
        'indicador_ie': str(ov.get('indicador_ie') if ov.get('indicador_ie') not in (None, '') else (getattr(cliente, 'indicador_ie', '9') if cliente else '9')).strip(),
        'endereco': str(ov.get('endereco') if ov.get('endereco') is not None else (cliente.endereco if cliente else '')).strip(),
        'numero': str(ov.get('numero') if ov.get('numero') is not None else (cliente.numero if cliente else '')).strip(),
        'complemento': str(ov.get('complemento') if ov.get('complemento') is not None else (cliente.complemento if cliente else '')).strip(),
        'bairro': str(ov.get('bairro') if ov.get('bairro') is not None else (cliente.bairro if cliente else '')).strip(),
        'cep': str(ov.get('cep') if ov.get('cep') is not None else (cliente.cep if cliente else '')).strip(),
        'cidade': str(ov.get('cidade') if ov.get('cidade') is not None else (cliente.cidade if cliente else '')).strip(),
        'uf': str(ov.get('uf') if ov.get('uf') is not None else (cliente.uf if cliente else '')).strip().upper()[:2],
        'codigo_municipio': digits(ov.get('codigo_municipio') if ov.get('codigo_municipio') not in (None, '') else (getattr(cliente, 'codigo_municipio', '') if cliente else '')).zfill(7)[:7] if (ov.get('codigo_municipio') or (getattr(cliente, 'codigo_municipio', '') if cliente else '')) else '',
        'pais': str(ov.get('pais') or (getattr(cliente, 'pais', 'Brasil') if cliente else 'Brasil') or 'Brasil').strip(),
        'codigo_pais': str(ov.get('codigo_pais') or (getattr(cliente, 'codigo_pais', '1058') if cliente else '1058') or '1058').strip(),
        'telefone': str(ov.get('telefone') if ov.get('telefone') is not None else (cliente.telefone if cliente else '')).strip(),
        'email': str(ov.get('email') if ov.get('email') is not None else ((getattr(cliente, 'email_fiscal', '') or cliente.email) if cliente else '')).strip(),
        'orgao_publico': bool(ov['orgao_publico']) if 'orgao_publico' in ov else bool(getattr(cliente, 'orgao_publico', False) if cliente else False),
    }


def _resolver_ou_criar_cliente(
    org,
    cliente: Cliente | None,
    dados_tomador: dict[str, Any] | None,
    *,
    atualizar_permanente: bool = False,
) -> tuple[Cliente, dict[str, Any]]:
    snap = _snapshot_tomador(cliente, dados_tomador)
    doc_digits = digits(snap.get('cpf_cnpj'))
    if cliente is None:
        if not doc_digits or not snap.get('nome_razao_social'):
            raise ValidationError('Selecione um cliente existente ou informe CPF/CNPJ e Razão Social/Nome do novo tomador.')
        existente = Cliente.objects.filter(organization=org).filter(
            Q(cpf_cnpj=snap['cpf_cnpj']) | Q(cpf_cnpj=doc_digits)
        ).first()
        if existente:
            cliente = existente
        else:
            tipo_p = 'PJ' if len(doc_digits) == 14 else 'PF'
            cliente = Cliente.objects.create(
                organization=org,
                tipo_pessoa=tipo_p,
                nome_razao_social=snap['nome_razao_social'][:255],
                nome_fantasia=snap['nome_fantasia'][:255],
                cpf_cnpj=doc_digits,
                inscricao_municipal=snap['inscricao_municipal'][:30],
                inscricao_estadual=snap['inscricao_estadual'][:30],
                indicador_ie=snap['indicador_ie'] or '9',
                endereco=snap['endereco'][:255],
                numero=snap['numero'][:20],
                complemento=snap['complemento'][:100],
                bairro=snap['bairro'][:100],
                cidade=snap['cidade'][:100],
                uf=snap['uf'][:2],
                cep=digits(snap['cep'])[:10],
                codigo_municipio=snap['codigo_municipio'][:7],
                pais=snap['pais'][:60],
                codigo_pais=snap['codigo_pais'][:4],
                telefone=snap['telefone'][:20],
                email=snap['email'][:254],
                email_fiscal=snap['email'][:254],
                orgao_publico=snap['orgao_publico'],
            )
            return cliente, _snapshot_tomador(cliente, dados_tomador)

    if cliente.organization_id != org.pk:
        raise ValidationError('Cliente selecionado não pertence à organização ativa.')

    if atualizar_permanente and dados_tomador:
        for field in (
            'nome_razao_social', 'nome_fantasia', 'inscricao_municipal', 'inscricao_estadual',
            'indicador_ie', 'endereco', 'numero', 'complemento', 'bairro', 'cidade', 'uf',
            'codigo_municipio', 'pais', 'codigo_pais', 'telefone',
        ):
            if snap.get(field) not in (None, ''):
                setattr(cliente, field, snap[field])
        if doc_digits and len(doc_digits) in (11, 14):
            cliente.cpf_cnpj = doc_digits
        if snap.get('cep'):
            cliente.cep = digits(snap['cep'])[:10]
        if snap.get('email'):
            cliente.email = snap['email'][:254]
            cliente.email_fiscal = snap['email'][:254]
        cliente.orgao_publico = bool(snap.get('orgao_publico'))
        cliente.save()
        snap = _snapshot_tomador(cliente, snap)

    return cliente, snap


def pre_validar_nfse(doc: m.DocumentoFiscal) -> tuple[list[str], list[str]]:
    """Valida todos os campos obrigatórios e retorna (erros_bloqueantes, avisos)."""
    erros: list[str] = []
    avisos: list[str] = []
    det = getattr(doc, 'detalhesnfse', None)
    if det is None:
        return ['Detalhes fiscais da NFS-e não encontrados.'], []

    prest = det.prestador_snapshot or resolver_perfil_prestador(doc.organization, doc.estabelecimento)
    toma = det.tomador_snapshot or _snapshot_tomador(doc.cliente)

    cnpj_prest = digits(prest.get('cnpj') or getattr(doc.estabelecimento, 'cnpj', '') or getattr(doc.organization, 'cnpj', ''))
    if len(cnpj_prest) != 14:
        erros.append('Prestador sem CNPJ válido de 14 dígitos nas configurações da empresa.')
    ibge_prest = digits(prest.get('codigo_ibge') or doc.municipio or det.municipio_incidencia)
    if len(ibge_prest) != 7 or ibge_prest == '0000000':
        erros.append('Município / Código IBGE do prestador (7 dígitos) é obrigatório.')
    if not prest.get('inscricao_municipal'):
        avisos.append('Prestador sem Inscrição Municipal informada; alguns municípios exigem IM para autorização.')

    doc_toma = digits(toma.get('cpf_cnpj'))
    if len(doc_toma) == 14:
        try:
            validate_cnpj(normalize_cnpj(doc_toma))
        except ValidationError:
            erros.append('CNPJ do tomador inválido (dígitos verificadores não conferem).')
    elif len(doc_toma) != 11:
        erros.append('Informe CPF (11 dígitos) ou CNPJ (14 dígitos) válido para o tomador.')

    if not toma.get('nome_razao_social'):
        erros.append('Razão social / Nome completo do tomador é obrigatório.')
    if not toma.get('endereco'):
        erros.append('Logradouro do tomador é obrigatório.')
    if not toma.get('numero'):
        erros.append('Número do endereço do tomador é obrigatório (use S/N se aplicável).')
    if not toma.get('bairro'):
        erros.append('Bairro do tomador é obrigatório.')
    if len(digits(toma.get('cep'))) != 8:
        erros.append('CEP do tomador deve ter 8 dígitos válidos.')
    if not toma.get('cidade') or len(str(toma.get('uf') or '')) != 2:
        erros.append('Município e UF do tomador são obrigatórios.')
    ibge_toma = digits(toma.get('codigo_municipio'))
    if len(ibge_toma) != 7:
        erros.append('Código IBGE (7 dígitos) do município do tomador é obrigatório.')
    if not toma.get('email'):
        avisos.append('Tomador sem e-mail informado; a entrega automática da nota por e-mail ficará indisponível.')

    cod_svc = det.codigo_tributacao_nacional or det.codigo_servico or doc.codigo_servico
    if not cod_svc:
        erros.append('Informe o código de tributação nacional / LC 116 do serviço.')
    if not (doc.descricao or '').strip():
        erros.append('Informe a discriminação detalhada dos serviços prestados.')
    if not det.competencia:
        erros.append('Informe a data de competência fiscal.')
    mun_inc = digits(det.municipio_incidencia or det.municipio_prestacao or doc.municipio)
    if len(mun_inc) != 7:
        erros.append('Código IBGE (7 dígitos) do município de incidência/prestação é obrigatório.')

    val_serv = det.valor_servicos if det.valor_servicos > 0 else doc.valor
    if val_serv <= 0:
        erros.append('Valor do serviço deve ser maior que zero.')
    if det.base_calculo < 0 or det.valor_liquido < 0:
        erros.append('Base de cálculo ou valor líquido não pode ser negativo.')

    if doc.contrato_id and det.competencia:
        dups = verificar_duplicidade_contrato(doc.organization, doc.contrato, det.competencia, excluir_doc_id=doc.pk)
        if dups:
            nums = ', '.join(f'#{d.numero or d.pk}' for d in dups[:5])
            avisos.append(f'Atenção: já existe(m) NFS-e ativa(s) ({nums}) para este contrato na competência {det.competencia:%m/%Y}.')

    motor = (doc.configuracao_fiscal.motor if doc.configuracao_fiscal else '') or (doc.snapshot_fiscal or {}).get('motor_nfse') or 'NFSE_ADN'
    if doc.ambiente == 'PRODUCAO':
        secrets = resolve_tenant_nfse_secrets(doc.organization)
        if motor == 'NFSE_NUVEM_FISCAL' and (not secrets.get('nuvem_fiscal_client_id') or not secrets.get('nuvem_fiscal_client_secret')):
            erros.append('Credenciais da Nuvem Fiscal não configuradas para Produção.')
        elif motor == 'NFSE_FOCUS_NFE' and not secrets.get('focus_nfe_token'):
            erros.append('Token Focus NFe não configurado para Produção.')

    return erros, avisos


@transaction.atomic
def criar_ou_atualizar_rascunho_nfse(
    user,
    estabelecimento,
    *,
    documento: m.DocumentoFiscal | None = None,
    cliente: Cliente | None = None,
    dados_tomador: dict[str, Any] | None = None,
    atualizar_cliente_permanente: bool = False,
    contrato=None,
    ordens_ids: list[int] | None = None,
    conta_bancaria: m.ContaBancaria | None = None,
    incluir_dados_bancarios: bool = False,
    destino_dados_bancarios: str = 'COMPLEMENTARES',
    dados_bancarios_manual: dict[str, Any] | None = None,
    modelo: m.ModeloNFSe | None = None,
    regra_tributaria: m.ConfiguracaoTributariaNFSe | None = None,
    dados_servico: dict[str, Any] | None = None,
    dados_tributos: dict[str, Any] | None = None,
    modo_tela: str | None = None,
    motor_override: str | None = None,
    ambiente_override: str | None = None,
    substitui_documento: m.DocumentoFiscal | None = None,
) -> tuple[m.DocumentoFiscal, list[str], list[str]]:
    """Cria ou atualiza rascunho completo/simplificado de NFS-e SEM transmitir e SEM queimar numeração."""
    require(user, 'fiscal_emitir')
    org = current_organization()
    if not org:
        raise ValidationError('Organização ativa é obrigatória.')
    if estabelecimento and estabelecimento.organization_id != org.pk:
        raise ValidationError('Estabelecimento fora da organização ativa.')

    if documento is not None:
        documento = m.DocumentoFiscal.objects.select_for_update().get(pk=documento.pk, organization=org, tipo='NFSE')
        if documento.status != 'RASCUNHO':
            raise ValidationError('Somente rascunhos podem ser editados diretamente. Use "Corrigir/Reemitir" ou "Substituir" para notas já transmitidas.')

    cliente_obj, toma_snap = _resolver_ou_criar_cliente(
        org,
        cliente or (documento.cliente if documento else None),
        dados_tomador,
        atualizar_permanente=atualizar_cliente_permanente,
    )

    cfg_nfse = get_nfse_config(org, filial=estabelecimento)
    amb = str(ambiente_override or (documento.ambiente if documento else '') or cfg_nfse.get('ambiente') or 'HOMOLOGACAO').upper()
    if amb not in ('SIMULACAO', 'HOMOLOGACAO', 'PRODUCAO'):
        amb = 'HOMOLOGACAO'
    motor_slug = str(motor_override or cfg_nfse.get('motor') or 'NFSE_ADN').upper()
    if amb in ('SIMULACAO', 'PRODUCAO') and motor_slug == 'NFSE_ADN_HOM':
        motor_slug = 'NFSE_ADN'
    serie_str = str(cfg_nfse.get('serie_dps') or '1')
    cfg_fiscal, serie_obj = _garantir_contexto_nfse(org, estabelecimento, cfg_nfse, ambiente=amb, motor=motor_slug, serie=serie_str)

    svc = dados_servico or {}
    trib_in = dados_tributos or {}
    prest_snap = resolver_perfil_prestador(org, estabelecimento)

    competencia = _parse_date(svc.get('competencia'), timezone.localdate())
    periodo_ini = _parse_date(svc.get('periodo_inicio'))
    periodo_fim = _parse_date(svc.get('periodo_fim'))
    cod_ctn = str(svc.get('codigo_tributacao_nacional') or svc.get('codigo_servico') or (modelo.codigo_tributacao_nacional if modelo else '') or cfg_nfse.get('codigo_servico_padrao') or '01.07.01').strip()
    cod_ctm = str(svc.get('codigo_tributacao_municipal') or (modelo.codigo_tributacao_municipal if modelo else '') or cfg_nfse.get('codigo_tributacao_municipio') or '').strip()
    item_lc116 = str(svc.get('item_lc116') or (modelo.item_lc116 if modelo else '') or cod_ctn[:5]).strip()
    cod_nbs = str(svc.get('codigo_nbs') or (modelo.codigo_nbs if modelo else '') or '').strip()
    cnae_svc = str(svc.get('cnae_servico') or prest_snap.get('cnae') or '').strip()

    mun_prest = digits(svc.get('municipio_prestacao') or svc.get('municipio_incidencia') or cfg_nfse.get('municipio_ibge') or prest_snap.get('codigo_ibge') or '').zfill(7)[:7]
    mun_incid = digits(svc.get('municipio_incidencia') or mun_prest).zfill(7)[:7]
    if mun_prest == '0000000':
        mun_prest = ''
    if mun_incid == '0000000':
        mun_incid = mun_prest

    descricao = str(svc.get('descricao') or (modelo.descricao_padrao if modelo else '') or 'Prestação de Serviços Técnicos').strip()
    inf_compl = str(svc.get('informacoes_complementares') or (modelo.informacoes_complementares if modelo else '') or '').strip()
    obs_gerais = str(svc.get('observacoes_gerais') or (modelo.observacoes_gerais if modelo else '') or '').strip()

    banc_snap = snapshot_conta_bancaria(conta_bancaria, dados_bancarios_manual) if (conta_bancaria or dados_bancarios_manual) else {}
    if incluir_dados_bancarios and banc_snap:
        bloco_banc = formatar_dados_bancarios(banc_snap)
        if destino_dados_bancarios == 'DESCRICAO':
            descricao = anexar_bancarios_no_texto(descricao, bloco_banc)
        elif destino_dados_bancarios == 'COMPLEMENTARES':
            inf_compl = anexar_bancarios_no_texto(inf_compl, bloco_banc)

    calc = calcular_tributos_nfse(
        org=org,
        estabelecimento=estabelecimento,
        cliente=cliente_obj,
        contrato=contrato,
        regra=regra_tributaria or (modelo.regra_tributaria if modelo else None),
        regime_tributario=str(trib_in.get('regime_tributario') or prest_snap.get('regime_tributario') or ''),
        valor_servicos=trib_in.get('valor_servicos') or svc.get('valor_servicos') or '0.01',
        desconto_condicionado=trib_in.get('desconto_condicionado', '0.00'),
        desconto_incondicionado=trib_in.get('desconto_incondicionado', '0.00'),
        deducoes=trib_in.get('deducoes', '0.00'),
        aliquota_iss=trib_in.get('aliquota_iss'),
        iss_retido=trib_in.get('iss_retido'),
        reter_irrf=trib_in.get('reter_irrf'),
        reter_inss=trib_in.get('reter_inss'),
        reter_pis=trib_in.get('reter_pis'),
        reter_cofins=trib_in.get('reter_cofins'),
        reter_csll=trib_in.get('reter_csll'),
        aliquota_irrf=trib_in.get('aliquota_irrf'),
        aliquota_inss=trib_in.get('aliquota_inss'),
        aliquota_pis=trib_in.get('aliquota_pis'),
        aliquota_cofins=trib_in.get('aliquota_cofins'),
        aliquota_csll=trib_in.get('aliquota_csll'),
        valor_irrf_manual=trib_in.get('valor_irrf_manual'),
        valor_inss_manual=trib_in.get('valor_inss_manual'),
        valor_pis_manual=trib_in.get('valor_pis_manual'),
        valor_cofins_manual=trib_in.get('valor_cofins_manual'),
        valor_csll_manual=trib_in.get('valor_csll_manual'),
        aplicar_ibscbs=trib_in.get('aplicar_ibscbs'),
        aliquota_ibs=trib_in.get('aliquota_ibs'),
        aliquota_cbs=trib_in.get('aliquota_cbs'),
        cst_ibscbs=str(trib_in.get('cst_ibscbs') or ''),
        classificacao_tributaria=str(trib_in.get('classificacao_tributaria') or ''),
        codigo_servico=cod_ctn,
        descricao=descricao,
    )

    ordens_list = []
    if ordens_ids:
        ordens_list = list(OrdemServico.objects.filter(organization=org, cliente=cliente_obj, pk__in=ordens_ids))
    ordem_unica = ordens_list[0] if len(ordens_list) == 1 else None

    impostos_dict = {
        'aliquota_iss': f"{calc['aliquota_iss']:.2f}",
        'exigibilidade_iss': str(trib_in.get('exigibilidade_iss') or cfg_nfse.get('exigibilidade_iss') or '1'),
        'retencao_iss': '2' if calc['iss_retido'] else '1',
        'opcao_simples': '3' if calc['regime_tributario'] == 'MEI' else ('2' if calc['regime_tributario'] == 'SIMPLES_NACIONAL' else '1'),
        'regime_tributario': calc['regime_tributario'],
    }
    retencoes_dict = {
        'iss_retido': f"{calc['valor_iss_retido']:.2f}",
        'irrf': f"{calc['valor_irrf']:.2f}",
        'inss': f"{calc['valor_inss']:.2f}",
        'pis': f"{calc['valor_pis']:.2f}",
        'cofins': f"{calc['valor_cofins']:.2f}",
        'csll': f"{calc['valor_csll']:.2f}",
        'ibs': f"{calc['valor_ibs']:.2f}",
        'cbs': f"{calc['valor_cbs']:.2f}",
        'total_retencoes': f"{calc['total_retencoes']:.2f}",
        'valor_liquido': f"{calc['valor_liquido']:.2f}",
    }

    snap_inicial = {
        'modo_emissao': 'NORMAL',
        'motor_nfse': motor_slug,
        'rascunho': True,
        'nota_json': calc.get('nota_json_rtc') or {},
    }

    val_doc = max(Decimal('0.01'), calc['valor_servicos'])
    dt_emi_info = None
    if svc.get('data_emissao_informada'):
        try:
            dt_emi_info = timezone.make_aware(datetime.fromisoformat(str(svc['data_emissao_informada'])[:19]))
        except Exception:
            dt_emi_info = None

    if documento is None:
        documento = m.DocumentoFiscal(
            organization=org,
            estabelecimento=estabelecimento,
            configuracao_fiscal=cfg_fiscal,
            serie_fiscal=serie_obj,
            tipo='NFSE',
            modelo='NFSE',
            ambiente=amb,
            serie=serie_obj.serie,
            numero='',
            cliente=cliente_obj,
            contrato=contrato,
            ordem=ordem_unica,
            conta_bancaria=conta_bancaria,
            substitui_documento=substitui_documento,
            municipio=mun_incid[:10],
            codigo_servico=cod_ctn[:30],
            descricao=descricao,
            valor=val_doc,
            impostos=impostos_dict,
            retencoes=retencoes_dict,
            snapshot_fiscal=snap_inicial,
            data_emissao_informada=dt_emi_info,
            criado_por=user,
        )
        documento._service_write = True
        documento._nfse_rascunho_edit = True
        documento.save()
    else:
        documento.estabelecimento = estabelecimento
        documento.configuracao_fiscal = cfg_fiscal
        documento.serie_fiscal = serie_obj
        documento.ambiente = amb
        documento.serie = serie_obj.serie
        documento.cliente = cliente_obj
        documento.contrato = contrato
        documento.ordem = ordem_unica
        documento.conta_bancaria = conta_bancaria
        if substitui_documento is not None:
            documento.substitui_documento = substitui_documento
        documento.municipio = mun_incid[:10]
        documento.codigo_servico = cod_ctn[:30]
        documento.descricao = descricao
        documento.valor = val_doc
        documento.impostos = impostos_dict
        documento.retencoes = retencoes_dict
        documento.snapshot_fiscal = snap_inicial
        if dt_emi_info is not None:
            documento.data_emissao_informada = dt_emi_info
        documento._service_write = True
        documento._nfse_rascunho_edit = True
        documento.save()

    det = m.DetalhesNFSe.objects.filter(documento=documento).first()
    if det is None:
        det = m.DetalhesNFSe(
            documento=documento,
            organization=org,
            competencia=competencia,
            municipio_incidencia=mun_incid,
        )
    det_mode = modo_tela or ('SIMPLIFICADA' if cliente_obj.cadastro_fiscal_nfse_completo else 'COMPLETA')
    det.competencia = competencia
    det.codigo_servico = cod_ctn[:30]
    det.codigo_tributacao_nacional = cod_ctn[:30]
    det.codigo_tributacao_municipal = cod_ctm[:30]
    det.item_lc116 = item_lc116[:20]
    det.codigo_nbs = cod_nbs[:20]
    det.cnae_servico = cnae_svc[:15]
    det.municipio_prestacao = mun_prest[:7]
    det.municipio_incidencia = mun_incid[:7]
    det.nome_municipio_prestacao = str(svc.get('nome_municipio_prestacao') or prest_snap.get('municipio') or '')[:120]
    det.nome_municipio_incidencia = str(svc.get('nome_municipio_incidencia') or prest_snap.get('municipio') or '')[:120]
    det.periodo_inicio = periodo_ini
    det.periodo_fim = periodo_fim
    det.quantidade = _parse_dec(svc.get('quantidade'), '1.0000', '0.0001')
    det.valor_unitario = _parse_dec(svc.get('valor_unitario'), str(val_doc), '0.01') if svc.get('valor_unitario') not in (None, '') else None
    det.informacoes_complementares = inf_compl
    det.observacoes_gerais = obs_gerais
    det.modo_tela = det_mode
    det.modelo_origem = modelo
    det.prestador_snapshot = prest_snap
    det.tomador_snapshot = toma_snap
    det.tipo_faturamento_contrato = str(svc.get('tipo_faturamento_contrato') or ('MENSAL' if contrato else 'AVULSO'))[:20]
    det.numero_contrato_ref = str(svc.get('numero_contrato_ref') or (contrato.numero if contrato else '') or '')[:60]
    det.numero_pregao_ref = str(svc.get('numero_pregao_ref') or (getattr(contrato, 'numero_pregao', '') if contrato else '') or '')[:60]
    det.numero_licitacao_ref = str(svc.get('numero_licitacao_ref') or (getattr(contrato, 'numero_licitacao', '') if contrato else '') or '')[:60]
    det.numero_empenho_ref = str(svc.get('numero_empenho_ref') or (getattr(contrato, 'numero_empenho', '') if contrato else '') or '')[:60]
    det.processo_administrativo_ref = str(svc.get('processo_administrativo_ref') or (getattr(contrato, 'processo_administrativo', '') if contrato else '') or '')[:80]
    det.horas_tecnicas = _parse_dec(svc.get('horas_tecnicas'), '0.00', '0.01') if svc.get('horas_tecnicas') not in (None, '') else None
    det.medicao_referencia = str(svc.get('medicao_referencia') or '')[:80]
    det.incluir_dados_bancarios = bool(incluir_dados_bancarios)
    det.destino_dados_bancarios = destino_dados_bancarios if destino_dados_bancarios in ('NENHUM', 'DESCRICAO', 'COMPLEMENTARES') else 'COMPLEMENTARES'
    det.dados_bancarios_snapshot = banc_snap
    det.regime_tributario = calc['regime_tributario']
    det.valor_servicos = calc['valor_servicos']
    det.desconto_condicionado = calc['desconto_condicionado']
    det.desconto_incondicionado = calc['desconto_incondicionado']
    det.deducoes = calc['deducoes']
    det.base_calculo = calc['base_calculo']
    det.aliquota_iss = calc['aliquota_iss']
    det.iss_apurado = calc['iss_apurado']
    det.iss_retido = calc['iss_retido']
    det.valor_iss_retido = calc['valor_iss_retido']
    det.valor_irrf = calc['valor_irrf']
    det.valor_inss = calc['valor_inss']
    det.valor_pis = calc['valor_pis']
    det.valor_cofins = calc['valor_cofins']
    det.valor_csll = calc['valor_csll']
    det.valor_ibs = calc['valor_ibs']
    det.valor_cbs = calc['valor_cbs']
    det.cst_ibscbs = calc['cst_ibscbs']
    det.classificacao_tributaria = calc['classificacao_tributaria']
    det.total_retencoes = calc['total_retencoes']
    det.valor_liquido = calc['valor_liquido']
    det.lancamento_vencimento = _parse_date(svc.get('lancamento_vencimento'))
    det.regime_financeiro = str(svc.get('regime_financeiro') or 'COMPETENCIA')[:15]
    det.regra_cancelamento_financeiro = str(svc.get('regra_cancelamento_financeiro') or 'BLOQUEAR_SE_PAGO')[:25]
    det.confirmada_para_transmissao = False
    det.nota_json = calc.get('nota_json_rtc') or {}
    det._service_write = True
    det.save()
    det.ordens_agrupadas.set(ordens_list)

    erros, avisos = pre_validar_nfse(documento)
    audit(user, 'FISCAL_NFSE_RASCUNHO_SALVO', documento, {'modo': det_mode, 'valor_servicos': str(calc['valor_servicos']), 'valor_liquido': str(calc['valor_liquido'])})
    return documento, erros, avisos


def clonar_ou_corrigir_nfse(user, doc_origem: m.DocumentoFiscal, *, substituir: bool = False) -> m.DocumentoFiscal:
    """Gera novo rascunho editável a partir de nota rejeitada, cancelada ou autorizada (para substituição)."""
    require(user, 'fiscal_emitir')
    det = getattr(doc_origem, 'detalhesnfse', None)
    svc = {
        'competencia': det.competencia.isoformat() if det and det.competencia else timezone.localdate().isoformat(),
        'periodo_inicio': det.periodo_inicio.isoformat() if det and det.periodo_inicio else '',
        'periodo_fim': det.periodo_fim.isoformat() if det and det.periodo_fim else '',
        'codigo_tributacao_nacional': det.codigo_tributacao_nacional if det else doc_origem.codigo_servico,
        'codigo_tributacao_municipal': det.codigo_tributacao_municipal if det else '',
        'item_lc116': det.item_lc116 if det else '',
        'codigo_nbs': det.codigo_nbs if det else '',
        'cnae_servico': det.cnae_servico if det else '',
        'municipio_prestacao': det.municipio_prestacao if det else doc_origem.municipio,
        'municipio_incidencia': det.municipio_incidencia if det else doc_origem.municipio,
        'descricao': doc_origem.descricao,
        'informacoes_complementares': det.informacoes_complementares if det else '',
        'observacoes_gerais': det.observacoes_gerais if det else '',
        'tipo_faturamento_contrato': det.tipo_faturamento_contrato if det else 'AVULSO',
        'numero_contrato_ref': det.numero_contrato_ref if det else '',
        'numero_pregao_ref': det.numero_pregao_ref if det else '',
        'numero_licitacao_ref': det.numero_licitacao_ref if det else '',
        'numero_empenho_ref': det.numero_empenho_ref if det else '',
        'processo_administrativo_ref': det.processo_administrativo_ref if det else '',
    }
    trib = {
        'regime_tributario': det.regime_tributario if det else 'SIMPLES_NACIONAL',
        'valor_servicos': det.valor_servicos if det and det.valor_servicos > 0 else doc_origem.valor,
        'desconto_condicionado': det.desconto_condicionado if det else ZERO,
        'desconto_incondicionado': det.desconto_incondicionado if det else ZERO,
        'deducoes': det.deducoes if det else ZERO,
        'aliquota_iss': det.aliquota_iss if det else (doc_origem.impostos or {}).get('aliquota_iss', '0.00'),
        'iss_retido': det.iss_retido if det else False,
        'valor_irrf_manual': det.valor_irrf if det else ZERO,
        'valor_inss_manual': det.valor_inss if det else ZERO,
        'valor_pis_manual': det.valor_pis if det else ZERO,
        'valor_cofins_manual': det.valor_cofins if det else ZERO,
        'valor_csll_manual': det.valor_csll if det else ZERO,
    }
    ordens_ids = list(det.ordens_agrupadas.values_list('pk', flat=True)) if det else ([doc_origem.ordem_id] if doc_origem.ordem_id else [])
    novo_doc, _, _ = criar_ou_atualizar_rascunho_nfse(
        user,
        doc_origem.estabelecimento,
        cliente=doc_origem.cliente,
        dados_tomador=(det.tomador_snapshot if det else None),
        contrato=doc_origem.contrato,
        ordens_ids=ordens_ids,
        conta_bancaria=doc_origem.conta_bancaria,
        incluir_dados_bancarios=bool(det.incluir_dados_bancarios) if det else False,
        destino_dados_bancarios=(det.destino_dados_bancarios if det else 'COMPLEMENTARES'),
        dados_bancarios_manual=(det.dados_bancarios_snapshot if det else None),
        modelo=det.modelo_origem if det else None,
        dados_servico=svc,
        dados_tributos=trib,
        substitui_documento=doc_origem if substituir else None,
        ambiente_override=doc_origem.ambiente,
    )
    return novo_doc


def _dispatch_motor_emit(
    motor_slug: str,
    amb: str,
    solicitacao: m.SolicitacaoFiscal,
    *,
    user,
    chave_privada=None,
    certificado=None,
    cliente_gateway=None,
    cliente_adn=None,
) -> dict[str, Any]:
    from django.conf import settings as dj_settings
    if (
        getattr(dj_settings, 'VERTYX_ENV', '') == 'homologacao'
        and str(amb or '').upper() == 'PRODUCAO'
        and cliente_gateway is None
        and cliente_adn is None
    ):
        raise ValidationError(
            'Bloqueio de segurança de ambiente: transmissão de NFS-e em PRODUÇÃO está bloqueada no servidor de Homologação.'
        )
    if motor_slug in GATEWAY_MOTORS:
        from fiscal.motors.nfse_gateway import MotorNFSeGateway
        provedor = 'NFSE_NUVEM_FISCAL' if motor_slug == 'NFSE_MUNICIPAL' else motor_slug
        motor_inst = MotorNFSeGateway(provedor=provedor, ambiente=amb, cliente=cliente_gateway)
        return motor_inst.emitir(solicitacao, user=user, anexar_documentos=True)

    from fiscal.motors.nfse_adn import MotorNFSeADN
    motor_inst = MotorNFSeADN(cliente_adn=cliente_adn, ambiente=amb)
    return motor_inst.emitir(
        solicitacao,
        chave_privada=chave_privada,
        certificado=certificado,
        user=user,
        anexar_documentos=True,
    )


def confirmar_e_transmitir_nfse(
    user,
    documento_id: int,
    *,
    confirmado: bool = False,
    request_id: uuid.UUID | None = None,
    motor_override: str | None = None,
    chave_privada=None,
    certificado=None,
    cliente_gateway=None,
    cliente_adn=None,
    raise_on_reject: bool = True,
) -> dict[str, Any]:
    """Valida, exige confirmação explícita na prévia, evita duplicidade e transmite a NFS-e."""
    require(user, 'fiscal_emitir')
    if not confirmado:
        raise ValidationError('A emissão exige revisão na pré-visualização ("Documento sem validade fiscal") e confirmação explícita do usuário.')

    org = current_organization()
    req_uuid = request_id or uuid.uuid4()

    # Proteção contra duplo clique / reenvio: consulta remota antes de tentar emitir novamente
    with transaction.atomic():
        doc = m.DocumentoFiscal.objects.select_for_update(of=('self',)).select_related('configuracao_fiscal', 'detalhesnfse', 'serie_fiscal').get(
            pk=documento_id, organization=org, tipo='NFSE'
        )
        if doc.status == 'AUTORIZADA':
            return {
                'documento': doc,
                'status': 'AUTORIZADA',
                'chave': doc.chave,
                'protocolo': doc.protocolo,
                'numero': doc.numero,
                'ja_autorizada': True,
            }
        if doc.status in ('CANCELADA', 'SUBSTITUIDA'):
            raise ValidationError(f'Nota fiscal em status {doc.get_status_display()} não pode ser transmitida.')
        if doc.status == 'REJEITADA':
            raise ValidationError('Esta NFS-e foi rejeitada pela prefeitura/ADN. Use "Corrigir e gerar rascunho" antes de reemitir.')

        if doc.status in ('ENVIADA', 'PROCESSANDO'):
            existing_sol = m.SolicitacaoFiscal.objects.filter(documento=doc, operacao='EMITIR').first()
            if existing_sol:
                try:
                    sync = consultar_nfse_universal(user, doc.pk, cliente_gateway=cliente_gateway, cliente_adn=cliente_adn)
                    if sync.get('status') == 'AUTORIZADA':
                        doc.refresh_from_db()
                        vincular_ou_criar_recebivel_nfse(doc, user)
                        return {'documento': doc, **sync, 'recuperada_por_consulta': True}
                except ValidationError:
                    pass
                raise ValidationError('Já existe uma transmissão em andamento para esta NFS-e; consulte o status antes de reenviar.')

        sol_mesmo_req = m.SolicitacaoFiscal.objects.filter(organization=org, request_id=req_uuid).first()
        if sol_mesmo_req:
            d_exist = sol_mesmo_req.documento
            return {
                'documento': d_exist,
                'status': d_exist.status,
                'chave': d_exist.chave,
                'protocolo': d_exist.protocolo,
                'numero': d_exist.numero,
                'idempotente': True,
            }

        erros_val, _ = pre_validar_nfse(doc)
        if erros_val:
            raise ValidationError(erros_val)

        det = doc.detalhesnfse
        cfg_nfse = get_nfse_config(org, filial=doc.estabelecimento)
        amb = doc.ambiente
        motor_slug = str(motor_override or (doc.configuracao_fiscal.motor if doc.configuracao_fiscal else '') or cfg_nfse.get('motor') or 'NFSE_ADN').upper()
        if amb in ('SIMULACAO', 'PRODUCAO') and motor_slug == 'NFSE_ADN_HOM':
            motor_slug = 'NFSE_ADN'

        serie_obj = doc.serie_fiscal
        if serie_obj is None:
            _, serie_obj = _garantir_contexto_nfse(org, doc.estabelecimento, cfg_nfse, ambiente=amb, motor=motor_slug, serie=str(cfg_nfse.get('serie_dps') or '1'))
        serie_locked = m.SerieFiscal.objects.select_for_update().get(pk=serie_obj.pk)
        if not digits(doc.numero):
            numero_dps = serie_locked.proximo_numero
            serie_locked.proximo_numero += 1
            write(serie_locked)
            doc.numero = str(numero_dps)
            doc.serie = serie_locked.serie
            doc.serie_fiscal = serie_locked
        else:
            numero_dps = int(digits(doc.numero))

        doc.status = 'ENVIADA'
        snap = dict(doc.snapshot_fiscal or {})
        snap.update({'rascunho': False, 'motor_nfse': motor_slug, 'numero_dps': str(numero_dps), 'confirmada_em': timezone.now().isoformat(timespec='seconds')})
        doc.snapshot_fiscal = snap
        doc._nfse_rascunho_edit = True
        write(doc)

        if not m.ReservaNumeracaoFiscal.objects.filter(serie=serie_locked, numero=numero_dps).exists():
            write(m.ReservaNumeracaoFiscal(
                organization=org,
                serie=serie_locked,
                documento=doc,
                numero=numero_dps,
            ))
        det.confirmada_para_transmissao = True
        det.motivo_rejeicao = ''
        det.identificador_dps_rps = det.identificador_dps_rps or f'DPS{numero_dps}'
        det._service_write = True
        det.save()

        payload_hash = hashlib.sha256(json.dumps({'doc': doc.pk, 'num': numero_dps, 'motor': motor_slug}, sort_keys=True).encode()).hexdigest()
        solicitacao = m.SolicitacaoFiscal.objects.filter(documento=doc, operacao='EMITIR').first()
        if solicitacao is None:
            solicitacao = write(m.SolicitacaoFiscal(
                organization=org,
                documento=doc,
                request_id=req_uuid,
                operacao='EMITIR',
                solicitante=user,
                payload_hash=payload_hash,
            ))

    # Transmissão fora da transação de reserva para nunca perder status REJEITADA em rollback!
    res = _dispatch_motor_emit(
        motor_slug,
        amb,
        solicitacao,
        user=user,
        chave_privada=chave_privada,
        certificado=certificado,
        cliente_gateway=cliente_gateway,
        cliente_adn=cliente_adn,
    )

    erros_msg = ''
    with transaction.atomic():
        locked = m.DocumentoFiscal.objects.select_for_update().get(pk=doc.pk)
        old_status = locked.status
        det = getattr(locked, 'detalhesnfse', None)

        if res['status'] == 'REJEITADA':
            erros_msg = '; '.join(str(e) for e in (res.get('erros') or [res.get('mensagem') or 'Rejeição na prefeitura/ADN']))
            locked.status = 'REJEITADA'
            write(locked)
            if det is not None:
                det.motivo_rejeicao = erros_msg
                det.ultimo_erro_sincronizacao = erros_msg[:250]
                det._service_write = True
                det.save()
            solicitacao.estado = 'REJEITADA'
            solicitacao.motivo = erros_msg[:500]
            write(solicitacao)
            write(m.EventoFiscal(documento=locked, solicitacao=solicitacao, usuario=user, evento='NFSE_REJEITADA', anterior=old_status, posterior='REJEITADA'))
            audit(user, 'FISCAL_NFSE_REJEITADA', locked, {'motor': motor_slug, 'erro': erros_msg[:200]})
        else:
            locked.status = res['status']
            if res.get('chave'):
                locked.chave = str(res['chave'])[:80]
            if res.get('protocolo'):
                locked.protocolo = str(res['protocolo'])[:150]
            if res.get('numero_nfse'):
                locked.numero = str(res['numero_nfse'])[:30]
            if res['status'] == 'AUTORIZADA':
                locked.autorizado_em = timezone.now()
            write(locked)

            if det is not None:
                nj = dict(det.nota_json or {})
                nj['gateway'] = {
                    'provedor': motor_slug,
                    'id_externo': res.get('id_externo') or '',
                    'codigo_verificacao': res.get('codigo_verificacao') or '',
                    'numero_dps': str(numero_dps),
                }
                if res.get('chave'):
                    det.identificador_dps_rps = str(res['chave'])[:80]
                if res.get('codigo_verificacao'):
                    det.codigo_verificacao = str(res['codigo_verificacao'])[:80]
                det.nota_json = nj
                det._service_write = True
                det.save()

            solicitacao.estado = 'CONCLUIDA'
            write(solicitacao)
            write(m.EventoFiscal(
                documento=locked,
                solicitacao=solicitacao,
                usuario=user,
                evento='NFSE_AUTORIZADA' if locked.status == 'AUTORIZADA' else 'NFSE_ENVIADA',
                anterior=old_status,
                posterior=locked.status,
            ))
            audit(user, 'FISCAL_NFSE_EMITIDA', locked, {'motor': motor_slug, 'status': locked.status, 'numero': locked.numero})

            if locked.status == 'AUTORIZADA' and locked.cliente_id:
                vincular_ou_criar_recebivel_nfse(locked, user)

    if res['status'] == 'REJEITADA':
        if raise_on_reject:
            raise ValidationError(erros_msg)
        return {'documento': locked, 'status': 'REJEITADA', 'mensagem': erros_msg, 'erros': res.get('erros') or [erros_msg]}

    return {
        'documento': locked,
        'status': locked.status,
        'chave': locked.chave,
        'protocolo': locked.protocolo,
        'numero': locked.numero,
        'motor': motor_slug,
        'danfse_pdf': res.get('danfse_pdf', b''),
        'nota_json': getattr(det, 'nota_json', {}) if det else {},
    }


def emitir_nfse_universal(
    user,
    estabelecimento,
    *,
    cliente,
    codigo_servico: str = '',
    municipio: str = '',
    descricao: str,
    valor: Decimal,
    ordem=None,
    contrato=None,
    conta_bancaria=None,
    aliquota_iss: Decimal | None = None,
    regime_transicao: str | None = '2026_TESTE',
    rtc_override: dict[str, Any] | None = None,
    motor_override: str | None = None,
    ambiente_override: str | None = None,
    chave_privada=None,
    certificado=None,
    cliente_gateway=None,
    cliente_adn=None,
    raise_on_reject: bool = True,
) -> dict[str, Any]:
    """Ponto único programático compatível com Hub, OS e Contratos (salva rascunho + valida + transmite)."""
    require(user, 'fiscal_emitir')
    org = current_organization()
    if not org:
        raise ValidationError('Organização ativa é obrigatória.')
    if estabelecimento and estabelecimento.organization_id != org.pk:
        raise ValidationError('Estabelecimento fora da organização ativa.')

    cfg_nfse = get_nfse_config(org, filial=estabelecimento)
    amb = str(ambiente_override or cfg_nfse.get('ambiente') or 'HOMOLOGACAO').upper()
    if amb not in ('SIMULACAO', 'HOMOLOGACAO', 'PRODUCAO'):
        amb = 'HOMOLOGACAO'

    motor_slug = str(motor_override or cfg_nfse.get('motor') or 'NFSE_ADN').upper()
    if amb in ('SIMULACAO', 'PRODUCAO') and motor_slug == 'NFSE_ADN_HOM':
        motor_slug = 'NFSE_ADN'

    cod_svc = (codigo_servico or cfg_nfse.get('codigo_servico_padrao') or '01.07.01').strip()
    mun_ibge = digits(municipio or cfg_nfse.get('municipio_ibge') or getattr(getattr(estabelecimento, 'perfil_fiscal', None), 'municipio_ibge', '')).zfill(7)[:7]
    if not mun_ibge or mun_ibge == '0000000':
        raise ValidationError('Informe o código IBGE do município (7 dígitos) antes de emitir a NFS-e.')

    aliq_dec = (
        Decimal(str(aliquota_iss))
        if aliquota_iss is not None
        else Decimal(str(cfg_nfse.get('aliquota_iss') or '5.00').replace(',', '.'))
    ).quantize(Decimal('0.01'))
    serie_str = str(cfg_nfse.get('serie_dps') or '1')

    with transaction.atomic():
        cfg_fiscal, serie_obj = _garantir_contexto_nfse(
            org, estabelecimento, cfg_nfse, ambiente=amb, motor=motor_slug, serie=serie_str
        )
        serie_locked = m.SerieFiscal.objects.select_for_update().get(pk=serie_obj.pk)
        numero_dps = serie_locked.proximo_numero
        serie_locked.proximo_numero += 1
        write(serie_locked)

        nota_json = None
        if rtc_override or regime_transicao:
            nota_json = gerar_nota_json_rtc(
                [{
                    'nItem': '1',
                    'descricao': descricao or 'Serviço NFS-e',
                    'valor_base': str(valor),
                    **({'rtc': rtc_override} if rtc_override else {}),
                }],
                numero=str(numero_dps),
                chave='',
                modelo='NFSE',
                serie=serie_locked.serie,
                data_emissao=timezone.now().isoformat(timespec='seconds'),
                regime_transicao=regime_transicao or '2026_TESTE',
                default_params=rtc_override,
            )

        impostos_dict = {
            'aliquota_iss': f'{aliq_dec:.2f}',
            'exigibilidade_iss': cfg_nfse.get('exigibilidade_iss', '1'),
            'retencao_iss': cfg_nfse.get('retencao_iss', '1'),
            'opcao_simples': cfg_nfse.get('opcao_simples', '2'),
            'regime_especial': cfg_nfse.get('regime_especial', ''),
        }
        if rtc_override:
            impostos_dict['rtc'] = rtc_override

        val_dec = Decimal(str(valor)).quantize(Decimal('0.01'))
        iss_apur = (val_dec * (aliq_dec / Decimal('100'))).quantize(Decimal('0.01'))
        ret_iss = impostos_dict['retencao_iss'] == '2'
        val_iss_ret = iss_apur if ret_iss else ZERO

        doc = m.DocumentoFiscal.objects.create(
            estabelecimento=estabelecimento,
            configuracao_fiscal=cfg_fiscal,
            serie_fiscal=serie_locked,
            tipo='NFSE',
            modelo='NFSE',
            ambiente=amb,
            serie=serie_locked.serie,
            numero=str(numero_dps),
            cliente=cliente,
            ordem=ordem,
            contrato=contrato,
            conta_bancaria=conta_bancaria,
            municipio=mun_ibge,
            codigo_servico=cod_svc,
            descricao=descricao,
            valor=val_dec,
            impostos=impostos_dict,
            snapshot_fiscal={'modo_emissao': 'NORMAL', 'motor_nfse': motor_slug, 'numero_dps': str(numero_dps), 'nota_json': nota_json or {}},
            criado_por=user,
        )
        write(m.ReservaNumeracaoFiscal(serie=serie_locked, documento=doc, numero=numero_dps))
        write(m.DetalhesNFSe(
            documento=doc,
            competencia=timezone.localdate(),
            codigo_servico=cod_svc,
            codigo_tributacao_nacional=cod_svc,
            municipio_incidencia=mun_ibge,
            municipio_prestacao=mun_ibge,
            identificador_dps_rps=f'DPS{numero_dps}',
            modo_emissao='NORMAL',
            aliquota_iss=aliq_dec,
            valor_servicos=val_dec,
            base_calculo=val_dec,
            iss_apurado=iss_apur,
            iss_retido=ret_iss,
            valor_iss_retido=val_iss_ret,
            total_retencoes=val_iss_ret,
            valor_liquido=max(ZERO, val_dec - val_iss_ret),
            confirmada_para_transmissao=True,
            nota_json=nota_json or {},
        ))
        req_uuid = uuid.uuid4()
        payload_hash = hashlib.sha256(json.dumps({'doc': doc.pk, 'num': numero_dps, 'motor': motor_slug}, sort_keys=True).encode()).hexdigest()
        solicitacao = write(m.SolicitacaoFiscal(documento=doc, request_id=req_uuid, operacao='EMITIR', solicitante=user, payload_hash=payload_hash))

    res = _dispatch_motor_emit(
        motor_slug,
        amb,
        solicitacao,
        user=user,
        chave_privada=chave_privada,
        certificado=certificado,
        cliente_gateway=cliente_gateway,
        cliente_adn=cliente_adn,
    )

    erros_msg = ''
    with transaction.atomic():
        locked = m.DocumentoFiscal.objects.select_for_update().get(pk=doc.pk)
        old_status = locked.status
        det = getattr(locked, 'detalhesnfse', None)

        if res['status'] == 'REJEITADA':
            erros_msg = '; '.join(str(e) for e in (res.get('erros') or [res.get('mensagem') or 'Rejeição na prefeitura/ADN']))
            locked.status = 'REJEITADA'
            write(locked)
            if det is not None:
                det.motivo_rejeicao = erros_msg
                det._service_write = True
                det.save()
            solicitacao.estado = 'REJEITADA'
            solicitacao.motivo = erros_msg[:500]
            write(solicitacao)
            write(m.EventoFiscal(documento=locked, solicitacao=solicitacao, usuario=user, evento='NFSE_REJEITADA', anterior=old_status, posterior='REJEITADA'))
            audit(user, 'FISCAL_NFSE_REJEITADA', locked, {'motor': motor_slug, 'erro': erros_msg[:200]})
        else:
            locked.status = res['status']
            if res.get('chave'):
                locked.chave = str(res['chave'])[:80]
            if res.get('protocolo'):
                locked.protocolo = str(res['protocolo'])[:150]
            if res.get('numero_nfse'):
                locked.numero = str(res['numero_nfse'])[:30]
            if res['status'] == 'AUTORIZADA':
                locked.autorizado_em = timezone.now()
            write(locked)

            if det is not None:
                nj = dict(det.nota_json or {})
                nj['gateway'] = {
                    'provedor': motor_slug,
                    'id_externo': res.get('id_externo') or '',
                    'codigo_verificacao': res.get('codigo_verificacao') or '',
                    'numero_dps': str(numero_dps),
                }
                if res.get('chave'):
                    det.identificador_dps_rps = str(res['chave'])[:80]
                det.nota_json = nj
                det._service_write = True
                det.save()

            solicitacao.estado = 'CONCLUIDA'
            write(solicitacao)
            write(m.EventoFiscal(
                documento=locked,
                solicitacao=solicitacao,
                usuario=user,
                evento='NFSE_AUTORIZADA' if locked.status == 'AUTORIZADA' else 'NFSE_ENVIADA',
                anterior=old_status,
                posterior=locked.status,
            ))
            audit(user, 'FISCAL_NFSE_EMITIDA', locked, {'motor': motor_slug, 'status': locked.status, 'numero': locked.numero})
            if locked.status == 'AUTORIZADA' and locked.cliente_id:
                vincular_ou_criar_recebivel_nfse(locked, user)

    if res['status'] == 'REJEITADA':
        if raise_on_reject:
            raise ValidationError(erros_msg)
        return {'documento': locked, 'status': 'REJEITADA', 'mensagem': erros_msg, 'erros': res.get('erros') or [erros_msg]}

    return {
        'documento': locked,
        'status': locked.status,
        'chave': locked.chave,
        'protocolo': locked.protocolo,
        'numero': locked.numero,
        'motor': motor_slug,
        'danfse_pdf': res.get('danfse_pdf', b''),
        'nota_json': nota_json,
    }


@transaction.atomic
def consultar_nfse_universal(user, documento_id: int, *, cliente_gateway=None, cliente_adn=None) -> dict[str, Any]:
    require(user, 'fiscal_consultar')
    doc = m.DocumentoFiscal.objects.select_for_update(of=('self',)).select_related('configuracao_fiscal', 'detalhesnfse').get(
        pk=documento_id, tipo='NFSE'
    )
    motor_slug = (doc.configuracao_fiscal.motor if doc.configuracao_fiscal else '') or (doc.snapshot_fiscal or {}).get('motor_nfse') or 'NFSE_ADN'
    if motor_slug in GATEWAY_MOTORS:
        from fiscal.motors.nfse_gateway import MotorNFSeGateway
        provedor = 'NFSE_NUVEM_FISCAL' if motor_slug == 'NFSE_MUNICIPAL' else motor_slug
        res = MotorNFSeGateway(provedor=provedor, ambiente=doc.ambiente, cliente=cliente_gateway).consultar_documento(doc, user=user)
    else:
        from fiscal.motors.nfse_adn import MotorNFSeADN
        res = MotorNFSeADN(cliente_adn=cliente_adn, ambiente=doc.ambiente).consultar_documento(doc, user=user)
    audit(user, 'FISCAL_NFSE_CONSULTA', doc, {'motor': motor_slug, 'status': doc.status})
    return res


@transaction.atomic
def cancelar_nfse_universal(
    user,
    documento_id: int,
    justificativa: str,
    *,
    regra_financeira: str | None = None,
    cliente_gateway=None,
    cliente_adn=None,
    chave_privada=None,
    certificado=None,
) -> dict[str, Any]:
    require(user, 'fiscal_cancelar')
    doc = m.DocumentoFiscal.objects.select_for_update(of=('self',)).select_related('configuracao_fiscal', 'detalhesnfse').get(
        pk=documento_id, tipo='NFSE'
    )
    if doc.status != 'AUTORIZADA':
        raise ValidationError('Somente NFS-e com status AUTORIZADA podem ser canceladas.')

    # Verifica e trata financeiro ANTES do cancelamento remoto irreversível
    status_fin = tratar_cancelamento_financeiro_nfse(doc, user, regra=regra_financeira, observacao=justificativa)

    motor_slug = (doc.configuracao_fiscal.motor if doc.configuracao_fiscal else '') or (doc.snapshot_fiscal or {}).get('motor_nfse') or 'NFSE_ADN'
    if motor_slug in GATEWAY_MOTORS:
        from fiscal.motors.nfse_gateway import MotorNFSeGateway
        provedor = 'NFSE_NUVEM_FISCAL' if motor_slug == 'NFSE_MUNICIPAL' else motor_slug
        res = MotorNFSeGateway(provedor=provedor, ambiente=doc.ambiente, cliente=cliente_gateway).cancelar_documento(
            doc, justificativa, user=user
        )
    else:
        from fiscal.motors.nfse_adn import MotorNFSeADN
        res = MotorNFSeADN(cliente_adn=cliente_adn, ambiente=doc.ambiente).cancelar_documento(
            doc, justificativa, user=user, chave_privada=chave_privada, certificado=certificado
        )

    old_status = doc.status
    doc.status = 'CANCELADA'
    if res.get('protocolo'):
        doc.protocolo = str(res['protocolo'])[:150]
    write(doc)

    det = getattr(doc, 'detalhesnfse', None)
    if det is not None:
        det.motivo_cancelamento = justificativa.strip()
        det.cancelada_em = timezone.now()
        det._service_write = True
        det.save()

    m.Documento.objects.filter(fiscal=doc, tipo='FISCAL_PDF').delete()
    danfse_cancelada = gerar_danfse_pdf(montar_danfse_payload_de_doc(doc))
    anexar_artefatos_nfse(
        doc,
        user,
        xml_bytes=res.get('xml_evento', b''),
        pdf_bytes=danfse_cancelada,
        prefixo_titulo='NFS-e Cancelada',
    )

    write(m.EventoFiscal(
        documento=doc,
        usuario=user,
        evento='NFSE_CANCELADA',
        anterior=old_status,
        posterior='CANCELADA',
    ))
    audit(user, 'FISCAL_NFSE_CANCELADA', doc, {'motor': motor_slug, 'justificativa': justificativa[:150], 'protocolo': doc.protocolo, 'financeiro': status_fin})
    return {**res, 'financeiro': status_fin}


def substituir_nfse_universal(
    user,
    doc_original_id: int,
    doc_substituta_id: int,
    justificativa: str,
    *,
    cliente_gateway=None,
    cliente_adn=None,
    chave_privada=None,
    certificado=None,
) -> dict[str, Any]:
    """Transmite nota substituta vinculada à original e marca a original como SUBSTITUIDA com consistência financeira."""
    require(user, 'fiscal_emitir')
    require(user, 'fiscal_cancelar')
    motivo = str(justificativa or '').strip()
    if len(motivo) < 15:
        raise ValidationError('Justificativa da substituição deve ter no mínimo 15 caracteres.')

    org = current_organization()
    with transaction.atomic():
        original = m.DocumentoFiscal.objects.select_for_update(of=('self',)).select_related('detalhesnfse').get(
            pk=doc_original_id, organization=org, tipo='NFSE'
        )
        if original.status != 'AUTORIZADA':
            raise ValidationError('Apenas NFS-e AUTORIZADA pode ser substituída.')

        substituta = m.DocumentoFiscal.objects.select_for_update(of=('self',)).select_related('detalhesnfse').get(
            pk=doc_substituta_id, organization=org, tipo='NFSE'
        )
        if substituta.status != 'RASCUNHO':
            raise ValidationError('A nota substituta precisa estar em rascunho para conferência e emissão.')

        substituta.substitui_documento = original
        substituta._service_write = True
        substituta._nfse_rascunho_edit = True
        substituta.save()

    res_sub = confirmar_e_transmitir_nfse(
        user,
        substituta.pk,
        confirmado=True,
        cliente_gateway=cliente_gateway,
        cliente_adn=cliente_adn,
        chave_privada=chave_privada,
        certificado=certificado,
    )

    with transaction.atomic():
        original = m.DocumentoFiscal.objects.select_for_update(of=('self',)).select_related('detalhesnfse').get(
            pk=doc_original_id, organization=org, tipo='NFSE'
        )
        old_orig = original.status
        original.status = 'SUBSTITUIDA'
        write(original)
        det_orig = getattr(original, 'detalhesnfse', None)
        if det_orig is not None:
            det_orig.motivo_cancelamento = f'Substituída pela NFS-e #{res_sub.get("numero")}: {motivo}'
            det_orig.cancelada_em = timezone.now()
            det_orig._service_write = True
            det_orig.save()

        m.Documento.objects.filter(fiscal=original, tipo='FISCAL_PDF').delete()
        write(m.EventoFiscal(
            documento=original,
            usuario=user,
            evento='NFSE_SUBSTITUIDA',
            anterior=old_orig,
            posterior='SUBSTITUIDA',
        ))
        audit(user, 'FISCAL_NFSE_SUBSTITUIDA', original, {'substituta_id': substituta.pk, 'numero_substituta': res_sub.get('numero'), 'motivo': motivo[:150]})
    return {**res_sub, 'documento_substituido': original}
