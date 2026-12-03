"""Motor Universal de Emissão de NFS-e via Gateways Multi-Município (Nuvem Fiscal & Focus NFe)."""
from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone

from gestao.services import write
from operacao.fiscal_models import SolicitacaoFiscal
from fiscal.nfse.config_vault import (
    build_tenant_pfx_bytes,
    get_nfse_config,
    resolve_tenant_nfse_secrets,
    save_nfse_config,
)
from fiscal.nfse.danfse import gerar_danfse_pdf
from fiscal.nfse.gateway import (
    ClienteFocusNFe,
    ClienteNuvemFiscal,
    RespostaGatewayNFSe,
)
from fiscal.nfse.utils import anexar_artefatos_nfse, digits, montar_danfse_payload_de_doc


def _garantir_cliente_gateway(provedor: str, org, ambiente: str, cfg_nfse: dict[str, Any]):
    secrets = resolve_tenant_nfse_secrets(org)
    if provedor == 'NFSE_NUVEM_FISCAL':
        return ClienteNuvemFiscal(
            client_id=secrets['nuvem_fiscal_client_id'],
            client_secret=secrets['nuvem_fiscal_client_secret'],
            ambiente=ambiente,
        )
    if provedor == 'NFSE_FOCUS_NFE':
        use_nacional = bool(cfg_nfse.get('focus_padrao_nacional'))
        return ClienteFocusNFe(
            token=secrets['focus_nfe_token'],
            ambiente=ambiente,
            nacional=use_nacional,
        )
    raise ValidationError(f'Provedor gateway NFS-e desconhecido: {provedor}')


def sincronizar_certificado_nuvem_fiscal(org, *, empresa=None, filial=None) -> dict[str, Any]:
    """Envia (ou atualiza) cadastro fiscal da organização e Certificado A1 PFX na Nuvem Fiscal."""
    cfg_nfse = get_nfse_config(org, empresa=empresa, filial=filial)
    amb = cfg_nfse.get('ambiente') or 'HOMOLOGACAO'
    if amb == 'SIMULACAO':
        amb = 'HOMOLOGACAO'
    cliente = _garantir_cliente_gateway('NFSE_NUVEM_FISCAL', org, amb, cfg_nfse)

    pfx_bytes = build_tenant_pfx_bytes(org, empresa=empresa, export_password='')
    if not pfx_bytes:
        raise ValidationError(
            'Nenhum Certificado Digital A1 (.pfx) com chave privada encontrado no cofre desta organização. '
            'Envie o certificado A1 antes de sincronizar com a Nuvem Fiscal.'
        )

    cnpj = digits((getattr(filial, 'cnpj', '') if filial else '') or getattr(org, 'cnpj', ''))
    perfil = getattr(filial, 'perfil_fiscal', None) if filial else None
    end_est = getattr(perfil, 'endereco_estruturado', {}) if perfil else {}
    endereco = None
    if cfg_nfse.get('municipio_ibge'):
        endereco = {
            'codigo_municipio': cfg_nfse['municipio_ibge'],
            'logradouro': end_est.get('logradouro') or getattr(org, 'endereco', '') or 'Centro',
            'numero': end_est.get('numero') or 'S/N',
            'bairro': end_est.get('bairro') or 'Centro',
            'cep': digits(end_est.get('cep') or '00000000').zfill(8)[:8],
        }

    is_live = getattr(settings, 'FISCAL_NFSE_GATEWAY_LIVE', False)
    if is_live:
        cliente.garantir_empresa_e_certificado(
            cnpj=cnpj,
            razao_social=getattr(org, 'razao_social', '') or getattr(org, 'nome_fantasia', '') or 'Empresa',
            inscricao_municipal=cfg_nfse.get('inscricao_municipal', ''),
            optante_simples=cfg_nfse.get('opcao_simples', '2') in ('2', '3'),
            endereco=endereco,
            email=getattr(org, 'email', '') or '',
            pfx_bytes=pfx_bytes,
            pfx_password='',
        )

    carimbo = timezone.localtime(timezone.now()).strftime('%d/%m/%Y %H:%M')
    cfg_updated = dict(cfg_nfse)
    cfg_updated['gateway_cert_sincronizado_em'] = carimbo
    save_nfse_config(org, empresa, cfg_updated, filial=filial)
    return {'sincronizado': True, 'ambiente': amb, 'carimbo': carimbo, 'cnpj': cnpj}


class MotorNFSeGateway:
    """Motor NFS-e via Gateway Universal (Nuvem Fiscal v2 ou Focus NFe v2) para todos os municípios."""

    tipo = 'NFSE'
    modelo = 'NFSE'

    def __init__(self, provedor: str = 'NFSE_NUVEM_FISCAL', ambiente: str = 'HOMOLOGACAO', cliente=None):
        self.provedor = provedor
        self.ambiente = str(ambiente or 'HOMOLOGACAO').upper()
        self._cliente_override = cliente

    def validar(self, documento) -> None:
        documento.full_clean()
        if documento.tipo != self.tipo:
            raise ValidationError('Tipo de documento incompatível com o motor NFS-e Gateway.')
        if not hasattr(documento, 'detalhesnfse'):
            raise ValidationError('NFS-e exige seus detalhes de serviço (competência, código e município).')
        det = documento.detalhesnfse
        cod_svc_eff = det.codigo_tributacao_nacional or det.codigo_servico or documento.codigo_servico
        if not cod_svc_eff:
            raise ValidationError('Código do serviço (LC 116 / NBS) é obrigatório.')
        mun_eff = det.municipio_incidencia or det.municipio_prestacao or documento.municipio
        if not mun_eff or len(digits(mun_eff)) != 7:
            raise ValidationError('Código IBGE do município (7 dígitos) é obrigatório.')
        cnpj_emit = digits(getattr(documento.estabelecimento, 'cnpj', '') or getattr(documento.organization, 'cnpj', ''))
        if len(cnpj_emit) != 14:
            raise ValidationError('CNPJ válido (14 dígitos) do prestador é obrigatório.')

    def _provedor_para_doc(self, doc) -> str:
        if doc.configuracao_fiscal and doc.configuracao_fiscal.motor in ('NFSE_NUVEM_FISCAL', 'NFSE_FOCUS_NFE'):
            return doc.configuracao_fiscal.motor
        return self.provedor

    def _cliente_para_doc(self, doc, cfg_nfse: dict[str, Any]):
        if self._cliente_override is not None:
            return self._cliente_override
        amb_str = str(doc.ambiente or cfg_nfse.get('ambiente') or self.ambiente or 'HOMOLOGACAO').upper()
        provedor = self._provedor_para_doc(doc)
        return _garantir_cliente_gateway(provedor, doc.organization, amb_str, cfg_nfse)

    def _garantir_cert_nuvem_se_preciso(self, doc, cfg_nfse: dict[str, Any], cliente) -> None:
        if self._provedor_para_doc(doc) != 'NFSE_NUVEM_FISCAL':
            return
        if cfg_nfse.get('gateway_cert_sincronizado_em') or not isinstance(cliente, ClienteNuvemFiscal):
            return
        pfx_bytes = build_tenant_pfx_bytes(doc.organization, export_password='')
        if not pfx_bytes:
            return
        cnpj = digits(getattr(doc.estabelecimento, 'cnpj', '') or getattr(doc.organization, 'cnpj', ''))
        cliente.garantir_empresa_e_certificado(
            cnpj=cnpj,
            razao_social=getattr(doc.organization, 'razao_social', '') or 'Empresa',
            inscricao_municipal=cfg_nfse.get('inscricao_municipal', ''),
            optante_simples=cfg_nfse.get('opcao_simples', '2') in ('2', '3'),
            pfx_bytes=pfx_bytes,
            pfx_password='',
        )
        cfg_updated = dict(cfg_nfse)
        cfg_updated['gateway_cert_sincronizado_em'] = timezone.localtime(timezone.now()).strftime('%d/%m/%Y %H:%M')
        save_nfse_config(doc.organization, None, cfg_updated, filial=doc.estabelecimento)

    def emitir(self, solicitacao: SolicitacaoFiscal, *, user=None, anexar_documentos: bool = False) -> dict[str, Any]:
        doc = solicitacao.documento
        self.validar(doc)
        org = doc.organization
        cfg_nfse = get_nfse_config(org, filial=doc.estabelecimento)
        provedor = self._provedor_para_doc(doc)
        amb_str = str(doc.ambiente or cfg_nfse.get('ambiente') or 'HOMOLOGACAO').upper()

        if amb_str == 'PRODUCAO' and (
            not doc.cliente or len(digits(getattr(doc.cliente, 'cpf_cnpj', ''))) not in (11, 14)
        ):
            raise ValidationError('Em Produção, informe um cliente/tomador com CPF ou CNPJ válido.')

        is_live = getattr(settings, 'FISCAL_NFSE_GATEWAY_LIVE', False) and amb_str in ('HOMOLOGACAO', 'PRODUCAO')
        if amb_str == 'PRODUCAO' and not is_live and self._cliente_override is None:
            raise ValidationError(
                'Emissão real via Gateway em PRODUÇÃO bloqueada no modo local/homologação: ative FISCAL_NFSE_GATEWAY_LIVE ou selecione ambiente de Homologação/Simulação.'
            )
        cliente = self._cliente_para_doc(doc, cfg_nfse)

        referencia = f'VERTYX-{org.pk}-{doc.pk}-{uuid.uuid4().hex[:8]}'
        if provedor == 'NFSE_NUVEM_FISCAL':
            if is_live:
                self._garantir_cert_nuvem_se_preciso(doc, cfg_nfse, cliente)
            payload = cliente.montar_payload_dps(doc, cfg_nfse)
            payload['referencia'] = referencia
            resp: RespostaGatewayNFSe = cliente.emitir_dps(payload, simulacao=not is_live)
        else:
            payload = cliente.montar_payload(doc, cfg_nfse)
            resp = cliente.emitir(referencia, payload, simulacao=not is_live)

        if not resp.sucesso or resp.status_fiscal == 'REJEITADA':
            res_err = {
                'status': 'REJEITADA',
                'provedor': provedor,
                'id_externo': resp.id_externo,
                'mensagem': resp.mensagem,
                'erros': resp.erros,
                'documento_id': doc.pk,
            }
            solicitacao.resultado_simulado = res_err
            write(solicitacao)
            return res_err

        aliquota_val = Decimal(
            str((doc.impostos or {}).get('aliquota_iss') or cfg_nfse.get('aliquota_iss') or '5.00').replace(',', '.')
        )
        pdf_danfse = resp.pdf_bytes
        if not pdf_danfse:
            danfse_dados = montar_danfse_payload_de_doc(
                doc,
                chave_acesso=resp.chave_acesso or resp.id_externo,
                numero_nfse=resp.numero_nfse or str(doc.numero or doc.pk),
                aliquota_iss=aliquota_val,
                municipio_nome=cfg_nfse.get('municipio_nome', ''),
                inscricao_municipal=cfg_nfse.get('inscricao_municipal', ''),
            )
            pdf_danfse = gerar_danfse_pdf(danfse_dados)

        if anexar_documentos:
            actor = user or getattr(solicitacao, 'solicitante', None)
            anexar_artefatos_nfse(
                doc,
                actor,
                xml_bytes=resp.xml_bytes,
                pdf_bytes=pdf_danfse,
                prefixo_titulo='NFS-e Nuvem Fiscal' if provedor == 'NFSE_NUVEM_FISCAL' else 'NFS-e Focus NFe',
            )

        status_out = 'AUTORIZADA' if resp.status_fiscal == 'AUTORIZADA' else 'ENVIADA'
        result = {
            'status': status_out,
            'provedor': provedor,
            'id_externo': resp.id_externo,
            'chave': resp.chave_acesso or resp.id_externo,
            'numero_nfse': resp.numero_nfse or str(doc.numero or ''),
            'codigo_verificacao': resp.codigo_verificacao,
            'protocolo': resp.protocolo or resp.id_externo,
            'mensagem': resp.mensagem,
            'xml_bytes': resp.xml_bytes,
            'danfse_pdf': pdf_danfse,
            'danfse_pdf_tamanho': len(pdf_danfse),
            'documento_id': doc.pk,
        }
        solicitacao.resultado_simulado = {
            k: v for k, v in result.items() if k not in ('danfse_pdf', 'xml_bytes')
        }
        write(solicitacao)
        return result

    def consultar_documento(self, doc, *, user=None) -> dict[str, Any]:
        cfg_nfse = get_nfse_config(doc.organization, filial=doc.estabelecimento)
        det = getattr(doc, 'detalhesnfse', None)
        gw_meta = (getattr(det, 'nota_json', None) or {}).get('gateway', {}) if det else {}
        id_ext = gw_meta.get('id_externo') or (doc.snapshot_fiscal or {}).get('id_externo_gateway') or doc.chave
        if not id_ext:
            raise ValidationError('Identificador externo do gateway não encontrado para consulta.')

        amb_str = str(doc.ambiente or cfg_nfse.get('ambiente') or 'HOMOLOGACAO').upper()
        is_live = getattr(settings, 'FISCAL_NFSE_GATEWAY_LIVE', False) and amb_str in ('HOMOLOGACAO', 'PRODUCAO')
        if amb_str == 'PRODUCAO' and not is_live and self._cliente_override is None:
            raise ValidationError(
                'Emissão real via Gateway em PRODUÇÃO bloqueada no modo local/homologação: ative FISCAL_NFSE_GATEWAY_LIVE ou selecione ambiente de Homologação/Simulação.'
            )
        cliente = self._cliente_para_doc(doc, cfg_nfse)
        provedor = self._provedor_para_doc(doc)

        if provedor == 'NFSE_NUVEM_FISCAL':
            resp = cliente.consultar_nfse(id_ext, simulacao=not is_live)
        else:
            resp = cliente.consultar(id_ext, simulacao=not is_live)

        if not resp.sucesso:
            raise ValidationError('; '.join(resp.erros or [resp.mensagem]))

        if resp.numero_nfse:
            doc.numero = resp.numero_nfse
        if resp.chave_acesso:
            doc.chave = resp.chave_acesso
        if resp.protocolo:
            doc.protocolo = resp.protocolo
        if resp.status_fiscal == 'AUTORIZADA':
            doc.status = 'AUTORIZADA'
            doc.autorizado_em = doc.autorizado_em or timezone.now()
        elif resp.status_fiscal == 'CANCELADA':
            doc.status = 'CANCELADA'
        write(doc)

        if user and (resp.xml_bytes or resp.pdf_bytes):
            anexar_artefatos_nfse(doc, user, xml_bytes=resp.xml_bytes, pdf_bytes=resp.pdf_bytes, prefixo_titulo='NFS-e Sync')

        return {
            'status': doc.status,
            'id_externo': id_ext,
            'chave': doc.chave,
            'numero_nfse': doc.numero,
            'protocolo': doc.protocolo,
            'mensagem': resp.mensagem,
        }

    def cancelar_documento(self, doc, justificativa: str, *, user=None) -> dict[str, Any]:
        motivo = str(justificativa or '').strip()
        if len(motivo) < 15:
            raise ValidationError('Justificativa de cancelamento deve ter no mínimo 15 caracteres.')
        if doc.status != 'AUTORIZADA':
            raise ValidationError('Apenas NFS-e autorizadas podem ser canceladas.')

        cfg_nfse = get_nfse_config(doc.organization, filial=doc.estabelecimento)
        det = getattr(doc, 'detalhesnfse', None)
        gw_meta = (getattr(det, 'nota_json', None) or {}).get('gateway', {}) if det else {}
        id_ext = gw_meta.get('id_externo') or (doc.snapshot_fiscal or {}).get('id_externo_gateway') or doc.chave
        if not id_ext:
            raise ValidationError('Identificador externo da NFS-e não encontrado para envio de cancelamento.')

        amb_str = str(doc.ambiente or cfg_nfse.get('ambiente') or 'HOMOLOGACAO').upper()
        is_live = getattr(settings, 'FISCAL_NFSE_GATEWAY_LIVE', False) and amb_str in ('HOMOLOGACAO', 'PRODUCAO')
        if amb_str == 'PRODUCAO' and not is_live and self._cliente_override is None:
            raise ValidationError(
                'Emissão real via Gateway em PRODUÇÃO bloqueada no modo local/homologação: ative FISCAL_NFSE_GATEWAY_LIVE ou selecione ambiente de Homologação/Simulação.'
            )
        cliente = self._cliente_para_doc(doc, cfg_nfse)
        provedor = self._provedor_para_doc(doc)

        if provedor == 'NFSE_NUVEM_FISCAL':
            resp = cliente.cancelar_nfse(id_ext, motivo, simulacao=not is_live)
        else:
            resp = cliente.cancelar(id_ext, motivo, simulacao=not is_live)

        if not resp.sucesso:
            raise ValidationError('; '.join(resp.erros or [resp.mensagem]))

        return {
            'status': 'CANCELADA',
            'id_externo': id_ext,
            'protocolo': resp.protocolo or f'CANC-{id_ext[:12]}',
            'mensagem': resp.mensagem,
        }
