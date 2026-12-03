"""Consultas automáticas de CNPJ (BrasilAPI / MinhaReceita / ReceitaWS) e CEP (ViaCEP / BrasilAPI)."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any

from django.core.exceptions import ValidationError

from platform_core.validators import normalize_cnpj, validate_cnpj


def _digits(value: Any) -> str:
    return re.sub(r'\D', '', str(value or ''))


def _fetch_json(url: str, *, timeout: float = 5.0) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            'User-Agent': 'VERTYX-ERP/2.0 (Fiscal-NFSe)',
            'Accept': 'application/json',
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode('utf-8', errors='replace')
    data = json.loads(raw or '{}')
    return data if isinstance(data, dict) else {}


def consultar_cep(cep: str, *, timeout: float = 5.0) -> dict[str, Any]:
    """Consulta endereço e código IBGE (7 dígitos) por CEP via ViaCEP com fallback BrasilAPI."""
    cep_clean = _digits(cep)
    if len(cep_clean) != 8:
        raise ValidationError('Informe um CEP válido com 8 dígitos.')

    erros: list[str] = []

    # 1. ViaCEP (fornece código IBGE oficial diretamente no campo `ibge`)
    try:
        data = _fetch_json(f'https://viacep.com.br/ws/{cep_clean}/json/', timeout=timeout)
        if data and not data.get('erro'):
            return {
                'cep': f'{cep_clean[:5]}-{cep_clean[5:]}',
                'logradouro': str(data.get('logradouro') or '').strip(),
                'complemento': str(data.get('complemento') or '').strip(),
                'bairro': str(data.get('bairro') or '').strip(),
                'municipio': str(data.get('localidade') or '').strip(),
                'uf': str(data.get('uf') or '').strip().upper()[:2],
                'codigo_municipio': _digits(data.get('ibge') or '').zfill(7)[:7] if data.get('ibge') else '',
                'pais': 'Brasil',
                'codigo_pais': '1058',
                'fonte': 'ViaCEP',
            }
        erros.append('CEP não encontrado no ViaCEP.')
    except Exception as exc:
        erros.append(f'ViaCEP indisponível: {exc}')

    # 2. Fallback BrasilAPI CEP v2
    try:
        data = _fetch_json(f'https://brasilapi.com.br/api/cep/v2/{cep_clean}', timeout=timeout)
        if data and data.get('city'):
            return {
                'cep': f'{cep_clean[:5]}-{cep_clean[5:]}',
                'logradouro': str(data.get('street') or '').strip(),
                'complemento': '',
                'bairro': str(data.get('neighborhood') or '').strip(),
                'municipio': str(data.get('city') or '').strip(),
                'uf': str(data.get('state') or '').strip().upper()[:2],
                'codigo_municipio': _digits(data.get('city_ibge') or '').zfill(7)[:7] if data.get('city_ibge') else '',
                'pais': 'Brasil',
                'codigo_pais': '1058',
                'fonte': 'BrasilAPI',
            }
        erros.append('CEP não localizado na BrasilAPI.')
    except Exception as exc:
        erros.append(f'BrasilAPI CEP indisponível: {exc}')

    raise ValidationError(' '.join(erros) or 'Não foi possível consultar o CEP informado.')


def consultar_cnpj(cnpj: str, *, enriquecer_cep: bool = True, timeout: float = 6.0) -> dict[str, Any]:
    """Consulta dados cadastrais públicos de PJ via BrasilAPI / MinhaReceita / ReceitaWS."""
    cnpj_clean = normalize_cnpj(cnpj)
    validate_cnpj(cnpj_clean)

    resultado: dict[str, Any] | None = None
    erros: list[str] = []

    # 1. BrasilAPI
    try:
        data = _fetch_json(f'https://brasilapi.com.br/api/cnpj/v1/{cnpj_clean}', timeout=timeout)
        if data and data.get('razao_social'):
            cep_raw = _digits(data.get('cep') or '')
            tipo_log = str(data.get('descricao_tipo_de_logradouro') or '').strip()
            log_raw = str(data.get('logradouro') or '').strip()
            logradouro = f'{tipo_log} {log_raw}'.strip() if tipo_log and log_raw and not log_raw.upper().startswith(tipo_log.upper()) else log_raw
            ibge_raw = _digits(data.get('codigo_municipio_ibge') or data.get('codigo_municipio') or '')
            resultado = {
                'cnpj': cnpj_clean,
                'razao_social': str(data.get('razao_social') or '').strip(),
                'nome_fantasia': str(data.get('nome_fantasia') or '').strip(),
                'logradouro': logradouro,
                'numero': str(data.get('numero') or 'S/N').strip(),
                'complemento': str(data.get('complemento') or '').strip(),
                'bairro': str(data.get('bairro') or '').strip(),
                'cep': f'{cep_raw[:5]}-{cep_raw[5:]}' if len(cep_raw) == 8 else cep_raw,
                'municipio': str(data.get('municipio') or '').strip(),
                'uf': str(data.get('uf') or '').strip().upper()[:2],
                'codigo_municipio': ibge_raw.zfill(7)[:7] if len(ibge_raw) >= 6 else '',
                'telefone': str(data.get('ddd_telefone_1') or '').strip(),
                'email': str(data.get('email') or '').strip(),
                'cnae_principal': str(data.get('cnae_fiscal') or '').strip(),
                'cnae_descricao': str(data.get('cnae_fiscal_descricao') or '').strip(),
                'opcao_simples': bool(data.get('opcao_pelo_simples')),
                'opcao_mei': bool(data.get('opcao_pelo_mei')),
                'situacao_cadastral': str(data.get('descricao_situacao_cadastral') or '').strip(),
                'pais': 'Brasil',
                'codigo_pais': '1058',
                'fonte': 'BrasilAPI',
            }
    except Exception as exc:
        erros.append(f'BrasilAPI: {exc}')

    # 2. MinhaReceita
    if resultado is None:
        try:
            data = _fetch_json(f'https://minhareceita.org/{cnpj_clean}', timeout=timeout)
            if data and data.get('razao_social'):
                cep_raw = _digits(data.get('cep') or '')
                ibge_raw = _digits(data.get('codigo_municipio_ibge') or '')
                resultado = {
                    'cnpj': cnpj_clean,
                    'razao_social': str(data.get('razao_social') or '').strip(),
                    'nome_fantasia': str(data.get('nome_fantasia') or '').strip(),
                    'logradouro': str(data.get('logradouro') or '').strip(),
                    'numero': str(data.get('numero') or 'S/N').strip(),
                    'complemento': str(data.get('complemento') or '').strip(),
                    'bairro': str(data.get('bairro') or '').strip(),
                    'cep': f'{cep_raw[:5]}-{cep_raw[5:]}' if len(cep_raw) == 8 else cep_raw,
                    'municipio': str(data.get('municipio') or '').strip(),
                    'uf': str(data.get('uf') or '').strip().upper()[:2],
                    'codigo_municipio': ibge_raw.zfill(7)[:7] if len(ibge_raw) >= 6 else '',
                    'telefone': str(data.get('ddd_telefone_1') or '').strip(),
                    'email': str(data.get('email') or '').strip(),
                    'cnae_principal': str(data.get('cnae_fiscal') or '').strip(),
                    'cnae_descricao': str(data.get('cnae_fiscal_descricao') or '').strip(),
                    'opcao_simples': bool(data.get('opcao_pelo_simples')),
                    'opcao_mei': bool(data.get('opcao_pelo_mei')),
                    'situacao_cadastral': str(data.get('descricao_situacao_cadastral') or '').strip(),
                    'pais': 'Brasil',
                    'codigo_pais': '1058',
                    'fonte': 'MinhaReceita',
                }
        except Exception as exc:
            erros.append(f'MinhaReceita: {exc}')

    # 3. ReceitaWS
    if resultado is None:
        try:
            data = _fetch_json(f'https://receitaws.com.br/v1/cnpj/{cnpj_clean}', timeout=timeout)
            if data and data.get('status') != 'ERROR' and data.get('nome'):
                cep_raw = _digits(data.get('cep') or '')
                atvs = data.get('atividade_principal') or []
                cnae = _digits(atvs[0].get('code', '')) if atvs and isinstance(atvs[0], dict) else ''
                cnae_desc = str(atvs[0].get('text', '')) if atvs and isinstance(atvs[0], dict) else ''
                resultado = {
                    'cnpj': cnpj_clean,
                    'razao_social': str(data.get('nome') or '').strip(),
                    'nome_fantasia': str(data.get('fantasia') or '').strip(),
                    'logradouro': str(data.get('logradouro') or '').strip(),
                    'numero': str(data.get('numero') or 'S/N').strip(),
                    'complemento': str(data.get('complemento') or '').strip(),
                    'bairro': str(data.get('bairro') or '').strip(),
                    'cep': f'{cep_raw[:5]}-{cep_raw[5:]}' if len(cep_raw) == 8 else cep_raw,
                    'municipio': str(data.get('municipio') or '').strip(),
                    'uf': str(data.get('uf') or '').strip().upper()[:2],
                    'codigo_municipio': '',
                    'telefone': str(data.get('telefone') or '').strip(),
                    'email': str(data.get('email') or '').strip(),
                    'cnae_principal': cnae,
                    'cnae_descricao': cnae_desc,
                    'opcao_simples': bool((data.get('simples') or {}).get('optante')),
                    'opcao_mei': bool((data.get('simei') or {}).get('optante')),
                    'situacao_cadastral': str(data.get('situacao') or '').strip(),
                    'pais': 'Brasil',
                    'codigo_pais': '1058',
                    'fonte': 'ReceitaWS',
                }
        except Exception as exc:
            erros.append(f'ReceitaWS: {exc}')

    if resultado is None:
        raise ValidationError(
            'Não foi possível consultar o CNPJ automaticamente (' + '; '.join(erros) + '). '
            'Você pode preencher os dados manualmente.'
        )

    if enriquecer_cep and (not resultado.get('codigo_municipio') or len(resultado['codigo_municipio']) != 7):
        cep_digits = _digits(resultado.get('cep') or '')
        if len(cep_digits) == 8:
            try:
                cep_info = consultar_cep(cep_digits, timeout=3.0)
                if cep_info.get('codigo_municipio'):
                    resultado['codigo_municipio'] = cep_info['codigo_municipio']
            except ValidationError:
                pass

    return resultado
