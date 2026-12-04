"""Regressão e validação das Demandas 4 e 5: fila Aguardando peças + peças x saldo x compras x assistência."""
import uuid
from decimal import Decimal
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from gestao import models as g, services as gs
from ordens import forms as os_forms, services as os_services
from ordens.models import CondicaoEquipamentoOS, HistoricoStatusOS, OrdemServico, Status
from platform_core.context import tenant_context

from . import dashboard, forms, models as m, notifications, os_workflow, planning_services, reporting, services as ops, stock
from .test_block2 import Block2Fixtures


class DemandaCustodiaPecasEComprasTests(Block2Fixtures, TestCase):
    def setUp(self):
        self.setup_operations()
        with tenant_context(self.a):
            self.buyer = self.user('comprador-a', self.a, 'COMPRAS')
            self.gerente_assist = self.user('ger-assist-a', self.a, 'GERENTE_ASSISTENCIA')

    def _create_os(self, *, tech=None, start=False, defeito='Oscilação na rede'):
        form = os_forms.OrdemForm(
            {
                'cliente': self.da['customer'].pk,
                'unidade': self.da['unit'].pk,
                'equipamento': self.da['equipment'].pk,
                'tecnico': tech.pk if tech else '',
                'prioridade': 'ALTA',
                'tipo_atendimento': 'CORRETIVA',
                'defeito': defeito,
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        os_obj = os_services.criar(self.admin, form)
        if start:
            os_services.iniciar(tech.usuario if tech and tech.usuario_id else self.admin, os_obj.pk, {'resultado': 'NEGADA'})
            os_obj.refresh_from_db()
        return os_obj

    def _dash_pecas_count(self, user):
        cards = dashboard.indicators(user)['operational_cards']
        return dict((label, count) for label, count, _ in cards)['Aguardando peças']

    def test_custodia_pecas_excludes_os_without_need_and_updates_counters_together(self):
        with tenant_context(self.a):
            # Simula OS-000031 (ABERTA, sem técnico, sem necessidade) e OS-000017 (EXECUCAO, com técnico, sem necessidade)
            os_aberta_sem_tec = self._create_os(tech=None, start=False, defeito='OS sem tecnico e sem peca')
            os_em_atendimento = self._create_os(tech=self.da['tech'], start=True, defeito='OS em atendimento sem peca')
            # A OS criada no fixture (self.da['order']) também não tem NecessidadePecaOS
            hist_count_31 = HistoricoStatusOS.objects.filter(ordem=os_aberta_sem_tec).count()
            hist_count_17 = HistoricoStatusOS.objects.filter(ordem=os_em_atendimento).count()

            self.client.force_login(self.admin)
            cust_admin = os_workflow.indicadores_custodia_os(os_services.visiveis(self.admin))
            self.assertEqual(cust_admin['aguardando_pecas'], 0)
            resp_list_admin = self.client.get(reverse('ordens:lista'), {'custodia': 'pecas'})
            self.assertEqual(resp_list_admin.status_code, 200)
            self.assertEqual(resp_list_admin.context['custodia']['aguardando_pecas'], 0)
            self.assertEqual(list(resp_list_admin.context['ordens']), [])

            self.assertEqual(self._dash_pecas_count(self.admin), 0)

            self.client.force_login(self.users['TECNICO'])
            resp_list_tec = self.client.get(reverse('ordens:lista'), {'custodia': 'pecas'})
            self.assertEqual(resp_list_tec.status_code, 200)
            self.assertEqual(resp_list_tec.context['custodia']['aguardando_pecas'], 0)
            self.assertEqual(list(resp_list_tec.context['ordens']), [])
            resp_pwa = self.client.get(reverse('operacao:tecnico'))
            self.assertEqual(resp_pwa.status_code, 200)
            self.assertEqual(resp_pwa.context['custodia']['aguardando_pecas'], 0)

            # Nenhum status ou histórico das OS existentes foi alterado pela consulta
            os_aberta_sem_tec.refresh_from_db()
            os_em_atendimento.refresh_from_db()
            self.assertEqual(os_aberta_sem_tec.status, Status.ABERTA)
            self.assertEqual(os_em_atendimento.status, Status.EXECUCAO)
            self.assertEqual(HistoricoStatusOS.objects.filter(ordem=os_aberta_sem_tec).count(), hist_count_31)
            self.assertEqual(HistoricoStatusOS.objects.filter(ordem=os_em_atendimento).count(), hist_count_17)

            # Registra necessidade real de peça em os_em_atendimento
            need_form = forms.NecessidadePecaForm({
                'peca': self.part.pk,
                'deposito': self.depot.pk,
                'quantidade': '1.000',
                'urgencia': 'URGENTE',
                'previsao_atendimento': (self.today + timezone.timedelta(days=3)).isoformat(),
                'observacoes': 'Placa fonte queimada',
            })
            self.assertTrue(need_form.is_valid(), need_form.errors)
            need = ops.necessidade_peca(self.users['TECNICO'], os_em_atendimento.pk, need_form)

            # Conclui visita mantendo necessidade aberta -> OS deve permanecer na fila/contador
            os_workflow.concluir_atividade_tecnica(
                self.users['TECNICO'],
                os_em_atendimento.pk,
                condicao_equipamento=CondicaoEquipamentoOS.INOPERANTE,
                status_os_destino=Status.ATIVIDADE_CONCLUIDA,
                possui_pendencia_reparo=True,
                servico_executado='Inspeção inicial concluída',
                observacoes='Aguardando chegada de peça para retorno',
            )
            os_em_atendimento.refresh_from_db()
            self.assertEqual(os_em_atendimento.status, Status.AG_PECA)

            # Confirma ADMIN e TECNICO enxergam contador = 1 e exatamente os_em_atendimento (sem os_aberta_sem_tec)
            for actor in (self.admin, self.users['TECNICO']):
                self.client.force_login(actor)
                resp_q = self.client.get(reverse('ordens:lista'), {'custodia': 'pecas'})
                self.assertEqual(resp_q.context['custodia']['aguardando_pecas'], 1)
                self.assertEqual([o.pk for o in resp_q.context['ordens']], [os_em_atendimento.pk])
                self.assertNotContains(resp_q, os_aberta_sem_tec.numero)
                resp_status = self.client.get(reverse('ordens:lista'), {'status': 'AG_PECA'})
                self.assertEqual([o.pk for o in resp_status.context['ordens']], [os_em_atendimento.pk])

            # Painel Assistência e PWA Técnico exibem contador = 1 e planning concorda
            self.assertEqual(self._dash_pecas_count(self.admin), 1)
            self.client.force_login(self.users['TECNICO'])
            self.assertEqual(self.client.get(reverse('operacao:tecnico')).context['custodia']['aguardando_pecas'], 1)
            self.assertTrue(planning_services.order_event(os_em_atendimento)['aguardando_peca'])
            self.assertFalse(planning_services.order_event(os_aberta_sem_tec)['aguardando_peca'])

            # Isolamento multi-tenant
            with tenant_context(self.b):
                self.assertEqual(os_workflow.indicadores_custodia_os(os_services.visiveis(self.admin_b))['aguardando_pecas'], 0)

            # Baixa da pendência atualiza lista e contador juntos para 0
            ops.resolver_necessidade(self.users['ESTOQUE'], need.pk, 'Peça entregue e aplicada')
            for actor in (self.admin, self.users['TECNICO']):
                self.client.force_login(actor)
                resp_after = self.client.get(reverse('ordens:lista'), {'custodia': 'pecas'})
                self.assertEqual(resp_after.context['custodia']['aguardando_pecas'], 0)
                self.assertEqual(list(resp_after.context['ordens']), [])
            self.assertEqual(self._dash_pecas_count(self.admin), 0)
            self.assertEqual(self.client.get(reverse('operacao:tecnico')).context['custodia']['aguardando_pecas'], 0)

    def test_piece_shortage_notifies_buyer_tracks_eta_and_notifies_assistencia_on_arrival(self):
        with tenant_context(self.a):
            os_obj = self._create_os(tech=self.da['tech'], start=True, defeito='Sem tensão na placa')
            eta_date = self.today + timezone.timedelta(days=5)

            # 1) Estoque com saldo livre suficiente não dispara alerta de falta para COMPRAS
            part_ok = g.Peca.objects.create(sku='PEC-OK-01', descricao='Cabo blindado', fornecedor=self.supplier, custo_aquisicao=Decimal('50.00'))
            gs.movimentar(self.admin, part_ok.pk, 'ENTRADA', Decimal('3.000'), destino_id=self.depot.pk, lote_data={'numero': 'LOT-OK', 'validade': self.today + timezone.timedelta(days=90), 'custo_unitario': Decimal('50.00')})
            form_ok = forms.NecessidadePecaForm({
                'peca': part_ok.pk,
                'deposito': self.depot.pk,
                'quantidade': '2.000',
                'urgencia': 'NORMAL',
                'observacoes': 'Disponível para separar',
            })
            self.assertTrue(form_ok.is_valid(), form_ok.errors)
            need_ok = ops.necessidade_peca(self.users['TECNICO'], os_obj.pk, form_ok)
            info_ok = stock.avaliar_necessidade_compra(need_ok)
            self.assertTrue(info_ok['saldo_atende'])
            self.assertEqual(info_ok['falta_comprar'], Decimal('0'))
            self.assertFalse(m.Notificacao.objects.filter(usuario=self.buyer, chave=f'peca-necessaria:{need_ok.pk}').exists())

            # 2) Peça com saldo insuficiente (1 disponível/reservado ou zero livre) dispara alerta detalhado para COMPRAS
            part_miss = g.Peca.objects.create(sku='PEC-MISS-01', descricao='Placa inversora X200', fornecedor=self.supplier, custo_aquisicao=Decimal('420.00'))
            form_miss = forms.NecessidadePecaForm({
                'peca': part_miss.pk,
                'deposito': self.depot.pk,
                'quantidade': '2.000',
                'urgencia': 'URGENTE',
                'previsao_atendimento': eta_date.isoformat(),
                'observacoes': 'Necessita reposição urgente em campo',
            })
            self.assertTrue(form_miss.is_valid(), form_miss.errors)
            need_miss = ops.necessidade_peca(self.users['TECNICO'], os_obj.pk, form_miss)
            info_miss = stock.avaliar_necessidade_compra(need_miss)
            self.assertFalse(info_miss['saldo_atende'])
            self.assertEqual(info_miss['falta_comprar'], Decimal('2.000'))

            buyer_notice = m.Notificacao.objects.get(usuario=self.buyer, chave=f'peca-necessaria:{need_miss.pk}')
            self.assertEqual(buyer_notice.link, f'/ordens/{os_obj.pk}/')
            self.assertIn('Placa inversora X200', buyer_notice.mensagem)
            self.assertIn('2.000', buyer_notice.mensagem)
            self.assertIn('Urgente', buyer_notice.mensagem)
            self.assertIn(str(self.da['customer']), buyer_notice.mensagem)
            self.assertIn(str(self.da['unit']), buyer_notice.mensagem)
            self.assertIn(os_obj.numero, buyer_notice.mensagem)

            # Comprador acessa /estoque/necessidades/, /relatorios/compras_pendentes/ e gera solicitação de compra
            self.client.force_login(self.buyer)
            resp_nec = self.client.get(reverse('operacao:necessidades'))
            self.assertEqual(resp_nec.status_code, 200)
            self.assertContains(resp_nec, 'Placa inversora X200')
            self.assertContains(resp_nec, os_obj.numero)

            resp_rel = self.client.get(reverse('gestao:relatorio', args=['compras_pendentes']))
            self.assertEqual(resp_rel.status_code, 200)
            self.assertContains(resp_rel, 'Placa inversora X200')
            self.assertContains(resp_rel, os_obj.numero)

            resp_buy = self.client.post(reverse('operacao:necessidade_compra', args=[need_miss.pk]))
            self.assertEqual(resp_buy.status_code, 302)
            need_miss.refresh_from_db()
            compra = need_miss.compra
            self.assertIsNotNone(compra)
            self.assertEqual(compra.previsao_recebimento, eta_date)

            ops.compra_acao(self.buyer, compra.pk, 'aprovar')
            ops.compra_acao(self.buyer, compra.pk, 'pedir')
            buyer_notice.refresh_from_db()
            self.assertIn(str(compra), buyer_notice.mensagem)
            self.assertIn(eta_date.strftime('%d/%m/%Y'), buyer_notice.mensagem)

            resp_rel_after = self.client.get(reverse('gestao:relatorio', args=['compras_pendentes']))
            self.assertContains(resp_rel_after, str(compra))
            self.assertContains(resp_rel_after, eta_date.strftime('%d/%m/%Y'))

            # 3) Recebimento da compra avisa Assistência Técnica e técnico responsável para retomar a OS
            item_compra = compra.itens.get()
            ops.receber_compra(
                self.buyer,
                compra.pk,
                [{'item_id': item_compra.pk, 'quantidade': Decimal('2.000'), 'lote': 'LOT-NEW'}],
                uuid.uuid4(),
            )
            assist_notice = m.Notificacao.objects.filter(
                usuario=self.gerente_assist,
                chave__startswith=f'peca-recebida:{need_miss.pk}:',
            ).first()
            self.assertIsNotNone(assist_notice)
            self.assertEqual(assist_notice.link, f'/ordens/{os_obj.pk}/')
            self.assertIn('Placa inversora X200', assist_notice.mensagem)
            self.assertTrue(
                m.Notificacao.objects.filter(
                    usuario=self.users['TECNICO'],
                    chave__startswith=f'peca-recebida:{need_miss.pk}:',
                ).exists()
            )
            buyer_notice.refresh_from_db()
            self.assertIsNotNone(buyer_notice.resolvida_em)

            # 4) Entrada manual de estoque também avisa Assistência sobre outra necessidade aberta dessa peça
            part_manual = g.Peca.objects.create(sku='PEC-MAN-01', descricao='Sensor de fluxo M1', fornecedor=self.supplier, custo_aquisicao=Decimal('180.00'))
            form_man = forms.NecessidadePecaForm({
                'peca': part_manual.pk,
                'deposito': self.depot.pk,
                'quantidade': '1.000',
                'urgencia': 'ALTA',
                'observacoes': 'Reposição via entrada avulsa',
            })
            self.assertTrue(form_man.is_valid(), form_man.errors)
            need_man = ops.necessidade_peca(self.users['TECNICO'], os_obj.pk, form_man)
            gs.movimentar(
                self.admin,
                part_manual.pk,
                'ENTRADA',
                Decimal('1.000'),
                observacao='NF entrada direta',
                destino_id=self.depot.pk,
                lote_data={'numero': 'LOT-MAN', 'validade': self.today + timezone.timedelta(days=60), 'custo_unitario': Decimal('180.00')},
            )
            self.assertTrue(
                m.Notificacao.objects.filter(
                    usuario=self.gerente_assist,
                    chave__startswith=f'peca-recebida:{need_man.pk}:',
                ).exists()
            )
            self.assertTrue(
                m.Notificacao.objects.filter(
                    usuario=self.users['TECNICO'],
                    chave__startswith=f'peca-recebida:{need_man.pk}:',
                ).exists()
            )
