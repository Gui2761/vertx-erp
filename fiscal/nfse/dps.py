"""Gerador do XML oficial da DPS (Declaração de Prestação de Serviços) da NFS-e Nacional."""
import re
from decimal import Decimal
from lxml import etree
from .contracts import DadosDPS, TipoAmbiente

NAMESPACE_NFSE = "http://www.sped.fazenda.gov.br/nfse"


def formatar_decimal(valor: Decimal) -> str:
    """Formata valor decimal com duas casas decimais."""
    return f"{valor:.2f}"


def gerar_chave_dps(dados: DadosDPS) -> str:
    """Gera o identificador único da DPS no padrão nacional (42 dígitos)."""
    cnpj_limpo = re.sub(r'\D', '', dados.prestador.cnpj)
    serie_formatada = f"{dados.serie[:5]:0>5}"
    n_dps_formatado = f"{dados.numero_dps:0>14}"
    tipo_insc = '1' if len(cnpj_limpo) == 14 else '2'
    chave = (
        f"{dados.servico.municipio_prestacao_ibge:0>7}"
        f"{dados.ambiente.value}"
        f"{tipo_insc}"
        f"{cnpj_limpo:0>14}"
        f"{serie_formatada}"
        f"{n_dps_formatado}"
    )
    return chave


def construir_xml_dps(dados: DadosDPS) -> etree._Element:
    """Monta a árvore de elementos XML da DPS em conformidade com o schema v1.00 do ADN."""
    chave_dps = gerar_chave_dps(dados)
    id_dps = f"DPS{chave_dps}"

    nsmap = {None: NAMESPACE_NFSE}
    root = etree.Element("DPS", versao="1.00", nsmap=nsmap)
    inf_dps = etree.SubElement(root, "infDPS", Id=id_dps)

    # Identificação da DPS
    etree.SubElement(inf_dps, "tpAmb").text = dados.ambiente.value
    etree.SubElement(inf_dps, "dhEmi").text = dados.data_hora_emissao
    etree.SubElement(inf_dps, "verAplic").text = dados.versao_aplicacao
    etree.SubElement(inf_dps, "serie").text = str(dados.serie)
    etree.SubElement(inf_dps, "nDPS").text = str(dados.numero_dps)
    etree.SubElement(inf_dps, "dCompet").text = dados.data_competencia
    etree.SubElement(inf_dps, "tpEmit").text = "1"  # Prestador
    etree.SubElement(inf_dps, "cLocEmi").text = dados.servico.municipio_prestacao_ibge

    if getattr(dados, "substituicao_chave_nfse", ""):
        subst = etree.SubElement(inf_dps, "subst")
        etree.SubElement(subst, "chSubstda").text = str(dados.substituicao_chave_nfse).strip()
        etree.SubElement(subst, "cMotivo").text = str(getattr(dados, "substituicao_codigo_motivo", "01") or "01")
        if getattr(dados, "substituicao_motivo", ""):
            etree.SubElement(subst, "xMotivo").text = str(dados.substituicao_motivo)[:255]

    # Prestador do Serviço
    prest = etree.SubElement(inf_dps, "prest")
    cnpj_prest = re.sub(r'\D', '', dados.prestador.cnpj)
    etree.SubElement(prest, "CNPJ").text = cnpj_prest
    if dados.prestador.inscricao_municipal:
        etree.SubElement(prest, "IM").text = dados.prestador.inscricao_municipal
    etree.SubElement(prest, "xNome").text = dados.prestador.razao_social[:150]
    reg_trib = etree.SubElement(prest, "regTrib")
    etree.SubElement(reg_trib, "opSimpNac").text = dados.prestador.opcao_simples.value
    if dados.prestador.regime_especial:
        etree.SubElement(reg_trib, "regEspTrib").text = str(dados.prestador.regime_especial)

    # Tomador do Serviço
    toma = etree.SubElement(inf_dps, "toma")
    doc_toma = re.sub(r'\D', '', dados.tomador.cnpj_cpf)
    if len(doc_toma) == 14:
        etree.SubElement(toma, "CNPJ").text = doc_toma
    elif doc_toma:
        etree.SubElement(toma, "CPF").text = doc_toma.zfill(11)[:11]
    if getattr(dados.tomador, "inscricao_municipal", None):
        etree.SubElement(toma, "IM").text = str(dados.tomador.inscricao_municipal)[:30]
    etree.SubElement(toma, "xNome").text = dados.tomador.razao_social_nome[:150]

    if dados.tomador.endereco and dados.tomador.endereco.municipio_ibge:
        end = etree.SubElement(toma, "end")
        end_nac = etree.SubElement(end, "endNac")
        etree.SubElement(end_nac, "cMun").text = re.sub(r'\D', '', dados.tomador.endereco.municipio_ibge).zfill(7)[:7]
        etree.SubElement(end_nac, "CEP").text = re.sub(r'\D', '', dados.tomador.endereco.cep or '').zfill(8)[:8]
        etree.SubElement(end, "xLgr").text = (dados.tomador.endereco.logradouro or 'Não informado')[:125]
        etree.SubElement(end, "nro").text = (dados.tomador.endereco.numero or 'S/N')[:10]
        if dados.tomador.endereco.complemento:
            etree.SubElement(end, "xCpl").text = dados.tomador.endereco.complemento[:60]
        etree.SubElement(end, "xBairro").text = (dados.tomador.endereco.bairro or 'Centro')[:60]

    if dados.tomador.telefone:
        etree.SubElement(toma, "fone").text = re.sub(r'\D', '', dados.tomador.telefone)[:11]
    if dados.tomador.email:
        etree.SubElement(toma, "email").text = dados.tomador.email[:80]

    # Detalhes do Serviço
    serv = etree.SubElement(inf_dps, "serv")
    loc_prest = etree.SubElement(serv, "locPrest")
    etree.SubElement(loc_prest, "cLocPrestacao").text = dados.servico.municipio_prestacao_ibge

    c_serv = etree.SubElement(serv, "cServ")
    codigo_trib = re.sub(r'\D', '', dados.servico.codigo_tributacao_nacional)
    etree.SubElement(c_serv, "cTribNac").text = codigo_trib
    if getattr(dados.servico, "codigo_tributacao_municipal", None):
        etree.SubElement(c_serv, "cTribMun").text = str(dados.servico.codigo_tributacao_municipal)[:20]
    etree.SubElement(c_serv, "xDescServ").text = dados.servico.discriminacao[:2000]
    if getattr(dados.servico, "codigo_nbs", None):
        nbs_clean = re.sub(r'\D', '', dados.servico.codigo_nbs)
        if nbs_clean:
            etree.SubElement(c_serv, "cNBS").text = nbs_clean[:9]
    if getattr(dados.servico, "informacoes_complementares", None):
        info_compl = etree.SubElement(serv, "infoCompl")
        etree.SubElement(info_compl, "xInfComp").text = str(dados.servico.informacoes_complementares)[:2000]

    # Valores e Tributos
    valores = etree.SubElement(inf_dps, "valores")
    v_serv_prest = etree.SubElement(valores, "vServPrest")
    etree.SubElement(v_serv_prest, "vServ").text = formatar_decimal(dados.valores.valor_servicos)

    if dados.valores.valor_desconto_incondicionado > 0 or dados.valores.valor_desconto_condicionado > 0:
        v_desc = etree.SubElement(valores, "vDescCondIncond")
        if dados.valores.valor_desconto_incondicionado > 0:
            etree.SubElement(v_desc, "vDescIncond").text = formatar_decimal(dados.valores.valor_desconto_incondicionado)
        if dados.valores.valor_desconto_condicionado > 0:
            etree.SubElement(v_desc, "vDescCond").text = formatar_decimal(dados.valores.valor_desconto_condicionado)

    if dados.valores.valor_deducoes > 0:
        v_ded_red = etree.SubElement(valores, "vDedRed")
        etree.SubElement(v_ded_red, "vDR").text = formatar_decimal(dados.valores.valor_deducoes)

    trib = etree.SubElement(valores, "trib")
    trib_mun = etree.SubElement(trib, "tribMun")
    etree.SubElement(trib_mun, "tribISSQN").text = dados.servico.exigibilidade_iss.value
    etree.SubElement(trib_mun, "vBC").text = formatar_decimal(dados.valores.base_calculo_iss)
    etree.SubElement(trib_mun, "pAliq").text = formatar_decimal(dados.servico.aliquota_iss)
    iss_calculado = dados.valores.calcular_iss(dados.servico.aliquota_iss)
    etree.SubElement(trib_mun, "vISSQN").text = formatar_decimal(iss_calculado)
    etree.SubElement(trib_mun, "tpRetISSQN").text = dados.servico.tipo_retencao_iss.value

    if any(
        getattr(dados.valores, f) > 0
        for f in ("retencao_pis", "retencao_cofins", "retencao_inss", "retencao_ir", "retencao_csll")
    ):
        trib_fed = etree.SubElement(trib, "tribFed")
        if dados.valores.retencao_pis > 0 or dados.valores.retencao_cofins > 0:
            piscofins = etree.SubElement(trib_fed, "piscofins")
            etree.SubElement(piscofins, "CST").text = "01"
            if dados.valores.retencao_pis > 0:
                etree.SubElement(piscofins, "vPis").text = formatar_decimal(dados.valores.retencao_pis)
            if dados.valores.retencao_cofins > 0:
                etree.SubElement(piscofins, "vCofins").text = formatar_decimal(dados.valores.retencao_cofins)
        if dados.valores.retencao_inss > 0:
            etree.SubElement(trib_fed, "vRetCP").text = formatar_decimal(dados.valores.retencao_inss)
        if dados.valores.retencao_ir > 0:
            etree.SubElement(trib_fed, "vRetIRRF").text = formatar_decimal(dados.valores.retencao_ir)
        if dados.valores.retencao_csll > 0:
            etree.SubElement(trib_fed, "vRetCSLL").text = formatar_decimal(dados.valores.retencao_csll)

    if getattr(dados.valores, "valor_ibs", Decimal("0")) > 0 or getattr(dados.valores, "valor_cbs", Decimal("0")) > 0:
        ibscbs = etree.SubElement(valores, "IBSCBS")
        etree.SubElement(ibscbs, "CST").text = getattr(dados.valores, "cst_ibscbs", "") or "000"
        etree.SubElement(ibscbs, "cClassTrib").text = getattr(dados.valores, "classificacao_tributaria", "") or "000001"
        if dados.valores.valor_ibs > 0:
            etree.SubElement(ibscbs, "vIBS").text = formatar_decimal(dados.valores.valor_ibs)
        if dados.valores.valor_cbs > 0:
            etree.SubElement(ibscbs, "vCBS").text = formatar_decimal(dados.valores.valor_cbs)

    return root


def dps_para_xml_bytes(dados: DadosDPS) -> bytes:
    """Gera os bytes XML brutos prontos para assinatura e validação."""
    element = construir_xml_dps(dados)
    return etree.tostring(element, encoding="utf-8", xml_declaration=True, pretty_print=True)


def construir_xml_cancelamento_nfse(
    chave_acesso: str,
    cnpj_autor: str,
    ambiente: TipoAmbiente,
    justificativa: str,
    *,
    codigo_motivo: str = "1",
    n_seq: int = 1,
    dh_evento: str | None = None,
    ver_aplic: str = "VERTYX_1.0",
) -> etree._Element:
    """Monta XML `<pedRegEvento>` (evento `e101101`) para cancelamento oficial na Sefin Nacional."""
    from datetime import datetime, timezone

    chave = str(chave_acesso or "").strip()
    if len(chave) < 40:
        raise ValueError("Chave de acesso da NFS-e inválida para cancelamento.")
    cnpj_limpo = re.sub(r"\D", "", str(cnpj_autor or "")).zfill(14)[:14]
    motivo_txt = str(justificativa or "").strip()
    if len(motivo_txt) < 15:
        raise ValueError("Justificativa de cancelamento deve ter no mínimo 15 caracteres.")

    id_ped_reg = f"PRE{chave}101101{int(n_seq):03d}"
    dh = dh_evento or datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    root = etree.Element("pedRegEvento", versao="1.00", nsmap={None: NAMESPACE_NFSE})
    inf = etree.SubElement(root, "infPedReg", Id=id_ped_reg)
    etree.SubElement(inf, "tpAmb").text = ambiente.value
    etree.SubElement(inf, "verAplic").text = ver_aplic
    etree.SubElement(inf, "dhEvento").text = dh
    etree.SubElement(inf, "CNPJAutor").text = cnpj_limpo
    etree.SubElement(inf, "chNFSe").text = chave
    etree.SubElement(inf, "nPedRegEvento").text = f"{int(n_seq):03d}"

    ev = etree.SubElement(inf, "e101101")
    etree.SubElement(ev, "xDesc").text = "Cancelamento de NFS-e"
    etree.SubElement(ev, "cMotivo").text = str(codigo_motivo or "1")
    etree.SubElement(ev, "xMotivo").text = motivo_txt[:255]
    return root


def evento_cancelamento_para_xml_bytes(
    chave_acesso: str,
    cnpj_autor: str,
    ambiente: TipoAmbiente,
    justificativa: str,
    **kwargs,
) -> bytes:
    """Serializa o pedido de cancelamento (`pedRegEvento`) em bytes UTF-8 para assinatura XMLDSig."""
    element = construir_xml_cancelamento_nfse(
        chave_acesso, cnpj_autor, ambiente, justificativa, **kwargs
    )
    return etree.tostring(element, encoding="utf-8", xml_declaration=True, pretty_print=True)
