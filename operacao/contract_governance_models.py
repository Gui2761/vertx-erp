"""Governança contratual genérica multi-tenant (perfis por contrato/unidade e histórico de decisões)."""
from __future__ import annotations

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from gestao.models import Validado


PAPEIS_CONTRATO = [
    ('SECRETARIO_SAUDE', 'Secretário de Saúde (Contratante)'),
    ('SUPERVISOR_CONTRATO', 'Supervisor do Contrato (Contratante)'),
    ('DIRETOR_HOSPITAL', 'Diretor do Hospital (Contratante)'),
    ('GERENTE_UBS', 'Gerente da UBS (Contratante)'),
    ('GERENTE_ASSISTENCIA', 'Gerente da Assistência Técnica (Contratada)'),
    ('TECNICO', 'Técnico Executor (Contratada)'),
]


class VinculoUsuarioContrato(Validado):
    """Escopo explícito de usuário por contrato e unidades autorizadas (genérico para qualquer organização/prefeitura)."""

    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='vinculos_contrato',
    )
    contrato = models.ForeignKey(
        'gestao.Contrato',
        on_delete=models.PROTECT,
        related_name='vinculos_usuarios',
    )
    papel = models.CharField('Papel no contrato', max_length=25, choices=PAPEIS_CONTRATO)
    todas_unidades = models.BooleanField(
        'Acesso a todas as unidades do contrato',
        default=False,
    )
    unidades = models.ManyToManyField(
        'clientes.Unidade',
        blank=True,
        related_name='vinculos_usuarios_contrato',
    )
    ativo = models.BooleanField(default=True)
    revogado_em = models.DateTimeField(null=True, blank=True)
    revogado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='vinculos_contrato_revogados',
    )
    motivo_revogacao = models.CharField(max_length=255, blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Vínculo Usuário x Contrato'
        verbose_name_plural = 'Vínculos Usuário x Contrato'
        ordering = ['contrato__numero', 'papel', 'usuario__username']
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'usuario', 'contrato', 'papel'],
                name='vinculo_usuario_contrato_papel_org',
            )
        ]

    def __str__(self):
        status_txt = 'Ativo' if self.ativo else 'Revogado'
        return f'{self.usuario} · {self.contrato} · {self.get_papel_display()} ({status_txt})'

    def clean(self):
        super().clean()
        if self.contrato_id and self.organization_id and self.contrato.organization_id != self.organization_id:
            raise ValidationError({'contrato': 'Contrato pertence a outra organização.'})
        if self.usuario_id and self.organization_id:
            if not self.usuario.memberships.filter(
                organization_id=self.organization_id,
                status='ATIVO',
            ).exists():
                raise ValidationError({'usuario': 'Usuário deve ter vínculo ativo na organização.'})


class EventoFluxoContratual(Validado):
    """Trilha imutável de aprovação, devolução, rejeição, execução, aceite eletrônico e revogação."""

    chamado = models.ForeignKey(
        'operacao.Chamado',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='eventos_contratuais',
    )
    ordem = models.ForeignKey(
        'ordens.OrdemServico',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='eventos_contratuais',
    )
    contrato = models.ForeignKey(
        'gestao.Contrato',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='eventos_contratuais',
    )
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    papel = models.CharField(max_length=30, blank=True)
    acao = models.CharField(max_length=40)
    status_anterior = models.CharField(max_length=35, blank=True)
    status_posterior = models.CharField(max_length=35, blank=True)
    observacao = models.TextField(blank=True)
    assinatura_hash = models.CharField(max_length=64, blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['pk']
        verbose_name = 'Evento de Fluxo Contratual'
        verbose_name_plural = 'Eventos de Fluxo Contratual'

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError('Evento de fluxo contratual é imutável.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Evento de fluxo contratual não pode ser excluído.')
