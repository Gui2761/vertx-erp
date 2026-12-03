"""Motor de Emissão Real de NFS-e no Padrão Nacional (SEFIN Nacional / ADN v1.00)."""
from __future__ import annotations

import os
import re
import tempfile
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone

from gestao.services import write
from operacao.fiscal_models import SolicitacaoFiscal
from fiscal.nfse.adn import ClienteADN, RespostaADN
from fiscal.nfse.config_vault import get_nfse_config, get_tenant_mtls_pem_paths
from fiscal.nfse.contracts import (
    DadosDPS,
    EnderecoNacional,
    ExigibilidadeISS,
    OpcaoSimplesNacional,
    PrestadorDPS,
    ServicoDPS,
    TipoAmbiente,
    TipoRetencaoISS,
    TomadorDPS,
    ValoresDPS,
)
from fiscal.nfse.danfse import gerar_danfse_pdf
from fiscal.nfse.dps import (
    dps_para_xml_bytes,
    evento_cancelamento_para_xml_bytes,
    gerar_chave_dps,
)
from fiscal.nfse.signature import assinar_xml_dps, assinar_xml_evento
from fiscal.nfse.utils import anexar_artefatos_nfse, digits, montar_danfse_payload_de_doc


def _limpar_temp_pem(paths: list[str]) -> None:
    for p in paths:
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except OSError:
            pass


def _materializar_pem_temporario(certificado, chave_privada) -> tuple[str | None, str | None, list[str]]:
    """Grava PEMs temporários 0o600 apenas quando o certificado vem em memória (sem caminho em disco)."""
    from cryptography.hazmat.primitives import serialization

    temp_files: list[str] = []
    if not certificado or not chave_privada:
        return None, None, temp_files
    try:
        cert_pem = certificado.public_bytes(serialization.Encoding.PEM)
        key_pem = chave_privada.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        fc = tempfile.NamedTemporaryFile(delete=False, suffix='.pem')
        fc.write(cert_pem)
        fc.close()
        temp_files.append(fc.name)
        fk = tempfile.NamedTemporaryFile(delete=False, suffix='.pem')
        fk.write(key_pem)
        fk.close()
        temp_files.append(fk.name)
        return fc.name, fk.name, temp_files
    except Exception:
        _limpar_temp_pem(temp_files)
        return None, None, []


class MotorNFSeADN:
    """Motor oficial da NFS-e Nacional via DPS v1.00, XMLDSig e mTLS com SEFIN Nacional."""

    tipo = 'NFSE'
    modelo = 'NFSE'
    ambiente = 'HOMOLOGACAO'

    def __init__(self, cliente_adn=None, ambiente: str | None = None):
        self.ambiente = str(ambiente or 'HOMOLOGACAO').upper()
        self._cliente_custom = cliente_adn is not None
        self.cliente_adn = cliente_adn or ClienteADN(ambiente=self.ambiente)

    def _cliente_para(self, ambiente: str) -> ClienteADN:
        if self._cliente_custom:
            return self.cliente_adn
        amb = 'PRODUCAO' if str(ambiente or '').upper() == 'PRODUCAO' else 'HOMOLOGACAO'
        if getattr(self.cliente_adn, 'ambiente', '') == amb:
            return self.cliente_adn
        return ClienteADN(ambiente=amb)

    def validar(self, documento) -> None:
        """Validação estrita de tenant, serviço, município IBGE e emitente."""
        documento.full_clean()
        if documento.tipo != self.tipo:
            raise ValidationError('Tipo de documento incompatível com o motor NFS-e Nacional.')
        if not hasattr(documento, 'detalhesnfse'):
            raise ValidationError('NFS-e exige seus detalhes de serviço (competência, código e município).')

        det = documento.detalhesnfse
        cod_svc_eff = det.codigo_tributacao_nacional or det.codigo_servico or documento.codigo_servico
        if not cod_svc_eff:
            raise ValidationError('Código de tributação nacional do serviço (LC 116 / NBS) é obrigatório.')
        mun_inc_eff = det.municipio_incidencia or det.municipio_prestacao or documento.municipio
        if not mun_inc_eff or len(digits(mun_inc_eff)) != 7:
            raise ValidationError('Código IBGE de 7 dígitos do município de incidência do serviço é obrigatório.')

        estab = documento.estabelecimento
        org = documento.organization
        cnpj_emit = digits(getattr(estab, 'cnpj', '') or getattr(org, 'cnpj', ''))
        if len(cnpj_emit) != 14:
            raise ValidationError('CNPJ válido (14 dígitos) do prestador é obrigatório para NFS-e.')

        config = documento.configuracao_fiscal
        if not config or not config.habilitada:
            raise ValidationError('Configuração fiscal de NFS-e não habilitada nesta organização.')

    def converter_para_dados_dps(self, documento) -> DadosDPS:
        """Converte documento e parâmetros do tenant em estrutura canônica de DPS v1.00."""
        self.validar(documento)
        det = documento.detalhesnfse
        estab = documento.estabelecimento
        org = documento.organization
        tomador_obj = documento.cliente
        cfg_nfse = get_nfse_config(org, filial=estab)
        impostos_doc = documento.impostos if isinstance(documento.impostos, dict) else {}

        amb_str = str(documento.ambiente or cfg_nfse.get('ambiente') or self.ambiente or 'HOMOLOGACAO').upper()
        amb_enum = TipoAmbiente.PRODUCAO if amb_str == 'PRODUCAO' else TipoAmbiente.HOMOLOGACAO

        # Prestador
        cnpj_prestador = digits(getattr(estab, 'cnpj', '') or getattr(org, 'cnpj', ''))
        razao_prestador = (getattr(org, 'razao_social', '') or getattr(estab, 'nome', '') or 'Prestador').strip()
        im_prestador = (
            getattr(estab, 'inscricao_municipal', '')
            or cfg_nfse.get('inscricao_municipal')
            or ''
        ).strip()
        op_map = {
            '1': OpcaoSimplesNacional.NAO_OPTANTE,
            '2': OpcaoSimplesNacional.OPTANTE_ME_EPP,
            '3': OpcaoSimplesNacional.OPTANTE_MEI,
        }
        opcao_simples = op_map.get(
            str(impostos_doc.get('opcao_simples') or cfg_nfse.get('opcao_simples') or '2'),
            OpcaoSimplesNacional.OPTANTE_ME_EPP,
        )
        prestador = PrestadorDPS(
            cnpj=cnpj_prestador,
            razao_social=razao_prestador,
            inscricao_municipal=im_prestador or None,
            opcao_simples=opcao_simples,
            regime_especial=str(impostos_doc.get('regime_especial') or cfg_nfse.get('regime_especial') or '') or None,
        )

        # Tomador (usa snapshot editado na nota ou cadastro atual do cliente)
        toma_snap = (getattr(det, 'tomador_snapshot', None) or {}) if det else {}
        if tomador_obj or toma_snap:
            doc_tomador = digits(toma_snap.get('cpf_cnpj') or getattr(tomador_obj, 'cpf_cnpj', ''))
            nome_tomador = (toma_snap.get('nome_razao_social') or getattr(tomador_obj, 'nome_razao_social', '') or 'Tomador').strip()
        else:
            if amb_str == 'PRODUCAO':
                raise ValidationError('Selecione um cliente/tomador com CPF ou CNPJ para emissão em Produção.')
            doc_tomador = '22333444000155'
            nome_tomador = 'Tomador Homologação VERTYX'

        if amb_str == 'PRODUCAO' and len(doc_tomador) not in (11, 14):
            raise ValidationError('CPF/CNPJ válido do tomador é obrigatório para emissão oficial de NFS-e.')

        mun_prest_ibge = digits(det.municipio_prestacao or det.municipio_incidencia or documento.municipio).zfill(7)[:7]
        mun_incid_ibge = digits(det.municipio_incidencia or det.municipio_prestacao or documento.municipio).zfill(7)[:7]

        end_nac = None
        cid_toma = toma_snap.get('cidade') or (getattr(tomador_obj, 'cidade', '') if tomador_obj else '')
        lgr_toma = toma_snap.get('endereco') or (getattr(tomador_obj, 'endereco', '') if tomador_obj else '')
        if cid_toma or lgr_toma:
            ibge_toma = digits(
                toma_snap.get('codigo_municipio')
                or (getattr(tomador_obj, 'codigo_municipio', '') if tomador_obj else '')
                or mun_incid_ibge
            ).zfill(7)[:7]
            end_nac = EnderecoNacional(
                municipio_ibge=ibge_toma,
                cep=digits(toma_snap.get('cep') or (getattr(tomador_obj, 'cep', '') if tomador_obj else '') or '00000000').zfill(8)[:8],
                logradouro=lgr_toma or 'Não informado',
                numero=toma_snap.get('numero') or (getattr(tomador_obj, 'numero', '') if tomador_obj else '') or 'S/N',
                bairro=toma_snap.get('bairro') or (getattr(tomador_obj, 'bairro', '') if tomador_obj else '') or 'Centro',
                uf=(toma_snap.get('uf') or (getattr(tomador_obj, 'uf', '') if tomador_obj else '') or getattr(org, 'uf', '') or 'SE').upper()[:2],
                complemento=toma_snap.get('complemento') or (getattr(tomador_obj, 'complemento', None) if tomador_obj else None),
            )

        tomador = TomadorDPS(
            cnpj_cpf=doc_tomador or '22333444000155',
            razao_social_nome=nome_tomador,
            endereco=end_nac,
            email=toma_snap.get('email') or (getattr(tomador_obj, 'email_fiscal', '') or getattr(tomador_obj, 'email', None) if tomador_obj else None),
            telefone=toma_snap.get('telefone') or (getattr(tomador_obj, 'telefone', None) if tomador_obj else None),
            inscricao_municipal=toma_snap.get('inscricao_municipal') or (getattr(tomador_obj, 'inscricao_municipal', None) if tomador_obj else None),
            inscricao_estadual=toma_snap.get('inscricao_estadual') or (getattr(tomador_obj, 'inscricao_estadual', None) if tomador_obj else None),
            codigo_pais=toma_snap.get('codigo_pais') or (getattr(tomador_obj, 'codigo_pais', '1058') if tomador_obj else '1058') or '1058',
        )

        # Serviço e Tributação Municipal
        aliquota_raw = (
            det.aliquota_iss
            if getattr(det, 'aliquota_iss', None) is not None and det.aliquota_iss > 0
            else (impostos_doc.get('aliquota_iss') or cfg_nfse.get('aliquota_iss') or '0.00')
        )
        aliquota_iss = Decimal(str(aliquota_raw).replace(',', '.')).quantize(Decimal('0.01'))
        exig_map = {e.value: e for e in ExigibilidadeISS}
        ret_map = {r.value: r for r in TipoRetencaoISS}
        ret_code = '2' if getattr(det, 'iss_retido', False) else str(impostos_doc.get('retencao_iss') or cfg_nfse.get('retencao_iss') or '1')
        servico = ServicoDPS(
            codigo_tributacao_nacional=det.codigo_tributacao_nacional or det.codigo_servico or documento.codigo_servico,
            discriminacao=documento.descricao or cfg_nfse.get('natureza_operacao_nfse') or 'Prestação de Serviços',
            municipio_prestacao_ibge=mun_prest_ibge,
            exigibilidade_iss=exig_map.get(
                str(impostos_doc.get('exigibilidade_iss') or cfg_nfse.get('exigibilidade_iss') or '1'),
                ExigibilidadeISS.EXIGIVEL,
            ),
            aliquota_iss=aliquota_iss,
            tipo_retencao_iss=ret_map.get(ret_code, TipoRetencaoISS.NAO_RETIDO),
            codigo_municipio_incidencia=mun_incid_ibge,
            codigo_tributacao_municipal=det.codigo_tributacao_municipal or None,
            codigo_nbs=det.codigo_nbs or None,
            informacoes_complementares=det.informacoes_complementares or None,
        )

        valor_total = Decimal(str((det.valor_servicos if det.valor_servicos > 0 else documento.valor) or '0.00')).quantize(Decimal('0.01'))
        valores = ValoresDPS(
            valor_servicos=valor_total,
            valor_deducoes=Decimal(str(det.deducoes or '0.00')).quantize(Decimal('0.01')),
            valor_desconto_incondicionado=Decimal(str(det.desconto_incondicionado or '0.00')).quantize(Decimal('0.01')),
            valor_desconto_condicionado=Decimal(str(det.desconto_condicionado or '0.00')).quantize(Decimal('0.01')),
            retencao_pis=Decimal(str(det.valor_pis or '0.00')).quantize(Decimal('0.01')),
            retencao_cofins=Decimal(str(det.valor_cofins or '0.00')).quantize(Decimal('0.01')),
            retencao_inss=Decimal(str(det.valor_inss or '0.00')).quantize(Decimal('0.01')),
            retencao_ir=Decimal(str(det.valor_irrf or '0.00')).quantize(Decimal('0.01')),
            retencao_csll=Decimal(str(det.valor_csll or '0.00')).quantize(Decimal('0.01')),
            valor_ibs=Decimal(str(det.valor_ibs or '0.00')).quantize(Decimal('0.01')),
            valor_cbs=Decimal(str(det.valor_cbs or '0.00')).quantize(Decimal('0.01')),
            cst_ibscbs=det.cst_ibscbs or '',
            classificacao_tributaria=det.classificacao_tributaria or '',
        )

        serie_num = documento.serie_fiscal.serie if documento.serie_fiscal else (documento.serie or cfg_nfse.get('serie_dps') or '1')
        numero = int(digits(documento.numero) or 1)
        subst_chave = documento.substitui_documento.chave if documento.substitui_documento_id else ''

        return DadosDPS(
            serie=str(serie_num),
            numero_dps=numero,
            data_competencia=det.competencia.strftime('%Y-%m-%d') if det.competencia else timezone.localdate().isoformat(),
            data_hora_emissao=(documento.data_emissao_informada or timezone.now()).astimezone().isoformat(timespec='seconds'),
            ambiente=amb_enum,
            prestador=prestador,
            tomador=tomador,
            servico=servico,
            valores=valores,
            substituicao_chave_nfse=subst_chave or '',
        )

    def _resolver_credenciais_a1(
        self,
        org,
        chave_privada=None,
        certificado=None,
        cert_pem_path: str | None = None,
        key_pem_path: str | None = None,
    ) -> tuple[Any, Any, str | None, str | None, list[str]]:
        temp_files: list[str] = []
        if chave_privada is None or certificado is None:
            v_cert, v_key, v_cert_path, v_key_path = get_tenant_mtls_pem_paths(org)
            certificado = certificado or v_cert
            chave_privada = chave_privada or v_key
            cert_pem_path = cert_pem_path or v_cert_path
            key_pem_path = key_pem_path or v_key_path

        if certificado and chave_privada and not (cert_pem_path and key_pem_path):
            cert_pem_path, key_pem_path, temp_files = _materializar_pem_temporario(certificado, chave_privada)
        return certificado, chave_privada, cert_pem_path, key_pem_path, temp_files

    def emitir(
        self,
        solicitacao: SolicitacaoFiscal,
        chave_privada=None,
        certificado=None,
        *,
        cert_pem_path: str | None = None,
        key_pem_path: str | None = None,
        user=None,
        anexar_documentos: bool = False,
    ) -> dict[str, Any]:
        """Processa a emissão real (ou simulada quando configurado) na SEFIN Nacional."""
        doc = solicitacao.documento
        dados_dps = self.converter_para_dados_dps(doc)
        xml_bruto = dps_para_xml_bytes(dados_dps)

        amb_str = str(doc.ambiente or 'HOMOLOGACAO').upper()
        motor_cfg = doc.configuracao_fiscal.motor if doc.configuracao_fiscal else 'NFSE_ADN'
        is_live = (
            getattr(settings, 'FISCAL_NFSE_ADN_LIVE', False)
            and amb_str in ('HOMOLOGACAO', 'PRODUCAO')
            and motor_cfg != 'SIMULADOR'
        )
        if amb_str == 'PRODUCAO' and not is_live and not self._cliente_custom:
            raise ValidationError(
                'Emissão em PRODUÇÃO bloqueada no modo local/homologação: ative FISCAL_NFSE_ADN_LIVE ou selecione ambiente de Homologação/Simulação.'
            )

        certificado, chave_privada, cert_pem, key_pem, temp_files = self._resolver_credenciais_a1(
            doc.organization,
            chave_privada=chave_privada,
            certificado=certificado,
            cert_pem_path=cert_pem_path,
            key_pem_path=key_pem_path,
        )
        try:
            if is_live and (not certificado or not chave_privada or not cert_pem or not key_pem):
                raise ValidationError(
                    'Certificado Digital A1 (.pfx) com chave privada é obrigatório para emissão real no Padrão Nacional (SEFIN/ADN). '
                    'Acesse Fiscal -> Configuração e vincule o certificado A1 da organização.'
                )

            if chave_privada and certificado:
                xml_assinado = assinar_xml_dps(xml_bruto, chave_privada, certificado)
            else:
                xml_assinado = xml_bruto

            cliente = self._cliente_para(amb_str)
            resp: RespostaADN = cliente.emitir_dps(
                xml_assinado,
                cert_pem_path=cert_pem,
                key_pem_path=key_pem,
                simulacao=not is_live,
            )

            if not resp.sucesso:
                result_err = {
                    'status': 'REJEITADA',
                    'mensagem': resp.mensagem,
                    'erros': resp.erros,
                    'status_http': resp.status_http,
                    'documento_id': doc.pk,
                }
                solicitacao.resultado_simulado = result_err
                write(solicitacao)
                return result_err

            pdf_danfse = b''
            if is_live and resp.chave_acesso:
                pdf_danfse = cliente.baixar_danfse(
                    resp.chave_acesso,
                    cert_pem_path=cert_pem,
                    key_pem_path=key_pem,
                )
            if not pdf_danfse:
                danfse_dados = montar_danfse_payload_de_doc(
                    doc,
                    chave_acesso=resp.chave_acesso,
                    numero_nfse=resp.numero_nfse or str(doc.numero or 1),
                    aliquota_iss=dados_dps.servico.aliquota_iss,
                    inscricao_municipal=dados_dps.prestador.inscricao_municipal or '',
                )
                pdf_danfse = gerar_danfse_pdf(danfse_dados)

            xml_final = resp.xml_retorno if resp.xml_retorno else xml_assinado
            if anexar_documentos:
                actor = user or getattr(solicitacao, 'solicitante', None)
                anexar_artefatos_nfse(doc, actor, xml_bytes=xml_final, pdf_bytes=pdf_danfse, prefixo_titulo='NFS-e ADN')

            result = {
                'status': 'AUTORIZADA',
                'chave': resp.chave_acesso,
                'protocolo': resp.protocolo,
                'numero_nfse': resp.numero_nfse or str(doc.numero or 1),
                'mensagem': resp.mensagem,
                'xml_assinado': xml_assinado.decode('utf-8') if isinstance(xml_assinado, bytes) else str(xml_assinado),
                'xml_retorno': xml_final.decode('utf-8', errors='replace') if isinstance(xml_final, bytes) else str(xml_final),
                'danfse_pdf': pdf_danfse,
                'danfse_pdf_tamanho': len(pdf_danfse),
                'documento_id': doc.pk,
            }

            solicitacao.resultado_simulado = {k: v for k, v in result.items() if k != 'danfse_pdf'}
            write(solicitacao)
            return result
        finally:
            _limpar_temp_pem(temp_files)

    def consultar_documento(self, doc, *, user=None) -> dict[str, Any]:
        """Consulta NFS-e na SEFIN Nacional via chave de acesso (mTLS)."""
        if not doc.chave:
            raise ValidationError('Documento não possui chave de acesso para consulta na SEFIN Nacional.')
        amb_str = str(doc.ambiente or 'HOMOLOGACAO').upper()
        is_live = getattr(settings, 'FISCAL_NFSE_ADN_LIVE', False) and amb_str in ('HOMOLOGACAO', 'PRODUCAO')
        if amb_str == 'PRODUCAO' and not is_live and not self._cliente_custom:
            raise ValidationError('Cancelamento real em PRODUÇÃO requer FISCAL_NFSE_ADN_LIVE habilitado.')
        if amb_str == 'PRODUCAO' and not is_live and not self._cliente_custom:
            raise ValidationError('Consulta real em PRODUÇÃO requer FISCAL_NFSE_ADN_LIVE habilitado.')
        cert, key, cert_pem, key_pem, temp_files = self._resolver_credenciais_a1(doc.organization)
        try:
            if is_live and (not cert or not key or not cert_pem or not key_pem):
                raise ValidationError('Certificado Digital A1 obrigatório para consulta mTLS na SEFIN Nacional.')
            cliente = self._cliente_para(amb_str)
            resp = cliente.consultar_nfse(
                doc.chave,
                cert_pem_path=cert_pem,
                key_pem_path=key_pem,
                simulacao=not is_live,
            )
            if not resp.sucesso:
                raise ValidationError('; '.join(resp.erros or [resp.mensagem]))
            if resp.numero_nfse and doc.numero != resp.numero_nfse:
                doc.numero = resp.numero_nfse
            if resp.protocolo:
                doc.protocolo = resp.protocolo
            brutos = resp.dados_brutos if isinstance(resp.dados_brutos, dict) else {}
            situacao_ret = str(brutos.get('situacao') or brutos.get('status') or '').upper()
            xml_txt = resp.xml_retorno.decode('utf-8', errors='ignore') if resp.xml_retorno else ''
            if 'CANCEL' in situacao_ret or '<cStat>101</cStat>' in xml_txt or 'e101101' in xml_txt:
                doc.status = 'CANCELADA'
            elif doc.status not in ('CANCELADA', 'SUBSTITUIDA'):
                doc.status = 'AUTORIZADA'
                doc.autorizado_em = doc.autorizado_em or timezone.now()
            write(doc)
            if user and resp.xml_retorno:
                anexar_artefatos_nfse(doc, user, xml_bytes=resp.xml_retorno, prefixo_titulo='NFS-e ADN Consulta')
            return {'status': doc.status, 'chave': resp.chave_acesso or doc.chave, 'protocolo': doc.protocolo, 'numero_nfse': doc.numero}
        finally:
            _limpar_temp_pem(temp_files)

    def cancelar_documento(
        self,
        doc,
        justificativa: str,
        *,
        user=None,
        chave_privada=None,
        certificado=None,
    ) -> dict[str, Any]:
        """Registra evento e101101 de Cancelamento de NFS-e na SEFIN Nacional."""
        motivo = str(justificativa or '').strip()
        if len(motivo) < 15:
            raise ValidationError('Justificativa de cancelamento deve ter no mínimo 15 caracteres.')
        if doc.status != 'AUTORIZADA':
            raise ValidationError('Apenas NFS-e autorizadas podem ser canceladas.')
        if not doc.chave:
            raise ValidationError('NFS-e sem chave de acesso registrada para cancelamento.')

        amb_str = str(doc.ambiente or 'HOMOLOGACAO').upper()
        amb_enum = TipoAmbiente.PRODUCAO if amb_str == 'PRODUCAO' else TipoAmbiente.HOMOLOGACAO
        cnpj_autor = digits(getattr(doc.estabelecimento, 'cnpj', '') or getattr(doc.organization, 'cnpj', ''))
        xml_evt = evento_cancelamento_para_xml_bytes(doc.chave, cnpj_autor, amb_enum, motivo)

        is_live = getattr(settings, 'FISCAL_NFSE_ADN_LIVE', False) and amb_str in ('HOMOLOGACAO', 'PRODUCAO')
        if amb_str == 'PRODUCAO' and not is_live and not self._cliente_custom:
            raise ValidationError('Cancelamento real em PRODUÇÃO requer FISCAL_NFSE_ADN_LIVE habilitado.')
        cert, key, cert_pem, key_pem, temp_files = self._resolver_credenciais_a1(
            doc.organization,
            chave_privada=chave_privada,
            certificado=certificado,
        )
        try:
            if is_live and (not cert or not key or not cert_pem or not key_pem):
                raise ValidationError('Certificado Digital A1 obrigatório para cancelar NFS-e na SEFIN Nacional.')
            if cert and key:
                xml_evt_assinado = assinar_xml_evento(xml_evt, key, cert)
            else:
                xml_evt_assinado = xml_evt

            cliente = self._cliente_para(amb_str)
            resp = cliente.registrar_evento(
                doc.chave,
                xml_evt_assinado,
                cert_pem_path=cert_pem,
                key_pem_path=key_pem,
                simulacao=not is_live,
            )
            if not resp.sucesso:
                raise ValidationError('; '.join(resp.erros or [resp.mensagem]))
            return {
                'status': 'CANCELADA',
                'protocolo': resp.protocolo,
                'chave': doc.chave,
                'xml_evento': resp.xml_retorno or xml_evt_assinado,
                'mensagem': resp.mensagem,
            }
        finally:
            _limpar_temp_pem(temp_files)
