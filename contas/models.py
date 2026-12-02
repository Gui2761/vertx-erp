from django.contrib.auth.models import AbstractUser
from django.db import models
from django.core.exceptions import ValidationError
from platform_core.tenancy import OrganizationOwned
from platform_core.access import effective_role


class Perfil(models.TextChoices):
    ADMINISTRADOR = "ADMIN", "Administrador"
    GESTOR = "GESTOR", "Gestor"
    GERENTE_ASSISTENCIA = "GERENTE_ASSISTENCIA", "Gerente da Assistência Técnica"
    TECNICO = "TECNICO", "Técnico"
    ESTOQUISTA = "ESTOQUE", "Estoquista"
    FINANCEIRO = "FINANCEIRO", "Financeiro"
    CONTABILIDADE = "CONTABILIDADE", "Contabilidade"
    CLIENTE = "CLIENTE", "Cliente do portal"
    SECRETARIO_SAUDE = "SECRETARIO_SAUDE", "Secretário de Saúde"
    SUPERVISOR_CONTRATO = "SUPERVISOR_CONTRATO", "Supervisor do Contrato"
    DIRETOR_HOSPITAL = "DIRETOR_HOSPITAL", "Diretor do Hospital"
    GERENTE_UBS = "GERENTE_UBS", "Gerente da UBS"
    PLANEJADOR = "PLANEJADOR", "Planejador"
    ATENDIMENTO = "ATENDIMENTO", "Atendimento"
    PAINEL = "PAINEL", "Somente painel operacional"
    PDV = 'PDV', 'Operador de PDV'
    VENDEDOR = 'VENDEDOR', 'Vendedor'
    COMPRAS = 'COMPRAS', 'Compras'
    RH = 'RH', 'Recursos humanos'
    PAINEL_TV = 'PAINEL_TV', 'Painel TV somente leitura'
    SERVIDOR_PUBLICO = 'SERVIDOR_PUBLICO', 'Servidor público (acesso municipal)'


class Usuario(AbstractUser):
    """
    Usuário do sistema. O cadastro de dados profissionais do técnico
    (especialidades, custo/hora, etc.) fica em Tecnico, vinculado
    opcionalmente a este usuário — uma pessoa pode existir como técnico
    sem ter login, e um login pode existir sem registro de técnico
    (ex.: financeiro, gestor).
    """

    perfil = models.CharField(
        max_length=25,
        choices=Perfil.choices,
        default=Perfil.TECNICO,
        verbose_name="Perfil de acesso",
    )
    telefone = models.CharField(max_length=20, blank=True)

    class Meta:
        verbose_name = "Usuário"
        verbose_name_plural = "Usuários"

    def __str__(self):
        return self.get_full_name() or self.username

    @property
    def is_administrador(self):
        return effective_role(self) == Perfil.ADMINISTRADOR

    @property
    def is_gestor(self):
        return effective_role(self) == Perfil.GESTOR

    @property
    def is_tecnico(self):
        return effective_role(self) == Perfil.TECNICO

    @property
    def is_estoquista(self):
        return effective_role(self) == Perfil.ESTOQUISTA

    @property
    def is_financeiro(self):
        return effective_role(self) == Perfil.FINANCEIRO


class Tecnico(OrganizationOwned):
    funcao = models.CharField('Função', max_length=100, blank=True)
    conselho = models.CharField(max_length=60, blank=True)
    numero_registro = models.CharField('Número do registro', max_length=100, blank=True)
    competencias = models.TextField('Competências', blank=True)
    """
    Ficha profissional do técnico. Separada da conta de acesso (Usuario)
    conforme pedido: um técnico pode existir sem login, e pode ser
    vinculado a um usuário depois.
    """

    usuario = models.ForeignKey(
        Usuario,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="fichas_tecnico",
        verbose_name="Conta de acesso vinculada",
    )
    nome = models.CharField(max_length=150)
    telefone = models.CharField(max_length=20, blank=True)
    whatsapp = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    especialidades = models.CharField(
        max_length=255,
        blank=True,
        help_text="Ex.: equipamentos odontológicos, ventiladores, autoclaves...",
    )
    registro_profissional = models.CharField(
        max_length=100, blank=True, help_text="Ex.: CREA, CRT, etc., quando aplicável."
    )
    jornada = models.CharField(
        max_length=100,
        blank=True,
        help_text="Ex.: Seg a sex, 08h-18h",
    )
    custo_hora = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Visível apenas para administradores e gestores.",
    )
    ativo = models.BooleanField(default=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Técnico"
        verbose_name_plural = "Técnicos"
        ordering = ["nome"]
        constraints = [models.UniqueConstraint(fields=['organization', 'usuario'], condition=models.Q(usuario__isnull=False), name='tecnico_usuario_por_org')]

    def __str__(self):
        return self.nome

    @property
    def whatsapp_digits(self):
        raw = self.whatsapp or self.telefone or ""
        digits = "".join(ch for ch in raw if ch.isdigit())
        if len(digits) in (10, 11):
            return f"55{digits}"
        elif len(digits) > 11 and digits.startswith("55"):
            return digits
        return digits

    @property
    def whatsapp_invite_url(self):
        digits = self.whatsapp_digits
        if not digits:
            return ""
        primeiro_nome = self.nome.split()[0] if self.nome else "Técnico"
        org_nome = getattr(self.organization, 'nome_fantasia', None) or getattr(self.organization, 'razao_social', None) or 'VERTYX'
        msg = (
            f"Olá {primeiro_nome}! Aqui está o seu acesso ao Aplicativo do Técnico VERTYX ({org_nome}).\n\n"
            f"📲 Acesse suas Demandas do Dia e Ordens de Serviço pelo link:\n"
            f"https://vertyxerp.com.br/tecnico/\n\n"
            f"💡 Como instalar no seu celular:\n"
            f"1. Abra o link no Chrome (Android) ou Safari (iPhone)\n"
            f"2. Toque no menu do navegador (ou Compartilhar) e selecione 'Adicionar à tela de início'\n"
            f"3. O aplicativo ficará instalado como PWA para você consultar as demandas e registrar atendimentos diariamente."
        )
        from urllib.parse import quote
        return f"https://wa.me/{digits}?text={quote(msg)}"

    def clean(self):
        super().clean()
        from platform_core.models import OrganizationMembership
        if self.usuario_id and not OrganizationMembership.objects.filter(organization_id=self.organization_id, user_id=self.usuario_id).exists():
            raise ValidationError({'usuario': 'Usuário deve possuir vínculo com esta organização.'})

    def save(self, *args, **kwargs):
        self.validate_tenant()
        self.clean()
        return super().save(*args, **kwargs)
