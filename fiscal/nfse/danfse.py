"""Gerador do DANFSE (Documento Auxiliar da NFS-e Nacional) em PDF com QR Code Oficial."""
import io
import qrcode
from decimal import Decimal
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle


def gerar_qrcode_bytes(url_consulta: str) -> io.BytesIO:
    """Gera o QR Code em memória para inclusão no PDF."""
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=4,
        border=1,
    )
    qr.add_data(url_consulta)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


def formatar_chave_50(chave: str) -> str:
    """Formata a chave nacional de 50 dígitos em blocos legíveis."""
    limpa = chave.replace(" ", "")
    return " ".join([limpa[i:i+4] for i in range(0, len(limpa), 4)])


def gerar_danfse_pdf(dados_nfse: dict) -> bytes:
    """Renderiza o documento auxiliar DANFSE em PDF segundo o leiaute do padrão nacional."""
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=12 * mm,
        leftMargin=12 * mm,
        topMargin=10 * mm,
        bottomMargin=10 * mm
    )

    styles = getSampleStyleSheet()
    
    style_title = ParagraphStyle(
        'DanfseTitle',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=11,
        leading=14,
        alignment=1,
        textColor=colors.HexColor('#0f172a')
    )
    
    style_subtitle = ParagraphStyle(
        'DanfseSubTitle',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=8,
        leading=10,
        alignment=1,
        textColor=colors.HexColor('#64748b')
    )
    
    style_label = ParagraphStyle(
        'DanfseLabel',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=7,
        leading=9,
        textColor=colors.HexColor('#475569')
    )
    
    style_val = ParagraphStyle(
        'DanfseValue',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor('#0f172a')
    )
    
    style_chave = ParagraphStyle(
        'DanfseChave',
        parent=styles['Normal'],
        fontName='Courier-Bold',
        fontSize=8,
        leading=10,
        alignment=1,
        textColor=colors.HexColor('#1e293b')
    )

    elements = []

    status_doc = str(dados_nfse.get('status') or '').upper()
    ambiente_doc = str(dados_nfse.get('ambiente') or '').upper()
    pre_viz = bool(dados_nfse.get('pre_visualizacao')) or status_doc in ('RASCUNHO', 'REJEITADA')

    # Tarja obrigatória de pré-visualização / rascunho / cancelada / homologação
    aviso_tarja = None
    aviso_bg = '#fff7ed'
    aviso_fg = '#9a3412'
    if status_doc == 'CANCELADA':
        aviso_tarja = 'NOTA FISCAL CANCELADA — SEM VALIDADE PARA COBRANÇA'
        aviso_bg, aviso_fg = '#fef2f2', '#991b1b'
    elif status_doc == 'SUBSTITUIDA':
        aviso_tarja = 'NOTA FISCAL SUBSTITUÍDA POR DOCUMENTO POSTERIOR'
        aviso_bg, aviso_fg = '#fffbeb', '#92400e'
    elif pre_viz:
        aviso_tarja = 'DOCUMENTO SEM VALIDADE FISCAL — PRÉ-VISUALIZAÇÃO / RASCUNHO DE CONFERÊNCIA'
        aviso_bg, aviso_fg = '#fef3c7', '#92400e'
    elif ambiente_doc in ('HOMOLOGACAO', 'SIMULACAO'):
        aviso_tarja = f'EMITIDA EM AMBIENTE DE {ambiente_doc} — SEM VALOR FISCAL'
        aviso_bg, aviso_fg = '#eff6ff', '#1e40af'

    if aviso_tarja:
        style_aviso = ParagraphStyle(
            'DanfseAviso',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=8.5,
            leading=11,
            alignment=1,
            textColor=colors.HexColor(aviso_fg),
        )
        t_av = Table([[Paragraph(aviso_tarja, style_aviso)]], colWidths=[188 * mm])
        t_av.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor(aviso_bg)),
            ('BOX', (0, 0), (-1, -1), 0.8, colors.HexColor(aviso_fg)),
            ('PADDING', (0, 0), (-1, -1), 4),
        ]))
        elements.append(t_av)
        elements.append(Spacer(1, 2.5 * mm))

    # 1. Cabeçalho
    header_text = [
        Paragraph("<b>DANFSE — Documento Auxiliar da Nota Fiscal de Serviço Eletrônica</b>", style_title),
        Paragraph("Sistema Nacional da NFS-e · Padrão Nacional / VERTYX Fiscal", style_subtitle),
    ]
    elements.extend(header_text)
    elements.append(Spacer(1, 3 * mm))

    # Chave e QR Code
    chave_acesso = dados_nfse.get('chave_acesso', '0' * 50)
    url_consulta = f"https://www.nfse.gov.br/consultapublica?chave={chave_acesso}"
    qr_buf = gerar_qrcode_bytes(url_consulta)
    qr_img = Image(qr_buf, width=26 * mm, height=26 * mm)

    periodo_exec = dados_nfse.get('periodo_execucao') or ''
    comp_line = f"<b>COMPETÊNCIA:</b> {dados_nfse.get('competencia', '-')}"
    if periodo_exec:
        comp_line += f" | <b>PERÍODO:</b> {periodo_exec}"

    info_box = [
        [
            Paragraph("<b>CHAVE DE ACESSO / IDENTIFICADOR</b>", style_label),
            Paragraph(f"<b>Nº DA NFS-E:</b> {dados_nfse.get('numero_nfse', '1')}", style_label),
        ],
        [
            Paragraph(formatar_chave_50(chave_acesso), style_chave),
            Paragraph(f"<b>EMISSÃO:</b> {dados_nfse.get('data_emissao', '-')}", style_val),
        ],
        [
            Paragraph("Consulte a autenticidade no Portal Nacional da NFS-e usando o QR Code ao lado.", style_subtitle),
            Paragraph(comp_line, style_val),
        ],
    ]

    t_info = Table(info_box, colWidths=[116 * mm, 44 * mm])
    t_info.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#94a3b8')),
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f8fafc')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('PADDING', (0, 0), (-1, -1), 4),
    ]))

    t_top = Table([[t_info, qr_img]], colWidths=[160 * mm, 28 * mm])
    t_top.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ALIGN', (1, 0), (1, 0), 'CENTER'),
    ]))
    elements.append(t_top)
    elements.append(Spacer(1, 2.5 * mm))

    # 2. Dados do Prestador
    prestador = dados_nfse.get('prestador', {})
    prest_rows = [
        [Paragraph("<b>EMITENTE / PRESTADOR DO SERVIÇO</b>", style_label), ""],
        [Paragraph(f"<b>Razão Social:</b> {prestador.get('razao_social', '-')}", style_val),
         Paragraph(f"<b>CNPJ:</b> {prestador.get('cnpj', '-')}", style_val)],
        [Paragraph(f"<b>Município:</b> {prestador.get('municipio', '-')}", style_val),
         Paragraph(f"<b>Inscrição Municipal:</b> {prestador.get('im', '-')}", style_val)],
    ]
    if prestador.get('endereco') or prestador.get('email'):
        prest_rows.append([
            Paragraph(f"<b>Endereço:</b> {prestador.get('endereco') or '-'}", style_val),
            Paragraph(f"<b>E-mail / Tel:</b> {prestador.get('email') or '-'} {prestador.get('telefone') or ''}".strip(), style_val),
        ])
    t_prest = Table(prest_rows, colWidths=[110 * mm, 78 * mm])
    t_prest.setStyle(TableStyle([
        ('SPAN', (0, 0), (1, 0)),
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e2e8f0')),
        ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#94a3b8')),
        ('PADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(t_prest)
    elements.append(Spacer(1, 2.5 * mm))

    # 3. Dados do Tomador
    tomador = dados_nfse.get('tomador', {})
    toma_rows = [
        [Paragraph("<b>TOMADOR DO SERVIÇO</b>", style_label), ""],
        [Paragraph(f"<b>Razão Social / Nome:</b> {tomador.get('razao_social_nome', '-')}", style_val),
         Paragraph(f"<b>CNPJ / CPF:</b> {tomador.get('cnpj_cpf', '-')}", style_val)],
        [Paragraph(f"<b>Endereço:</b> {tomador.get('endereco', '-')}", style_val),
         Paragraph(f"<b>E-mail:</b> {tomador.get('email', '-')}" + (f" | <b>IM:</b> {tomador.get('inscricao_municipal')}" if tomador.get('inscricao_municipal') else ''), style_val)],
    ]
    t_toma = Table(toma_rows, colWidths=[110 * mm, 78 * mm])
    t_toma.setStyle(TableStyle([
        ('SPAN', (0, 0), (1, 0)),
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e2e8f0')),
        ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#94a3b8')),
        ('PADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(t_toma)
    elements.append(Spacer(1, 2.5 * mm))

    # 4. Discriminação e Códigos do Serviço
    servico = dados_nfse.get('servico', {})
    cod_parts = [f"<b>CTN / Serviço:</b> {servico.get('codigo_tributacao', '01.07')}"]
    if servico.get('item_lc116'):
        cod_parts.append(f"<b>LC 116:</b> {servico.get('item_lc116')}")
    if servico.get('codigo_nbs'):
        cod_parts.append(f"<b>NBS:</b> {servico.get('codigo_nbs')}")
    if servico.get('codigo_tributacao_municipal'):
        cod_parts.append(f"<b>CTM:</b> {servico.get('codigo_tributacao_municipal')}")

    serv_rows = [
        [Paragraph("<b>DISCRIMINAÇÃO DOS SERVIÇOS</b>", style_label)],
        [Paragraph(str(servico.get('discriminacao', '-')).replace('\n', '<br/>'), style_val)],
        [Paragraph(' &nbsp;|&nbsp; '.join(cod_parts), style_label)],
    ]
    if servico.get('informacoes_complementares') or dados_nfse.get('dados_bancarios'):
        comp_txt = str(servico.get('informacoes_complementares') or '').replace('\n', '<br/>')
        serv_rows.append([Paragraph(f"<b>INFORMAÇÕES COMPLEMENTARES / BANCÁRIAS:</b><br/>{comp_txt or '-'}", style_val)])

    t_serv = Table(serv_rows, colWidths=[188 * mm])
    t_serv.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, 0), colors.HexColor('#e2e8f0')),
        ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#94a3b8')),
        ('INNERGRID', (0, 1), (-1, -1), 0.3, colors.HexColor('#e2e8f0')),
        ('PADDING', (0, 0), (-1, -1), 4.5),
    ]))
    elements.append(t_serv)
    elements.append(Spacer(1, 2.5 * mm))

    # 5. Quadro de Tributação Municipal, Retenções e Totais (DANFSe v2.0)
    valores = dados_nfse.get('valores', {})
    iss_ret_lbl = 'Retido pelo Tomador' if valores.get('iss_retido') else 'Não Retido'
    t_vals = Table([
        [
            Paragraph("<b>VALOR DO SERVIÇO</b>", style_label),
            Paragraph("<b>DEDUÇÕES / DESC.</b>", style_label),
            Paragraph("<b>BASE CÁLCULO</b>", style_label),
            Paragraph("<b>ALÍQUOTA</b>", style_label),
            Paragraph(f"<b>ISS ({iss_ret_lbl})</b>", style_label),
            Paragraph("<b>TOTAL RETENÇÕES</b>", style_label),
        ],
        [
            Paragraph(f"R$ {valores.get('valor_servicos', '0,00')}", style_val),
            Paragraph(f"R$ {valores.get('valor_deducoes', '0,00')}", style_val),
            Paragraph(f"R$ {valores.get('base_calculo', '0,00')}", style_val),
            Paragraph(f"{valores.get('aliquota', '0,00')}%", style_val),
            Paragraph(f"R$ {valores.get('valor_iss', '0,00')}", style_val),
            Paragraph(f"R$ {valores.get('total_retencoes', '0,00')}", style_val),
        ],
    ], colWidths=[31 * mm, 31 * mm, 31 * mm, 24 * mm, 37 * mm, 34 * mm])
    t_vals.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e2e8f0')),
        ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#94a3b8')),
        ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#cbd5e1')),
        ('PADDING', (0, 0), (-1, -1), 4),
        ('ALIGN', (0, 1), (-1, 1), 'CENTER'),
    ]))
    elements.append(t_vals)
    elements.append(Spacer(1, 2 * mm))

    # Retenções Federais & IBS/CBS & Valor Líquido Final
    t_totais = Table([
        [
            Paragraph("<b>IRRF</b>", style_label),
            Paragraph("<b>INSS</b>", style_label),
            Paragraph("<b>PIS</b>", style_label),
            Paragraph("<b>COFINS</b>", style_label),
            Paragraph("<b>CSLL</b>", style_label),
            Paragraph("<b>IBS / CBS</b>", style_label),
            Paragraph("<b>VALOR LÍQUIDO DA NFS-E</b>", style_label),
        ],
        [
            Paragraph(f"R$ {valores.get('valor_irrf', '0,00')}", style_val),
            Paragraph(f"R$ {valores.get('valor_inss', '0,00')}", style_val),
            Paragraph(f"R$ {valores.get('valor_pis', '0,00')}", style_val),
            Paragraph(f"R$ {valores.get('valor_cofins', '0,00')}", style_val),
            Paragraph(f"R$ {valores.get('valor_csll', '0,00')}", style_val),
            Paragraph(f"R$ {valores.get('valor_ibs', '0,00')} / R$ {valores.get('valor_cbs', '0,00')}", style_val),
            Paragraph(f"<b>R$ {valores.get('valor_liquido', '0,00')}</b>", style_val),
        ],
    ], colWidths=[22 * mm, 22 * mm, 22 * mm, 24 * mm, 22 * mm, 36 * mm, 40 * mm])
    t_totais.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e2e8f0')),
        ('BACKGROUND', (6, 1), (6, 1), colors.HexColor('#ecfdf5')),
        ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#94a3b8')),
        ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#cbd5e1')),
        ('PADDING', (0, 0), (-1, -1), 4),
        ('ALIGN', (0, 1), (-1, 1), 'CENTER'),
    ]))
    elements.append(t_totais)

    doc.build(elements)
    return buffer.getvalue()
