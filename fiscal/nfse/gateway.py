"""Adaptadores HTTP REST para Gateways Universais de NFS-e (Nuvem Fiscal v2 e Focus NFe v2).

Permitem emissão, consulta, download de PDF/XML e cancelamento em TODOS os municípios
brasileiros (Padrão Nacional ADN ou provedores municipais ABRASF/Ginfes/WebISS/Betha/ISSNet)
com isolamento estrito multi-tenant por credencial e certificado A1.
"""
from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError

from fiscal.nfse.utils import digits, format_lc116_codigo


NUVEM_AUTH_URL = 'https://auth.nuvemfiscal.com.br/oauth/token'
NUVEM_API_HOM = 'https://api.sandbox.nuvemfiscal.com.br'
NUVEM_API_PROD = 'https://api.nuvemfiscal.com.br'

FOCUS_API_HOM = 'https://homologacao.focusnfe.com.br'
FOCUS_API_PROD = 'https://api.focusnfe.com.br'

_OAUTH_CACHE_LOCK = threading.Lock()
_OAUTH_TOKEN_CACHE: dict[str, tuple[str, float]] = {}


@dataclass
class RespostaGatewayNFSe:
    sucesso: bool
    status_http: int
    status_fiscal: str = ''  # AUTORIZADA | PROCESSANDO | REJEITADA | CANCELADA
    id_externo: str = ''
    chave_acesso: str = ''
    numero_nfse: str = ''
    codigo_verificacao: str = ''
    protocolo: str = ''
    mensagem: str = ''
    xml_bytes: bytes = b''
    pdf_bytes: bytes = b''
    erros: list[str] = field(default_factory=list)
    dados_brutos: dict[str, Any] = field(default_factory=dict)


def _http_call(
    url: str,
    *,
    method: str = 'GET',
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: int = 30,
) -> tuple[int, bytes]:
    req_headers = {'User-Agent': 'VERTYX-ERP/2.0', **(headers or {})}
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.getcode(), resp.read()


def _parse_gateway_errors(raw_text: str) -> list[str]:
    try:
        data = json.loads(raw_text)
    except Exception:
        return [raw_text or 'Erro HTTP sem corpo JSON']

    msgs: list[str] = []
    if isinstance(data, dict):
        if isinstance(data.get('error'), dict):
            err_obj = data['error']
            if err_obj.get('message'):
                msgs.append(str(err_obj['message']))
            for sub in err_obj.get('errors') or []:
                if isinstance(sub, dict):
                    msgs.append(str(sub.get('message') or sub.get('codigo') or sub))
                elif sub:
                    msgs.append(str(sub))
        for key in ('erros', 'mensagens', 'errors'):
            seq = data.get(key)
            if isinstance(seq, list):
                for item in seq:
                    if isinstance(item, dict):
                        txt = item.get('mensagem') or item.get('message') or item.get('descricao') or str(item)
                        cod = item.get('codigo') or ''
                        msgs.append(f'[{cod}] {txt}'.strip() if cod else str(txt))
                    elif item:
                        msgs.append(str(item))
        for key in ('mensagem', 'message', 'mensagem_sefaz', 'error_description'):
            if data.get(key) and str(data[key]) not in msgs:
                msgs.append(str(data[key]))
    return msgs or [raw_text[:300]]


class ClienteNuvemFiscal:
    """Cliente OAuth2 REST para a API Nuvem Fiscal v2 (`/nfse/dps`, `/empresas`, `/nfse/{id}`)."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        ambiente: str = 'HOMOLOGACAO',
        timeout: int = 30,
    ):
        self.client_id = str(client_id or '').strip()
        self.client_secret = str(client_secret or '').strip()
        self.ambiente = 'PRODUCAO' if str(ambiente or '').upper() == 'PRODUCAO' else 'HOMOLOGACAO'
        self.base_url = NUVEM_API_PROD if self.ambiente == 'PRODUCAO' else NUVEM_API_HOM
        self.timeout = timeout

    def _obter_token(self) -> str:
        if not self.client_id or not self.client_secret:
            raise ValidationError(
                'Credenciais da Nuvem Fiscal (Client ID e Client Secret) não configuradas. '
                'Informe em Fiscal -> Configuração -> Gateway NFS-e.'
            )
        cache_key = hashlib.sha256(f'{self.client_id}:{self.client_secret}'.encode()).hexdigest()
        now = time.monotonic()
        with _OAUTH_CACHE_LOCK:
            cached = _OAUTH_TOKEN_CACHE.get(cache_key)
            if cached and cached[1] > now + 60:
                return cached[0]

        form_data = urllib.parse.urlencode({
            'grant_type': 'client_credentials',
            'client_id': self.client_id,
            'client_secret': self.client_secret,
            'scope': 'empresa nfse',
        }).encode('utf-8')
        try:
            _, raw = _http_call(
                NUVEM_AUTH_URL,
                method='POST',
                headers={'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json'},
                body=form_data,
                timeout=self.timeout,
            )
            dados = json.loads(raw.decode('utf-8'))
            token = str(dados.get('access_token') or '')
            expires_in = float(dados.get('expires_in') or 3600)
            if not token:
                raise ValidationError('Token OAuth2 vazio retornado pela Nuvem Fiscal.')
            with _OAUTH_CACHE_LOCK:
                _OAUTH_TOKEN_CACHE[cache_key] = (token, now + expires_in)
            return token
        except urllib.error.HTTPError as exc:
            body = exc.read().decode('utf-8', errors='ignore')
            raise ValidationError(f'Falha de autenticação OAuth2 Nuvem Fiscal: {"; ".join(_parse_gateway_errors(body))}')
        except Exception as exc:
            if isinstance(exc, ValidationError):
                raise
            raise ValidationError(f'Erro de conexão com autenticação Nuvem Fiscal: {exc}')

    def _request(
        self,
        path: str,
        *,
        method: str = 'GET',
        payload: dict[str, Any] | None = None,
        accept: str = 'application/json',
    ) -> tuple[int, bytes]:
        token = self._obter_token()
        url = path if path.startswith('http') else f'{self.base_url}{path}'
        headers = {'Authorization': f'Bearer {token}', 'Accept': accept}
        body = None
        if payload is not None:
            headers['Content-Type'] = 'application/json'
            body = json.dumps(payload).encode('utf-8')
        return _http_call(url, method=method, headers=headers, body=body, timeout=self.timeout)

    def garantir_empresa_e_certificado(
        self,
        *,
        cnpj: str,
        razao_social: str,
        inscricao_municipal: str = '',
        optante_simples: bool = True,
        endereco: dict[str, Any] | None = None,
        email: str = '',
        pfx_bytes: bytes | None = None,
        pfx_password: str = '',
    ) -> None:
        """Registra/atualiza a empresa prestadora e envia o A1 PFX quando disponível."""
        cnpj_clean = digits(cnpj)
        if len(cnpj_clean) != 14:
            raise ValidationError('CNPJ do prestador inválido para cadastro na Nuvem Fiscal.')

        empresa_payload: dict[str, Any] = {
            'cpf_cnpj': cnpj_clean,
            'nome_razao_social': razao_social[:150],
            'optante_simples_nacional': bool(optante_simples),
            'inscricao_municipal': inscricao_municipal or None,
            'email': email or None,
        }
        if endereco and endereco.get('codigo_municipio'):
            empresa_payload['endereco'] = endereco

        try:
            self._request(f'/empresas/{cnpj_clean}', method='GET')
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                self._request('/empresas', method='POST', payload=empresa_payload)
            else:
                raise

        if pfx_bytes:
            self._request(
                f'/empresas/{cnpj_clean}/certificado',
                method='PUT',
                payload={
                    'certificado': base64.b64encode(pfx_bytes).decode('ascii'),
                    'password': pfx_password,
                },
            )

    def montar_payload_dps(self, doc, cfg_nfse: dict[str, Any]) -> dict[str, Any]:
        """Monta payload JSON oficial de `/nfse/dps` da Nuvem Fiscal v2."""
        org = doc.organization
        estab = doc.estabelecimento
        det = doc.detalhesnfse
        cli = doc.cliente
        impostos = doc.impostos if isinstance(doc.impostos, dict) else {}

        cnpj_prest = digits(getattr(estab, 'cnpj', '') or getattr(org, 'cnpj', ''))
        mun_ibge = digits(doc.municipio or det.municipio_incidencia or det.municipio_prestacao or cfg_nfse.get('municipio_ibge') or '').zfill(7)[:7]
        mun_prest = digits(det.municipio_prestacao or mun_ibge).zfill(7)[:7]
        im = (getattr(estab, 'inscricao_municipal', '') or cfg_nfse.get('inscricao_municipal') or '').strip()
        op_simples = int(impostos.get('opcao_simples') or cfg_nfse.get('opcao_simples') or 2)
        aliquota = float(Decimal(str((det.aliquota_iss if det.aliquota_iss else None) or impostos.get('aliquota_iss') or cfg_nfse.get('aliquota_iss') or '0.00').replace(',', '.')))
        ctrib_nac, _ = format_lc116_codigo(det.codigo_tributacao_nacional or det.codigo_servico or cfg_nfse.get('codigo_servico_padrao') or '010701')
        valor_serv = float(Decimal(str((det.valor_servicos if det.valor_servicos > 0 else doc.valor) or '0.00')).quantize(Decimal('0.01')))
        ret_iss = 2 if getattr(det, 'iss_retido', False) else int(impostos.get('retencao_iss') or cfg_nfse.get('retencao_iss') or 1)
        trib_iss = int(impostos.get('exigibilidade_iss') or cfg_nfse.get('exigibilidade_iss') or 1)

        from django.utils import timezone
        dh_emi = (doc.data_emissao_informada or timezone.now()).astimezone().isoformat(timespec='seconds')
        d_comp = det.competencia.isoformat() if det.competencia else timezone.localdate().isoformat()
        toma_snap = det.tomador_snapshot or {}

        toma: dict[str, Any] = {
            'xNome': (toma_snap.get('nome_razao_social') or (getattr(cli, 'nome_razao_social', '') if cli else '') or 'Tomador')[:150],
        }
        doc_toma = digits(toma_snap.get('cpf_cnpj') or (getattr(cli, 'cpf_cnpj', '') if cli else '')) or '22333444000155'
        if len(doc_toma) == 14:
            toma['CNPJ'] = doc_toma
        elif doc_toma:
            toma['CPF'] = doc_toma.zfill(11)[:11]
        tom_email = toma_snap.get('email') or (getattr(cli, 'email_fiscal', '') or getattr(cli, 'email', '') if cli else '')
        if tom_email:
            toma['email'] = str(tom_email)[:80]
        if toma_snap.get('endereco') or (cli and getattr(cli, 'endereco', '')):
            toma['end'] = {
                'endNac': {
                    'cMun': digits(toma_snap.get('codigo_municipio') or (getattr(cli, 'codigo_municipio', '') if cli else '') or mun_ibge).zfill(7)[:7],
                    'CEP': digits(toma_snap.get('cep') or (getattr(cli, 'cep', '') if cli else '') or '00000000').zfill(8)[:8],
                },
                'xLgr': (toma_snap.get('endereco') or (getattr(cli, 'endereco', '') if cli else '') or 'Rua')[:125],
                'nro': (toma_snap.get('numero') or (getattr(cli, 'numero', '') if cli else '') or 'S/N')[:10],
                'xBairro': (toma_snap.get('bairro') or (getattr(cli, 'bairro', '') if cli else '') or 'Centro')[:60],
            }

        c_serv: dict[str, Any] = {
            'cTribNac': ctrib_nac,
            'xDescServ': (doc.descricao or cfg_nfse.get('natureza_operacao_nfse') or 'Serviços Técnicos')[:2000],
        }
        ctm = det.codigo_tributacao_municipal or cfg_nfse.get('codigo_tributacao_municipio')
        if ctm:
            c_serv['cTribMun'] = str(ctm)
        if det.codigo_nbs:
            nbs_d = digits(det.codigo_nbs)
            if nbs_d:
                c_serv['cNBS'] = nbs_d[:9]

        prest: dict[str, Any] = {
            'CNPJ': cnpj_prest,
            'regTrib': {'opSimpNac': op_simples},
        }
        if im:
            prest['IM'] = im

        serv_block: dict[str, Any] = {
            'locPrest': {'cLocPrestacao': mun_prest},
            'cServ': c_serv,
        }
        if det.informacoes_complementares:
            serv_block['infoCompl'] = {'xInfComp': det.informacoes_complementares[:2000]}

        trib_dict: dict[str, Any] = {
            'tribMun': {
                'tribISSQN': trib_iss,
                'pAliq': aliquota,
                'tpRetISSQN': ret_iss,
            }
        }
        if any(getattr(det, f, Decimal('0')) > 0 for f in ('valor_irrf', 'valor_inss', 'valor_pis', 'valor_cofins', 'valor_csll')):
            trib_fed: dict[str, Any] = {}
            if det.valor_pis > 0 or det.valor_cofins > 0:
                trib_fed['piscofins'] = {
                    'CST': '01',
                    **({'vPis': float(det.valor_pis)} if det.valor_pis > 0 else {}),
                    **({'vCofins': float(det.valor_cofins)} if det.valor_cofins > 0 else {}),
                }
            if det.valor_inss > 0:
                trib_fed['vRetCP'] = float(det.valor_inss)
            if det.valor_irrf > 0:
                trib_fed['vRetIRRF'] = float(det.valor_irrf)
            if det.valor_csll > 0:
                trib_fed['vRetCSLL'] = float(det.valor_csll)
            trib_dict['tribFed'] = trib_fed

        valores_dict: dict[str, Any] = {
            'vServPrest': {'vServ': valor_serv},
            'trib': trib_dict,
        }
        if det.desconto_incondicionado > 0 or det.desconto_condicionado > 0:
            valores_dict['vDescCondIncond'] = {
                **({'vDescIncond': float(det.desconto_incondicionado)} if det.desconto_incondicionado > 0 else {}),
                **({'vDescCond': float(det.desconto_condicionado)} if det.desconto_condicionado > 0 else {}),
            }
        if det.deducoes > 0:
            valores_dict['vDedRed'] = {'vDR': float(det.deducoes)}

        return {
            'provedor': 'padrao',
            'ambiente': 'producao' if self.ambiente == 'PRODUCAO' else 'homologacao',
            'referencia': f'VERTYX-NFSE-{doc.organization_id}-{doc.pk}-{doc.numero or doc.pk}',
            'infDPS': {
                'tpAmb': 1 if self.ambiente == 'PRODUCAO' else 2,
                'dhEmi': dh_emi,
                'dCompet': d_comp,
                'cLocEmi': mun_ibge,
                'serie': str(doc.serie or cfg_nfse.get('serie_dps') or '1'),
                'nDPS': int(digits(doc.numero) or 1),
                'prest': prest,
                'toma': toma,
                'serv': serv_block,
                'valores': valores_dict,
            },
        }

    def emitir_dps(self, payload: dict[str, Any], *, simulacao: bool = False) -> RespostaGatewayNFSe:
        if simulacao:
            ref = str(payload.get('referencia') or 'SIM')
            h = hashlib.sha256(ref.encode()).hexdigest()[:12].upper()
            return RespostaGatewayNFSe(
                sucesso=True,
                status_http=200,
                status_fiscal='AUTORIZADA',
                id_externo=f'nfs_sim_{h.lower()}',
                chave_acesso=f'NFSE-NUVEM-SIM-{h}',
                numero_nfse=str((payload.get('infDPS') or {}).get('nDPS') or 1),
                protocolo=f'NVF-SIM-{h}',
                mensagem='NFS-e simulada via Gateway Nuvem Fiscal.',
            )

        try:
            status_code, raw = self._request('/nfse/dps', method='POST', payload=payload)
            dados = json.loads(raw.decode('utf-8') or '{}')
            return self._mapear_resposta_nfse(status_code, dados, baixar_artefatos=True)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode('utf-8', errors='ignore')
            return RespostaGatewayNFSe(
                sucesso=False,
                status_http=exc.code,
                status_fiscal='REJEITADA',
                mensagem='Rejeição na API Nuvem Fiscal.',
                erros=_parse_gateway_errors(body),
            )
        except Exception as exc:
            return RespostaGatewayNFSe(
                sucesso=False,
                status_http=500,
                status_fiscal='REJEITADA',
                mensagem=f'Erro de transporte Nuvem Fiscal: {exc}',
                erros=[str(exc)],
            )

    def _mapear_resposta_nfse(self, status_code: int, dados: dict[str, Any], *, baixar_artefatos: bool = True) -> RespostaGatewayNFSe:
        id_ext = str(dados.get('id') or '')
        status_raw = str(dados.get('status') or '').lower()
        dps_info = dados.get('DPS') or dados.get('declaracao_prestacao_servico') or {}
        chave = str(dados.get('chave') or dados.get('chave_acesso') or dps_info.get('chave') or '').strip()
        numero = str(dados.get('numero') or '').strip()
        cod_ver = str(dados.get('codigo_verificacao') or '').strip()

        if status_raw in ('erro', 'rejeitada', 'negada'):
            mensagens = dados.get('mensagens') or []
            erros = [str(m.get('descricao') or m.get('mensagem') or m) if isinstance(m, dict) else str(m) for m in mensagens]
            return RespostaGatewayNFSe(
                sucesso=False,
                status_http=status_code,
                status_fiscal='REJEITADA',
                id_externo=id_ext,
                mensagem='NFS-e rejeitada pelo provedor municipal/nacional via Nuvem Fiscal.',
                erros=erros or ['Rejeição sem detalhe retornado'],
                dados_brutos=dados,
            )

        xml_bytes = b''
        pdf_bytes = b''
        if baixar_artefatos and id_ext and status_raw == 'autorizada':
            try:
                _, xml_bytes = self._request(f'/nfse/{id_ext}/xml', method='GET', accept='application/xml')
            except Exception:
                xml_bytes = b''
            try:
                _, pdf_candidate = self._request(f'/nfse/{id_ext}/pdf', method='GET', accept='application/pdf')
                if pdf_candidate.startswith(b'%PDF-'):
                    pdf_bytes = pdf_candidate
            except Exception:
                pdf_bytes = b''

        status_fiscal = 'PROCESSANDO'
        if status_raw == 'autorizada':
            status_fiscal = 'AUTORIZADA'
        elif status_raw == 'cancelada':
            status_fiscal = 'CANCELADA'

        return RespostaGatewayNFSe(
            sucesso=True,
            status_http=status_code,
            status_fiscal=status_fiscal,
            id_externo=id_ext,
            chave_acesso=chave or id_ext,
            numero_nfse=numero,
            codigo_verificacao=cod_ver,
            protocolo=str(dados.get('codigo_verificacao') or id_ext),
            mensagem='NFS-e autorizada via Nuvem Fiscal.' if status_fiscal == 'AUTORIZADA' else f'Status na Nuvem Fiscal: {status_raw or "processando"}',
            xml_bytes=xml_bytes,
            pdf_bytes=pdf_bytes,
            dados_brutos=dados,
        )

    def consultar_nfse(self, id_externo: str, *, simulacao: bool = False) -> RespostaGatewayNFSe:
        if simulacao:
            return RespostaGatewayNFSe(
                sucesso=True,
                status_http=200,
                status_fiscal='AUTORIZADA',
                id_externo=id_externo,
                chave_acesso=id_externo,
                protocolo=f'NVF-SYNC-{id_externo[:8]}',
                mensagem='Consulta simulada Nuvem Fiscal.',
            )
        try:
            code, raw = self._request(f'/nfse/{id_externo}', method='GET')
            dados = json.loads(raw.decode('utf-8') or '{}')
            return self._mapear_resposta_nfse(code, dados, baixar_artefatos=True)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode('utf-8', errors='ignore')
            return RespostaGatewayNFSe(sucesso=False, status_http=exc.code, status_fiscal='REJEITADA', erros=_parse_gateway_errors(body), mensagem='Erro ao consultar Nuvem Fiscal.')

    def cancelar_nfse(self, id_externo: str, justificativa: str, *, codigo: str = '1', simulacao: bool = False) -> RespostaGatewayNFSe:
        if simulacao:
            return RespostaGatewayNFSe(
                sucesso=True,
                status_http=200,
                status_fiscal='CANCELADA',
                id_externo=id_externo,
                protocolo=f'NVF-CANC-SIM-{id_externo[:8]}',
                mensagem='Cancelamento simulado na Nuvem Fiscal.',
            )
        try:
            code, raw = self._request(
                f'/nfse/{id_externo}/cancelamento',
                method='POST',
                payload={'codigo': codigo, 'motivo': justificativa.strip()[:255]},
            )
            dados = json.loads(raw.decode('utf-8') or '{}')
            return RespostaGatewayNFSe(
                sucesso=True,
                status_http=code,
                status_fiscal='CANCELADA',
                id_externo=id_externo,
                protocolo=str(dados.get('id') or f'NVF-CANC-{id_externo[:10]}'),
                mensagem='Cancelamento solicitado/efetivado na Nuvem Fiscal.',
                dados_brutos=dados,
            )
        except urllib.error.HTTPError as exc:
            body = exc.read().decode('utf-8', errors='ignore')
            return RespostaGatewayNFSe(sucesso=False, status_http=exc.code, erros=_parse_gateway_errors(body), mensagem='Erro ao cancelar na Nuvem Fiscal.')


class ClienteFocusNFe:
    """Cliente REST HTTP Basic para API Focus NFe v2 (`/v2/nfse` e `/v2/nfsen`)."""

    def __init__(
        self,
        *,
        token: str,
        ambiente: str = 'HOMOLOGACAO',
        nacional: bool = False,
        timeout: int = 30,
    ):
        self.token = str(token or '').strip()
        self.ambiente = 'PRODUCAO' if str(ambiente or '').upper() == 'PRODUCAO' else 'HOMOLOGACAO'
        self.base_url = FOCUS_API_PROD if self.ambiente == 'PRODUCAO' else FOCUS_API_HOM
        self.endpoint_base = '/v2/nfsen' if nacional else '/v2/nfse'
        self.timeout = timeout

    def _auth_header(self) -> str:
        if not self.token:
            raise ValidationError('Token da API Focus NFe não configurado para esta organização.')
        encoded = base64.b64encode(f'{self.token}:'.encode('utf-8')).decode('ascii')
        return f'Basic {encoded}'

    def _request(self, path: str, *, method: str = 'GET', payload: dict[str, Any] | None = None) -> tuple[int, bytes]:
        url = path if path.startswith('http') else f'{self.base_url}{path}'
        headers = {'Authorization': self._auth_header(), 'Accept': 'application/json'}
        body = None
        if payload is not None:
            headers['Content-Type'] = 'application/json'
            body = json.dumps(payload).encode('utf-8')
        return _http_call(url, method=method, headers=headers, body=body, timeout=self.timeout)

    def _download_relativo(self, caminho: str) -> bytes:
        if not caminho:
            return b''
        url = caminho if caminho.startswith('http') else f'{self.base_url}/{caminho.lstrip("/")}'
        try:
            _, raw = _http_call(url, method='GET', headers={'Authorization': self._auth_header()}, timeout=self.timeout)
            return raw
        except Exception:
            return b''

    def montar_payload(self, doc, cfg_nfse: dict[str, Any]) -> dict[str, Any]:
        org = doc.organization
        estab = doc.estabelecimento
        det = doc.detalhesnfse
        cli = doc.cliente
        impostos = doc.impostos if isinstance(doc.impostos, dict) else {}

        cnpj_prest = digits(getattr(estab, 'cnpj', '') or getattr(org, 'cnpj', ''))
        mun_ibge = digits(doc.municipio or det.municipio_incidencia or det.municipio_prestacao or cfg_nfse.get('municipio_ibge') or '').zfill(7)[:7]
        im = (getattr(estab, 'inscricao_municipal', '') or cfg_nfse.get('inscricao_municipal') or '').strip()
        _, item_lista = format_lc116_codigo(det.item_lc116 or det.codigo_tributacao_nacional or det.codigo_servico or cfg_nfse.get('codigo_servico_padrao') or '01.07')
        aliquota = float(Decimal(str((det.aliquota_iss if det.aliquota_iss else None) or impostos.get('aliquota_iss') or cfg_nfse.get('aliquota_iss') or '0.00').replace(',', '.')))
        valor_serv = float(Decimal(str((det.valor_servicos if det.valor_servicos > 0 else doc.valor) or '0.00')).quantize(Decimal('0.01')))
        iss_retido = bool(getattr(det, 'iss_retido', False)) or str(impostos.get('retencao_iss') or cfg_nfse.get('retencao_iss') or '1') == '2'
        optante_simples = str(impostos.get('opcao_simples') or cfg_nfse.get('opcao_simples') or '2') in ('2', '3')
        toma_snap = det.tomador_snapshot or {}

        from django.utils import timezone
        toma: dict[str, Any] = {
            'razao_social': (toma_snap.get('nome_razao_social') or (getattr(cli, 'nome_razao_social', '') if cli else '') or 'Tomador')[:150],
        }
        doc_toma = digits(toma_snap.get('cpf_cnpj') or (getattr(cli, 'cpf_cnpj', '') if cli else '')) or '22333444000155'
        if len(doc_toma) == 14:
            toma['cnpj'] = doc_toma
        elif doc_toma:
            toma['cpf'] = doc_toma.zfill(11)[:11]
        tom_email = toma_snap.get('email') or (getattr(cli, 'email_fiscal', '') or getattr(cli, 'email', '') if cli else '')
        if tom_email:
            toma['email'] = str(tom_email)[:80]
        if toma_snap.get('endereco') or (cli and getattr(cli, 'endereco', '')):
            toma['endereco'] = {
                'logradouro': (toma_snap.get('endereco') or (getattr(cli, 'endereco', '') if cli else '') or 'Rua')[:125],
                'numero': (toma_snap.get('numero') or (getattr(cli, 'numero', '') if cli else '') or 'S/N')[:10],
                'bairro': (toma_snap.get('bairro') or (getattr(cli, 'bairro', '') if cli else '') or 'Centro')[:60],
                'codigo_municipio': digits(toma_snap.get('codigo_municipio') or (getattr(cli, 'codigo_municipio', '') if cli else '') or mun_ibge).zfill(7)[:7],
                'uf': (toma_snap.get('uf') or (getattr(cli, 'uf', '') if cli else '') or getattr(org, 'uf', '') or 'SE').upper()[:2],
                'cep': digits(toma_snap.get('cep') or (getattr(cli, 'cep', '') if cli else '') or '00000000').zfill(8)[:8],
            }

        servico: dict[str, Any] = {
            'aliquota': aliquota,
            'discriminacao': (doc.descricao or 'Serviços Técnicos')[:2000],
            'iss_retido': iss_retido,
            'item_lista_servico': item_lista,
            'valor_servicos': valor_serv,
            'codigo_municipio': digits(det.municipio_prestacao or mun_ibge).zfill(7)[:7],
        }
        ctm = det.codigo_tributacao_municipal or cfg_nfse.get('codigo_tributacao_municipio')
        if ctm:
            servico['codigo_tributario_municipio'] = str(ctm)
        if det.deducoes > 0:
            servico['valor_deducoes'] = float(det.deducoes)
        if det.desconto_incondicionado > 0:
            servico['desconto_incondicionado'] = float(det.desconto_incondicionado)
        if det.valor_irrf > 0:
            servico['valor_ir'] = float(det.valor_irrf)
        if det.valor_inss > 0:
            servico['valor_inss'] = float(det.valor_inss)
        if det.valor_pis > 0:
            servico['valor_pis'] = float(det.valor_pis)
        if det.valor_cofins > 0:
            servico['valor_cofins'] = float(det.valor_cofins)
        if det.valor_csll > 0:
            servico['valor_csll'] = float(det.valor_csll)

        return {
            'data_emissao': (doc.data_emissao_informada or timezone.now()).astimezone().isoformat(timespec='seconds'),
            'optante_simples_nacional': optante_simples,
            'prestador': {
                'cnpj': cnpj_prest,
                'inscricao_municipal': im,
                'codigo_municipio': mun_ibge,
            },
            'tomador': toma,
            'servico': servico,
        }

    def emitir(self, referencia: str, payload: dict[str, Any], *, simulacao: bool = False) -> RespostaGatewayNFSe:
        if simulacao:
            h = hashlib.sha256(referencia.encode()).hexdigest()[:12].upper()
            return RespostaGatewayNFSe(
                sucesso=True,
                status_http=200,
                status_fiscal='AUTORIZADA',
                id_externo=referencia,
                chave_acesso=f'FOCUS-SIM-{h}',
                numero_nfse=str(int(h[:4], 16)),
                protocolo=f'FCS-SIM-{h}',
                mensagem='NFS-e simulada via Gateway Focus NFe.',
            )
        try:
            ref_q = urllib.parse.quote(referencia, safe='')
            code, raw = self._request(f'{self.endpoint_base}?ref={ref_q}', method='POST', payload=payload)
            dados = json.loads(raw.decode('utf-8') or '{}')
            return self._mapear_resposta(code, referencia, dados)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode('utf-8', errors='ignore')
            return RespostaGatewayNFSe(sucesso=False, status_http=exc.code, status_fiscal='REJEITADA', erros=_parse_gateway_errors(body), mensagem='Rejeição na API Focus NFe.')
        except Exception as exc:
            return RespostaGatewayNFSe(sucesso=False, status_http=500, status_fiscal='REJEITADA', erros=[str(exc)], mensagem=f'Erro de comunicação Focus NFe: {exc}')

    def _mapear_resposta(self, code: int, referencia: str, dados: dict[str, Any]) -> RespostaGatewayNFSe:
        status_raw = str(dados.get('status') or '').lower()
        if status_raw in ('erro_autorizacao', 'erro', 'rejeitado'):
            return RespostaGatewayNFSe(
                sucesso=False,
                status_http=code,
                status_fiscal='REJEITADA',
                id_externo=referencia,
                erros=_parse_gateway_errors(json.dumps(dados)),
                mensagem='NFS-e rejeitada pela prefeitura via Focus NFe.',
                dados_brutos=dados,
            )

        xml_bytes = self._download_relativo(dados.get('caminho_xml_nota_fiscal') or '')
        pdf_raw = self._download_relativo(dados.get('caminho_danfse') or dados.get('url_danfse') or '')
        pdf_bytes = pdf_raw if pdf_raw.startswith(b'%PDF-') else b''

        status_fiscal = 'PROCESSANDO'
        if status_raw in ('autorizado', 'autorizada'):
            status_fiscal = 'AUTORIZADA'
        elif status_raw in ('cancelado', 'cancelada'):
            status_fiscal = 'CANCELADA'

        return RespostaGatewayNFSe(
            sucesso=True,
            status_http=code,
            status_fiscal=status_fiscal,
            id_externo=referencia,
            chave_acesso=str(dados.get('chave_nfse') or dados.get('codigo_verificacao') or referencia),
            numero_nfse=str(dados.get('numero') or ''),
            codigo_verificacao=str(dados.get('codigo_verificacao') or ''),
            protocolo=str(dados.get('codigo_verificacao') or referencia),
            mensagem='NFS-e autorizada via Focus NFe.' if status_fiscal == 'AUTORIZADA' else f'Status Focus NFe: {status_raw or "processando"}',
            xml_bytes=xml_bytes,
            pdf_bytes=pdf_bytes,
            dados_brutos=dados,
        )

    def consultar(self, referencia: str, *, simulacao: bool = False) -> RespostaGatewayNFSe:
        if simulacao:
            return RespostaGatewayNFSe(sucesso=True, status_http=200, status_fiscal='AUTORIZADA', id_externo=referencia, protocolo=f'FCS-SYNC-{referencia[:8]}')
        try:
            ref_q = urllib.parse.quote(referencia, safe='')
            code, raw = self._request(f'{self.endpoint_base}/{ref_q}', method='GET')
            dados = json.loads(raw.decode('utf-8') or '{}')
            return self._mapear_resposta(code, referencia, dados)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode('utf-8', errors='ignore')
            return RespostaGatewayNFSe(sucesso=False, status_http=exc.code, erros=_parse_gateway_errors(body), mensagem='Erro ao consultar Focus NFe.')

    def cancelar(self, referencia: str, justificativa: str, *, simulacao: bool = False) -> RespostaGatewayNFSe:
        if simulacao:
            return RespostaGatewayNFSe(sucesso=True, status_http=200, status_fiscal='CANCELADA', id_externo=referencia, protocolo=f'FCS-CANC-SIM-{referencia[:8]}')
        try:
            ref_q = urllib.parse.quote(referencia, safe='')
            code, raw = self._request(f'{self.endpoint_base}/{ref_q}', method='DELETE', payload={'justificativa': justificativa.strip()[:255]})
            dados = json.loads(raw.decode('utf-8') or '{}')
            return RespostaGatewayNFSe(
                sucesso=True,
                status_http=code,
                status_fiscal='CANCELADA',
                id_externo=referencia,
                protocolo=str(dados.get('protocolo') or f'FCS-CANC-{referencia[:10]}'),
                mensagem='Cancelamento efetivado na Focus NFe.',
                dados_brutos=dados,
            )
        except urllib.error.HTTPError as exc:
            body = exc.read().decode('utf-8', errors='ignore')
            return RespostaGatewayNFSe(sucesso=False, status_http=exc.code, erros=_parse_gateway_errors(body), mensagem='Erro ao cancelar na Focus NFe.')
