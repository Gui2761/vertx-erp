"""Motor tributário individualizado, dados do prestador e formatador bancário para NFS-e."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from fiscal.nfse.config_vault import get_nfse_config
from fiscal.nfse.utils import digits
from fiscal.tributaria import gerar_nota_json_rtc
from operacao import models as m

ZERO = Decimal('0.00')


def _dec(val: Any, default: str = '0.00', places: str = '0.01') -> Decimal:
    if val is None or val == '':
        return Decimal(default).quantize(Decimal(places))
    try:
        raw = str(val).strip()
        if ',' in raw and '.' in raw:
            raw = raw.replace('.', '').replace(',', '.')
        elif ',' in raw:
            raw = raw.replace(',', '.')
        return Decimal(raw).quantize(Decimal(places), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return Decimal(default).quantize(Decimal(places))


def resolver_perfil_prestador(org, estabelecimento=None) -> dict[str, Any]:
    """Carrega dados fiscais completos da empresa emissora e do estabelecimento selecionado."""
    cfg_emp = getattr(org, 'configuracao_empresa', None)
    cfg_nfse = get_nfse_config(org, filial=estabelecimento)
    perfil = getattr(estabelecimento, 'perfil_fiscal', None) if estabelecimento else None
    end_est = getattr(perfil, 'endereco_estruturado', None) or {}
    regra_padrao = (
        m.ConfiguracaoTributariaNFSe.objects.filter(organization=org, ativo=True)
        .filter(estabelecimento=estabelecimento)
        .order_by('-padrao', 'pk')
        .first()
        or m.ConfiguracaoTributariaNFSe.objects.filter(organization=org, ativo=True, estabelecimento__isnull=True)
        .order_by('-padrao', 'pk')
        .first()
    )

    regime = (
        (regra_padrao.regime_tributario if regra_padrao else '')
        or (getattr(cfg_emp, 'regime_tributario', '') or '')
        or ('SIMPLES_NACIONAL' if str(cfg_nfse.get('opcao_simples', '2')) in ('2', '3') else 'LUCRO_PRESUMIDO')
    )
    return {
        'razao_social': getattr(org, 'razao_social', '') or getattr(org, 'nome_fantasia', '') or '',
        'nome_fantasia': getattr(estabelecimento, 'nome', '') or getattr(org, 'nome_fantasia', '') or '',
        'cnpj': digits((getattr(estabelecimento, 'cnpj', '') if estabelecimento else '') or getattr(org, 'cnpj', '')),
        'inscricao_municipal': (
            (getattr(estabelecimento, 'inscricao_municipal', '') if estabelecimento else '')
            or getattr(cfg_emp, 'inscricao_municipal', '')
            or cfg_nfse.get('inscricao_municipal', '')
            or ''
        ),
        'inscricao_estadual': (
            (getattr(estabelecimento, 'inscricao_estadual', '') if estabelecimento else '')
            or getattr(cfg_emp, 'inscricao_estadual', '')
            or ''
        ),
        'logradouro': end_est.get('logradouro') or getattr(estabelecimento, 'endereco', '') or getattr(org, 'endereco', '') or '',
        'numero': end_est.get('numero') or 'S/N',
        'complemento': end_est.get('complemento') or '',
        'bairro': end_est.get('bairro') or '',
        'cep': end_est.get('cep') or getattr(org, 'cep', '') or '',
        'municipio': cfg_nfse.get('municipio_nome') or getattr(org, 'cidade', '') or '',
        'uf': (getattr(perfil, 'uf', '') or getattr(org, 'uf', '') or '').upper(),
        'codigo_ibge': digits(
            cfg_nfse.get('municipio_ibge')
            or getattr(perfil, 'municipio_ibge', '')
        ).zfill(7)[:7] if (cfg_nfse.get('municipio_ibge') or getattr(perfil, 'municipio_ibge', '')) else '',
        'telefone': getattr(org, 'telefone', '') or '',
        'email': getattr(org, 'email', '') or '',
        'cnae': (regra_padrao.cnae if regra_padrao and regra_padrao.cnae else '') or (getattr(perfil, 'atividade', '') or ''),
        'regime_tributario': regime,
        'enquadramento_simples': (
            (regra_padrao.enquadramento_simples if regra_padrao else '')
            or {'1': 'Não optante', '2': 'Optante ME/EPP', '3': 'Optante MEI'}.get(str(cfg_nfse.get('opcao_simples', '2')), 'Optante ME/EPP')
        ),
        'crt': getattr(cfg_emp, 'crt', '') or '',
        'natureza_operacao': getattr(cfg_emp, 'natureza_operacao', '') or cfg_nfse.get('natureza_operacao_nfse', '') or 'Prestação de Serviços',
        'aliquota_iss_padrao': str(
            (regra_padrao.aliquota_iss if regra_padrao else None)
            or getattr(cfg_emp, 'iss_informativo', None)
            or cfg_nfse.get('aliquota_iss')
            or '0.00'
        ),
        'regra_padrao_id': getattr(regra_padrao, 'pk', None),
        'motor': cfg_nfse.get('motor', 'NFSE_ADN'),
        'ambiente': cfg_nfse.get('ambiente', 'HOMOLOGACAO'),
    }


def formatar_dados_bancarios(dados_bancarios: dict[str, Any] | None) -> str:
    """Formata dados bancários opcionais para inclusão em descrição ou informações complementares."""
    if not dados_bancarios:
        return ''
    partes = []
    banco = str(dados_bancarios.get('banco') or '').strip()
    codigo = str(dados_bancarios.get('codigo_banco') or '').strip()
    if banco or codigo:
        partes.append(f"Banco {banco}{f' ({codigo})' if codigo else ''}".strip())
    ag = str(dados_bancarios.get('agencia') or '').strip()
    if ag:
        partes.append(f'Ag. {ag}')
    conta = str(dados_bancarios.get('numero') or dados_bancarios.get('conta') or '').strip()
    tipo = str(dados_bancarios.get('tipo_conta_bancaria') or dados_bancarios.get('tipo_conta') or '').strip()
    if conta:
        tipo_lbl = {'CORRENTE': 'C/C', 'POUPANCA': 'C/P', 'PAGAMENTO': 'C.Pgto', 'SALARIO': 'C.Sal'}.get(tipo, 'Conta')
        partes.append(f'{tipo_lbl} {conta}')
    titular = str(dados_bancarios.get('titular') or '').strip()
    doc = str(dados_bancarios.get('cpf_cnpj_titular') or '').strip()
    if titular:
        partes.append(f'Titular: {titular}' + (f' ({doc})' if doc else ''))
    pix = str(dados_bancarios.get('chave_pix') or '').strip()
    if pix:
        partes.append(f'PIX: {pix}')
    if not partes:
        return ''
    return 'Dados Bancários: ' + ' | '.join(partes)


def snapshot_conta_bancaria(conta: m.ContaBancaria | None, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    base = {
        'conta_id': getattr(conta, 'pk', None),
        'nome': getattr(conta, 'nome', '') if conta else '',
        'banco': getattr(conta, 'banco', '') if conta else '',
        'codigo_banco': getattr(conta, 'codigo_banco', '') if conta else '',
        'agencia': getattr(conta, 'agencia', '') if conta else '',
        'numero': getattr(conta, 'numero', '') if conta else '',
        'tipo_conta_bancaria': getattr(conta, 'tipo_conta_bancaria', 'CORRENTE') if conta else 'CORRENTE',
        'titular': getattr(conta, 'titular', '') if conta else '',
        'cpf_cnpj_titular': getattr(conta, 'cpf_cnpj_titular', '') if conta else '',
        'chave_pix': getattr(conta, 'chave_pix', '') if conta else '',
    }
    if overrides:
        for k in ('banco', 'codigo_banco', 'agencia', 'numero', 'tipo_conta_bancaria', 'titular', 'cpf_cnpj_titular', 'chave_pix'):
            if overrides.get(k) not in (None, ''):
                base[k] = str(overrides[k]).strip()
    return base


def anexar_bancarios_no_texto(texto_base: str, bloco_bancario: str) -> str:
    """Anexa bloco bancário de forma idempotente caso ainda não conste no texto."""
    base = (texto_base or '').strip()
    bloco = (bloco_bancario or '').strip()
    if not bloco:
        return base
    if bloco in base or 'Dados Bancários:' in base:
        return base
    return f'{base}\n\n{bloco}'.strip() if base else bloco


def calcular_tributos_nfse(
    *,
    org,
    estabelecimento=None,
    cliente=None,
    contrato=None,
    regra: m.ConfiguracaoTributariaNFSe | None = None,
    regime_tributario: str = '',
    valor_servicos: Any = '0.00',
    desconto_condicionado: Any = '0.00',
    desconto_incondicionado: Any = '0.00',
    deducoes: Any = '0.00',
    aliquota_iss: Any = None,
    iss_retido: bool | None = None,
    reter_irrf: bool | None = None,
    reter_inss: bool | None = None,
    reter_pis: bool | None = None,
    reter_cofins: bool | None = None,
    reter_csll: bool | None = None,
    aliquota_irrf: Any = None,
    aliquota_inss: Any = None,
    aliquota_pis: Any = None,
    aliquota_cofins: Any = None,
    aliquota_csll: Any = None,
    valor_irrf_manual: Any = None,
    valor_inss_manual: Any = None,
    valor_pis_manual: Any = None,
    valor_cofins_manual: Any = None,
    valor_csll_manual: Any = None,
    aplicar_ibscbs: bool | None = None,
    aliquota_ibs: Any = None,
    aliquota_cbs: Any = None,
    cst_ibscbs: str = '',
    classificacao_tributaria: str = '',
    codigo_servico: str = '',
    descricao: str = '',
) -> dict[str, Any]:
    """Calcula base de cálculo, ISS, retenções federais, IBS/CBS e valor líquido sem taxas fixas globais."""
    cfg_nfse = get_nfse_config(org, filial=estabelecimento)
    cfg_emp = getattr(org, 'configuracao_empresa', None)

    if regra is None:
        regra = (
            m.ConfiguracaoTributariaNFSe.objects.filter(organization=org, ativo=True, estabelecimento=estabelecimento)
            .order_by('-padrao', 'pk')
            .first()
            or m.ConfiguracaoTributariaNFSe.objects.filter(organization=org, ativo=True, estabelecimento__isnull=True)
            .order_by('-padrao', 'pk')
            .first()
        )

    regime = (
        regime_tributario
        or (regra.regime_tributario if regra else '')
        or (getattr(cfg_emp, 'regime_tributario', '') or '')
        or ('SIMPLES_NACIONAL' if str(cfg_nfse.get('opcao_simples', '2')) in ('2', '3') else 'LUCRO_PRESUMIDO')
    ).upper()
    if 'MEI' in regime:
        regime_canon = 'MEI'
    elif 'SIMPLES' in regime:
        regime_canon = 'SIMPLES_NACIONAL'
    elif 'REAL' in regime:
        regime_canon = 'LUCRO_REAL'
    elif 'PRESUMIDO' in regime:
        regime_canon = 'LUCRO_PRESUMIDO'
    else:
        regime_canon = 'SIMPLES_NACIONAL'

    val_serv = max(ZERO, _dec(valor_servicos))
    desc_cond = max(ZERO, _dec(desconto_condicionado))
    desc_incond = max(ZERO, _dec(desconto_incondicionado))
    val_ded = max(ZERO, _dec(deducoes))

    base_calc = max(ZERO, (val_serv - val_ded - desc_incond).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))

    # Alíquota ISS: explícita -> contrato -> regra -> empresa/config -> 0.00
    aliq_default = (
        getattr(contrato, 'aliquota_iss_padrao', None)
        if contrato and getattr(contrato, 'aliquota_iss_padrao', None) is not None
        else (regra.aliquota_iss if regra else None)
    )
    if aliq_default is None:
        aliq_default = getattr(cfg_emp, 'iss_informativo', None) or cfg_nfse.get('aliquota_iss') or '0.00'
    aliq_iss = max(Decimal('0.0000'), _dec(aliquota_iss if aliquota_iss not in (None, '') else aliq_default, '0.0000', '0.0001'))
    if regime_canon == 'MEI' and aliquota_iss in (None, ''):
        aliq_iss = Decimal('0.0000')

    iss_ret = (
        bool(iss_retido)
        if iss_retido is not None
        else bool(
            (contrato and getattr(contrato, 'reter_iss', False))
            or (cliente and getattr(cliente, 'reter_iss_padrao', False))
            or (cliente and getattr(cliente, 'orgao_publico', False) and (regra.reter_iss_orgao_publico if regra else False))
            or (regra and regra.iss_retido_padrao)
            or str(cfg_nfse.get('retencao_iss', '1')) == '2'
        )
    )
    if regime_canon == 'MEI' and iss_retido is None:
        iss_ret = False

    iss_apurado = (base_calc * (aliq_iss / Decimal('100'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    val_iss_retido = iss_apurado if iss_ret else ZERO

    ret_ctr = (getattr(contrato, 'retencoes_padrao', None) or {}) if contrato else {}
    pode_ret_federal_padrao = regime_canon in ('LUCRO_PRESUMIDO', 'LUCRO_REAL') or bool(cliente and getattr(cliente, 'orgao_publico', False))

    def _calc_fed(manual_val, flag_ret, aliq_in, aliq_regra, key_ctr, flag_cli, min_val=ZERO):
        if manual_val not in (None, ''):
            return max(ZERO, _dec(manual_val))
        ativo = flag_ret
        if ativo is None:
            ativo = bool(ret_ctr.get(key_ctr)) or bool(flag_cli) or (pode_ret_federal_padrao and _dec(aliq_regra or 0) > 0)
        if not ativo:
            return ZERO
        rate = _dec(aliq_in if aliq_in not in (None, '') else (ret_ctr.get(f'aliquota_{key_ctr}') or aliq_regra or 0), '0.0000', '0.0001')
        val = (base_calc * (rate / Decimal('100'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if min_val > ZERO and val < min_val:
            return ZERO
        return val

    min_irrf = regra.valor_minimo_irrf if regra else Decimal('10.00')
    min_csrf = regra.valor_minimo_csrf if regra else Decimal('10.00')

    val_irrf = _calc_fed(valor_irrf_manual, reter_irrf, aliquota_irrf, regra.aliquota_irrf if regra else ZERO, 'irrf', getattr(cliente, 'reter_irrf_padrao', False) if cliente else False, min_irrf)
    val_inss = _calc_fed(valor_inss_manual, reter_inss, aliquota_inss, regra.aliquota_inss if regra else ZERO, 'inss', getattr(cliente, 'reter_inss_padrao', False) if cliente else False, ZERO)

    flag_csrf_cli = getattr(cliente, 'reter_pis_cofins_csll_padrao', False) if cliente else False
    raw_pis = _calc_fed(valor_pis_manual, reter_pis, aliquota_pis, regra.aliquota_pis if regra else ZERO, 'pis', flag_csrf_cli, ZERO)
    raw_cofins = _calc_fed(valor_cofins_manual, reter_cofins, aliquota_cofins, regra.aliquota_cofins if regra else ZERO, 'cofins', flag_csrf_cli, ZERO)
    raw_csll = _calc_fed(valor_csll_manual, reter_csll, aliquota_csll, regra.aliquota_csll if regra else ZERO, 'csll', flag_csrf_cli, ZERO)
    csrf_manuais = any(v not in (None, '') for v in (valor_pis_manual, valor_cofins_manual, valor_csll_manual))
    if not csrf_manuais and min_csrf > ZERO and (raw_pis + raw_cofins + raw_csll) < min_csrf:
        val_pis = val_cofins = val_csll = ZERO
    else:
        val_pis, val_cofins, val_csll = raw_pis, raw_cofins, raw_csll

    usar_ibscbs = bool(aplicar_ibscbs) if aplicar_ibscbs is not None else (regra.aplicar_ibscbs_reforma if regra else True)
    if regime_canon == 'MEI' and aplicar_ibscbs is None:
        usar_ibscbs = False
    aliq_ibs = _dec(aliquota_ibs if aliquota_ibs not in (None, '') else (regra.aliquota_ibs if regra else '0.1000'), '0.1000', '0.0001')
    aliq_cbs = _dec(aliquota_cbs if aliquota_cbs not in (None, '') else (regra.aliquota_cbs if regra else '0.9000'), '0.9000', '0.0001')
    val_ibs = (base_calc * (aliq_ibs / Decimal('100'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) if usar_ibscbs else ZERO
    val_cbs = (base_calc * (aliq_cbs / Decimal('100'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) if usar_ibscbs else ZERO
    cst_eff = (cst_ibscbs or (regra.cst_ibscbs if regra else '') or '000').strip()
    cclass_eff = (classificacao_tributaria or (regra.classificacao_tributaria if regra else '') or '000001').strip()

    total_retencoes = (val_iss_retido + val_irrf + val_inss + val_pis + val_cofins + val_csll).quantize(Decimal('0.01'))
    valor_liquido = max(ZERO, (val_serv - desc_incond - total_retencoes).quantize(Decimal('0.01')))

    rtc_params = {
        'CST': cst_eff,
        'cClassTrib': cclass_eff,
        'pIBSUF': f'{aliq_ibs:.4f}',
        'pCBS': f'{aliq_cbs:.4f}',
    } if usar_ibscbs else {}
    nota_json_rtc = gerar_nota_json_rtc(
        [{
            'nItem': '1',
            'descricao': (descricao or 'Prestação de Serviços')[:200],
            'valor_base': str(base_calc),
            **({'rtc': rtc_params} if rtc_params else {}),
        }],
        numero='',
        chave='',
        modelo='NFSE',
        serie='1',
        regime_transicao='2026_TESTE' if usar_ibscbs else None,
        default_params=rtc_params or None,
    ) if usar_ibscbs else {}

    return {
        'regime_tributario': regime_canon,
        'valor_servicos': val_serv,
        'desconto_condicionado': desc_cond,
        'desconto_incondicionado': desc_incond,
        'deducoes': val_ded,
        'base_calculo': base_calc,
        'aliquota_iss': aliq_iss,
        'iss_apurado': iss_apurado,
        'iss_retido': iss_ret,
        'valor_iss_retido': val_iss_retido,
        'valor_irrf': val_irrf,
        'valor_inss': val_inss,
        'valor_pis': val_pis,
        'valor_cofins': val_cofins,
        'valor_csll': val_csll,
        'aplicar_ibscbs': usar_ibscbs,
        'aliquota_ibs': aliq_ibs,
        'aliquota_cbs': aliq_cbs,
        'valor_ibs': val_ibs,
        'valor_cbs': val_cbs,
        'cst_ibscbs': cst_eff,
        'classificacao_tributaria': cclass_eff,
        'total_retencoes': total_retencoes,
        'valor_liquido': valor_liquido,
        'nota_json_rtc': nota_json_rtc,
    }
