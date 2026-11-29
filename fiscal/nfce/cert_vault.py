"""Cofre criptografado multi-tenant para Certificados Digitais A1 (.pfx / .p12).

Garante persistência 100% resiliente a deploys em containers efêmeros (Fly.io)
usando criptografia autenticada Fernet (AES-128-CBC + HMAC-SHA256) com chave
derivada exclusivamente por organização via PBKDF2-HMAC-SHA256, além de unificar
o estado entre Cadastro Inicial, Configuração Fiscal e Comprovante NFC-e do PDV.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone as dt_tz
from typing import Any

from cryptography import x509
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    pkcs12,
)
from cryptography.x509.oid import NameOID
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone


def _derive_tenant_fernet(org) -> Fernet:
    org_uid = str(getattr(org, 'public_id', '') or getattr(org, 'pk', 'default'))
    salt = f'vertyx-a1-vault-v1:{org_uid}'.encode('utf-8')
    raw_key = hashlib.pbkdf2_hmac(
        'sha256',
        settings.SECRET_KEY.encode('utf-8'),
        salt,
        100_000,
        dklen=32,
    )
    return Fernet(base64.urlsafe_b64encode(raw_key))


def _cert_dir() -> str:
    path = os.path.join(settings.BASE_DIR, 'private', 'certificates')
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
    except OSError:
        pass
    return path


def _write_private_file(path: str, data: bytes) -> None:
    try:
        with open(path, 'wb') as fh:
            fh.write(data)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except OSError:
        pass


def _extract_cert_metadata(cert: x509.Certificate, org) -> dict[str, str]:
    cnpj_extraido = ''
    try:
        from fiscal.nfce.certificates import cnpj_certificado
        cnpj_extraido = cnpj_certificado(cert) or ''
    except Exception:
        subject_str = cert.subject.rfc4514_string()
        m_cnpj = re.search(r'\b(\d{14})\b', subject_str)
        if m_cnpj:
            cnpj_extraido = m_cnpj.group(1)

    titular = ''
    for oid in (NameOID.COMMON_NAME, NameOID.ORGANIZATION_NAME):
        for attr in cert.subject:
            if attr.oid == oid and attr.value:
                titular = str(attr.value)
                break
        if titular:
            break
    if not titular and org:
        titular = getattr(org, 'razao_social', '') or getattr(org, 'nome_fantasia', '') or 'Empresa'

    emissor = ''
    for attr in cert.issuer:
        if attr.oid == NameOID.COMMON_NAME and attr.value:
            emissor = str(attr.value)
            break
    if not emissor:
        emissor = 'Autoridade Certificadora ICP-Brasil'

    der_bytes = cert.public_bytes(Encoding.DER)
    sha256_fp = hashlib.sha256(der_bytes).hexdigest()

    return {
        'titular': titular,
        'cnpj': cnpj_extraido or (getattr(org, 'cnpj', '') if org else ''),
        'emissor': emissor,
        'valido_de': cert.not_valid_before_utc.strftime('%d/%m/%Y'),
        'valido_ate': cert.not_valid_after_utc.strftime('%d/%m/%Y'),
        'fingerprint_sha256': sha256_fp,
        'serial_number': str(cert.serial_number),
    }


def persist_certificate_bundle(
    org,
    empresa,
    cert: x509.Certificate,
    private_key,
    additional_certs=None,
    *,
    filename: str = 'certificado.pfx',
    ambiente: str = 'PRODUCAO',
    emissor_override: str | None = None,
) -> dict[str, Any]:
    """Salva o par X.509 + chave privada criptografado no banco e sincroniza todas as visões."""
    from operacao.fiscal_models import ConfiguracaoFiscal, CredencialFiscal, VinculoCredencialFiscal

    if not org or not empresa:
        raise ValidationError('Organização ativa não identificada para vincular o certificado.')

    meta = _extract_cert_metadata(cert, org)
    if emissor_override:
        meta['emissor'] = emissor_override

    cert_pem = cert.public_bytes(Encoding.PEM).decode('ascii')
    key_pem = (
        private_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode('ascii')
        if private_key is not None
        else ''
    )
    chain_pems = [
        c.public_bytes(Encoding.PEM).decode('ascii')
        for c in (additional_certs or [])
        if c is not None
    ]

    fernet = _derive_tenant_fernet(org)
    vault_payload = json.dumps({
        'cert_pem': cert_pem,
        'key_pem': key_pem,
        'chain_pems': chain_pems,
        'sha256': meta['fingerprint_sha256'],
    }).encode('utf-8')
    encrypted_blob = fernet.encrypt(vault_payload).decode('ascii')

    # Materializa cópia efêmera local com permissão restrita 0600
    cdir = _cert_dir()
    cert_pem_path = os.path.join(cdir, f'cert_org_{org.pk}.pem')
    key_pem_path = os.path.join(cdir, f'key_org_{org.pk}.pem')
    _write_private_file(cert_pem_path, cert_pem.encode('ascii'))
    if key_pem:
        _write_private_file(key_pem_path, key_pem.encode('ascii'))

    ref_cofre = f'cofre://{uuid.uuid4()}'
    amb_cred = 'HOMOLOGACAO' if str(ambiente).upper() in ('SANDBOX', 'HOMOLOGACAO') else 'PRODUCAO'

    for prev in CredencialFiscal.objects.filter(organization=org, ativa=True):
        prev.ativa = False
        prev._service_write = True
        prev.save()

    cred = CredencialFiscal(
        organization=org,
        referencia=ref_cofre,
        mecanismo='REFERENCIA',
        ambiente=amb_cred,
        expira_em=cert.not_valid_after_utc,
        ativa=True,
        versao=1,
    )
    cred._service_write = True
    cred.save()

    for cfg in ConfiguracaoFiscal.objects.filter(estabelecimento__organization=org, ambiente=amb_cred):
        if not VinculoCredencialFiscal.objects.filter(configuracao=cfg, credencial=cred).exists():
            vinculo = VinculoCredencialFiscal(configuracao=cfg, credencial=cred)
            vinculo._service_write = True
            vinculo.save()

    now_str = timezone.localtime(timezone.now()).strftime('%d/%m/%Y %H:%M')
    now_utc = datetime.now(dt_tz.utc)
    expirado = cert.not_valid_after_utc < now_utc
    status_label = (
        f"Certificado A1 expirado em {meta['valido_ate']}"
        if expirado
        else f"Certificado A1 válido até {meta['valido_ate']}"
    )

    cert_a1_dict = {
        'ativo': not expirado,
        'nome_arquivo': filename,
        'titular': meta['titular'],
        'cnpj': meta['cnpj'],
        'valido_de': meta['valido_de'],
        'valido_ate': meta['valido_ate'],
        'emissor': meta['emissor'],
        'fingerprint_sha256': meta['fingerprint_sha256'],
        'serial_number': meta['serial_number'],
        'referencia_cofre': ref_cofre,
        'ambiente': amb_cred,
        'cadastrado_em': now_str,
    }
    nfce_cert_dict = {
        'filename': filename,
        'cert_pem': cert_pem_path,
        'key_pem': key_pem_path if key_pem else None,
        'valido_de': meta['valido_de'],
        'valido_ate': meta['valido_ate'],
        'subject': meta['titular'],
        'titular': meta['titular'],
        'cnpj': meta['cnpj'],
        'emissor': meta['emissor'],
        'status': status_label,
        'referencia_cofre': ref_cofre,
        'atualizado_em': now_str,
    }

    ret = dict(empresa.retencoes_informativas) if isinstance(empresa.retencoes_informativas, dict) else {}
    ret['certificado_a1'] = cert_a1_dict
    ret['_vault_a1_enc'] = encrypted_blob
    nfce_section = dict(ret.get('nfce') or ret.get('nfce_config') or {})
    nfce_section['certificado'] = nfce_cert_dict
    ret['nfce'] = nfce_section
    ret['nfce_config'] = dict(nfce_section)

    empresa.retencoes_informativas = ret
    empresa.save(update_fields=['retencoes_informativas'])

    if meta['cnpj'] and not getattr(org, 'cnpj', ''):
        try:
            org.cnpj = meta['cnpj']
            org.save(update_fields=['cnpj'])
        except Exception:
            pass

    return {
        **cert_a1_dict,
        'status': status_label,
        'expirado': expirado,
        'valido_ate_dt': cert.not_valid_after_utc,
    }


def store_certificate_a1(
    org,
    empresa,
    pfx_bytes: bytes,
    password: str = '',
    *,
    filename: str = 'certificado.pfx',
    ambiente: str = 'PRODUCAO',
) -> dict[str, Any]:
    """Valida arquivo PKCS#12 (.pfx / .p12) com sua senha e armazena no cofre multi-tenant."""
    if not pfx_bytes:
        raise ValidationError('Selecione um arquivo de certificado digital A1 (.pfx ou .p12).')

    password_bytes = password.encode('utf-8') if password else None
    try:
        private_key, cert, additional_certs = pkcs12.load_key_and_certificates(pfx_bytes, password_bytes)
    except Exception as exc:
        raise ValidationError(
            'Senha do certificado digital inválida ou arquivo .pfx / .p12 corrompido. '
            'Confira a senha exata do certificado A1 e tente novamente.'
        ) from exc

    if cert is None or private_key is None:
        raise ValidationError('O arquivo enviado não contém um par válido de Certificado X.509 e Chave Privada A1.')

    return persist_certificate_bundle(
        org,
        empresa,
        cert,
        private_key,
        additional_certs,
        filename=filename or 'certificado.pfx',
        ambiente=ambiente,
    )


def remove_certificate_a1(org, empresa) -> None:
    """Remove o certificado de todas as visões e desativa credenciais fiscais da organização."""
    from operacao.fiscal_models import CredencialFiscal

    if empresa and isinstance(empresa.retencoes_informativas, dict):
        ret = dict(empresa.retencoes_informativas)
        ret.pop('certificado_a1', None)
        ret.pop('_vault_a1_enc', None)
        for key in ('nfce', 'nfce_config'):
            if isinstance(ret.get(key), dict):
                sec = dict(ret[key])
                sec.pop('certificado', None)
                ret[key] = sec
        empresa.retencoes_informativas = ret
        empresa.save(update_fields=['retencoes_informativas'])

    if org:
        for prev in CredencialFiscal.objects.filter(organization=org, ativa=True):
            prev.ativa = False
            prev._service_write = True
            prev.save()

        cdir = _cert_dir()
        for prefix in ('cert_org_', 'key_org_'):
            for ext in ('.pfx', '.pem'):
                fpath = os.path.join(cdir, f'{prefix}{org.pk}{ext}')
                try:
                    if os.path.exists(fpath):
                        os.remove(fpath)
                except OSError:
                    pass


def load_tenant_certificate_and_key(org, empresa=None):
    """Carrega e descriptografa (cert, private_key) do cofre persistente no banco."""
    from platform_core.models import ConfiguracaoEmpresa

    if not org:
        return None, None
    if empresa is None:
        empresa = ConfiguracaoEmpresa.objects.filter(organization=org).first()
    ret = empresa.retencoes_informativas if empresa and isinstance(empresa.retencoes_informativas, dict) else {}
    enc = ret.get('_vault_a1_enc')
    if not enc:
        return None, None

    try:
        fernet = _derive_tenant_fernet(org)
        payload = json.loads(fernet.decrypt(enc.encode('ascii')).decode('utf-8'))
        cert = x509.load_pem_x509_certificate(payload['cert_pem'].encode('ascii'))
        key = (
            serialization.load_pem_private_key(payload['key_pem'].encode('ascii'), password=None)
            if payload.get('key_pem')
            else None
        )
        # Re-hidrata PEMs locais caso o container tenha sido recriado após deploy
        cdir = _cert_dir()
        cert_pem_path = os.path.join(cdir, f'cert_org_{org.pk}.pem')
        key_pem_path = os.path.join(cdir, f'key_org_{org.pk}.pem')
        if not os.path.exists(cert_pem_path):
            _write_private_file(cert_pem_path, payload['cert_pem'].encode('ascii'))
        if key and not os.path.exists(key_pem_path):
            _write_private_file(key_pem_path, payload['key_pem'].encode('ascii'))
        return cert, key
    except (InvalidToken, ValueError, KeyError, TypeError):
        return None, None


def _parse_br_date(date_str: str):
    if not date_str:
        return None
    try:
        return datetime.strptime(str(date_str).strip()[:10], '%d/%m/%Y').date()
    except ValueError:
        return None


def resolve_certificate_status(org, empresa=None) -> dict[str, Any]:
    """Fonte única de verdade para status do Certificado Digital A1 em todo o ERP e PDV."""
    from operacao.fiscal_models import CredencialFiscal
    from platform_core.models import ConfiguracaoEmpresa

    empty = {
        'ativo': False,
        'tem_certificado': False,
        'tem_chave_cofre': False,
        'expirado': False,
        'status': '',
        'titular': '',
        'subject': '',
        'cnpj': '',
        'emissor': '',
        'nome_arquivo': '',
        'filename': '',
        'valido_de': '',
        'valido_ate': '',
        'referencia_cofre': '',
        'cadastrado_em': '',
    }
    if not org:
        return empty

    if empresa is None:
        empresa = ConfiguracaoEmpresa.objects.filter(organization=org).first()

    ret = empresa.retencoes_informativas if empresa and isinstance(empresa.retencoes_informativas, dict) else {}
    cert_a1 = ret.get('certificado_a1') if isinstance(ret.get('certificado_a1'), dict) else {}
    nfce_sec = ret.get('nfce') or ret.get('nfce_config') or {}
    nfce_cert = nfce_sec.get('certificado') if isinstance(nfce_sec, dict) and isinstance(nfce_sec.get('certificado'), dict) else {}

    cred = CredencialFiscal.objects.filter(organization=org, ativa=True).order_by('-id').first()

    if not cert_a1 and not nfce_cert and not cred:
        return empty

    titular = (
        cert_a1.get('titular')
        or nfce_cert.get('titular')
        or nfce_cert.get('subject')
        or getattr(org, 'razao_social', '')
        or getattr(org, 'nome_fantasia', '')
        or ''
    )
    cnpj = cert_a1.get('cnpj') or nfce_cert.get('cnpj') or getattr(org, 'cnpj', '') or ''
    emissor = cert_a1.get('emissor') or nfce_cert.get('emissor') or ('ICP-Brasil' if cred else '')
    filename = cert_a1.get('nome_arquivo') or nfce_cert.get('filename') or 'certificado_a1.pfx'
    valido_de = cert_a1.get('valido_de') or nfce_cert.get('valido_de') or ''
    valido_ate = (
        cert_a1.get('valido_ate')
        or nfce_cert.get('valido_ate')
        or (cred.expira_em.strftime('%d/%m/%Y') if cred and cred.expira_em else '')
    )
    ref_cofre = (
        (cred.referencia if cred else '')
        or cert_a1.get('referencia_cofre')
        or nfce_cert.get('referencia_cofre')
        or ''
    )
    cadastrado_em = cert_a1.get('cadastrado_em') or nfce_cert.get('atualizado_em') or ''

    exp_date = _parse_br_date(valido_ate)
    today = timezone.localdate()
    expirado = bool(exp_date and exp_date < today)
    if not expirado and cred and cred.expira_em and cred.expira_em < timezone.now():
        expirado = True

    ativo_flag = cert_a1.get('ativo', True) if cert_a1 else bool(nfce_cert.get('valido_ate') or nfce_cert.get('status') or cred)
    tem_certificado = bool(ativo_flag and not expirado and (valido_ate or cred))

    # Verifica disponibilidade real da chave privada no cofre criptografado ou disco
    cert_obj, key_obj = load_tenant_certificate_and_key(org, empresa=empresa)
    disk_pem = os.path.join(_cert_dir(), f'key_org_{org.pk}.pem')
    tem_chave_cofre = bool(key_obj is not None or os.path.exists(disk_pem))

    if expirado:
        status_str = f'Certificado A1 expirado em {valido_ate}'
    elif tem_certificado:
        status_str = f'Certificado A1 válido até {valido_ate}' if valido_ate else 'Certificado A1 válido e vinculado'
    else:
        status_str = ''

    return {
        'ativo': tem_certificado,
        'tem_certificado': tem_certificado,
        'tem_chave_cofre': tem_chave_cofre,
        'expirado': expirado,
        'status': status_str,
        'titular': titular,
        'subject': titular,
        'cnpj': cnpj,
        'emissor': emissor,
        'nome_arquivo': filename,
        'filename': filename,
        'valido_de': valido_de,
        'valido_ate': valido_ate,
        'referencia_cofre': ref_cofre,
        'cadastrado_em': cadastrado_em,
        'fingerprint_sha256': cert_a1.get('fingerprint_sha256', ''),
        'serial_number': cert_a1.get('serial_number', ''),
    }
