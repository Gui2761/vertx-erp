"""Geração do Termo de Retirada e Termo de Entrega/Devolução de Equipamento em PDF (ReportLab)."""
import base64
import hashlib
import io
from xml.sax.saxutils import escape
from django.core.exceptions import ValidationError
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from .models import Foto
from .storage import private_storage
from .templatetags.ordens_format import data_os


def _digest_json(data):
    import json
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def render_termo_bytes(termo):
    """Renderiza PDF auditado de Termo de Retirada ou Termo de Entrega com fotos, acessórios, patrimônio, série e assinaturas."""
    termo.validate_tenant()
    d = termo.snapshot_dados or {}
    if _digest_json(d) != termo.snapshot_sha256:
        raise ValidationError('Snapshot do termo não corresponde ao hash de integridade.')
    raw_resp = base64.b64decode(termo.assinatura_responsavel)
    if hashlib.sha256(raw_resp).hexdigest() != termo.assinatura_responsavel_sha256:
        raise ValidationError('Assinatura do responsável pela unidade violada.')
    if termo.assinatura_tecnico:
        raw_tec = base64.b64decode(termo.assinatura_tecnico)
        if hashlib.sha256(raw_tec).hexdigest() != termo.assinatura_tecnico_sha256:
            raise ValidationError('Assinatura do técnico violada.')

    output = io.BytesIO()
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle('TBody', fontSize=9, leading=12.5, spaceAfter=3, wordWrap='CJK'))
    styles.add(ParagraphStyle('TBold', fontSize=9.5, leading=13, spaceAfter=3, textColor=colors.HexColor('#111827'), wordWrap='CJK'))
    styles.add(ParagraphStyle('TCaption', fontSize=7.5, leading=10, spaceAfter=2, textColor=colors.HexColor('#4b5563'), wordWrap='CJK'))
    styles.add(ParagraphStyle('TTitle', fontSize=14, leading=18, textColor=colors.HexColor('#0f172a'), spaceAfter=3))
    styles.add(ParagraphStyle('TBand', fontSize=10, leading=13, textColor=colors.HexColor('#0f172a'), spaceAfter=0))

    def p(val, style='TBody'):
        text = str(val if val not in (None, '') else '-')
        return Paragraph(escape(text).replace('\n', '<br/>'), styles[style])

    def pb(label, val=''):
        lbl = f'<b>{escape(str(label))}</b>'
        body = f'<br/>{escape(str(val if val not in (None, "") else "-")).replace(chr(10), "<br/>")}' if val != '' else ''
        return Paragraph(lbl + body, styles['TBody'])

    story = []

    def band(title):
        tbl = Table([[Paragraph(f'<b>{escape(title)}</b>', styles['TBand'])]], colWidths=[172 * mm], hAlign='LEFT')
        tbl.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#e2e8f0')),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]))
        story.extend([tbl, Spacer(1, 2 * mm)])

    issuer = d.get('organization', {})
    info_lines = [
        f"<b>{escape(issuer.get('nome', 'VERTYX'))}</b>",
        escape(issuer.get('razao_social') or ''),
        f"CNPJ: {escape(issuer.get('cnpj') or '-')}",
        escape(f"{issuer.get('email') or ''} · {issuer.get('telefone') or ''}".strip(' ·')),
    ]
    left_header = Paragraph('<br/>'.join(line for line in info_lines if line), styles['TBody'])
    right_cell = Paragraph('', styles['TBody'])
    logo_key = issuer.get('logo_key')
    if logo_key:
        try:
            with private_storage.open(logo_key, 'rb') as fh:
                logo_img = Image(io.BytesIO(fh.read()))
                logo_img._restrictSize(32 * mm, 16 * mm)
                right_cell = logo_img
        except Exception:
            right_cell = Paragraph('', styles['TBody'])

    hdr = Table([[left_header, right_cell]], colWidths=[132 * mm, 40 * mm], hAlign='LEFT')
    hdr.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP')]))
    story.extend([hdr, Spacer(1, 3 * mm)])

    is_retirada = termo.tipo == 'RETIRADA'
    titulo_doc = 'TERMO DE RETIRADA DE EQUIPAMENTO PARA MANUTENÇÃO' if is_retirada else 'TERMO DE ENTREGA E DEVOLUÇÃO DE EQUIPAMENTO'
    story.append(Paragraph(f'<b>{titulo_doc}</b>', styles['TTitle']))
    story.append(Paragraph(
        f'<b>Termo:</b> {escape(termo.numero_termo)} · <b>OS:</b> {escape(d.get("ordem_numero", "-"))} · <b>Data/hora:</b> {escape(data_os(d.get("emitido_em", "")))}',
        styles['TBold'],
    ))
    story.append(Spacer(1, 3 * mm))

    band('1) Identificação do Cliente, Unidade e Ordem de Serviço')
    id_rows = [
        [pb('Cliente / Órgão', d.get('cliente')), pb('Contrato', d.get('contrato') or 'Sem vínculo contratual')],
        [pb('Unidade de Saúde / Local', d.get('unidade')), pb('Endereço', d.get('local'))],
        [pb('Responsável da Unidade', f"{d.get('responsavel_nome', '-')} ({d.get('responsavel_cargo') or '-'})"), pb('Documento / Matrícula', d.get('responsavel_documento') or '-')],
        [pb('Técnico / Responsável Execução', d.get('tecnico') or '-'), pb('Destino / Local de Custódia', d.get('destino_manutencao') or '-')],
    ]
    id_tbl = Table(id_rows, colWidths=[86 * mm, 86 * mm], hAlign='LEFT')
    id_tbl.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#cbd5e1')),
        ('INNERGRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#e2e8f0')),
        ('PADDING', (0, 0), (-1, -1), 4),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
    ]))
    story.extend([id_tbl, Spacer(1, 3 * mm)])

    band('2) Identificação do Equipamento, Patrimônio e Série')
    eq_rows = [
        [pb('Equipamento', d.get('equipamento_nome')), pb('Marca / Modelo', d.get('marca_modelo') or '-')],
        [pb('Patrimônio', d.get('patrimonio') or 'Não informado'), pb('Número de Série', d.get('numero_serie') or 'Não informado')],
        [pb('Classificação de Conservação', d.get('estado_geral_display') or '-'), pb('Condição Operacional', d.get('condicao_equipamento_display') or 'Não avaliada')],
    ]
    eq_tbl = Table(eq_rows, colWidths=[86 * mm, 86 * mm], hAlign='LEFT')
    eq_tbl.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#cbd5e1')),
        ('INNERGRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#e2e8f0')),
        ('PADDING', (0, 0), (-1, -1), 4),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
    ]))
    story.extend([eq_tbl, Spacer(1, 3 * mm)])

    band('3) Estado de Conservação, Acessórios e Observações')
    cond_rows = [
        [pb('Estado de Conservação Detalhado', d.get('estado_conservacao') or '-')],
        [pb('Acessórios Conferidos', d.get('acessorios') or 'Nenhum acessório adicional informado')],
        [pb('Motivo / Observações', d.get('motivo_ou_observacoes') or '-')],
    ]
    if not is_retirada and d.get('termo_retirada_numero'):
        cond_rows.append([pb('Referência da Retirada Original', f"{d.get('termo_retirada_numero')} · Acessórios na retirada: {d.get('termo_retirada_acessorios') or '-'}")])
    cond_tbl = Table(cond_rows, colWidths=[172 * mm], hAlign='LEFT')
    cond_tbl.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#cbd5e1')),
        ('INNERGRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#e2e8f0')),
        ('PADDING', (0, 0), (-1, -1), 4),
    ]))
    story.extend([cond_tbl, Spacer(1, 3 * mm)])

    band('4) Registros Fotográficos Vinculados ao Termo')
    fotos_info = d.get('fotos', [])
    if fotos_info:
        foto_cells = []
        for fmeta in fotos_info:
            foto_obj = Foto.objects.filter(pk=fmeta.get('id'), ordem_id=termo.ordem_id).first()
            if not foto_obj:
                continue
            try:
                with private_storage.open(foto_obj.arquivo.name, 'rb') as fh:
                    raw_img = fh.read()
                if hashlib.sha256(raw_img).hexdigest() != fmeta.get('sha256'):
                    raise ValidationError(f'Hash fotográfico inválido para foto #{foto_obj.pk}.')
                img = Image(io.BytesIO(raw_img))
                img._restrictSize(52 * mm, 38 * mm)
                leg = p(f"{fmeta.get('categoria') or 'Foto'}: {fmeta.get('descricao') or '-'}", 'TCaption')
                foto_cells.append([img, leg])
            except ValidationError:
                raise
            except Exception:
                foto_cells.append([p(f"Foto #{foto_obj.pk} indisponível no momento", 'TCaption')])
        if foto_cells:
            paired = []
            for idx in range(0, len(foto_cells), 2):
                left_c = foto_cells[idx]
                right_c = foto_cells[idx + 1] if idx + 1 < len(foto_cells) else Spacer(1, 1)
                paired.append([left_c, right_c])
            ftbl = Table(paired, colWidths=[86 * mm, 86 * mm], hAlign='LEFT')
            ftbl.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'), ('PADDING', (0, 0), (-1, -1), 4)]))
            story.extend([ftbl, Spacer(1, 3 * mm)])
        else:
            story.extend([p('Sem imagens anexadas diretamente neste termo.', 'TBody'), Spacer(1, 2 * mm)])
    else:
        story.extend([p('Sem fotos vinculadas a este termo.', 'TBody'), Spacer(1, 2 * mm)])

    band('5) Assinaturas e Termo de Responsabilidade')
    sig_resp_img = Image(io.BytesIO(raw_resp))
    sig_resp_img._restrictSize(64 * mm, 24 * mm)
    if termo.assinatura_tecnico:
        sig_tec_img = Image(io.BytesIO(base64.b64decode(termo.assinatura_tecnico)))
        sig_tec_img._restrictSize(64 * mm, 24 * mm)
        sig_row = [
            [sig_resp_img, pb(d.get('responsavel_nome'), d.get('responsavel_cargo') or 'Responsável pela Unidade')],
            [sig_tec_img, pb(d.get('tecnico') or d.get('usuario_registro'), 'Técnico / Executor Responsável')],
        ]
        sig_tbl = Table(sig_row, colWidths=[86 * mm, 86 * mm], hAlign='LEFT')
    else:
        sig_tbl = Table([[sig_resp_img, pb(d.get('responsavel_nome'), f"{d.get('responsavel_cargo') or 'Responsável pela Unidade'} · Técnico: {d.get('tecnico') or '-'}")]], colWidths=[86 * mm, 86 * mm], hAlign='LEFT')
    sig_tbl.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#cbd5e1')),
        ('INNERGRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#e2e8f0')),
        ('PADDING', (0, 0), (-1, -1), 6),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
    ]))
    story.extend([sig_tbl, Spacer(1, 3 * mm)])
    story.append(p(
        f"Integridade SHA-256 · Termo: {termo.snapshot_sha256} · Ass. Unidade: {termo.assinatura_responsavel_sha256[:24]}...",
        'TCaption',
    ))

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 7.5)
        canvas.setFillColor(colors.HexColor('#475569'))
        canvas.drawString(19 * mm, 12 * mm, f"{issuer.get('nome', 'VERTYX')} · {termo.numero_termo} · OS {d.get('ordem_numero', '')}")
        canvas.drawRightString(191 * mm, 12 * mm, f'Página {doc.page}')
        canvas.restoreState()

    SimpleDocTemplate(
        output,
        pagesize=A4,
        rightMargin=19 * mm,
        leftMargin=19 * mm,
        topMargin=16 * mm,
        bottomMargin=20 * mm,
        title=f'{termo.numero_termo} - {d.get("ordem_numero", "")}',
        author=issuer.get('nome', 'VERTYX'),
    ).build(story, onFirstPage=footer, onLaterPages=footer)
    return output.getvalue()
