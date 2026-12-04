"""Modelos multi-tenant para WhatsApp Business Cloud API oficial (Meta)."""
from pathlib import PurePosixPath
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

from ordens.storage import private_storage
from .models import Validado


def _wa_media_path(instance, filename):
    org_uid = getattr(getattr(instance, 'organization', None), 'public_id', 'org')
    conv_id = getattr(instance, 'conversa_id', None) or 'geral'
    suffix = PurePosixPath(filename or 'arquivo.bin').suffix.lower()
    if len(suffix) > 12:
        suffix = '.bin'
    return f'organizations/{org_uid}/assistencia/whatsapp/{conv_id}/{uuid.uuid4().hex}{suffix}'


class ConfiguracaoWhatsApp(Validado):
    """Configuração isolada por organização para número próprio na Cloud API da Meta."""

    STATUS_CONEXAO_CHOICES = [
        ('NAO_CONFIGURADO', 'Não configurado'),
        ('PENDENTE_VERIFICACAO', 'Aguardando verificação Meta'),
        ('CONECTADO', 'Conectado e verificado'),
        ('ERRO', 'Erro de conexão / credenciais'),
    ]

    ativo = models.BooleanField('Ativar canal WhatsApp', default=False)
    waba_id = models.CharField('WABA ID (WhatsApp Business Account)', max_length=80, blank=True)
    phone_number_id = models.CharField('Phone Number ID (Meta)', max_length=80, blank=True)
    numero_exibicao = models.CharField('Número comercial (+55...)', max_length=30, blank=True)
    nome_exibicao = models.CharField('Nome verificado na Meta', max_length=150, blank=True)
    access_token_cifrado = models.TextField(blank=True, editable=False)
    app_secret_cifrado = models.TextField(blank=True, editable=False)
    verify_token = models.CharField('Verify Token (Webhook Meta)', max_length=120, blank=True)
    status_conexao = models.CharField(
        max_length=25,
        choices=STATUS_CONEXAO_CHOICES,
        default='NAO_CONFIGURADO',
    )
    ultimo_erro = models.TextField(blank=True)
    verificado_em = models.DateTimeField(null=True, blank=True)
    atualizado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
    )
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['organization'], name='whatsapp_config_por_org'),
            models.UniqueConstraint(
                fields=['phone_number_id'],
                condition=Q(phone_number_id__gt=''),
                name='whatsapp_phone_number_id_global_unico',
            ),
        ]

    def __str__(self):
        return f'WhatsApp {self.numero_exibicao or self.phone_number_id or self.organization}'

    @property
    def numero_digitos(self):
        return ''.join(ch for ch in (self.numero_exibicao or '') if ch.isdigit())

    @property
    def link_atendimento(self):
        return f'https://wa.me/{self.numero_digitos}' if self.numero_digitos else ''

    @property
    def token_configurado(self):
        return bool(self.access_token_cifrado)

    @property
    def app_secret_configurado(self):
        return bool(self.app_secret_cifrado)

    def clean(self):
        super().clean()
        self.phone_number_id = (self.phone_number_id or '').strip()
        self.waba_id = (self.waba_id or '').strip()
        self.verify_token = (self.verify_token or '').strip()
        if self.phone_number_id:
            dup = (
                type(self)._base_manager.filter(phone_number_id=self.phone_number_id)
                .exclude(organization_id=self.organization_id)
                .exists()
            )
            if dup:
                raise ValidationError({'phone_number_id': 'Este Phone Number ID já pertence a outra organização.'})


class WhatsAppConversa(Validado):
    """Thread de atendimento via navegador isolada por organização e número."""

    STATUS_CHOICES = [
        ('ABERTA', 'Aberta'),
        ('EM_ATENDIMENTO', 'Em atendimento'),
        ('RESOLVIDA', 'Resolvida'),
    ]

    configuracao = models.ForeignKey(
        ConfiguracaoWhatsApp,
        on_delete=models.PROTECT,
        related_name='conversas',
    )
    wa_id = models.CharField('WhatsApp ID do contato', max_length=40)
    contato_nome = models.CharField('Nome do contato', max_length=160, blank=True)
    contato_telefone = models.CharField('Telefone exibido', max_length=40, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='ABERTA')
    atribuido_para = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='whatsapp_conversas_atribuidas',
    )
    cliente = models.ForeignKey(
        'clientes.Cliente',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='whatsapp_conversas',
    )
    chamado = models.ForeignKey(
        'operacao.Chamado',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='whatsapp_conversas',
    )
    ordem = models.ForeignKey(
        'ordens.OrdemServico',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='whatsapp_conversas',
    )
    ultima_mensagem_cliente_em = models.DateTimeField(null=True, blank=True)
    ultima_mensagem_em = models.DateTimeField(null=True, blank=True)
    nao_lidas = models.PositiveIntegerField(default=0)
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-ultima_mensagem_em', '-pk']
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'configuracao', 'wa_id'],
                name='wa_conversa_unica_org_config_waid',
            ),
        ]

    def __str__(self):
        return f'{self.contato_nome or self.contato_telefone or self.wa_id}'

    @property
    def janela_24h_aberta(self):
        if not self.ultima_mensagem_cliente_em:
            return False
        return (timezone.now() - self.ultima_mensagem_cliente_em) <= timezone.timedelta(hours=24)

    @property
    def janela_24h_expira_em(self):
        if not self.ultima_mensagem_cliente_em:
            return None
        return self.ultima_mensagem_cliente_em + timezone.timedelta(hours=24)

    def clean(self):
        super().clean()
        if self.configuracao_id and self.organization_id and self.configuracao.organization_id != self.organization_id:
            raise ValidationError('Configuração WhatsApp pertence a outra organização.')
        for field_name in ('cliente', 'chamado', 'ordem'):
            rel = getattr(self, field_name)
            if rel is not None and rel.organization_id != self.organization_id:
                raise ValidationError({field_name: 'Vínculo pertence a outra organização.'})
        if self.atribuido_para_id and self.organization_id:
            if not self.atribuido_para.memberships.filter(organization_id=self.organization_id, status='ATIVO').exists():
                raise ValidationError({'atribuido_para': 'Atendente não pertence a esta organização.'})


class WhatsAppMensagem(Validado):
    """Histórico imutável por organização com status/erros de entrega da Meta Cloud API."""

    DIRECAO_CHOICES = [('ENTRADA', 'Recebida'), ('SAIDA', 'Enviada')]
    TIPO_CHOICES = [
        ('TEXTO', 'Texto'),
        ('TEMPLATE', 'Template aprovado Meta'),
        ('IMAGEM', 'Imagem'),
        ('DOCUMENTO', 'Documento'),
        ('AUDIO', 'Áudio'),
        ('VIDEO', 'Vídeo'),
    ]
    STATUS_ENTREGA_CHOICES = [
        ('RECEBIDA', 'Recebida'),
        ('ENVIANDO', 'Enviando'),
        ('ENVIADA', 'Enviada'),
        ('ENTREGUE', 'Entregue'),
        ('LIDA', 'Lida'),
        ('FALHA', 'Falha na entrega'),
    ]

    conversa = models.ForeignKey(WhatsAppConversa, on_delete=models.CASCADE, related_name='mensagens')
    direcao = models.CharField(max_length=10, choices=DIRECAO_CHOICES)
    tipo = models.CharField(max_length=20, choices=TIPO_CHOICES, default='TEXTO')
    wamid = models.CharField('WhatsApp Message ID', max_length=160, blank=True, db_index=True)
    conteudo = models.TextField('Conteúdo', blank=True)
    template_nome = models.CharField(max_length=120, blank=True)
    template_idioma = models.CharField(max_length=20, default='pt_BR', blank=True)
    template_parametros = models.JSONField(default=list, blank=True)
    anexo_arquivo = models.FileField(
        upload_to=_wa_media_path,
        storage=private_storage,
        max_length=500,
        null=True,
        blank=True,
    )
    anexo_nome = models.CharField(max_length=200, blank=True)
    anexo_mime = models.CharField(max_length=100, blank=True)
    meta_media_id = models.CharField(max_length=120, blank=True)
    status_entrega = models.CharField(
        max_length=20,
        choices=STATUS_ENTREGA_CHOICES,
        default='ENVIANDO',
    )
    erro_codigo = models.CharField(max_length=40, blank=True)
    erro_mensagem = models.TextField(blank=True)
    enviada_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='whatsapp_mensagens_enviadas',
    )
    timestamp_meta = models.DateTimeField(null=True, blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['criado_em', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'wamid'],
                condition=Q(wamid__gt=''),
                name='wa_mensagem_wamid_unico_org',
            ),
        ]

    def __str__(self):
        return f'{self.get_direcao_display()} · {self.conversa}'
