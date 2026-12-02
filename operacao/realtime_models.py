"""Modelos de sincronização em tempo real (SSE outbox/cursor) e Web Push multi-tenant."""
from __future__ import annotations

import hashlib

from django.conf import settings
from django.db import models

from operacao.models import Validado


class RealtimeEvent(Validado):
    """Evento persistido com cursor monotônico e deduplicação estrita por organização."""

    dedup_key = models.CharField(max_length=180)
    event_type = models.CharField(max_length=50, db_index=True)
    ordem_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    chamado_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    contrato_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    unidade_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    target_user_ids = models.JSONField(default=list, blank=True)
    target_roles = models.JSONField(default=list, blank=True)
    title = models.CharField(max_length=180)
    message = models.TextField(blank=True)
    link = models.CharField(max_length=255, blank=True)
    priority = models.CharField(max_length=20, default='NORMAL')
    payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['id']
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'dedup_key'],
                name='realtime_event_org_dedup',
            ),
        ]
        indexes = [
            models.Index(fields=['organization', 'id'], name='realtime_event_org_id_idx'),
        ]

    def __str__(self) -> str:
        return f'{self.event_type} · {self.title}'


class PushSubscription(Validado):
    """Inscrição Web Push (VAPID) vinculada ao usuário e organização."""

    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='push_subscriptions',
    )
    endpoint = models.TextField()
    endpoint_hash = models.CharField(max_length=64, db_index=True, blank=True)
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)
    user_agent = models.CharField(max_length=255, blank=True)
    ativo = models.BooleanField(default=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)
    ultimo_envio_em = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-atualizado_em']
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'usuario', 'endpoint_hash'],
                name='push_sub_org_user_ep_hash',
            ),
        ]

    def clean(self):
        if self.endpoint:
            self.endpoint_hash = hashlib.sha256(self.endpoint.encode('utf-8')).hexdigest()
        super().clean()

    def save(self, *args, **kwargs):
        if self.endpoint and not self.endpoint_hash:
            self.endpoint_hash = hashlib.sha256(self.endpoint.encode('utf-8')).hexdigest()
        return super().save(*args, **kwargs)
