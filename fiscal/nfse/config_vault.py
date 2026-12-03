"""Cofre e gerenciamento multi-tenant de configurações e credenciais NFS-e (ADN + Gateways).

Mantém credenciais sensíveis (Client Secret da Nuvem Fiscal, Token Focus NFe)
criptografadas por organização via Fernet (mesmo esquema do Cofre Certificado A1),
nunca expondo segredos em templates, logs ou respostas HTTP públicas.
"""
from __future__ import annotations

import json
import os
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from cryptography.fernet import InvalidToken
from cryptography.hazmat.primitives.serialization import BestAvailableEncryption, NoEncryption, pkcs12
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone

from fiscal.nfce.cert_vault import (
    _cert_dir,
    _derive_tenant_fernet,
    load_tenant_certificate_and_key,
)


NFSE_MOTORES = (
    'NFSE_ADN',
    'NFSE_ADN_HOM',
    'NFSE_NUVEM_FISCAL',
    'NFSE_FOCUS_NFE',
    'NFSE_MUNICIPAL',
    'NFSE_RPS_CONTINGENCIA',
    'SIMULADOR',
)


def _digits(value: Any) -> str:
    return re.sub(r'\D', '', str(value or ''))


def _mask_secret(value: str) -> str:
    raw = str(value or '').strip()
    if not raw:
        return ''
    if len(raw) <= 6:
        return '*' * len(raw)
    return f'{raw[:3]}•••{raw[-3:]}'


def _normalize_aliquota(raw: Any, default: str = '5.00') -> str:
    txt = str(raw if raw is not None else default).strip().replace(',', '.').replace('%', '')
    if not txt:
        txt = default
    try:
        dec = Decimal(txt).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        dec = Decimal(default)
    if dec < Decimal('0.00') or dec > Decimal('100.00'):
        raise ValidationError('Alíquota de ISS deve estar entre 0,00% e 100,00%.')
    return f'{dec:.2f}'


def _default_opcao_simples(empresa) -> str:
    crt = str(getattr(empresa, 'crt', '') or '').strip()
    if crt in ('1', '2'):
        return '2'
    if crt == '4':
        return '3'
    return '1'


def resolve_tenant_nfse_secrets(org, empresa=None) -> dict[str, str]:
    """Descriptografa credenciais NFS-e do cofre da organização, com fallback opcional de env."""
    from platform_core.models import ConfiguracaoEmpresa

    secrets = {
        'nuvem_fiscal_client_id': '',
        'nuvem_fiscal_client_secret': '',
        'focus_nfe_token': '',
        'origem_nuvem_fiscal': 'nenhuma',
        'origem_focus_nfe': 'nenhuma',
    }
    if org:
        if empresa is None:
            empresa = ConfiguracaoEmpresa.objects.filter(organization=org).first()
        ret = empresa.retencoes_informativas if empresa and isinstance(empresa.retencoes_informativas, dict) else {}
        enc = ret.get('_vault_nfse_gw_enc')
        if enc:
            try:
                fernet = _derive_tenant_fernet(org)
                data = json.loads(fernet.decrypt(enc.encode('ascii')).decode('utf-8'))
                if isinstance(data, dict):
                    cid = str(data.get('nuvem_fiscal_client_id') or '').strip()
                    csec = str(data.get('nuvem_fiscal_client_secret') or '').strip()
                    ftok = str(data.get('focus_nfe_token') or '').strip()
                    if cid and csec:
                        secrets['nuvem_fiscal_client_id'] = cid
                        secrets['nuvem_fiscal_client_secret'] = csec
                        secrets['origem_nuvem_fiscal'] = 'cofre_tenant'
                    if ftok:
                        secrets['focus_nfe_token'] = ftok
                        secrets['origem_focus_nfe'] = 'cofre_tenant'
            except (InvalidToken, ValueError, TypeError):
                pass

    if not secrets['nuvem_fiscal_client_id'] or not secrets['nuvem_fiscal_client_secret']:
        env_id = str(getattr(settings, 'NUVEM_FISCAL_CLIENT_ID', '') or os.environ.get('NUVEM_FISCAL_CLIENT_ID', '')).strip()
        env_sec = str(getattr(settings, 'NUVEM_FISCAL_CLIENT_SECRET', '') or os.environ.get('NUVEM_FISCAL_CLIENT_SECRET', '')).strip()
        if env_id and env_sec:
            secrets['nuvem_fiscal_client_id'] = env_id
            secrets['nuvem_fiscal_client_secret'] = env_sec
            secrets['origem_nuvem_fiscal'] = 'plataforma'

    if not secrets['focus_nfe_token']:
        env_tok = str(getattr(settings, 'FOCUS_NFE_TOKEN', '') or os.environ.get('FOCUS_NFE_TOKEN', '')).strip()
        if env_tok:
            secrets['focus_nfe_token'] = env_tok
            secrets['origem_focus_nfe'] = 'plataforma'

    return secrets


def get_nfse_config(org, empresa=None, *, filial=None) -> dict[str, Any]:
    """Retorna configuração consolidada da NFS-e para o tenant (sem expor segredos)."""
    from operacao.fiscal_models import ConfiguracaoFiscal, PerfilFiscalEstabelecimento, SerieFiscal
    from platform_core.models import ConfiguracaoEmpresa, FilialEmpresa

    if not org:
        return {}
    if empresa is None:
        empresa = ConfiguracaoEmpresa.objects.filter(organization=org).first()
    if filial is None:
        filial = FilialEmpresa.objects.filter(organization=org, ativo=True).first()
    perfil = PerfilFiscalEstabelecimento.objects.filter(organization=org, estabelecimento=filial).first() if filial else None

    ret = empresa.retencoes_informativas if empresa and isinstance(empresa.retencoes_informativas, dict) else {}
    sec = ret.get('nfse') if isinstance(ret.get('nfse'), dict) else {}

    cfg_fiscal = (
        ConfiguracaoFiscal.objects.filter(organization=org, tipo='NFSE', habilitada=True)
        .order_by('-versao', '-pk')
        .first()
    )

    ambiente = str(
        sec.get('ambiente')
        or (cfg_fiscal.ambiente if cfg_fiscal else '')
        or (ret.get('nfce') or {}).get('ambiente')
        or 'HOMOLOGACAO'
    ).upper()
    if ambiente not in ('SIMULACAO', 'HOMOLOGACAO', 'PRODUCAO'):
        ambiente = 'HOMOLOGACAO'

    motor = str(sec.get('motor') or (cfg_fiscal.motor if cfg_fiscal else '') or 'NFSE_ADN').upper()
    if motor not in NFSE_MOTORES:
        motor = 'NFSE_ADN'

    serie = str(sec.get('serie_dps') or '1').strip()[:10] or '1'
    serie_obj = (
        SerieFiscal.objects.filter(
            organization=org,
            estabelecimento=filial,
            tipo='NFSE',
            ambiente=ambiente,
            serie=serie,
        ).first()
        if filial
        else None
    )
    proximo_num = serie_obj.proximo_numero if serie_obj else int(sec.get('proximo_numero_dps') or 1)

    secrets = resolve_tenant_nfse_secrets(org, empresa=empresa)

    return {
        'motor': motor,
        'ambiente': ambiente,
        'municipio_ibge': _digits(
            sec.get('municipio_ibge') or (getattr(perfil, 'municipio_ibge', '') if perfil else '')
        )[:7],
        'municipio_nome': sec.get('municipio_nome') or getattr(org, 'cidade', '') or '',
        'uf': str(sec.get('uf') or (getattr(perfil, 'uf', '') if perfil else '') or getattr(org, 'uf', '') or '').upper()[:2],
        'inscricao_municipal': (
            sec.get('inscricao_municipal')
            or (getattr(filial, 'inscricao_municipal', '') if filial else '')
            or (getattr(empresa, 'inscricao_municipal', '') if empresa else '')
            or ''
        ),
        'cnae': sec.get('cnae') or '',
        'codigo_servico_padrao': sec.get('codigo_servico_padrao') or '01.07.01',
        'codigo_tributacao_municipio': sec.get('codigo_tributacao_municipio') or '',
        'aliquota_iss': _normalize_aliquota(sec.get('aliquota_iss'), default='5.00'),
        'exigibilidade_iss': str(sec.get('exigibilidade_iss') or '1'),
        'retencao_iss': str(sec.get('retencao_iss') or '1'),
        'opcao_simples': str(sec.get('opcao_simples') or _default_opcao_simples(empresa)),
        'regime_especial': str(sec.get('regime_especial') or ''),
        'serie_dps': serie,
        'proximo_numero_dps': proximo_num,
        'natureza_operacao_nfse': sec.get('natureza_operacao_nfse') or 'Prestação de Serviços',
        'gateway_cert_sincronizado_em': sec.get('gateway_cert_sincronizado_em') or '',
        'has_nuvem_fiscal_credentials': bool(secrets['nuvem_fiscal_client_id'] and secrets['nuvem_fiscal_client_secret']),
        'has_focus_nfe_token': bool(secrets['focus_nfe_token']),
        'origem_nuvem_fiscal': secrets['origem_nuvem_fiscal'],
        'origem_focus_nfe': secrets['origem_focus_nfe'],
        'nuvem_fiscal_client_id_masked': _mask_secret(secrets['nuvem_fiscal_client_id']),
        'focus_nfe_token_masked': _mask_secret(secrets['focus_nfe_token']),
        'atualizado_em': sec.get('atualizado_em') or '',
    }


def save_nfse_config(
    org,
    empresa,
    data: dict[str, Any],
    secrets_update: dict[str, str] | None = None,
    *,
    filial=None,
) -> dict[str, Any]:
    """Persiste configurações e credenciais criptografadas de NFS-e e sincroniza modelos fiscais."""
    from operacao.fiscal_models import ConfiguracaoFiscal, PerfilFiscalEstabelecimento, SerieFiscal
    from platform_core.context import tenant_context
    from platform_core.models import ConfiguracaoEmpresa, FilialEmpresa

    if not org:
        raise ValidationError('Organização ativa é obrigatória.')

    with tenant_context(org):
        if empresa is None:
            empresa, _ = ConfiguracaoEmpresa.objects.get_or_create(organization=org)
        if filial is None:
            filial = FilialEmpresa.objects.filter(organization=org, ativo=True).first()

        motor = str(data.get('motor') or 'NFSE_ADN').strip().upper()
        if motor not in NFSE_MOTORES:
            raise ValidationError('Motor de NFS-e selecionado é inválido.')

        ambiente = str(data.get('ambiente') or 'HOMOLOGACAO').strip().upper()
        if ambiente not in ('SIMULACAO', 'HOMOLOGACAO', 'PRODUCAO'):
            ambiente = 'HOMOLOGACAO'

        if motor == 'NFSE_ADN_HOM' and ambiente != 'HOMOLOGACAO':
            motor = 'NFSE_ADN'
        if motor == 'NFSE_RPS_CONTINGENCIA' and ambiente == 'PRODUCAO':
            raise ValidationError('Contingência RPS é restrita à homologação/simulação.')

        ibge = _digits(data.get('municipio_ibge'))[:7]
        if ibge and len(ibge) != 7:
            raise ValidationError('Código IBGE do município deve ter exatamente 7 dígitos.')

        serie = re.sub(r'[^A-Za-z0-9_-]', '', str(data.get('serie_dps') or '1').strip())[:10] or '1'
        try:
            proximo_num = max(1, int(data.get('proximo_numero_dps') or 1))
        except (TypeError, ValueError):
            proximo_num = 1

        aliquota_iss = _normalize_aliquota(data.get('aliquota_iss'), default='5.00')
        im = str(data.get('inscricao_municipal') or '').strip()[:30]
        uf = re.sub(r'[^A-Za-z]', '', str(data.get('uf') or getattr(org, 'uf', '') or '').upper())[:2]

        ret = dict(empresa.retencoes_informativas) if isinstance(empresa.retencoes_informativas, dict) else {}
        prev_sec = dict(ret.get('nfse')) if isinstance(ret.get('nfse'), dict) else {}

        new_sec = {
            'motor': motor,
            'ambiente': ambiente,
            'municipio_ibge': ibge or prev_sec.get('municipio_ibge', ''),
            'municipio_nome': str(data.get('municipio_nome') or getattr(org, 'cidade', '') or '').strip()[:100],
            'uf': uf,
            'inscricao_municipal': im,
            'cnae': _digits(data.get('cnae'))[:10],
            'codigo_servico_padrao': str(data.get('codigo_servico_padrao') or '01.07.01').strip()[:30] or '01.07.01',
            'codigo_tributacao_municipio': str(data.get('codigo_tributacao_municipio') or '').strip()[:40],
            'aliquota_iss': aliquota_iss,
            'exigibilidade_iss': str(data.get('exigibilidade_iss') or '1')[:1] or '1',
            'retencao_iss': str(data.get('retencao_iss') or '1')[:1] or '1',
            'opcao_simples': str(data.get('opcao_simples') or _default_opcao_simples(empresa))[:1] or '2',
            'regime_especial': str(data.get('regime_especial') or '')[:2],
            'serie_dps': serie,
            'proximo_numero_dps': proximo_num,
            'natureza_operacao_nfse': str(data.get('natureza_operacao_nfse') or 'Prestação de Serviços').strip()[:150],
            'gateway_cert_sincronizado_em': data.get('gateway_cert_sincronizado_em') or prev_sec.get('gateway_cert_sincronizado_em', ''),
            'atualizado_em': timezone.localtime(timezone.now()).strftime('%d/%m/%Y %H:%M'),
        }
        ret['nfse'] = new_sec

        # Atualiza segredos no cofre somente se informados (preserva credenciais já salvas quando em branco)
        if secrets_update:
            existing_vault: dict[str, str] = {}
            enc_prev = ret.get('_vault_nfse_gw_enc')
            if enc_prev:
                try:
                    existing_vault = json.loads(_derive_tenant_fernet(org).decrypt(enc_prev.encode('ascii')).decode('utf-8'))
                except (InvalidToken, ValueError, TypeError):
                    existing_vault = {}
            for key in ('nuvem_fiscal_client_id', 'nuvem_fiscal_client_secret', 'focus_nfe_token'):
                if secrets_update.get(key) is not None and str(secrets_update[key]).strip():
                    existing_vault[key] = str(secrets_update[key]).strip()
            if secrets_update.get('limpar_credenciais_gateway'):
                existing_vault = {}
            if existing_vault:
                ret['_vault_nfse_gw_enc'] = _derive_tenant_fernet(org).encrypt(
                    json.dumps(existing_vault).encode('utf-8')
                ).decode('ascii')
            else:
                ret.pop('_vault_nfse_gw_enc', None)

        empresa.retencoes_informativas = ret
        if im and empresa.inscricao_municipal != im:
            empresa.inscricao_municipal = im
            empresa.save(update_fields=['retencoes_informativas', 'inscricao_municipal'])
        else:
            empresa.save(update_fields=['retencoes_informativas'])

        if filial:
            if im and filial.inscricao_municipal != im:
                filial.inscricao_municipal = im
                filial.save(update_fields=['inscricao_municipal'])

            if len(new_sec['municipio_ibge']) == 7 and len(uf) == 2:
                perfil = PerfilFiscalEstabelecimento.objects.filter(organization=org, estabelecimento=filial).first()
                if perfil:
                    perfil.municipio_ibge = new_sec['municipio_ibge']
                    perfil.uf = uf
                    perfil._service_write = True
                    perfil.save()
                else:
                    p_new = PerfilFiscalEstabelecimento(
                        organization=org,
                        estabelecimento=filial,
                        municipio_ibge=new_sec['municipio_ibge'],
                        uf=uf,
                    )
                    p_new._service_write = True
                    p_new.save()

            s_obj = SerieFiscal.objects.filter(
                organization=org,
                estabelecimento=filial,
                tipo='NFSE',
                ambiente=ambiente,
                serie=serie,
            ).first()
            if s_obj is None:
                s_obj = SerieFiscal(
                    organization=org,
                    estabelecimento=filial,
                    tipo='NFSE',
                    ambiente=ambiente,
                    serie=serie,
                    proximo_numero=proximo_num,
                )
                s_obj._service_write = True
                s_obj.save()
            elif s_obj.proximo_numero != proximo_num:
                s_obj.proximo_numero = proximo_num
                s_obj._service_write = True
                s_obj.save()

            # Garante ConfiguracaoFiscal versionada sem tocar em registros de preparação documental NFC-e
            cfg = (
                ConfiguracaoFiscal.objects.filter(
                    organization=org,
                    estabelecimento=filial,
                    tipo='NFSE',
                    ambiente=ambiente,
                )
                .order_by('-versao')
                .first()
            )
            if cfg is None:
                cfg = ConfiguracaoFiscal(
                    organization=org,
                    estabelecimento=filial,
                    tipo='NFSE',
                    ambiente=ambiente,
                    versao=1,
                    motor=motor,
                    habilitada=True,
                )
                cfg._service_write = True
                cfg.save()
            elif cfg.motor != motor or not cfg.habilitada:
                cfg.motor = motor
                cfg.habilitada = True
                cfg._service_write = True
                cfg.save()

        return get_nfse_config(org, empresa=empresa, filial=filial)


def get_tenant_mtls_pem_paths(org, empresa=None) -> tuple[Any, Any, str | None, str | None]:
    """Obtém (cert, key, cert_pem_path, key_pem_path) re-hidratando o cofre A1 se necessário."""
    if not org:
        return None, None, None, None
    cert, key = load_tenant_certificate_and_key(org, empresa=empresa)
    if not cert or not key:
        return cert, key, None, None
    cdir = _cert_dir()
    cert_path = os.path.join(cdir, f'cert_org_{org.pk}.pem')
    key_path = os.path.join(cdir, f'key_org_{org.pk}.pem')
    if os.path.exists(cert_path) and os.path.exists(key_path):
        return cert, key, cert_path, key_path
    return cert, key, None, None


def build_tenant_pfx_bytes(org, empresa=None, export_password: str = '') -> bytes | None:
    """Reconstrói um PKCS#12 (.pfx) em memória a partir do cofre A1 para envio seguro ao gateway."""
    cert, key = load_tenant_certificate_and_key(org, empresa=empresa)
    if not cert or not key:
        return None
    enc = (
        BestAvailableEncryption(export_password.encode('utf-8'))
        if export_password
        else NoEncryption()
    )
    return pkcs12.serialize_key_and_certificates(
        name=b'vertyx-a1',
        key=key,
        cert=cert,
        cas=None,
        encryption_algorithm=enc,
    )
