from decimal import Decimal
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Sum
from django.utils import timezone
from platform_core.tenancy import OrganizationOwned, TenantManager, TenantQuerySet

ZERO = Decimal('0')


class Validado(OrganizationOwned):
    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        self.validate_tenant()
        self.full_clean()
        return super().save(*args, **kwargs)


class SemExclusao(TenantQuerySet):
    def delete(self):
        raise ValidationError('Histórico não pode ser excluído.')


class RegistroImutavel(Validado):
    objects = TenantManager.from_queryset(SemExclusao)()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self.pk or not getattr(self, '_service_write', False):
            raise ValidationError('Use o serviço transacional; histórico é imutável.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Histórico não pode ser excluído.')


class Fornecedor(Validado):
    nome_fantasia = models.CharField(max_length=150, blank=True)
    endereco = models.TextField('Endereço', blank=True)
    representante = models.CharField(max_length=150, blank=True)
    produtos_categorias = models.TextField('Produtos/categorias fornecidos', blank=True)
    observacoes = models.TextField(blank=True)
    nome = models.CharField(max_length=150)
    documento = models.CharField(max_length=20, blank=True)
    contato = models.CharField(max_length=150, blank=True)
    telefone = models.CharField(max_length=30, blank=True)
    email = models.EmailField(blank=True)
    ativo = models.BooleanField(default=True)

    class Meta:
        ordering = ['nome']

    def __str__(self):
        return self.nome


class Peca(Validado):
    imagem=models.ForeignKey('operacao.Documento',on_delete=models.PROTECT,null=True,blank=True,related_name='imagens_produtos')
    descricao_curta = models.CharField(max_length=100, blank=True)
    subcategoria = models.CharField(max_length=100, blank=True)
    gtin = models.CharField(max_length=14, blank=True, db_index=True)
    codigo_barras = models.CharField(max_length=80, blank=True, db_index=True)
    unidade_compra = models.CharField(max_length=20, blank=True)
    unidade_venda = models.CharField(max_length=20, blank=True)
    fator_compra = models.DecimalField(max_digits=14, decimal_places=6, default=Decimal('1'), validators=[MinValueValidator(Decimal('.000001'))])
    fator_venda = models.DecimalField(max_digits=14, decimal_places=6, default=Decimal('1'), validators=[MinValueValidator(Decimal('.000001'))])
    fracionavel = models.BooleanField(default=True)
    exige_lote = models.BooleanField(default=False)
    registro_anvisa = models.CharField(max_length=80, blank=True)
    cest = models.CharField(max_length=7, blank=True)
    origem_fiscal = models.CharField(max_length=2, blank=True)
    cst = models.CharField(max_length=3, blank=True)
    csosn = models.CharField(max_length=3, blank=True)
    observacoes = models.TextField(blank=True)
    sku = models.CharField('Código interno / SKU', max_length=60)
    descricao = models.CharField('Descrição', max_length=255)
    fabricante = models.CharField(max_length=150, blank=True)
    marca = models.CharField(max_length=100, blank=True)
    referencia = models.CharField('Modelo / referência', max_length=150, blank=True)
    categoria = models.ForeignKey('operacao.CategoriaPeca', on_delete=models.PROTECT, null=True, blank=True)
    estoque_maximo = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True, validators=[MinValueValidator(ZERO)])
    ncm = models.CharField('NCM', max_length=8, blank=True)
    cfop = models.CharField('CFOP', max_length=4, blank=True)
    cst_csosn = models.CharField('CST/CSOSN', max_length=5, blank=True)
    unidade_medida = models.CharField('Unidade de medida', max_length=20, default='UN')
    quantidade_atual = models.DecimalField(max_digits=14, decimal_places=3, default=ZERO, editable=False)
    estoque_minimo = models.DecimalField('Estoque mínimo', max_digits=14, decimal_places=3, default=ZERO, validators=[MinValueValidator(ZERO)])
    localizacao = models.CharField('Localização física', max_length=150, blank=True)
    custo_aquisicao = models.DecimalField('Custo de aquisição', max_digits=14, decimal_places=2, default=ZERO, validators=[MinValueValidator(ZERO)])
    preco_venda = models.DecimalField('Preço de venda', max_digits=14, decimal_places=2, default=ZERO, validators=[MinValueValidator(ZERO)])
    fornecedor = models.ForeignKey(Fornecedor, on_delete=models.PROTECT, null=True, blank=True)
    lote = models.CharField('Lote de referência', max_length=100, blank=True)
    validade = models.DateField('Data de validade', null=True, blank=True)
    controla_validade = models.BooleanField('Exige validade nas entradas por lote', default=False)
    ativo = models.BooleanField(default=True)

    class Meta:
        ordering = ['sku']
        constraints = [models.UniqueConstraint(fields=['organization', 'sku'], name='peca_sku_org'), models.CheckConstraint(check=models.Q(quantidade_atual__gte=0), name='peca_saldo_nao_negativo')]

    def __str__(self):
        return f'{self.sku} · {self.descricao}'

    @property
    def abaixo_minimo(self):
        return self.ativo and self.quantidade_atual <= self.estoque_minimo

    def save(self, *args, **kwargs):
        if not getattr(self, '_stock_write', False):
            old = type(self).objects.filter(pk=self.pk).first() if self.pk else None
            if self.quantidade_atual != (old.quantidade_atual if old else ZERO):
                raise ValidationError('Quantidade é alterada somente por movimentação de estoque.')
        return super().save(*args, **kwargs)


    def clean(self):
        super().clean()
        if self.gtin and (not self.gtin.isdigit() or len(self.gtin) not in (8, 12, 13, 14)):
            raise ValidationError({'gtin': 'GTIN deve ter 8, 12, 13 ou 14 dígitos.'})
        for field, size in [('ncm', 8), ('cest', 7), ('cfop', 4)]:
            value = getattr(self, field)
            if value and (not value.isdigit() or len(value) != size):
                raise ValidationError({field: f'Informe {size} dígitos, conforme orientação fiscal.'})
        if self.imagem_id and (self.imagem.tipo!='IMAGEM' or self.imagem.peca_id!=self.pk or self.imagem.funcionario_id):
            raise ValidationError({'imagem':'Use imagem privada da central de documentos vinculada a este produto.'})


class CodigoProduto(Validado):
    peca = models.ForeignKey(Peca, on_delete=models.PROTECT, related_name='codigos_alternativos')
    codigo = models.CharField(max_length=80)
    class Meta:
        constraints = [models.UniqueConstraint(fields=['organization', 'codigo'], name='produto_codigo_alternativo_org')]
    def __str__(self):
        return self.codigo


class FornecedorProduto(Validado):
    peca = models.ForeignKey(Peca, on_delete=models.PROTECT, related_name='fornecedores_comerciais')
    fornecedor = models.ForeignKey(Fornecedor, on_delete=models.PROTECT)
    referencia = models.CharField(max_length=100, blank=True)
    ultimo_custo = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(ZERO)])
    class Meta:
        constraints = [models.UniqueConstraint(fields=['organization','peca','fornecedor'], name='produto_fornecedor_org')]


class Movimentacao(RegistroImutavel):
    detalhamento = models.JSONField(default=dict, blank=True, editable=False)
    class Tipo(models.TextChoices):
        ENTRADA = 'ENTRADA', 'Entrada'
        SAIDA = 'SAIDA', 'Saída'
        PERDA = 'PERDA', 'Perda / descarte'
        AJUSTE = 'AJUSTE', 'Ajuste de saldo'
        DEVOLUCAO = 'DEVOLUCAO', 'Devolução'
        OS = 'OS', 'Utilização em OS'
        TRANSFERENCIA = 'TRANSFER', 'Transferência entre depósitos'
        INVENTARIO = 'INVENTARIO', 'Ajuste aprovado de inventário'

    TIPO_PERDA = Tipo.PERDA

    peca = models.ForeignKey(Peca, on_delete=models.PROTECT, related_name='movimentacoes')
    origem = models.ForeignKey('operacao.Deposito', on_delete=models.PROTECT, null=True, blank=True, related_name='movimentos_saida')
    destino = models.ForeignKey('operacao.Deposito', on_delete=models.PROTECT, null=True, blank=True, related_name='movimentos_entrada')
    tipo = models.CharField(max_length=12, choices=Tipo.choices)
    quantidade = models.DecimalField(max_digits=14, decimal_places=3, validators=[MinValueValidator(ZERO)])
    variacao = models.DecimalField(max_digits=14, decimal_places=3)
    saldo_apos = models.DecimalField(max_digits=14, decimal_places=3)
    custo_unitario = models.DecimalField(max_digits=14, decimal_places=2)
    custo_total = models.DecimalField(max_digits=30, decimal_places=5, null=True, blank=True, editable=False)
    preco_unitario = models.DecimalField(max_digits=14, decimal_places=2)
    ordem = models.ForeignKey('ordens.OrdemServico', on_delete=models.PROTECT, null=True, blank=True, related_name='movimentacoes_estoque')
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    observacao = models.TextField('Observação', blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    request_id = models.UUIDField(editable=False)

    class Meta:
        ordering = ['-criado_em', '-pk']
        constraints = [models.CheckConstraint(check=models.Q(saldo_apos__gte=0), name='mov_saldo_nao_negativo'), models.UniqueConstraint(fields=['organization', 'request_id'], name='mov_request_org_unique')]

    def __str__(self):
        return f'{self.get_tipo_display()} · {self.peca.sku} · {self.quantidade}'

    def get_tipo_display(self):
        if self.tipo == self.TIPO_PERDA:
            return 'Perda / descarte'
        return dict(self._meta.get_field('tipo').choices).get(self.tipo, self.tipo)

    @property
    def saldo_antes(self):
        return self.saldo_apos - self.variacao

    @property
    def valor_custo(self):
        quantity = self.quantidade if self.tipo == 'TRANSFER' else abs(self.variacao)
        return self.custo_total if self.custo_total is not None else quantity * self.custo_unitario


class Orcamento(Validado):
    class Status(models.TextChoices):
        RASCUNHO = 'RASCUNHO', 'Rascunho'
        ENVIADO = 'ENVIADO', 'Enviado'
        APROVADO = 'APROVADO', 'Aprovado'
        RECUSADO = 'RECUSADO', 'Recusado'
        VENCIDO = 'VENCIDO', 'Vencido'
        CONVERTIDO = 'CONVERTIDO', 'Convertido em OS'
        CANCELADO = 'CANCELADO', 'Cancelado'

    numero_personalizado = models.CharField(max_length=40, blank=True, editable=False)
    cliente = models.ForeignKey('clientes.Cliente', on_delete=models.PROTECT)
    unidade = models.ForeignKey('clientes.Unidade', on_delete=models.PROTECT, null=True, blank=True)
    equipamento = models.ForeignKey('equipamentos.Equipamento', on_delete=models.PROTECT, null=True, blank=True)
    ordem = models.ForeignKey('ordens.OrdemServico', on_delete=models.PROTECT, null=True, blank=True, related_name='orcamentos')
    ordem_convertida = models.ForeignKey('ordens.OrdemServico', on_delete=models.PROTECT, null=True, blank=True, related_name='orcamentos_convertidos', editable=False)
    data = models.DateField(default=timezone.localdate)
    validade = models.DateField()
    diagnostico = models.TextField('Diagnóstico', blank=True)
    servicos = models.TextField('Serviços previstos', blank=True)
    desconto = models.DecimalField('Desconto global (R$)', max_digits=14, decimal_places=2, default=ZERO, validators=[MinValueValidator(ZERO)])
    deslocamento = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO, blank=True, validators=[MinValueValidator(ZERO)])
    impostos = models.DecimalField('Impostos informados (R$)', max_digits=14, decimal_places=2, default=ZERO, blank=True, validators=[MinValueValidator(ZERO)])
    observacoes = models.TextField('Observações', blank=True)
    condicoes_pagamento = models.TextField('Condições de pagamento', blank=True)
    prazo_execucao = models.CharField('Prazo de execução', max_length=150, blank=True)
    gerar_recebivel = models.BooleanField('Gerar conta a receber ao aprovar', default=False)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.RASCUNHO, editable=False)
    criado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, editable=False)

    class Meta:
        ordering = ['-data', '-pk']

    @property
    def numero(self):
        return self.numero_personalizado or (f'ORC-{self.pk:06d}' if self.pk else 'Novo orçamento')

    @property
    def subtotal(self):
        return sum((item.subtotal for item in self.itens.all()), ZERO) if self.pk else ZERO

    @property
    def total(self):
        return self.subtotal - self.desconto + self.deslocamento + self.impostos

    @property
    def situacao(self):
        if self.status in [self.Status.RASCUNHO, self.Status.ENVIADO] and self.validade < timezone.localdate():
            return self.Status.VENCIDO
        return self.status

    def __str__(self):
        return self.numero

    def clean(self):
        super().clean()
        if self.data and self.validade and self.validade < self.data:
            raise ValidationError({'validade': 'Validade não pode ser anterior à data.'})
        validar_cliente(self)
        if self.ordem_id and (self.ordem.cliente_id != self.cliente_id or self.ordem.equipamento_id != self.equipamento_id or self.ordem.unidade_id != self.unidade_id):
            raise ValidationError({'ordem': 'Cliente, unidade e equipamento devem coincidir com a OS.'})

    def save(self, *args, **kwargs):
        old = type(self).objects.filter(pk=self.pk).first() if self.pk else None
        if not getattr(self, '_service_write', False) and (self.status != self.Status.RASCUNHO or old and old.status != self.Status.RASCUNHO):
            raise ValidationError('Orçamento enviado/aprovado não pode ser editado diretamente.')
        new = self._state.adding
        result = super().save(*args, **kwargs)
        if new:
            from operacao.models import Configuracao
            config = Configuracao.objects.first()
            if config:
                self.numero_personalizado = f'{config.prefixo_orcamento}-{self.pk:0{config.digitos_numero}d}'
                super().save(update_fields=['numero_personalizado'])
        return result


def validar_cliente(instance):
    if getattr(instance, 'unidade_id', None) and instance.unidade.cliente_id != instance.cliente_id:
        raise ValidationError({'unidade': 'A unidade deve pertencer ao cliente.'})
    if getattr(instance, 'equipamento_id', None):
        if instance.equipamento.cliente_id != instance.cliente_id:
            raise ValidationError({'equipamento': 'O equipamento deve pertencer ao cliente.'})
        if (
            getattr(instance, 'unidade_id', None)
            and instance.equipamento.unidade_id
            and instance.equipamento.unidade_id != instance.unidade_id
        ):
            raise ValidationError({'unidade': 'Este equipamento pertence a outra unidade; use a unidade dele ou desvincule-o primeiro.'})


class ItemOrcamento(Validado):
    orcamento = models.ForeignKey(Orcamento, on_delete=models.PROTECT, related_name='itens')
    tipo = models.CharField(max_length=10, choices=[('SERVICO', 'Serviço'), ('PECA', 'Peça')])
    peca = models.ForeignKey(Peca, on_delete=models.PROTECT, null=True, blank=True)
    descricao = models.CharField('Descrição', max_length=255)
    quantidade = models.DecimalField(max_digits=14, decimal_places=3, validators=[MinValueValidator(Decimal('0.001'))])
    valor_unitario = models.DecimalField('Valor unitário', max_digits=14, decimal_places=2, validators=[MinValueValidator(ZERO)])
    desconto = models.DecimalField('Desconto do item (R$)', max_digits=14, decimal_places=2, default=ZERO, validators=[MinValueValidator(ZERO)])

    class Meta:
        ordering = ['pk']

    @property
    def subtotal(self):
        return (self.quantidade * self.valor_unitario).quantize(Decimal('0.01')) - self.desconto

    def clean(self):
        super().clean()
        if self.orcamento.status != Orcamento.Status.RASCUNHO:
            raise ValidationError('Itens só podem mudar em orçamento rascunho.')
        if self.peca_id and self.tipo != 'PECA':
            raise ValidationError({'peca': 'Selecione tipo Peça para vincular estoque.'})
        if self.quantidade is not None and self.valor_unitario is not None and self.desconto is not None and self.subtotal < 0:
            raise ValidationError({'desconto': 'Desconto excede o valor do item.'})

    def delete(self, *args, **kwargs):
        self.clean()
        return super().delete(*args, **kwargs)


class Contrato(Validado):
    numero = models.CharField('Número do contrato', max_length=60)
    cliente = models.ForeignKey('clientes.Cliente', on_delete=models.PROTECT)
    unidades = models.ManyToManyField('clientes.Unidade', through='ContratoUnidade')
    equipamentos = models.ManyToManyField('equipamentos.Equipamento', through='ContratoEquipamento')
    data_inicial = models.DateField()
    data_final = models.DateField()
    valor = models.DecimalField('Valor por cobrança', max_digits=14, decimal_places=2, validators=[MinValueValidator(ZERO)])
    periodicidade_cobranca = models.CharField('Periodicidade de cobrança', max_length=12, choices=[('UNICA', 'Única'), ('MENSAL', 'Mensal'), ('TRIMESTRAL', 'Trimestral'), ('SEMESTRAL', 'Semestral'), ('ANUAL', 'Anual')], default='MENSAL')
    tipo = models.CharField('Tipo de contrato', max_length=100, default='Manutenção')
    quantidade_visitas = models.PositiveIntegerField('Quantidade de visitas previstas', default=0, help_text='0: todas as visitas segundo a periodicidade. Cada visita abrange os equipamentos cobertos.')
    periodicidade_preventiva_meses = models.PositiveIntegerField('Periodicidade das preventivas (meses)', default=1, validators=[MinValueValidator(1)])
    sla_horas = models.PositiveIntegerField('SLA em horas', null=True, blank=True, validators=[MinValueValidator(1)])
    observacoes = models.TextField('Observações', blank=True)
    reajuste = models.CharField('Regra de reajuste', max_length=255, blank=True)
    cobertura_servicos = models.TextField('Cobertura de serviços', blank=True)
    cobertura_pecas = models.TextField('Cobertura de peças', blank=True)
    objeto = models.TextField('Objeto do contrato', blank=True)
    numero_pregao = models.CharField('Número do pregão', max_length=60, blank=True)
    numero_licitacao = models.CharField('Número da licitação', max_length=60, blank=True)
    numero_empenho = models.CharField('Número do empenho', max_length=60, blank=True)
    processo_administrativo = models.CharField('Processo administrativo', max_length=80, blank=True)
    dia_faturamento = models.PositiveSmallIntegerField('Dia padrão de faturamento', default=10, validators=[MinValueValidator(1), MaxValueValidator(31)])
    conta_bancaria_padrao = models.ForeignKey('operacao.ContaBancaria', on_delete=models.PROTECT, null=True, blank=True, related_name='contratos_faturamento')
    descricao_padrao_faturamento = models.TextField('Descrição padrão para faturamento / NFS-e', blank=True)
    reter_iss = models.BooleanField('ISS retido pelo contratante', default=False)
    aliquota_iss_padrao = models.DecimalField('Alíquota ISS padrão (%)', max_digits=6, decimal_places=4, null=True, blank=True)
    retencoes_padrao = models.JSONField('Configuração padrão de retenções do contrato', default=dict, blank=True)
    status = models.CharField(max_length=12, choices=[('ATIVO', 'Ativo'), ('PROXIMO', 'Próximo do vencimento'), ('VENCIDO', 'Vencido'), ('SUSPENSO', 'Suspenso'), ('ENCERRADO', 'Encerrado')], default='ATIVO')

    class Meta:
        ordering = ['data_final', 'numero']
        constraints = [models.UniqueConstraint(fields=['organization', 'numero'], name='contrato_numero_org'), models.CheckConstraint(check=models.Q(data_final__gte=models.F('data_inicial')), name='contrato_datas_validas')]

    def __str__(self):
        return self.numero

    @property
    def situacao(self):
        if self.status in ['SUSPENSO', 'ENCERRADO']:
            return self.status
        remaining = (self.data_final - timezone.localdate()).days
        return 'VENCIDO' if remaining < 0 else 'PROXIMO' if remaining <= 30 else 'ATIVO'

    def clean(self):
        super().clean()
        if self.data_inicial and self.data_final and self.data_final < self.data_inicial:
            raise ValidationError({'data_final': 'Data final deve ser posterior ou igual à inicial.'})
        old = type(self).objects.filter(pk=self.pk).first() if self.pk else None
        if old and self.lancamentos.exists() and any(getattr(old, field) != getattr(self, field) for field in ['cliente_id', 'data_inicial', 'data_final', 'valor', 'periodicidade_cobranca']):
            raise ValidationError('Condições de cobrança já lançadas são preservadas. Encerre o contrato e cadastre a renovação.')


class ContratoUnidade(Validado):
    contrato = models.ForeignKey(Contrato, on_delete=models.PROTECT)
    unidade = models.ForeignKey('clientes.Unidade', on_delete=models.PROTECT)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['contrato', 'unidade'], name='contrato_unidade_unique')]

    def clean(self):
        super().clean()
        if self.unidade.cliente_id != self.contrato.cliente_id:
            raise ValidationError('Unidade deve pertencer ao cliente do contrato.')


class ContratoEquipamento(Validado):
    contrato = models.ForeignKey(Contrato, on_delete=models.PROTECT)
    equipamento = models.ForeignKey('equipamentos.Equipamento', on_delete=models.PROTECT)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['contrato', 'equipamento'], name='contrato_equipamento_unique')]

    def clean(self):
        super().clean()
        if self.equipamento.cliente_id != self.contrato.cliente_id:
            raise ValidationError('Equipamento deve pertencer ao cliente do contrato.')
        units = list(self.contrato.unidades.values_list('pk', flat=True))
        if units and self.equipamento.unidade_id and self.equipamento.unidade_id not in units:
            raise ValidationError('Equipamento fora das unidades cobertas pelo contrato.')


class AgendaPreventiva(Validado):
    contrato = models.ForeignKey(Contrato, on_delete=models.PROTECT, related_name='agenda')
    equipamento = models.ForeignKey('equipamentos.Equipamento', on_delete=models.PROTECT)
    data_prevista = models.DateField()
    tecnico = models.ForeignKey('contas.Tecnico', on_delete=models.PROTECT, null=True, blank=True)
    ordem = models.OneToOneField('ordens.OrdemServico', on_delete=models.PROTECT, null=True, blank=True, related_name='agenda_contrato')
    cancelada = models.BooleanField(default=False)

    class Meta:
        ordering = ['data_prevista', 'pk']
        constraints = [models.UniqueConstraint(fields=['contrato', 'equipamento', 'data_prevista'], name='agenda_contrato_equip_data')]

    @property
    def situacao(self):
        if self.ordem_id and self.ordem.status in ['FINALIZADA','APROVADA','FATURADA']:
            return 'CONCLUIDA'
        if self.cancelada or self.contrato.status in ['SUSPENSO', 'ENCERRADO'] or self.ordem_id and self.ordem.status == 'CANCELADA':
            return 'CANCELADA'
        if self.ordem_id:
            return 'AGENDADA'
        return 'ATRASADA' if self.data_prevista < timezone.localdate() else 'PENDENTE'

    def clean(self):
        super().clean()
        if not self.contrato.equipamentos.filter(pk=self.equipamento_id).exists():
            raise ValidationError('Equipamento não está coberto por este contrato.')
        if not self.contrato.data_inicial <= self.data_prevista <= self.contrato.data_final:
            raise ValidationError('Preventiva deve ocorrer dentro do contrato.')
        if self.ordem_id and (self.ordem.equipamento_id != self.equipamento_id or self.ordem.tecnico_id != self.tecnico_id):
            raise ValidationError('OS e técnico devem coincidir com o planejamento.')


class CadastroFinanceiro(Validado):
    nome = models.CharField(max_length=100)
    ativo = models.BooleanField(default=True)

    class Meta:
        abstract = True
        ordering = ['nome']
        constraints = [models.UniqueConstraint(fields=['organization', 'nome'], name='%(class)s_nome_org')]

    def __str__(self):
        return self.nome


class CategoriaFinanceira(CadastroFinanceiro):
    natureza = models.CharField(max_length=10, choices=[('RECEITA', 'Receita'), ('DESPESA', 'Despesa'), ('AMBAS', 'Receita e despesa')], default='AMBAS')


class CentroCusto(CadastroFinanceiro):
    tipo=models.CharField(max_length=20,default='OUTRO',choices=[('ADMINISTRATIVO','Administrativo'),('LOJA','Loja'),('ASSISTENCIA','Assistência'),('COMERCIAL','Comercial'),('FINANCEIRO','Financeiro'),('OPERACIONAL','Operacional'),('OUTRO','Outro')])


class FormaPagamento(CadastroFinanceiro):
    tipo_pdv = models.CharField(max_length=20, blank=True, choices=[('DINHEIRO','Dinheiro'),('PIX','PIX'),('DEBITO','Cartão de débito'),('CREDITO','Cartão de crédito'),('BOLETO','Boleto'),('TRANSFERENCIA','Transferência bancária'),('CREDIARIO','Crediário'),('OUTRO','Outros')])
    conta_pdv = models.ForeignKey('operacao.ContaBancaria', on_delete=models.PROTECT, null=True, blank=True)


class Lancamento(Validado):
    origem_raiz = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True, editable=False, related_name='parcelamentos_derivados')
    tipo = models.CharField(max_length=8, choices=[('RECEBER', 'Conta a receber / receita'), ('PAGAR', 'Conta a pagar / despesa')])
    descricao = models.CharField('Descrição', max_length=255)
    cliente = models.ForeignKey('clientes.Cliente', on_delete=models.PROTECT, null=True, blank=True)
    fornecedor = models.ForeignKey(Fornecedor, on_delete=models.PROTECT, null=True, blank=True)
    categoria = models.ForeignKey(CategoriaFinanceira, on_delete=models.PROTECT, null=True, blank=True)
    centro_custo = models.ForeignKey(CentroCusto, on_delete=models.PROTECT, null=True, blank=True)
    forma_pagamento = models.ForeignKey(FormaPagamento, on_delete=models.PROTECT, null=True, blank=True)
    valor = models.DecimalField(max_digits=14, decimal_places=2, validators=[MinValueValidator(Decimal('0.01'))])
    data_emissao = models.DateField('Data de emissão', default=timezone.localdate)
    vencimento = models.DateField()
    status = models.CharField(max_length=10, choices=[('PENDENTE', 'Pendente'), ('LIQUIDADO', 'Pago / recebido'), ('VENCIDO', 'Vencido'), ('CANCELADO', 'Cancelado')], default='PENDENTE', editable=False)
    data_liquidacao = models.DateField(null=True, blank=True, editable=False)
    observacoes = models.TextField('Observações', blank=True)
    ordem = models.ForeignKey('ordens.OrdemServico', on_delete=models.PROTECT, null=True, blank=True, related_name='lancamentos', editable=False)
    orcamento = models.ForeignKey(Orcamento, on_delete=models.PROTECT, null=True, blank=True, related_name='lancamentos', editable=False)
    contrato = models.ForeignKey(Contrato, on_delete=models.PROTECT, null=True, blank=True, related_name='lancamentos', editable=False)
    competencia = models.DateField(null=True, blank=True, editable=False)
    valor_bruto_fiscal = models.DecimalField('Valor bruto fiscal', max_digits=14, decimal_places=2, null=True, blank=True, editable=False)
    valor_retencoes_fiscal = models.DecimalField('Retenções fiscais', max_digits=14, decimal_places=2, default=ZERO, editable=False)
    conta_bancaria = models.ForeignKey('operacao.ContaBancaria', on_delete=models.PROTECT, null=True, blank=True, related_name='lancamentos_receber')
    documento_fiscal_numero = models.CharField('Número da nota fiscal vinculada', max_length=40, blank=True, editable=False)
    criado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, editable=False)

    class Meta:
        ordering = ['vencimento', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['organization', 'ordem'], condition=models.Q(ordem__isnull=False, tipo='RECEBER'), name='recebivel_os_unique'),
            models.UniqueConstraint(fields=['organization', 'orcamento'], condition=models.Q(orcamento__isnull=False, tipo='RECEBER'), name='recebivel_orcamento_unique'),
            models.UniqueConstraint(fields=['organization', 'contrato', 'competencia'], condition=models.Q(contrato__isnull=False, tipo='RECEBER'), name='recebivel_contrato_comp_unique'),
            models.CheckConstraint(check=models.Q(valor__gt=0), name='lancamento_valor_positivo'),
            models.CheckConstraint(check=(models.Q(status='LIQUIDADO', data_liquidacao__isnull=False) | (~models.Q(status='LIQUIDADO') & models.Q(data_liquidacao__isnull=True))), name='lancamento_liquidacao_coerente'),
        ]

    def __str__(self):
        return self.descricao

    @property
    def situacao(self):
        if self.status in ['LIQUIDADO', 'CANCELADO']:
            return self.status
        if self.status in ['PENDENTE', 'VENCIDO'] and self.saldo < self.valor and self.saldo > ZERO:
            return 'PARCIAL'
        return 'VENCIDO' if self.vencimento < timezone.localdate() else 'PENDENTE'

    @property
    def saldo(self):
        if self.status in ['LIQUIDADO', 'CANCELADO']:
            return ZERO
        cache=getattr(self,'_prefetched_objects_cache',{})
        abatement=sum((event.valor for event in cache['eventos'] if event.tipo=='ABATIMENTO'),ZERO) if 'eventos' in cache else self.eventos.filter(tipo='ABATIMENTO').aggregate(total=Sum('valor'))['total'] or ZERO
        paid=sum((payment.valor for payment in cache['pagamentos']),ZERO) if 'pagamentos' in cache else self.pagamentos.aggregate(total=Sum('valor'))['total'] or ZERO
        if 'pagamentos' in cache:
            interest = sum((payment.juros for payment in cache['pagamentos']), ZERO)
            fine = sum((payment.multa for payment in cache['pagamentos']), ZERO)
            discount = sum((payment.desconto for payment in cache['pagamentos']), ZERO)
        else:
            adjustments = self.pagamentos.aggregate(juros=Sum('juros'), multa=Sum('multa'), desconto=Sum('desconto'))
            interest, fine, discount = adjustments['juros'] or ZERO, adjustments['multa'] or ZERO, adjustments['desconto'] or ZERO
        charges = interest + fine - discount
        return max(ZERO, self.valor + charges - paid - abatement)

    @property
    def valor_pago(self):
        cache=getattr(self,'_prefetched_objects_cache',{})
        return sum((payment.valor for payment in cache['pagamentos']), ZERO) if 'pagamentos' in cache else self.pagamentos.aggregate(total=Sum('valor'))['total'] or ZERO

    def _ajustes(self):
        cache=getattr(self,'_prefetched_objects_cache',{})
        if 'pagamentos' in cache:
            return tuple(sum((getattr(payment, field) for payment in cache['pagamentos']), ZERO) for field in ('desconto','juros','multa'))
        result=self.pagamentos.aggregate(desconto=Sum('desconto'), juros=Sum('juros'), multa=Sum('multa'))
        return tuple(result[key] or ZERO for key in ('desconto','juros','multa'))

    @property
    def desconto_total(self): return self._ajustes()[0]

    @property
    def juros_total(self): return self._ajustes()[1]

    @property
    def multa_total(self): return self._ajustes()[2]

    @property
    def valor_atualizado(self): return self.valor + self.juros_total + self.multa_total - self.desconto_total

    @property
    def raiz_financeira(self):
        return self.origem_raiz if self.origem_raiz_id else self

    @property
    def origem_financeira(self):
        root = self.raiz_financeira
        return root.ordem or root.orcamento or root.contrato or getattr(root, 'venda_origem', None) or getattr(root, 'compra_origem', None) or getattr(root,'devolucao_origem',None) or 'Manual'

    def clean(self):
        super().clean()
        natureza_esperada = {'RECEBER': 'RECEITA', 'PAGAR': 'DESPESA'}.get(self.tipo)
        if self.categoria_id and self.categoria.natureza not in ['AMBAS', natureza_esperada]:
            raise ValidationError({'categoria': 'Natureza da categoria não corresponde ao tipo do lançamento.'})
        if self.origem_raiz_id:
            root = self.origem_raiz
            if root.pk == self.pk or root.origem_raiz_id or root.tipo != self.tipo or root.cliente_id != self.cliente_id or root.fornecedor_id != self.fornecedor_id:
                raise ValidationError('Origem raiz incompatível com a parcela.')
        if sum(bool(getattr(self, field + '_id')) for field in ['ordem', 'orcamento', 'contrato']) > 1:
            raise ValidationError('Um lançamento deve ter somente uma origem.')
        for origin in [self.ordem if self.ordem_id else None, self.orcamento if self.orcamento_id else None, self.contrato if self.contrato_id else None]:
            if origin and origin.cliente_id != self.cliente_id:
                raise ValidationError({'cliente': 'Cliente deve coincidir com a origem.'})

    def save(self, *args, **kwargs):
        old = type(self).objects.filter(pk=self.pk).first() if self.pk else None
        if not getattr(self, '_service_write', False):
            if self.status != 'PENDENTE' or old and old.status != 'PENDENTE' or self.data_liquidacao:
                raise ValidationError('Use a operação financeira para liquidar/cancelar.')
            if old and (old.origem_raiz_id or old.ordem_id or old.orcamento_id or old.contrato_id or self.pagamentos.exists() or hasattr(self, 'compra_origem') or hasattr(self, 'venda_origem') or hasattr(self,'devolucao_origem')):
                frozen = ['tipo', 'descricao', 'cliente_id', 'fornecedor_id', 'valor', 'data_emissao', 'vencimento', 'ordem_id', 'orcamento_id', 'contrato_id', 'competencia', 'criado_por_id']
                frozen.append('origem_raiz_id')
                if any(getattr(old, field) != getattr(self, field) for field in frozen):
                    raise ValidationError('Condições de lançamento automático são preservadas; apenas classificação e observações podem mudar.')
        return super().save(*args, **kwargs)


class EventoFinanceiro(RegistroImutavel):
    lancamento = models.ForeignKey(Lancamento, on_delete=models.PROTECT, related_name='eventos')
    tipo = models.CharField(max_length=12, choices=[('LIQUIDACAO', 'Liquidação'), ('CANCELAMENTO', 'Cancelamento'), ('ABATIMENTO', 'Abatimento por devolução')])
    valor = models.DecimalField(max_digits=14, decimal_places=2)
    data = models.DateField()
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    observacao = models.TextField('Observação', blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['criado_em', 'pk']


class NotaFiscalServicoExterna(Validado):
    """Registro de NFS-e emitida fora do VERTYX para compor o DRE sem alterar saldo nem reemitir nota."""
    cliente = models.ForeignKey('clientes.Cliente', on_delete=models.PROTECT, related_name='nfses_externas')
    numero = models.CharField('Número da NFS-e', max_length=60)
    data_emissao = models.DateField('Data de emissão')
    competencia = models.DateField('Competência do serviço')
    valor_bruto = models.DecimalField(
        'Valor bruto',
        max_digits=14,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))],
    )
    municipio = models.CharField('Município', max_length=120, blank=True)
    observacoes = models.TextField('Observações', blank=True)
    lancamentos = models.ManyToManyField(
        Lancamento,
        through='VinculoLancamentoNFSeExterna',
        related_name='nfses_externas',
    )
    criado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, editable=False)
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-competencia', '-data_emissao', '-pk']
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'cliente', 'numero'],
                name='nfse_ext_cliente_numero_org',
            ),
            models.CheckConstraint(
                check=models.Q(valor_bruto__gt=0),
                name='nfse_ext_valor_bruto_positivo',
            ),
        ]

    def __str__(self):
        return f'NFS-e ext. {self.numero} ({self.competencia:%m/%Y})'

    def clean(self):
        super().clean()
        self.numero = (self.numero or '').strip()
        if not self.numero:
            raise ValidationError({'numero': 'Informe o número da NFS-e.'})
        if self.competencia:
            self.competencia = self.competencia.replace(day=1)
        if self.cliente_id and self.organization_id and self.cliente.organization_id != self.organization_id:
            raise ValidationError({'cliente': 'Cliente pertence a outra organização.'})


class VinculoLancamentoNFSeExterna(Validado):
    """Vínculo idempotente entre título(s)/parcelas em Contas a Receber e a NFS-e externa."""
    nfse_externa = models.ForeignKey(NotaFiscalServicoExterna, on_delete=models.CASCADE, related_name='vinculos')
    lancamento = models.ForeignKey(Lancamento, on_delete=models.PROTECT, related_name='vinculos_nfse_externa')
    criado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, editable=False)
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['nfse_externa', 'lancamento'],
                name='vinculo_nfse_ext_lancamento_unico',
            ),
        ]

    def clean(self):
        super().clean()
        if self.lancamento_id:
            if self.lancamento.tipo != 'RECEBER':
                raise ValidationError('Apenas títulos de Contas a Receber podem receber vínculo de NFS-e externa.')
            if self.lancamento.status == 'CANCELADO':
                raise ValidationError('Título cancelado não aceita vínculo de NFS-e externa.')
            root = self.lancamento.raiz_financeira
            entry_client_id = self.lancamento.cliente_id or root.cliente_id
            if self.nfse_externa_id and entry_client_id != self.nfse_externa.cliente_id:
                raise ValidationError('Cliente do título diverge do cliente da NFS-e externa.')
