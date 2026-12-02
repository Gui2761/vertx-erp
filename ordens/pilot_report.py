"""Padrão 2 (Layout Relatório de Tarefas / Manutenção estilo Auvo): snapshot técnico + integridade SHA-256."""
import base64
import hashlib
import io
from xml.sax.saxutils import escape
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image, KeepTogether
from django.core.exceptions import ValidationError
from django.utils import timezone
from .models import Foto
from .storage import private_storage
from .services import digest
from .templatetags.ordens_format import data_os


def render(assinatura):
    assinatura.validate_tenant()
    d = assinatura.conferencia.dados
    issuer = d['organization']
    if issuer['id'] != str(assinatura.ordem.organization.public_id) or digest(d) != assinatura.conferencia.digest:
        raise ValidationError('Snapshot ou emissor inconsistente.')
    raw = base64.b64decode(assinatura.imagem)
    if hashlib.sha256(raw).hexdigest() != assinatura.imagem_sha256:
        raise ValidationError('Assinatura não corresponde ao hash.')

    output = io.BytesIO()
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle('OSBody', fontSize=9, leading=12.5, spaceAfter=3, wordWrap='CJK'))
    styles.add(ParagraphStyle('OSBold', fontSize=9.5, leading=13, spaceAfter=3, textColor=colors.HexColor('#111827'), wordWrap='CJK'))
    styles.add(ParagraphStyle('OSCaption', fontSize=7.5, leading=10, spaceAfter=2, textColor=colors.HexColor('#4b5563'), wordWrap='CJK'))
    styles.add(ParagraphStyle('OSTitle', fontSize=17, leading=21, textColor=colors.HexColor('#0f172a'), spaceAfter=4))
    styles.add(ParagraphStyle('OSBand', fontSize=10, leading=13, textColor=colors.HexColor('#0f172a'), spaceAfter=0))

    story = []

    def p(value, style='OSBody'):
        return Paragraph(escape(str(value if value not in (None, '') else '-')).replace('\n', '<br/>'), styles[style])

    def pb(label, value=''):
        lbl = f'<b>{escape(str(label))}</b>'
        val = f'<br/>{escape(str(value if value not in (None, "") else "-")).replace(chr(10), "<br/>")}' if value != '' else ''
        return Paragraph(lbl + val, styles['OSBody'])

    def band(title):
        tbl = Table([[Paragraph(f'<b>{escape(title)}</b>', styles['OSBand'])]], colWidths=[172 * mm], hAlign='LEFT')
        tbl.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#e2e8f0')),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]))
        story.extend([tbl, Spacer(1, 2 * mm)])

    # Cabeçalho topo: Dados do emitente à esquerda + logo à direita
    info_lines = [
        f"<b>{escape(issuer['nome'])}</b>",
        escape(issuer.get('razao_social') or ''),
        escape(' · '.join(filter(None, [
            f"Tel: {issuer['telefone']}" if issuer.get('telefone') else '',
            f"CNPJ: {issuer['cnpj']}" if issuer.get('cnpj') else '',
        ]))),
        escape(issuer.get('email') or ''),
        escape(issuer.get('details') or ''),
    ]
    left_hdr = Paragraph('<br/>'.join(line for line in info_lines if line), styles['OSBody'])
    right_hdr = Paragraph('', styles['OSCaption'])
    if issuer.get('logo_key'):
        try:
            with private_storage.open(issuer['logo_key'], 'rb') as f:
                logo = Image(io.BytesIO(f.read()))
            logo._restrictSize(44 * mm, 22 * mm)
            right_hdr = logo
        except (OSError, FileNotFoundError):
            pass
    hdr_tbl = Table(
        [[Paragraph(f'<b>Relatório de Atendimento · {escape(d["numero"])}</b>', styles['OSTitle']), ''],
         [left_hdr, right_hdr]],
        colWidths=[122 * mm, 50 * mm],
        hAlign='LEFT',
    )
    hdr_tbl.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (1, 1), (1, 1), 'RIGHT'),
        ('SPAN', (0, 0), (1, 0)),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    story.extend([hdr_tbl, Spacer(1, 3 * mm)])

    # Bloco Informações do cliente & Unidade
    band('Informações do cliente')
    cli_tbl = Table([
        [pb('Cliente', d['cliente']), pb('CPF/CNPJ', d['documento'])],
        [pb('Unidade / Local', f"{d['unidade']}\n{d['local']}"), pb('Contrato', d.get('contrato') or 'Avulso / Sem contrato')],
        [pb('Endereço cadastral', d['cliente_endereco']), pb('Responsável / Contato', f"{d.get('responsavel') or '-'}\n{d.get('cliente_telefone') or ''} {d.get('cliente_email') or ''}".strip())],
    ], colWidths=[108 * mm, 64 * mm], hAlign='LEFT')
    cli_tbl.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.4, colors.HexColor('#cbd5e1')),
        ('INNERGRID', (0, 0), (-1, -1), 0.3, colors.HexColor('#e2e8f0')),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
    ]))
    story.extend([cli_tbl, Spacer(1, 3 * mm)])

    # Bloco Ordem de Serviço / Tarefa
    band(f"Atendimento {d['numero']} (Versão {assinatura.ciclo} · {d.get('status', 'Finalizada')})")
    os_tbl = Table([
        [pb('Quem executou', f"{d['tecnico']} ({d['registro_profissional'] or 'Sem registro'})"), pb('Data / Hora', f"Início: {data_os(d['inicio'])}\nConclusão: {data_os(d['conclusao'])}")],
        [pb('Tipo de atendimento', d['tipo']), pb('Duração técnica', d.get('duracao_tecnica') or '-')],
        [pb('Orientação / Solicitação', d.get('defeito') or '-'), ''],
    ], colWidths=[108 * mm, 64 * mm], hAlign='LEFT')
    os_tbl.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.4, colors.HexColor('#cbd5e1')),
        ('INNERGRID', (0, 0), (-1, -1), 0.3, colors.HexColor('#e2e8f0')),
        ('SPAN', (0, 2), (1, 2)),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
    ]))
    story.extend([os_tbl, Spacer(1, 3 * mm)])

    # Relatório de Manutenção Preventiva/Corretiva (Numeração padrão Auvo 1..8)
    band('Relatório de Manutenção Preventiva / Corretiva')
    eq_desc = f"{d['equipamento']} | Fab./Mod.: {d.get('fabricante') or '-'} {d.get('modelo') or ''} | Série: {d.get('serie') or '-'} | Patrimônio: {d.get('patrimonio') or '-'} | Setor: {d.get('setor') or '-'}"
    story.append(pb('1) Equipamento:', eq_desc))
    story.append(Spacer(1, 2 * mm))

    story.append(pb('2) Foto do Equipamento / Evidências:', ''))
    sorted_photos = sorted(
        d['fotos'],
        key=lambda f: ({'Antes': 0, 'Durante': 1, 'Depois': 2}.get(f.get('categoria'), 3), f['id']),
    )
    if sorted_photos:
        cells = []
        row = []
        for item in sorted_photos:
            photo = Foto.objects.get(pk=item['id'], ordem=assinatura.ordem)
            with photo.arquivo.open('rb') as f:
                image_bytes = f.read()
            if hashlib.sha256(image_bytes).hexdigest() != item['sha256']:
                raise ValidationError('Foto não corresponde ao snapshot.')
            img = Image(io.BytesIO(image_bytes))
            img._restrictSize(52 * mm, 42 * mm)
            cap = p(f"{item.get('categoria') or 'Foto'} · {item.get('descricao') or ''} ({data_os(item['data'])})", 'OSCaption')
            row.append([img, cap])
            if len(row) == 3:
                cells.append(row)
                row = []
        if row:
            while len(row) < 3:
                row.append('')
            cells.append(row)
        photo_tbl = Table(cells, colWidths=[57 * mm, 57 * mm, 58 * mm], hAlign='LEFT')
        photo_tbl.setStyle(TableStyle([
            ('BOX', (0, 0), (-1, -1), 0.3, colors.HexColor('#cbd5e1')),
            ('INNERGRID', (0, 0), (-1, -1), 0.3, colors.HexColor('#e2e8f0')),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]))
        story.extend([photo_tbl, Spacer(1, 3 * mm)])
    else:
        story.append(p('Sem fotografias anexadas.'))

    problema_txt = '\n'.join(filter(None, [
        d.get('defeito') or '',
        f"Diagnóstico: {d['diagnostico']}" if d.get('diagnostico') else '',
        f"Causa provável: {d['causa_provavel']}" if d.get('causa_provavel') else '',
    ]))
    story.append(pb('3) Problema encontrado:', problema_txt or 'Não informado'))
    story.append(Spacer(1, 1.5 * mm))

    servico_txt = '\n'.join(filter(None, [
        d.get('servico_executado') or '',
        f"Solução aplicada: {d['solucao']}" if d.get('solucao') else '',
        f"Condição final: {d['condicao_final']}" if d.get('condicao_final') else '',
    ]))
    story.append(pb('4) Serviço executado:', servico_txt or 'Não informado'))
    story.append(Spacer(1, 1.5 * mm))

    if d.get('checklist'):
        chk_lines = []
        for item in d['checklist']:
            ans = item.get('resposta')
            if isinstance(ans, bool):
                ans = ('Conforme' if ans else 'Não conforme') if item.get('tipo') == 'CONFORMIDADE' else ('Sim' if ans else 'Não')
            if item.get('tipo') == 'FOTO' and ans:
                ans = f'Foto #{ans}'
            chk_lines.append(f"• {item['item']}: {'Concluído' if item.get('concluido') else 'Pendente'} {ans if ans is not None else ''} {item.get('unidade', '')} {item.get('observacao', '')}".strip())
        story.append(pb('Checklist / Testes e medições:', '\n'.join(chk_lines)))
        story.append(Spacer(1, 1.5 * mm))

    mat_lines = [d.get('pecas') or '', d.get('materiais') or '']
    for item in d.get('pecas_estoque', []):
        for lot in item.get('lotes', []):
            mat_lines.append(f"{item['sku']} | {item['tipo']} | Lote {lot['numero']} | Qtd {lot['quantidade']}")
    materiais_txt = '\n'.join(filter(None, mat_lines))
    story.append(pb('5) Materiais utilizados:', materiais_txt or '-'))
    story.append(Spacer(1, 1.5 * mm))

    obs_txt = '\n'.join(filter(None, [
        d.get('observacoes') or '',
        f"Recomendações: {d['recomendacoes']}" if d.get('recomendacoes') else '',
        f"Pendências: {d['pendencias']}" if d.get('pendencias') else '',
    ]))
    story.append(pb('6) Observações gerais / pendências:', obs_txt or '-'))
    story.append(Spacer(1, 3 * mm))

    # 7) Assinatura cliente + 8) Assinatura técnico
    sig_cli = Image(io.BytesIO(raw))
    sig_cli._restrictSize(72 * mm, 26 * mm)
    bloco_7 = [pb('7) Assinatura do cliente / responsável:', ''), sig_cli, p(f"Assinado por: {assinatura.nome} · {assinatura.cargo}", 'OSBold')]

    bloco_8 = [pb('8) Assinatura do técnico responsável:', '')]
    if assinatura.imagem_tecnico:
        tech_raw = base64.b64decode(assinatura.imagem_tecnico)
        if hashlib.sha256(tech_raw).hexdigest() != assinatura.imagem_tecnico_sha256:
            raise ValidationError('Assinatura técnica alterada.')
        sig_tec = Image(io.BytesIO(tech_raw))
        sig_tec._restrictSize(72 * mm, 26 * mm)
        bloco_8.extend([sig_tec, p(f"Assinado por: {d['tecnico']}", 'OSBold')])
    else:
        bloco_8.append(p(f"Registrado por: {d['tecnico']} ({assinatura.usuario})", 'OSBody'))

    sigs = Table([[bloco_7, bloco_8]], colWidths=[86 * mm, 86 * mm], hAlign='LEFT')
    sigs.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, -1), 0.3, colors.HexColor('#cbd5e1')),
        ('INNERGRID', (0, 0), (-1, -1), 0.3, colors.HexColor('#e2e8f0')),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))
    story.append(KeepTogether([
        sigs,
        Spacer(1, 2 * mm),
        Paragraph('<b>Assinaturas e integridade</b>', styles['OSBand']),
        Spacer(1, 1.5 * mm),
        p(f"Assinado eletronicamente em {timezone.localtime(assinatura.assinado_em).strftime('%d/%m/%Y %H:%M:%S %z')}", 'OSCaption'),
        p(f"Conferência SHA-256: {assinatura.conferencia.digest}", 'OSCaption'),
        p(f"Assinatura cliente SHA-256: {assinatura.imagem_sha256}", 'OSCaption'),
    ]))

    def footer(canvas, doc):
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(colors.HexColor('#526779'))
        canvas.drawString(19 * mm, 11 * mm, f"{issuer['nome'][:48]} | {d['numero']} | v{assinatura.ciclo}")
        canvas.drawRightString(191 * mm, 11 * mm, f'Página {doc.page}')

    SimpleDocTemplate(
        output,
        pagesize=A4,
        leftMargin=19 * mm,
        rightMargin=19 * mm,
        topMargin=14 * mm,
        bottomMargin=18 * mm,
        title=f"{d['numero']} - {issuer['nome']}",
        author=issuer['nome'],
        invariant=1,
    ).build(story, onFirstPage=footer, onLaterPages=footer)
    return output.getvalue()
