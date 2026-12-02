"""Conector de Comunicação REST + mTLS com o Padrão Nacional NFS-e (SEFIN Nacional / ADN)."""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from lxml import etree

URL_SEFIN_HOMOLOGACAO = "https://sefin.producaorestrita.nfse.gov.br/SefinNacional"
URL_SEFIN_PRODUCAO = "https://sefin.nfse.gov.br/SefinNacional"
URL_ADN_HOMOLOGACAO = "https://adn.producaorestrita.nfse.gov.br"
URL_ADN_PRODUCAO = "https://adn.nfse.gov.br"


@dataclass
class RespostaADN:
    sucesso: bool
    status_http: int
    chave_acesso: str = ""
    protocolo: str = ""
    mensagem: str = ""
    xml_retorno: bytes = b""
    erros: list = field(default_factory=list)
    numero_nfse: str = ""
    dados_brutos: dict[str, Any] = field(default_factory=dict)


def _descompactar_gzip_b64(b64_gz: str) -> bytes:
    if not b64_gz:
        return b""
    try:
        raw = base64.b64decode(b64_gz)
        return gzip.decompress(raw)
    except Exception:
        return b""


def _extrair_dados_xml_nfse(xml_bytes: bytes) -> tuple[str, str]:
    """Extrai `(chaveAcesso, nNFSe)` do XML autorizado retornado pela SEFIN Nacional."""
    if not xml_bytes:
        return "", ""
    try:
        root = etree.fromstring(xml_bytes)
        inf = root.find(".//{*}infNFSe")
        chave = ""
        if inf is not None:
            raw_id = inf.get("Id", "")
            chave = raw_id[3:] if raw_id.startswith("NFS") else raw_id
        num_nfse = root.findtext(".//{*}infNFSe/{*}nNFSe") or root.findtext(".//{*}nNFSe") or ""
        return chave.strip(), num_nfse.strip()
    except Exception:
        return "", ""


def _extrair_mensagens_erro(corpo_erro: str) -> list[str]:
    try:
        detalhes = json.loads(corpo_erro)
    except Exception:
        return [corpo_erro or "Erro desconhecido na SEFIN Nacional."]

    msgs: list[str] = []
    erros_lista = detalhes.get("erros") or detalhes.get("Erros") or []
    if isinstance(erros_lista, list):
        for item in erros_lista:
            if isinstance(item, dict):
                cod = item.get("Codigo") or item.get("codigo") or ""
                desc = item.get("Descricao") or item.get("descricao") or item.get("mensagem") or str(item)
                msgs.append(f"[{cod}] {desc}".strip() if cod else desc)
            elif item:
                msgs.append(str(item))
    elif isinstance(erros_lista, dict):
        msgs.append(str(erros_lista))

    for key in ("mensagem", "Mensagem", "message", "erro", "Erro"):
        val = detalhes.get(key)
        if val and str(val) not in msgs:
            msgs.append(str(val))
    return msgs or [corpo_erro]


class ClienteADN:
    """Cliente HTTP/mTLS para emissão, consulta, eventos e DANFSE no Padrão Nacional NFS-e."""

    def __init__(self, ambiente: str = "HOMOLOGACAO", timeout: int = 30):
        amb = "PRODUCAO" if str(ambiente or "").upper() == "PRODUCAO" else "HOMOLOGACAO"
        self.ambiente = amb
        self.base_url = URL_SEFIN_PRODUCAO if amb == "PRODUCAO" else URL_SEFIN_HOMOLOGACAO
        self.adn_url = URL_ADN_PRODUCAO if amb == "PRODUCAO" else URL_ADN_HOMOLOGACAO
        self.timeout = timeout

    def preparar_payload_dps(self, xml_bytes: bytes) -> str:
        """Comprime XML assinado (DPS ou pedRegEvento) em GZip + Base64 conforme manual SEFIN."""
        buf = gzip.compress(xml_bytes)
        return base64.b64encode(buf).decode("ascii")

    def criar_contexto_ssl(self, cert_pem_path: str | None = None, key_pem_path: str | None = None) -> ssl.SSLContext:
        """Cria contexto SSL com mTLS usando certificado digital A1 (ICP-Brasil)."""
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
        if cert_pem_path and key_pem_path:
            ctx.load_cert_chain(certfile=cert_pem_path, keyfile=key_pem_path)
        return ctx

    def _request_raw(
        self,
        url: str,
        *,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
        cert_pem_path: str | None = None,
        key_pem_path: str | None = None,
        accept: str = "application/json",
    ) -> tuple[int, bytes]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Accept": accept,
            "User-Agent": "VERTYX-ERP/2.0",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        ssl_ctx = self.criar_contexto_ssl(cert_pem_path, key_pem_path)
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, context=ssl_ctx, timeout=self.timeout) as resp:
            return resp.getcode(), resp.read()

    def _tratar_erro_http(self, exc: Exception, acao: str) -> RespostaADN:
        if isinstance(exc, urllib.error.HTTPError):
            corpo_erro = exc.read().decode("utf-8", errors="ignore")
            return RespostaADN(
                sucesso=False,
                status_http=exc.code,
                mensagem=f"Rejeição na SEFIN Nacional ao {acao} (HTTP {exc.code}).",
                erros=_extrair_mensagens_erro(corpo_erro),
            )
        return RespostaADN(
            sucesso=False,
            status_http=500,
            mensagem=f"Falha de transporte/conexão mTLS com SEFIN Nacional ao {acao}: {exc}",
            erros=[str(exc)],
        )

    def emitir_dps(
        self,
        dps_xml_assinado: bytes,
        cert_pem_path: str | None = None,
        key_pem_path: str | None = None,
        simulacao: bool = False,
    ) -> RespostaADN:
        """Transmite DPS assinada via POST /nfse (mTLS ICP-Brasil) para SEFIN Nacional."""
        if simulacao:
            h = hashlib.sha256(dps_xml_assinado).hexdigest()[:16].upper()
            chave_mock = f"3526111122233300018155001{h:0>26}"[:50]
            return RespostaADN(
                sucesso=True,
                status_http=200,
                chave_acesso=chave_mock,
                protocolo=f"ADN-{'PROD' if self.ambiente == 'PRODUCAO' else 'HOM'}-{h}",
                mensagem="DPS recebida e autorizada com sucesso no Ambiente de Dados Nacional.",
                xml_retorno=dps_xml_assinado,
                erros=[],
            )

        url = f"{self.base_url}/nfse"
        payload = {"dpsXmlGZipB64": self.preparar_payload_dps(dps_xml_assinado)}
        try:
            status, raw = self._request_raw(
                url,
                method="POST",
                payload=payload,
                cert_pem_path=cert_pem_path,
                key_pem_path=key_pem_path,
            )
            dados = json.loads(raw.decode("utf-8") or "{}")
            xml_ret = _descompactar_gzip_b64(dados.get("nfseXmlGZipB64", ""))
            chave_xml, num_nfse = _extrair_dados_xml_nfse(xml_ret)
            chave = str(dados.get("chaveAcesso") or chave_xml or "").strip()
            proto = str(dados.get("protocolo") or dados.get("idDps") or chave[:20] or "").strip()
            return RespostaADN(
                sucesso=True,
                status_http=status,
                chave_acesso=chave,
                protocolo=proto,
                numero_nfse=num_nfse,
                mensagem=str(dados.get("mensagem") or "NFS-e autorizada com sucesso na SEFIN Nacional."),
                xml_retorno=xml_ret or dps_xml_assinado,
                erros=[],
                dados_brutos=dados,
            )
        except Exception as exc:
            return self._tratar_erro_http(exc, "emitir DPS")

    def consultar_nfse(
        self,
        chave_acesso: str,
        cert_pem_path: str | None = None,
        key_pem_path: str | None = None,
        simulacao: bool = False,
    ) -> RespostaADN:
        """Consulta NFS-e autorizada via GET /nfse/{chaveAcesso} com mTLS."""
        chave = str(chave_acesso or "").strip()
        if simulacao:
            return RespostaADN(
                sucesso=True,
                status_http=200,
                chave_acesso=chave,
                protocolo=f"ADN-CONSULTA-{chave[:12]}",
                mensagem="NFS-e localizada no ambiente simulado.",
            )

        url = f"{self.base_url}/nfse/{chave}"
        try:
            status, raw = self._request_raw(
                url,
                method="GET",
                cert_pem_path=cert_pem_path,
                key_pem_path=key_pem_path,
            )
            dados = json.loads(raw.decode("utf-8") or "{}")
            xml_ret = _descompactar_gzip_b64(dados.get("nfseXmlGZipB64", ""))
            chave_xml, num_nfse = _extrair_dados_xml_nfse(xml_ret)
            return RespostaADN(
                sucesso=True,
                status_http=status,
                chave_acesso=str(dados.get("chaveAcesso") or chave_xml or chave),
                protocolo=str(dados.get("protocolo") or dados.get("idDps") or ""),
                numero_nfse=num_nfse,
                mensagem="NFS-e sincronizada com sucesso da SEFIN Nacional.",
                xml_retorno=xml_ret,
                dados_brutos=dados,
            )
        except Exception as exc:
            return self._tratar_erro_http(exc, "consultar NFS-e")

    def registrar_evento(
        self,
        chave_acesso: str,
        evento_xml_assinado: bytes,
        cert_pem_path: str | None = None,
        key_pem_path: str | None = None,
        simulacao: bool = False,
    ) -> RespostaADN:
        """Registra evento fiscal (ex.: Cancelamento e101101) via POST /nfse/{chaveAcesso}/eventos."""
        chave = str(chave_acesso or "").strip()
        if simulacao:
            h = hashlib.sha256(evento_xml_assinado).hexdigest()[:12].upper()
            return RespostaADN(
                sucesso=True,
                status_http=200,
                chave_acesso=chave,
                protocolo=f"ADN-EVT-SIM-{h}",
                mensagem="Evento de cancelamento registrado em modo simulação.",
                xml_retorno=evento_xml_assinado,
            )

        url = f"{self.base_url}/nfse/{chave}/eventos"
        payload = {"pedidoRegistroEventoXmlGZipB64": self.preparar_payload_dps(evento_xml_assinado)}
        try:
            status, raw = self._request_raw(
                url,
                method="POST",
                payload=payload,
                cert_pem_path=cert_pem_path,
                key_pem_path=key_pem_path,
            )
            dados = json.loads(raw.decode("utf-8") or "{}")
            xml_ret = _descompactar_gzip_b64(dados.get("eventoXmlGZipB64", ""))
            proto = str(dados.get("protocolo") or dados.get("idEvento") or f"EVT-{chave[:12]}").strip()
            return RespostaADN(
                sucesso=True,
                status_http=status,
                chave_acesso=chave,
                protocolo=proto,
                mensagem=str(dados.get("mensagem") or "Evento registrado com sucesso na SEFIN Nacional."),
                xml_retorno=xml_ret or evento_xml_assinado,
                dados_brutos=dados,
            )
        except Exception as exc:
            return self._tratar_erro_http(exc, "registrar evento")

    def baixar_danfse(
        self,
        chave_acesso: str,
        cert_pem_path: str | None = None,
        key_pem_path: str | None = None,
    ) -> bytes:
        """Baixa o PDF oficial do DANFSE no ADN Nacional quando disponível."""
        chave = str(chave_acesso or "").strip()
        if not chave:
            return b""
        url = f"{self.adn_url}/danfse/{chave}"
        try:
            _, raw = self._request_raw(
                url,
                method="GET",
                cert_pem_path=cert_pem_path,
                key_pem_path=key_pem_path,
                accept="application/pdf",
            )
            return raw if raw.startswith(b"%PDF-") else b""
        except Exception:
            return b""
