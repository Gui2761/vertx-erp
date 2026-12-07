from datetime import timedelta
from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from clientes.models import Unidade
from ordens.models import HistoricoStatusOS, OrdemServico, StatusAtividadeTecnica
from ordens.services import autorizar, visiveis
from platform_core.context import tenant_context
from platform_core.models import ERPProductModule, FeatureFlag

from . import field_travel
from .field_travel_models import DeslocamentoEntreUnidades
from .test_block2 import Block2Fixtures


class DeslocamentoUBSTests(Block2Fixtures, TestCase):
    def setUp(self):
        self.setup_operations()
        self.user_tecnico = self.users['TECNICO']
        ERPProductModule.objects.get_or_create(erp=self.erp, code='assistencia', defaults={'name': 'Assistencia'})
        ERPProductModule.objects.get_or_create(erp=self.erp, code='pwa_tecnico', defaults={'name': 'PWA tecnico'})
        self.flag = FeatureFlag.objects.create(chave=field_travel.FLAG, nome='Deslocamento entre UBS')
        self.flag.empresas_incluidas.add(self.a)
        with tenant_context(self.a):
            self.cliente = self.da['customer']
            self.origem = self.da['unit']
            self.destino = Unidade.objects.create(cliente=self.cliente, nome='UBS de destino')
            self.mesma_ubs = self.os(self.origem, 'Atendimento na mesma UBS')
            self.outra_ubs = self.os(self.destino, 'Atendimento na outra UBS')
            self.conclusao = HistoricoStatusOS.objects.create(
                ordem=self.da['order'], usuario=self.user_tecnico,
                status_os_novo='ATIVIDADE_CONCLUIDA',
                status_atividade_anterior=StatusAtividadeTecnica.EM_ATENDIMENTO,
                status_atividade_novo=StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA,
            )

    def os(self, unidade, defeito):
        return OrdemServico.objects.create(
            cliente=self.cliente, unidade=unidade, tecnico=self.da['tech'], defeito=defeito,
        )

    def test_trava_outra_ubs_e_preserva_atendimento_da_mesma(self):
        with tenant_context(self.a):
            autorizar(self.user_tecnico, self.mesma_ubs)
            with self.assertRaises(PermissionDenied):
                autorizar(self.user_tecnico, self.outra_ubs)
            ids = set(visiveis(self.user_tecnico).values_list('pk', flat=True))
            self.assertIn(self.mesma_ubs.pk, ids)
            self.assertNotIn(self.outra_ubs.pk, ids)
            autorizar(self.admin, self.outra_ubs)
        self.client.force_login(self.user_tecnico)
        response = self.client.get(reverse('operacao:tecnico'))
        self.assertContains(response, 'Iniciar deslocamento')
        self.assertEqual(self.client.get(reverse('ordens:detalhe', args=[self.outra_ubs.pk])).status_code, 403)
        response = self.client.post(reverse('operacao:tecnico_deslocamento_ubs'), {
            'acao': 'sair', 'origem': self.conclusao.pk,
        })
        self.assertRedirects(response, reverse('operacao:tecnico'), fetch_redirect_response=False)
        with tenant_context(self.a):
            autorizar(self.user_tecnico, self.outra_ubs)
            self.assertTrue(DeslocamentoEntreUnidades.objects.filter(chegou_em__isnull=True).exists())

    def test_chegada_pode_ocorrer_antes_da_nova_os_sem_duplicar_trecho(self):
        inicio = timezone.now()
        chegada = inicio + timedelta(minutes=22)
        with tenant_context(self.a):
            with patch('operacao.field_travel.timezone.now', return_value=inicio):
                trecho = field_travel.iniciar(self.user_tecnico, self.conclusao.pk)
                self.assertEqual(field_travel.iniciar(self.user_tecnico, self.conclusao.pk).pk, trecho.pk)
            with patch('operacao.field_travel.timezone.now', return_value=chegada):
                field_travel.chegar(self.user_tecnico, trecho.pk)
                nova_os = self.os(self.destino, 'Nova OS depois de chegar')
                field_travel.vincular_destino(self.user_tecnico, nova_os)
            trecho.refresh_from_db()
            self.assertEqual(trecho.minutos, 22)
            self.assertEqual(trecho.ordem_destino, nova_os)
            self.assertEqual(DeslocamentoEntreUnidades.objects.count(), 1)

    def test_fora_da_empresa_configurada_nao_aplica_trava(self):
        self.flag.empresas_incluidas.remove(self.a)
        with tenant_context(self.a):
            autorizar(self.user_tecnico, self.outra_ubs)
            with self.assertRaises(PermissionDenied):
                field_travel.iniciar(self.user_tecnico, self.conclusao.pk)
