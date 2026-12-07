import base64
import binascii
import io
import math
from decimal import Decimal, InvalidOperation
from PIL import Image, ImageOps, UnidentifiedImageError
from django import forms
from .models import (
    OrdemServico,
    Status,
    StatusAtividadeTecnica,
    CondicaoEquipamentoOS,
    AtendimentoOS,
    TermoEquipamentoOS,
)
from platform_core.forms import TenantModelForm
from platform_core.validators import normalize_cnpj, validate_cnpj


class ClienteBasicoOSForm(forms.Form):
    cnpj = forms.CharField(label='CNPJ', max_length=18, validators=[validate_cnpj])
    nome_fantasia = forms.CharField(label='Nome fantasia', max_length=255)

    def clean_cnpj(self):
        cnpj = normalize_cnpj(self.cleaned_data['cnpj'])
        if not cnpj:
            raise forms.ValidationError('Informe o CNPJ do cliente.')
        return cnpj


def normalizar_foto_upload(arquivo):
    if arquivo.size > 10 * 1024 * 1024:
        raise forms.ValidationError('Foto deve ter no máximo 10 MB.')
    try:
        with Image.open(arquivo) as img:
            if img.width * img.height > 25_000_000:
                raise ValueError()
            img = ImageOps.exif_transpose(img).convert('RGB')
            img.thumbnail((2000, 2000))
            buffer = io.BytesIO()
            img.save(buffer, 'JPEG', quality=88)
    except (ValueError, OSError, Image.DecompressionBombError):
        raise forms.ValidationError('Imagem inválida ou grande demais.')
    from django.core.files.base import ContentFile
    return ContentFile(buffer.getvalue(), name='foto.jpg')


def normalizar_assinatura_png(value):
    try:
        if not value or not value.startswith('data:image/png;base64,'):
            raise ValueError()
        raw = base64.b64decode(value.split(',', 1)[1], validate=True)
        if len(raw) > 300000:
            raise ValueError()
        with Image.open(io.BytesIO(raw)) as img:
            if img.format != 'PNG' or not (100 <= img.width <= 1600 and 50 <= img.height <= 800):
                raise ValueError()
            rgba = img.convert('RGBA')
            white = Image.new('RGBA', rgba.size, 'white')
            white.alpha_composite(rgba)
            gray = white.convert('L')
            if sum(n for i, n in enumerate(gray.histogram()) if i < 220) < 30:
                raise ValueError()
            output = io.BytesIO()
            white.convert('RGB').save(output, 'PNG')
            raw = output.getvalue()
    except (ValueError, binascii.Error, OSError, UnidentifiedImageError, Image.DecompressionBombError):
        raise forms.ValidationError('Desenhe uma assinatura válida antes de confirmar.')
    return base64.b64encode(raw).decode('ascii')


class OrdemForm(TenantModelForm):
    ESSENTIAL_FIELDS = [
        'cliente', 'unidade', 'contrato', 'equipamento',
        'tipo_atendimento', 'prioridade', 'tecnico', 'agendada_para', 'defeito',
    ]
    revisao = forms.IntegerField(widget=forms.HiddenInput, required=False)

    class Meta:
        model = OrdemServico
        fields = [
            'cliente', 'unidade', 'equipamento', 'contrato', 'tecnico', 'auxiliares',
            'modelo_checklist', 'tipo_atendimento', 'prioridade', 'agendada_para', 'agendada_ate',
            'prazo', 'previsao_atendimento', 'defeito', 'diagnostico', 'condicao_equipamento',
            'condicao_final', 'pendencias_tecnicas', 'possui_pendencia_reparo', 'causa_provavel',
            'solucao', 'servico_executado', 'recomendacoes', 'materiais', 'pecas', 'horas',
            'deslocamento_km', 'observacoes', 'valor_cobranca', 'vencimento_cobranca',
        ]
        widgets = {name: forms.Textarea(attrs={'rows': 3}) for name in ['defeito', 'diagnostico', 'servico_executado', 'pecas', 'observacoes']}

    def __init__(self, *args, operacional=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.operacional = operacional
        # Campos aditivos de resultado técnico, independentes do cadastro físico.
        if operacional:
            for name in ['cliente', 'unidade', 'equipamento', 'contrato', 'tecnico', 'auxiliares', 'modelo_checklist', 'tipo_atendimento', 'prioridade', 'agendada_para', 'agendada_ate', 'prazo', 'defeito', 'valor_cobranca', 'vencimento_cobranca']:
                self.fields.pop(name)
        if 'equipamento' in self.fields:
            self.fields['equipamento'].required = False
            self.fields['equipamento'].label = 'Equipamento (opcional · filtrado por unidade)'
        if 'unidade' in self.fields:
            self.fields['unidade'].label = 'Unidade / UBS / Hospital'
        if 'defeito' in self.fields:
            self.fields['defeito'].label = 'Orientação / Problema relatado'
        self.fields['revisao'].initial = self.instance.revisao
        for name in ['agendada_para', 'agendada_ate', 'prazo']:
            if name in self.fields:
                self.fields[name].widget = forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M')
        if 'previsao_atendimento' in self.fields:
            self.fields['previsao_atendimento'].widget = forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d')
        for name, field in self.fields.items():
            if not isinstance(field.widget, (forms.HiddenInput, forms.CheckboxInput)):
                field.widget.attrs.setdefault('class', 'form-select' if isinstance(field.widget, forms.Select) else 'form-control')

    def essential_bound_fields(self):
        return [self[name] for name in self.ESSENTIAL_FIELDS if name in self.fields]

    def advanced_bound_fields(self):
        hidden_or_essential = set(self.ESSENTIAL_FIELDS) | {'revisao'}
        return [self[name] for name in self.fields if name not in hidden_or_essential]

    def _save_m2m(self):
        # Tenant-validated explicit through rows are written by ordens.services.
        pass

    def clean_valor_cobranca(self):
        return self.cleaned_data.get('valor_cobranca') or Decimal('0')

    def clean_horas(self):
        return self.cleaned_data.get('horas') or Decimal('0')

    def clean_deslocamento_km(self):
        return self.cleaned_data.get('deslocamento_km') or Decimal('0')


class GeoForm(forms.Form):
    resultado = forms.ChoiceField(choices=[(s, s) for s in ['OBTIDA', 'NEGADA', 'INDISPONIVEL', 'TIMEOUT', 'NAO_SUPORTADA']])
    latitude = forms.CharField(required=False)
    longitude = forms.CharField(required=False)
    precisao = forms.CharField(required=False)

    def clean(self):
        data = super().clean()
        if data.get('resultado') == 'OBTIDA':
            for name, limite in [('latitude', 90), ('longitude', 180)]:
                try:
                    value = Decimal(data.get(name, ''))
                    if not value.is_finite() or abs(value) > limite:
                        raise ValueError()
                    data[name] = value.quantize(Decimal('0.0000001'))
                except (InvalidOperation, ValueError):
                    self.add_error(name, 'Coordenada inválida.')
            try:
                value = float(data['precisao']) if data.get('precisao') else None
                if value is not None and (not math.isfinite(value) or value < 0):
                    raise ValueError()
                data['precisao'] = value
            except ValueError:
                self.add_error('precisao', 'Precisão inválida.')
        else:
            if any(data.get(k) for k in ['latitude', 'longitude', 'precisao']):
                raise forms.ValidationError('Uma tentativa sem sucesso não pode conter coordenadas.')
            data.update(latitude=None, longitude=None, precisao=None)
        return data


class FotoForm(forms.Form):
    from .models import Foto
    categoria = forms.ChoiceField(label='Categoria', choices=[('', 'Sem classificação')] + list(Foto._meta.get_field('categoria').choices), required=False, widget=forms.Select(attrs={'class': 'form-select'}))
    arquivo = forms.ImageField(widget=forms.FileInput(attrs={'accept': 'image/*', 'capture': 'environment', 'class': 'form-control'}))
    descricao = forms.CharField(label='Descrição (opcional)', max_length=255, required=False, widget=forms.TextInput(attrs={'class': 'form-control'}))

    def clean_arquivo(self):
        return normalizar_foto_upload(self.cleaned_data['arquivo'])


class AssinaturaForm(forms.Form):
    imagem_tecnico = forms.CharField(widget=forms.HiddenInput, max_length=400000, required=False)
    token = forms.CharField(widget=forms.HiddenInput)
    nome = forms.CharField(label='Nome completo', max_length=150)
    cargo = forms.CharField(label='Cargo / função', max_length=100)
    imagem = forms.CharField(widget=forms.HiddenInput, max_length=400000)
    confirmacao = forms.BooleanField(label='Conferi os dados acima e confirmo o recebimento do serviço.')

    def clean_imagem(self):
        return normalizar_assinatura_png(self.cleaned_data['imagem'])

    def clean_imagem_tecnico(self):
        value = self.cleaned_data.get('imagem_tecnico')
        return normalizar_assinatura_png(value) if value else ''


class ReabrirForm(forms.Form):
    justificativa = forms.CharField(min_length=10, max_length=2000, widget=forms.Textarea(attrs={'rows': 3, 'class': 'form-control'}))


class TransicaoStatusForm(forms.Form):
    status_os = forms.ChoiceField(label='Novo status da OS', choices=Status.choices, widget=forms.Select(attrs={'class': 'form-select'}))
    status_atividade = forms.ChoiceField(
        label='Status da atividade técnica',
        choices=[('', 'Automático conforme ação')] + list(StatusAtividadeTecnica.choices),
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    condicao_equipamento = forms.ChoiceField(
        label='Condição operacional do equipamento',
        choices=[('', 'Manter condição atual')] + list(CondicaoEquipamentoOS.choices),
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    previsao_atendimento = forms.DateField(
        label='Previsão de atendimento / retorno',
        required=False,
        widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'),
    )
    possui_pendencia_reparo = forms.BooleanField(
        label='Manter pendência de reparo/peça/devolução aberta (impede encerramento)',
        required=False,
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )
    observacoes = forms.CharField(
        label='Observações obrigatórias do registro',
        min_length=3,
        max_length=2000,
        widget=forms.Textarea(attrs={'rows': 2, 'class': 'form-control', 'placeholder': 'Descreva o motivo, andamento ou condição observada...'}),
    )


class ConcluirAtividadeForm(forms.Form):
    condicao_equipamento = forms.ChoiceField(
        label='Condição operacional atual do equipamento',
        choices=CondicaoEquipamentoOS.choices,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    status_os_destino = forms.ChoiceField(
        label='Situação em que a OS deve permanecer após esta atividade',
        choices=[
            (Status.ATIVIDADE_CONCLUIDA, 'Atividade concluída (aguardando validação/continuidade)'),
            (Status.AG_PECA, 'Aguardando peças'),
            (Status.AG_APROVACAO, 'Aguardando autorização'),
            (Status.EM_BANCADA, 'Em manutenção na bancada'),
            (Status.AG_DEVOLUCAO, 'Aguardando devolução'),
            (Status.SEM_REPARO, 'Sem possibilidade de reparo'),
        ],
        initial=Status.ATIVIDADE_CONCLUIDA,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    possui_pendencia_reparo = forms.BooleanField(
        label='Há pendência de peça, reparo ou devolução (não encerrar OS)',
        required=False,
        initial=True,
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )
    diagnostico = forms.CharField(label='Diagnóstico / achado desta atividade', required=False, widget=forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}))
    servico_executado = forms.CharField(label='Atividade técnica executada nesta visita', widget=forms.Textarea(attrs={'rows': 3, 'class': 'form-control'}))
    pendencias = forms.CharField(label='Pendências identificadas para próximos atendimentos', required=False, widget=forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}))
    deslocamento_km = forms.DecimalField(label='Deslocamento da visita (km)', required=False, min_value=Decimal('0'), widget=forms.NumberInput(attrs={'step': '0.1', 'class': 'form-control'}))
    observacoes = forms.CharField(label='Observações registradas no histórico', min_length=3, widget=forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}))


class NovaVisitaForm(forms.Form):
    tipo_visita = forms.ChoiceField(label='Tipo do novo atendimento / visita', choices=AtendimentoOS.TIPOS_VISITA, initial='RETORNO', widget=forms.Select(attrs={'class': 'form-select'}))
    condicao_equipamento = forms.ChoiceField(label='Condição inicial verificada', choices=[('', 'Manter atual')] + list(CondicaoEquipamentoOS.choices), required=False, widget=forms.Select(attrs={'class': 'form-select'}))
    observacoes = forms.CharField(label='Objetivo / observação do novo atendimento', min_length=3, widget=forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}))


class TermoEquipamentoForm(forms.Form):
    equipamento_nome = forms.CharField(label='Nome / identificação do equipamento', max_length=160, widget=forms.TextInput(attrs={'class': 'form-control'}))
    patrimonio = forms.CharField(label='Patrimônio', max_length=100, required=False, widget=forms.TextInput(attrs={'class': 'form-control'}))
    numero_serie = forms.CharField(label='Número de série', max_length=100, required=False, widget=forms.TextInput(attrs={'class': 'form-control'}))
    marca_modelo = forms.CharField(label='Marca / Modelo', max_length=160, required=False, widget=forms.TextInput(attrs={'class': 'form-control'}))
    acessorios = forms.CharField(label='Acessórios (cabos, sensores, fontes, suportes, etc.)', required=False, widget=forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}))
    estado_geral = forms.ChoiceField(label='Classificação de conservação', choices=TermoEquipamentoOS.ESTADOS_GERAIS, initial='BOM', widget=forms.Select(attrs={'class': 'form-select'}))
    estado_conservacao = forms.CharField(label='Estado de conservação detalhado', min_length=3, widget=forms.Textarea(attrs={'rows': 3, 'class': 'form-control', 'placeholder': 'Ex.: Carcaça íntegra, visor sem trincas, cabos conferidos...'}))
    condicao_equipamento = forms.ChoiceField(label='Condição operacional do equipamento', choices=CondicaoEquipamentoOS.choices, widget=forms.Select(attrs={'class': 'form-select'}))
    destino_manutencao = forms.CharField(label='Destino / local de custódia', max_length=160, required=False, widget=forms.TextInput(attrs={'class': 'form-control'}))
    motivo_ou_observacoes = forms.CharField(label='Observações / justificativa', required=False, widget=forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}))
    fotos_selecionadas = forms.MultipleChoiceField(label='Fotos da OS para incluir no PDF do termo', required=False, widget=forms.CheckboxSelectMultiple)
    nova_foto = forms.ImageField(label='Capturar / anexar foto neste ato (opcional)', required=False, widget=forms.FileInput(attrs={'accept': 'image/*', 'capture': 'environment', 'class': 'form-control'}))
    nova_foto_descricao = forms.CharField(label='Legenda da foto (opcional)', max_length=255, required=False, widget=forms.TextInput(attrs={'class': 'form-control'}))
    responsavel_nome = forms.CharField(label='Nome do responsável pela unidade', max_length=150, widget=forms.TextInput(attrs={'class': 'form-control'}))
    responsavel_cargo = forms.CharField(label='Cargo / setor', max_length=100, required=False, widget=forms.TextInput(attrs={'class': 'form-control'}))
    responsavel_documento = forms.CharField(label='Documento / matrícula (opcional)', max_length=60, required=False, widget=forms.TextInput(attrs={'class': 'form-control'}))
    assinatura_responsavel = forms.CharField(widget=forms.HiddenInput, max_length=400000)
    assinatura_tecnico = forms.CharField(widget=forms.HiddenInput, max_length=400000, required=False)
    concluir_atividade_apos_termo = forms.BooleanField(label='Concluir esta visita técnica mantendo a OS aberta para próximas etapas', required=False, initial=True, widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}))

    def __init__(self, *args, ordem=None, **kwargs):
        super().__init__(*args, **kwargs)
        if ordem is not None:
            choices = [(str(f.pk), f'Foto #{f.pk} · {f.get_categoria_display() or "Geral"} · {f.descricao or "Sem legenda"}') for f in ordem.fotos.order_by('pk')]
            self.fields['fotos_selecionadas'].choices = choices

    def clean_nova_foto(self):
        upload = self.cleaned_data.get('nova_foto')
        return normalizar_foto_upload(upload) if upload else None

    def clean_assinatura_responsavel(self):
        return normalizar_assinatura_png(self.cleaned_data.get('assinatura_responsavel', ''))

    def clean_assinatura_tecnico(self):
        value = self.cleaned_data.get('assinatura_tecnico', '')
        return normalizar_assinatura_png(value) if value else ''
