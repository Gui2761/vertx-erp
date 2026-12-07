from django.conf import settings
from django.db import models

from gestao.models import Validado


class DeslocamentoEntreUnidades(Validado):
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    evento_origem = models.OneToOneField('ordens.HistoricoStatusOS', on_delete=models.PROTECT)
    unidade_origem = models.ForeignKey('clientes.Unidade', on_delete=models.PROTECT)
    ordem_destino = models.ForeignKey(
        'ordens.OrdemServico', on_delete=models.PROTECT, null=True, blank=True,
        related_name='deslocamentos_recebidos',
    )
    saiu_em = models.DateTimeField()
    chegou_em = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'usuario'], condition=models.Q(chegou_em__isnull=True),
                name='deslocamento_entre_ubs_aberto',
            ),
        ]
        indexes = [models.Index(fields=['organization', 'usuario', '-saiu_em'], name='desloc_ubs_org_user_inicio')]

    @property
    def minutos(self):
        if self.chegou_em:
            return int((self.chegou_em - self.saiu_em).total_seconds() // 60)
