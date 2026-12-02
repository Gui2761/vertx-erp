import uuid
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from decimal import Decimal
from django.db import models
from django.utils import timezone
from .storage import private_storage
from platform_core.tenancy import OrganizationOwned, TenantOwned, TenantQuerySet, TenantManager


class HistoricoQuerySet(TenantQuerySet):
    def update(self, **kwargs):
        raise ValidationError('Use o fluxo auditado; atualização em lote não é permitida.')

    def bulk_update(self, *args, **kwargs):
        raise ValidationError('Use o fluxo auditado; atualização em lote não é permitida.')

    def delete(self):
        raise ValidationError('Ordens e históricos não podem ser excluídos.')


class Status(models.TextChoices):
    ABERTA = 'ABERTA', 'Aberta'
    AUTORIZADA = 'AUTORIZADA', 'Autorizada'
    AGENDADA = 'AGENDADA', 'Agendada'
    DESLOCAMENTO = 'DESLOCAMENTO', 'Em deslocamento'
    EXECUCAO = 'EXECUCAO', 'Em atendimento'
    AG_PECA = 'AG_PECA', 'Aguardando peças'
    AG_APROVACAO = 'AG_APROVACAO', 'Aguardando autorização'
    AG_CLIENTE = 'AG_CLIENTE', 'Aguardando cliente'
    EQ_RETIRADO = 'EQ_RETIRADO', 'Equipamento retirado para manutenção'
    EM_BANCADA = 'EM_BANCADA', 'Em manutenção na bancada'
    AG_DEVOLUCAO = 'AG_DEVOLUCAO', 'Aguardando devolução'
    ATIVIDADE_CONCLUIDA = 'ATIVIDADE_CONCLUIDA', 'Atividade concluída'
    EQ_DEVOLVIDO = 'EQ_DEVOLVIDO', 'Equipamento devolvido'
    SEM_REPARO = 'SEM_REPARO', 'Sem possibilidade de reparo'
    AG_ACEITE_UNIDADE = 'AG_ACEITE_UNIDADE', 'Aguardando aceite da unidade'
    FINALIZADA = 'FINALIZADA', 'Finalizada'
    APROVADA = 'APROVADA', 'Aprovada'
    FATURADA = 'FATURADA', 'Faturada'
    CANCELADA = 'CANCELADA', 'Cancelada'


class StatusAtividadeTecnica(models.TextChoices):
    NAO_INICIADA = 'NAO_INICIADA', 'Não iniciada'
    EM_DESLOCAMENTO = 'EM_DESLOCAMENTO', 'Em deslocamento'
    EM_ATENDIMENTO = 'EM_ATENDIMENTO', 'Em atendimento'
    PAUSADA = 'PAUSADA', 'Pausada / aguardando'
    ATIVIDADE_CONCLUIDA = 'ATIVIDADE_CONCLUIDA', 'Atividade concluída'
    CANCELADA = 'CANCELADA', 'Cancelada'


class CondicaoEquipamentoOS(models.TextChoices):
    OK = 'OK', 'Funcionando'
    RESTRICAO = 'RESTRICAO', 'Funcionando com restrição'
    INOPERANTE = 'INOPERANTE', 'Inoperante'
    DESATIVADO = 'DESATIVADO', 'Desativado'
    NAO_TESTADO = 'NAO_TESTADO', 'Não testado'


STATUS_ENCERRADOS_OS = (
    Status.FINALIZADA,
    Status.APROVADA,
    Status.FATURADA,
    Status.CANCELADA,
)

STATUS_BLOQUEIO_ENCERRAMENTO = (
    Status.AG_PECA,
    Status.AG_APROVACAO,
    Status.EQ_RETIRADO,
    Status.EM_BANCADA,
    Status.AG_DEVOLUCAO,
)


class OrdemServico(OrganizationOwned):
    @property
    def custo_pecas(self):
        return sum(((-1 if movement.tipo == 'DEVOLUCAO' else 1) * movement.valor_custo for movement in self.movimentacoes_estoque.filter(tipo__in=['OS','DEVOLUCAO'])), Decimal('0'))

    objects = TenantManager.from_queryset(HistoricoQuerySet)()
    codigo = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    cliente = models.ForeignKey('clientes.Cliente', on_delete=models.PROTECT)
    unidade = models.ForeignKey('clientes.Unidade', on_delete=models.PROTECT, null=True, blank=True)
    equipamento = models.ForeignKey('equipamentos.Equipamento', on_delete=models.PROTECT, related_name='ordens', null=True, blank=True)
    equipamento_vinculo_pendente = models.BooleanField('Vínculo equipamento/unidade pendente', default=False)
    tecnico = models.ForeignKey('contas.Tecnico', on_delete=models.PROTECT, related_name='ordens', null=True, blank=True)
    auxiliares = models.ManyToManyField('contas.Tecnico', through='TecnicoAuxiliar', blank=True, related_name='ordens_auxiliares')
    modelo_checklist = models.ForeignKey('operacao.ModeloChecklist', on_delete=models.PROTECT, null=True, blank=True)
    tipo_atendimento = models.CharField(max_length=30, choices=[('CORRETIVA', 'Corretiva'), ('PREVENTIVA', 'Preventiva'), ('CALIBRACAO', 'Calibração'), ('INSTALACAO', 'Instalação'), ('INSPECAO', 'Inspeção'), ('VISITA', 'Visita técnica'), ('RETIRADA', 'Retirada'), ('ENTREGA', 'Entrega'), ('TREINAMENTO', 'Treinamento'), ('AVALIACAO', 'Avaliação/orçamento'), ('OUTRO', 'Outro')], default='CORRETIVA')
    contrato = models.ForeignKey('gestao.Contrato', on_delete=models.PROTECT, null=True, blank=True)
    prioridade = models.CharField(max_length=10, choices=[('BAIXA', 'Baixa'), ('NORMAL', 'Normal'), ('ALTA', 'Alta'), ('URGENTE', 'Urgente')], default='NORMAL', blank=True)
    agendada_para = models.DateTimeField(null=True, blank=True)
    agendada_ate = models.DateTimeField('Término previsto', null=True, blank=True)
    prazo = models.DateTimeField('Prazo de atendimento', null=True, blank=True)
    horas = models.DecimalField('Horas trabalhadas', max_digits=8, decimal_places=2, default=Decimal('0'), blank=True, validators=[MinValueValidator(Decimal('0'))])
    deslocamento_km = models.DecimalField('Deslocamento (km)', max_digits=9, decimal_places=2, default=Decimal('0'), blank=True, validators=[MinValueValidator(Decimal('0'))])
    checklist = models.JSONField(default=list, blank=True)
    numero_personalizado = models.CharField(max_length=40, blank=True, editable=False)
    defeito = models.TextField('Defeito / reclamação')
    diagnostico = models.TextField('Diagnóstico', blank=True)
    condicao_final = models.CharField('Condição final após atendimento', max_length=20, blank=True, choices=[('OK','Funcionando'),('RESTRICAO','Funcionando com restrição'),('INOPERANTE','Inoperante'),('NAO_TESTADO','Não testado')])
    pendencias_tecnicas = models.TextField('Pendências do atendimento', blank=True)
    causa_provavel = models.TextField('Causa provável', blank=True)
    solucao = models.TextField('Solução aplicada', blank=True)
    recomendacoes = models.TextField('Recomendações', blank=True)
    materiais = models.TextField('Materiais utilizados', blank=True)
    servico_executado = models.TextField('Serviço executado', blank=True)
    pecas = models.TextField('Peças utilizadas', blank=True, help_text='Descrição e quantidades; não movimenta estoque.')
    observacoes = models.TextField('Observações', blank=True)
    valor_cobranca = models.DecimalField('Valor a cobrar (R$)', max_digits=14, decimal_places=2, default=Decimal('0'), blank=True, validators=[MinValueValidator(Decimal('0'))], help_text='0: sem cobrança automática. Conta a receber gerada na finalização.')
    vencimento_cobranca = models.DateField('Vencimento da cobrança', null=True, blank=True)
    status = models.CharField(max_length=35, choices=Status.choices, default=Status.ABERTA)
    status_atividade = models.CharField('Status da atividade técnica', max_length=30, choices=StatusAtividadeTecnica.choices, default=StatusAtividadeTecnica.NAO_INICIADA)
    condicao_equipamento = models.CharField('Condição operacional do equipamento', max_length=25, choices=CondicaoEquipamentoOS.choices, blank=True)
    equipamento_retirado = models.BooleanField('Equipamento retirado para manutenção', default=False)
    em_manutencao_bancada = models.BooleanField('Em manutenção na bancada', default=False)
    aguardando_devolucao = models.BooleanField('Aguardando devolução', default=False)
    equipamento_devolvido = models.BooleanField('Equipamento devolvido', default=False)
    possui_pendencia_reparo = models.BooleanField('Pendência técnica / reparo em aberto', default=False)
    previsao_atendimento = models.DateField('Previsão de atendimento / peça', null=True, blank=True)
    contrato_sla_horas = models.PositiveIntegerField('SLA contratual (h)', null=True, blank=True)
    sla_pausado_em = models.DateTimeField(null=True, blank=True, editable=False)
    sla_pausado_segundos = models.PositiveIntegerField(default=0, editable=False)
    aceito_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='ordens_aceitas_unidade')
    aceito_em = models.DateTimeField(null=True, blank=True)
    aceite_observacao = models.TextField('Observação do aceite da unidade', blank=True)
    abertura = models.DateTimeField(auto_now_add=True)
    inicio = models.DateTimeField(null=True, blank=True)
    conclusao = models.DateTimeField(null=True, blank=True)
    revisao = models.PositiveIntegerField(default=1)
    ciclo = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ['-abertura', '-pk']
        verbose_name = 'Ordem de Serviço'
        verbose_name_plural = 'Ordens de Serviço'
        indexes = [models.Index(fields=['organization', 'status', '-abertura'], name='os_org_status_abertura')]

    @property
    def numero(self):
        return self.numero_personalizado or (f'OS-{self.pk:06d}' if self.pk else 'Nova OS')

    @property
    def condicao_equipamento_efetiva(self):
        return (
            self.condicao_equipamento
            or self.condicao_final
            or (self.equipamento.situacao_operacional if self.equipamento_id else '')
        )

    @property
    def condicao_equipamento_efetiva_display(self):
        code = self.condicao_equipamento_efetiva
        if not code:
            return 'Não avaliada'
        return dict(CondicaoEquipamentoOS.choices).get(code, code)

    @property
    def possui_pendencias_abertas(self):
        if self.equipamento_retirado and not self.equipamento_devolvido:
            return True
        if self.aguardando_devolucao or self.possui_pendencia_reparo:
            return True
        if self.status in STATUS_BLOQUEIO_ENCERRAMENTO:
            return True
        return self.necessidades_pecas.filter(resolvida_em__isnull=True).exists()

    @property
    def em_custodia_externa(self):
        return bool(self.equipamento_retirado and not self.equipamento_devolvido)

    def __str__(self):
        return self.numero

    def clean(self):
        super().clean()
        errors = {}
        if self.status == 'EXECUCAO' and not self.tecnico_id:
            errors['tecnico'] = 'Atendimento em execução exige técnico responsável.'
        if self.agendada_ate and (not self.agendada_para or self.agendada_ate <= self.agendada_para):
            errors['agendada_ate'] = 'Informe início e término previsto posterior ao início.'
        if self.equipamento_id:
            if self.equipamento.cliente_id != self.cliente_id:
                errors['equipamento'] = 'O equipamento deve pertencer ao cliente.'
            elif (
                self.equipamento.unidade_id
                and self.equipamento.unidade_id != self.unidade_id
            ):
                errors['unidade'] = 'Este equipamento está vinculado a outra unidade. Selecione a unidade correta.'
        if self.unidade_id and self.unidade.cliente_id != self.cliente_id:
            errors['unidade'] = 'A unidade deve pertencer ao cliente.'
        if errors:
            raise ValidationError(errors)
        from operacao.models import checklist_valido
        checklist_valido(self.checklist)
        if self.pk:
            original = type(self).objects.get(pk=self.pk)
            if original.checklist and original.modelo_checklist_id != self.modelo_checklist_id:
                raise ValidationError({'modelo_checklist': 'O modelo copiado para a OS deve ser preservado; alterações pertencem a novas OS.'})
        if self.contrato_id:
            if self.contrato.cliente_id != self.cliente_id:
                raise ValidationError({'contrato': 'Contrato pertence a outro cliente.'})
            if self.unidade_id and self.contrato.unidades.exists() and not self.contrato.unidades.filter(pk=self.unidade_id).exists():
                raise ValidationError({'unidade': 'Unidade não está vinculada ao contrato selecionado.'})
        self.equipamento_vinculo_pendente = bool(
            self.unidade_id and (not self.equipamento_id or not self.equipamento.unidade_id)
        )
        if self.pk and self.lancamentos.filter(tipo='RECEBER').exists():
            old = type(self).objects.get(pk=self.pk)
            if self.cliente_id != old.cliente_id or self.valor_cobranca != old.valor_cobranca:
                raise ValidationError('Cliente e valor da cobrança já lançada devem ser preservados.')

    def save(self, *args, **kwargs):
        self.validate_tenant()
        if self.pk and not getattr(self, '_transicao_autorizada', False):
            anterior = type(self).objects.get(pk=self.pk)
            if anterior.status in [Status.FINALIZADA, Status.APROVADA, Status.FATURADA, Status.CANCELADA]:
                raise ValidationError('OS finalizada é imutável. Use a reabertura auditada.')
            for campo in (
                'status',
                'status_atividade',
                'inicio',
                'conclusao',
                'ciclo',
                'equipamento_retirado',
                'em_manutencao_bancada',
                'aguardando_devolucao',
                'equipamento_devolvido',
            ):
                if getattr(anterior, campo) != getattr(self, campo):
                    raise ValidationError('Use o fluxo de atendimento para alterar datas e status.')
        self.full_clean()
        new = self._state.adding
        result = super().save(*args, **kwargs)
        if new:
            from operacao.models import Configuracao
            config = Configuracao.objects.first()
            if config:
                self.numero_personalizado = f'{config.prefixo_os}-{self.pk:0{config.digitos_numero}d}'
                super().save(update_fields=['numero_personalizado'])
        return result

    def delete(self, *args, **kwargs):
        raise ValidationError('Ordens de Serviço não podem ser excluídas.')


class Imutavel(TenantOwned):
    objects = TenantManager.from_queryset(HistoricoQuerySet)()
    tenant_lookup = 'ordem__organization_id'
    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError('Registro histórico imutável.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Registro histórico não pode ser excluído.')


class Localizacao(Imutavel):
    ordem = models.ForeignKey(OrdemServico, on_delete=models.PROTECT, related_name='localizacoes')
    ciclo = models.PositiveIntegerField()
    evento = models.CharField(max_length=10, choices=[('INICIO', 'Início'), ('FINAL', 'Finalização')])
    resultado = models.CharField(max_length=20, choices=[('OBTIDA', 'Obtida'), ('NEGADA', 'Permissão negada'), ('INDISPONIVEL', 'Indisponível'), ('TIMEOUT', 'Tempo esgotado'), ('NAO_SUPORTADA', 'Não suportada')])
    latitude = models.DecimalField(max_digits=10, decimal_places=7, null=True)
    longitude = models.DecimalField(max_digits=11, decimal_places=7, null=True)
    precisao = models.FloatField(null=True)
    registrado_em = models.DateTimeField(auto_now_add=True)
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.CheckConstraint(check=(models.Q(resultado='OBTIDA', latitude__gte=-90, latitude__lte=90, longitude__gte=-180, longitude__lte=180, latitude__isnull=False, longitude__isnull=False) | (~models.Q(resultado='OBTIDA') & models.Q(latitude__isnull=True, longitude__isnull=True, precisao__isnull=True))), name='geo_resultado_coerente'),
            models.CheckConstraint(check=models.Q(precisao__isnull=True) | models.Q(precisao__gte=0), name='geo_precisao_positiva'),
            models.UniqueConstraint(fields=['ordem', 'ciclo', 'evento'], condition=models.Q(evento='INICIO'), name='geo_inicio_unico_ciclo'),
        ]

    @property
    def mapa_url(self):
        if self.resultado == 'OBTIDA':
            return f'https://www.google.com/maps/search/?api=1&query={self.latitude}%2C{self.longitude}'
        return ''


def foto_path(instance, filename):
    return f'organizations/{instance.ordem.organization.public_id}/assistencia/ordens/{instance.ordem.codigo}/fotos/{uuid.uuid4().hex}.jpg'


class Foto(Imutavel):
    ordem = models.ForeignKey(OrdemServico, on_delete=models.PROTECT, related_name='fotos')
    arquivo = models.ImageField(upload_to=foto_path, storage=private_storage, max_length=500)
    descricao = models.CharField('Descrição', max_length=255, blank=True)
    categoria = models.CharField(max_length=15, blank=True, choices=[('ANTES', 'Antes'), ('DURANTE', 'Durante'), ('DEPOIS', 'Depois'), ('DEFEITO', 'Defeito'), ('IDENTIFICACAO', 'Identificação'), ('SERIE', 'Número de série'), ('PECA', 'Peça'), ('OUTROS', 'Outros')])
    sha256 = models.CharField(max_length=64)
    criado_em = models.DateTimeField(auto_now_add=True)
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)


class Conferencia(Imutavel):
    ordem = models.ForeignKey(OrdemServico, on_delete=models.PROTECT, related_name='conferencias')
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    revisao = models.PositiveIntegerField()
    ciclo = models.PositiveIntegerField()
    dados = models.JSONField()
    digest = models.CharField(max_length=64)
    localizacao_final = models.OneToOneField(Localizacao, on_delete=models.PROTECT)
    criado_em = models.DateTimeField(auto_now_add=True)
    issuer = models.JSONField(default=dict, blank=True)  # Emissor de documentos anteriores à VERTYX, sem alterar snapshot/digest.


class Assinatura(Imutavel):
    imagem_tecnico = models.TextField(blank=True, editable=False)
    imagem_tecnico_sha256 = models.CharField(max_length=64, blank=True, editable=False)
    ordem = models.ForeignKey(OrdemServico, on_delete=models.PROTECT, related_name='assinaturas')
    conferencia = models.OneToOneField(Conferencia, on_delete=models.PROTECT)
    ciclo = models.PositiveIntegerField()
    nome = models.CharField('Nome completo', max_length=150)
    cargo = models.CharField('Cargo / função', max_length=100)
    imagem = models.TextField()  # PNG validado, codificado em base64; acesso autenticado.
    imagem_sha256 = models.CharField(max_length=64)
    assinado_em = models.DateTimeField(auto_now_add=True)
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['ordem', 'ciclo'], name='assinatura_unica_ciclo')]


class Auditoria(Imutavel):
    ordem = models.ForeignKey(OrdemServico, on_delete=models.PROTECT, related_name='historico')
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    data = models.DateTimeField(auto_now_add=True)
    acao = models.CharField(max_length=50)
    alteracoes = models.JSONField(default=dict)
    justificativa = models.TextField(blank=True)

    class Meta:
        ordering = ['data', 'pk']

    @property
    def organization(self):
        return self.ordem.organization

    @property
    def erp_code(self):
        return 'assistencia'


class DocumentoOSAssinado(Imutavel):
    """Arquivo emitido uma única vez; hash e conteúdo preservados por assinatura."""
    ordem = models.ForeignKey(OrdemServico, on_delete=models.PROTECT)
    assinatura = models.OneToOneField(Assinatura, on_delete=models.PROTECT, related_name='documento_emitido')
    arquivo = models.FileField(storage=private_storage, upload_to='documentos-os', max_length=500)
    sha256 = models.CharField(max_length=64)
    emitido_em = models.DateTimeField(auto_now_add=True)

    def clean(self):
        super().clean()
        if self.assinatura.ordem_id != self.ordem_id:
            raise ValidationError('Documento fora da OS assinada.')


class TecnicoAuxiliar(OrganizationOwned):
    ordem = models.ForeignKey(OrdemServico, on_delete=models.PROTECT, related_name='vinculos_auxiliares')
    tecnico = models.ForeignKey('contas.Tecnico', on_delete=models.PROTECT)
    class Meta:
        constraints = [models.UniqueConstraint(fields=['ordem', 'tecnico'], name='os_auxiliar_unico')]
    def clean(self):
        super().clean()
        if self.ordem.status in ['FINALIZADA', 'APROVADA', 'FATURADA', 'CANCELADA']:
            raise ValidationError('Equipe de OS encerrada é preservada.')
        if not self.tecnico.ativo or self.tecnico_id == self.ordem.tecnico_id:
            raise ValidationError('Selecione auxiliar ativo diferente do responsável.')
    def save(self, *args, **kwargs):
        self.validate_tenant()
        self.full_clean()
        return super().save(*args, **kwargs)


class AtendimentoOS(OrganizationOwned):
    """Registra múltiplos atendimentos / visitas técnicas dentro da mesma Ordem de Serviço."""

    TIPOS_VISITA = [
        ('CAMPO', 'Atendimento em campo / unidade'),
        ('DESLOCAMENTO', 'Deslocamento técnico'),
        ('RETIRADA', 'Retirada de equipamento'),
        ('BANCADA', 'Manutenção na bancada'),
        ('DEVOLUCAO', 'Devolução / entrega técnica'),
        ('RETORNO', 'Nova visita / retorno'),
    ]

    ordem = models.ForeignKey(OrdemServico, on_delete=models.PROTECT, related_name='atendimentos')
    sequencia = models.PositiveIntegerField(default=1)
    ciclo = models.PositiveIntegerField(default=1)
    tecnico = models.ForeignKey('contas.Tecnico', on_delete=models.PROTECT, null=True, blank=True, related_name='atendimentos_os')
    usuario_responsavel = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='atendimentos_os')
    tipo_visita = models.CharField(max_length=20, choices=TIPOS_VISITA, default='CAMPO')
    status_atividade = models.CharField(max_length=30, choices=StatusAtividadeTecnica.choices, default=StatusAtividadeTecnica.EM_ATENDIMENTO)
    condicao_equipamento_momento = models.CharField(max_length=25, choices=CondicaoEquipamentoOS.choices, blank=True)
    status_os_resultante = models.CharField(max_length=35, choices=Status.choices, blank=True)
    iniciado_em = models.DateTimeField(default=timezone.now)
    concluido_em = models.DateTimeField(null=True, blank=True)
    deslocamento_km = models.DecimalField(max_digits=9, decimal_places=2, default=Decimal('0'), validators=[MinValueValidator(Decimal('0'))])
    resumo_atividade = models.TextField('Resumo da atividade realizada', blank=True)
    diagnostico_visita = models.TextField('Diagnóstico da visita', blank=True)
    servico_executado_visita = models.TextField('Serviço executado nesta visita', blank=True)
    pendencias_identificadas = models.TextField('Pendências identificadas', blank=True)
    observacoes = models.TextField('Observações', blank=True)
    manter_os_aberta = models.BooleanField(default=True)
    geo_resultado = models.CharField(max_length=20, blank=True)
    latitude = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    longitude = models.DecimalField(max_digits=11, decimal_places=7, null=True, blank=True)
    precisao = models.FloatField(null=True, blank=True)

    class Meta:
        ordering = ['sequencia', 'pk']
        constraints = [models.UniqueConstraint(fields=['ordem', 'sequencia'], name='atendimento_os_seq_unico')]
        indexes = [models.Index(fields=['organization', 'ordem', 'sequencia'], name='atend_os_org_ord_seq_idx')]

    def clean(self):
        super().clean()
        if self.ordem_id and self.organization_id and self.ordem.organization_id != self.organization_id:
            raise ValidationError('Atendimento pertence a outra organização.')
        if self.tecnico_id and self.organization_id and self.tecnico.organization_id != self.organization_id:
            raise ValidationError('Técnico fora da organização.')

    def save(self, *args, **kwargs):
        if self.ordem_id and not self.organization_id:
            self.organization_id = self.ordem.organization_id
        self.validate_tenant()
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Registros de visitas e atendimentos não podem ser excluídos.')


class HistoricoStatusOS(Imutavel):
    """Linha do tempo cronológica imutável com separação de Status da OS, Atividade Técnica e Condição do Equipamento."""

    ORIGENS = [
        ('WEB', 'Sistema Web'),
        ('PWA_TECNICO', 'Aplicativo / PWA do Técnico'),
        ('PORTAL_CONTRATO', 'Portal Contratual / Prefeitura'),
        ('SISTEMA', 'Automático do Sistema'),
    ]

    ordem = models.ForeignKey(OrdemServico, on_delete=models.PROTECT, related_name='historico_status')
    atendimento = models.ForeignKey(AtendimentoOS, on_delete=models.PROTECT, null=True, blank=True, related_name='eventos_status')
    registrado_em = models.DateTimeField(auto_now_add=True)
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='alteracoes_status_os')
    tecnico = models.ForeignKey('contas.Tecnico', on_delete=models.PROTECT, null=True, blank=True)
    status_os_anterior = models.CharField(max_length=35, choices=Status.choices, blank=True)
    status_os_novo = models.CharField(max_length=35, choices=Status.choices)
    status_atividade_anterior = models.CharField(max_length=30, choices=StatusAtividadeTecnica.choices, blank=True)
    status_atividade_novo = models.CharField(max_length=30, choices=StatusAtividadeTecnica.choices, blank=True)
    condicao_equipamento_anterior = models.CharField(max_length=25, choices=CondicaoEquipamentoOS.choices, blank=True)
    condicao_equipamento_novo = models.CharField(max_length=25, choices=CondicaoEquipamentoOS.choices, blank=True)
    origem = models.CharField(max_length=20, choices=ORIGENS, default='WEB')
    observacoes = models.TextField(blank=True)
    dados_extras = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['registrado_em', 'pk']
        indexes = [models.Index(fields=['ordem', 'registrado_em'], name='hist_status_os_ordem_dt_idx')]

    def clean(self):
        super().clean()
        if self.atendimento_id and self.atendimento.ordem_id != self.ordem_id:
            raise ValidationError('Atendimento não pertence a esta OS.')


def termo_pdf_path(instance, filename):
    return f'organizations/{instance.ordem.organization.public_id}/assistencia/ordens/{instance.ordem.codigo}/termos/{instance.codigo_termo}.pdf'


class TermoEquipamentoOS(Imutavel):
    """Termo digital assinado (PDF imutável) de retirada ou devolução de equipamento vinculada à OS."""

    TIPOS = [
        ('RETIRADA', 'Termo de Retirada para Manutenção'),
        ('ENTREGA', 'Termo de Entrega / Devolução'),
    ]
    ESTADOS_GERAIS = [
        ('OTIMO', 'Ótimo'),
        ('BOM', 'Bom'),
        ('REGULAR', 'Regular'),
        ('RUIM', 'Com avarias / desgaste'),
    ]

    ordem = models.ForeignKey(OrdemServico, on_delete=models.PROTECT, related_name='termos_equipamento')
    atendimento = models.ForeignKey(AtendimentoOS, on_delete=models.PROTECT, null=True, blank=True, related_name='termos_equipamento')
    termo_retirada_origem = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True, related_name='termos_entrega')
    tipo = models.CharField(max_length=15, choices=TIPOS)
    codigo_termo = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    numero_termo = models.CharField(max_length=50, editable=False)
    emitido_em = models.DateTimeField(default=timezone.now)
    usuario_registro = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='termos_equipamento_emitidos')
    tecnico = models.ForeignKey('contas.Tecnico', on_delete=models.PROTECT, null=True, blank=True)
    equipamento = models.ForeignKey('equipamentos.Equipamento', on_delete=models.PROTECT, null=True, blank=True)
    equipamento_nome = models.CharField('Equipamento', max_length=160)
    patrimonio = models.CharField('Patrimônio', max_length=100, blank=True)
    numero_serie = models.CharField('Número de série', max_length=100, blank=True)
    marca_modelo = models.CharField('Marca / Modelo', max_length=160, blank=True)
    acessorios = models.TextField('Acessórios acompanhantes', blank=True)
    estado_geral = models.CharField('Classificação de conservação', max_length=15, choices=ESTADOS_GERAIS, default='BOM')
    estado_conservacao = models.TextField('Estado de conservação detalhado')
    condicao_equipamento = models.CharField('Condição operacional do equipamento', max_length=25, choices=CondicaoEquipamentoOS.choices, blank=True)
    destino_manutencao = models.CharField('Destino / local de custódia', max_length=160, blank=True)
    motivo_ou_observacoes = models.TextField('Motivo / observações', blank=True)
    fotos_ids = models.JSONField(default=list, blank=True)
    responsavel_nome = models.CharField('Responsável pela unidade', max_length=150)
    responsavel_cargo = models.CharField('Cargo / setor do responsável', max_length=100, blank=True)
    responsavel_documento = models.CharField('Matrícula / documento', max_length=60, blank=True)
    assinatura_responsavel = models.TextField()
    assinatura_responsavel_sha256 = models.CharField(max_length=64)
    assinatura_tecnico = models.TextField(blank=True)
    assinatura_tecnico_sha256 = models.CharField(max_length=64, blank=True)
    snapshot_dados = models.JSONField(default=dict)
    snapshot_sha256 = models.CharField(max_length=64)
    arquivo_pdf = models.FileField(storage=private_storage, upload_to=termo_pdf_path, max_length=500, blank=True)
    pdf_sha256 = models.CharField(max_length=64, blank=True)

    class Meta:
        ordering = ['emitido_em', 'pk']
        indexes = [models.Index(fields=['ordem', 'tipo', 'emitido_em'], name='termo_os_tipo_dt_idx')]

    def clean(self):
        super().clean()
        if self.termo_retirada_origem_id and self.termo_retirada_origem.ordem_id != self.ordem_id:
            raise ValidationError('Termo de retirada de origem pertence a outra OS.')
