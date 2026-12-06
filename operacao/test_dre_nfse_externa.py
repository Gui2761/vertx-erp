"""Testes de DRE + vínculo de NFS-e externa em Contas a Receber (Demanda 1)."""
import datetime
import uuid
from decimal import Decimal
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from clientes.models import Cliente
from gestao import models as g, services as gs
from ordens import services as os_services
from ordens.models import OrdemServico, Status
from platform_core.context import tenant_context

from . import executive, models as m, services as ops
from .test_block2 import Block2Fixtures


class DreNfseExternaTests(Block2Fixtures, TestCase):
    def setUp(self):
        self.setup_operations()
        with tenant_context(self.a):
            self.cliente_aracaju = Cliente.objects.create(
                nome_razao_social='Fundo Municipal de Saúde de Aracaju',
                cpf_cnpj='13128780000100',
                cidade='Aracaju',
                uf='SE',
            )
            self.cliente_carira = Cliente.objects.create(
                nome_razao_social='Prefeitura Municipal de Carira',
                cpf_cnpj='13128799000100',
                cidade='Carira',
                uf='SE',
            )
            self.comp_out = datetime.date(2026, 10, 1)
            self.titulo_aracaju = gs.write(
                g.Lancamento(
                    tipo='RECEBER',
                    descricao='Serviços de engenharia clínica 10/2026 · Aracaju',
                    cliente=self.cliente_aracaju,
                    valor=Decimal('3211.11'),
                    data_emissao=datetime.date(2026, 10, 12),
                    vencimento=datetime.date(2026, 11, 10),
                    competencia=self.comp_out,
                    criado_por=self.admin,
                )
            )
            # Contrato global sem faturamento (não deve entrar no DRE)
            self.contrato_carira = g.Contrato.objects.create(
                numero='CTR-CARIRA-2026',
                cliente=self.cliente_carira,
                data_inicial=datetime.date(2026, 1, 1),
                data_final=datetime.date(2026, 12, 31),
                valor=Decimal('191868.74'),
            )

    def test_dre_mostra_nota_credito_em_conta_e_baixa_historica(self):
        with tenant_context(self.a):
            title = self.titulo_aracaju
            gs.vincular_nfse_externa(self.admin, title.pk, {
                'numero': '2026000100',
                'data_emissao': datetime.date(2026, 10, 12),
                'competencia': self.comp_out,
                'valor_bruto': title.valor,
                'municipio': 'Aracaju/SE',
            })
            bank = m.ContaBancaria.objects.create(nome='Banco DRE')
            date = datetime.date(2026, 11, 10)
            ops.pagar(self.admin, title.pk, Decimal('1500.00'), date, account_id=bank.pk)
            ops.pagar(self.admin, title.pk, Decimal('500.00'), date, observation='Migração')

            data = executive.indicators(self.admin, self.comp_out, date)
            services = data['segmentacao']['servicos']
            self.assertEqual(services['total'], Decimal('3211.11'))
            self.assertEqual(services['recebido'], Decimal('1500.00'))
            self.assertEqual(services['baixas_sem_conta_2026'], Decimal('500.00'))
            self.assertEqual(data['financeiro']['comparativo_receitas'], [
                {'mes': '2026-10', 'emitido': Decimal('3211.11'), 'recebido_em_conta': 0,
                 'baixas_sem_conta': 0, 'em_aberto': 0},
                {'mes': '2026-11', 'emitido': 0, 'recebido_em_conta': Decimal('1500.00'),
                 'baixas_sem_conta': Decimal('500.00'), 'em_aberto': Decimal('1211.11')},
            ])

    def test_aracaju_nfse_externa_compoe_dre_outubro_sem_baixar_titulo_e_carira_fica_fora(self):
        with tenant_context(self.a):
            self.client.force_login(self.users['FINANCEIRO'])

            # Opção aparece no detalhe E na tela de edição do título em aberto
            resp_det = self.client.get(reverse('gestao:lancamento_detalhe', args=[self.titulo_aracaju.pk]))
            self.assertEqual(resp_det.status_code, 200)
            self.assertContains(resp_det, 'Vincular NFS-e externa')
            resp_ed = self.client.get(reverse('gestao:lancamento_editar', args=[self.titulo_aracaju.pk]))
            self.assertEqual(resp_ed.status_code, 200)
            self.assertContains(resp_ed, 'Vincular NFS-e externa')

            # Registra vínculo da NFS-e externa de R$ 3.211,11 para competência 10/2026
            saldo_antes = self.titulo_aracaju.saldo
            total_lanc_antes = g.Lancamento.objects.count()
            total_fiscal_antes = m.DocumentoFiscal.objects.count()

            resp_post = self.client.post(
                reverse('gestao:vincular_nfse_externa', args=[self.titulo_aracaju.pk]),
                {
                    'numero': '2026000999',
                    'data_emissao': '2026-10-15',
                    'competencia': '10/2026',
                    'valor_bruto': '3211.11',
                    'municipio': 'Aracaju/SE',
                    'observacoes': 'Emitida no portal municipal de Aracaju',
                },
            )
            self.assertEqual(resp_post.status_code, 302)

            self.titulo_aracaju.refresh_from_db()
            self.assertEqual(self.titulo_aracaju.status, 'PENDENTE')
            self.assertIsNone(self.titulo_aracaju.data_liquidacao)
            self.assertEqual(self.titulo_aracaju.saldo, saldo_antes)
            self.assertEqual(g.Lancamento.objects.count(), total_lanc_antes)
            self.assertEqual(m.DocumentoFiscal.objects.count(), total_fiscal_antes)

            # DRE de outubro/2026 computa R$ 3.211,11 em Serviços & Manutenção e Faturamento Bruto; Carira fica fora
            ind_out = executive.indicators(self.admin, datetime.date(2026, 10, 1), datetime.date(2026, 10, 31))
            self.assertEqual(ind_out['segmentacao']['servicos']['total'], Decimal('3211.11'))
            self.assertEqual(ind_out['dre']['faturamento_bruto'], Decimal('3211.11'))
            self.assertEqual(ind_out['segmentacao']['servicos']['nfse_externas_qtd'], 1)

            # DRE executivo HTML renderizado para 10/2026
            self.client.force_login(self.admin)
            resp_dre = self.client.get(reverse('operacao:executive'), {'inicio': '2026-10-01', 'fim': '2026-10-31'})
            self.assertEqual(resp_dre.status_code, 200)
            self.assertContains(resp_dre, '3.211,11')
            self.assertNotContains(resp_dre, '191.868,74')
            self.assertNotContains(resp_dre, '191868')

            # Outra competência (11/2026) não inclui nota de 10/2026
            ind_nov = executive.indicators(self.admin, datetime.date(2026, 11, 1), datetime.date(2026, 11, 30))
            self.assertEqual(ind_nov['segmentacao']['servicos']['total'], Decimal('0'))
            self.assertEqual(ind_nov['dre']['faturamento_bruto'], Decimal('0'))

    def test_lancamento_antigo_liquidado_e_deduplicacao_parcelas_os_fiscal_no_dre(self):
        with tenant_context(self.a):
            # 1) Lançamento antigo já liquidado continua aceitando vínculo de NFS-e externa pelo detalhe
            antigo = gs.write(
                g.Lancamento(
                    tipo='RECEBER',
                    descricao='Título antigo liquidado sem nota',
                    cliente=self.cliente_aracaju,
                    valor=Decimal('1000.00'),
                    data_emissao=datetime.date(2026, 9, 5),
                    vencimento=datetime.date(2026, 9, 20),
                    competencia=datetime.date(2026, 9, 1),
                    criado_por=self.admin,
                )
            )
            gs.liquidar(self.admin, antigo.pk, datetime.date(2026, 9, 20), 'Pago anteriormente')
            antigo.refresh_from_db()
            self.assertEqual(antigo.status, 'LIQUIDADO')

            self.client.force_login(self.admin)
            resp_ant = self.client.post(
                reverse('gestao:vincular_nfse_externa', args=[antigo.pk]),
                {
                    'numero': '2026000101',
                    'data_emissao': '2026-09-06',
                    'competencia': '09/2026',
                    'valor_bruto': '1000.00',
                    'municipio': 'Aracaju/SE',
                },
            )
            self.assertEqual(resp_ant.status_code, 302)
            ind_sep = executive.indicators(self.admin, datetime.date(2026, 9, 1), datetime.date(2026, 9, 30))
            self.assertEqual(ind_sep['segmentacao']['servicos']['total'], Decimal('1000.00'))

            # 2) Título parcelado em 3x vinculado à mesma NFS-e conta UMA única vez (3.000,00, nunca 9.000,00)
            raiz = gs.write(
                g.Lancamento(
                    tipo='RECEBER',
                    descricao='Faturamento parcelado Aracaju',
                    cliente=self.cliente_aracaju,
                    valor=Decimal('3000.00'),
                    data_emissao=datetime.date(2026, 10, 5),
                    vencimento=datetime.date(2026, 10, 20),
                    competencia=datetime.date(2026, 10, 1),
                    criado_por=self.admin,
                )
            )
            parcelas = ops.parcelar(self.admin, raiz.pk, 3, datetime.date(2026, 10, 20))
            for idx, parc in enumerate(parcelas):
                gs.vincular_nfse_externa(
                    self.admin,
                    parc.lancamento_id,
                    {
                        'numero': '2026000777',
                        'data_emissao': datetime.date(2026, 10, 5),
                        'competencia': datetime.date(2026, 10, 1),
                        'valor_bruto': Decimal('3000.00'),
                        'municipio': 'Aracaju/SE',
                    },
                )
            self.assertEqual(g.NotaFiscalServicoExterna.objects.filter(numero='2026000777').count(), 1)

            # 3) OS já faturada em outubro + recebível vinculado à NFS-e externa não soma dobrado
            os_fat = OrdemServico.objects.create(
                cliente=self.cliente_aracaju,
                tecnico=self.da['tech'],
                status=Status.FATURADA,
                valor_cobranca=Decimal('1500.00'),
                defeito='Serviço já faturado na OS',
                abertura=timezone.make_aware(datetime.datetime(2026, 10, 10, 9, 0)),
                conclusao=timezone.make_aware(datetime.datetime(2026, 10, 11, 16, 0)),
            )
            lanc_os = gs.novo_recebivel(
                self.admin,
                {
                    'descricao': os_fat.numero,
                    'cliente': self.cliente_aracaju,
                    'valor': Decimal('1500.00'),
                    'data_emissao': datetime.date(2026, 10, 11),
                    'vencimento': datetime.date(2026, 10, 30),
                    'competencia': datetime.date(2026, 10, 1),
                },
                ordem=os_fat,
            )
            gs.vincular_nfse_externa(
                self.admin,
                lanc_os.pk,
                {
                    'numero': '2026000888',
                    'data_emissao': datetime.date(2026, 10, 11),
                    'competencia': datetime.date(2026, 10, 1),
                    'valor_bruto': Decimal('1500.00'),
                    'municipio': 'Aracaju/SE',
                },
            )

            # 4) DocumentoFiscal AUTORIZADA em 10/2026 ligado ao recebível + tentativa externa do mesmo nº não duplica
            lanc_fiscal = gs.write(
                g.Lancamento(
                    tipo='RECEBER',
                    descricao='Título já coberto por NFS-e interna',
                    cliente=self.cliente_aracaju,
                    valor=Decimal('500.00'),
                    data_emissao=datetime.date(2026, 10, 12),
                    vencimento=datetime.date(2026, 10, 28),
                    competencia=datetime.date(2026, 10, 1),
                    criado_por=self.admin,
                )
            )
            doc_auth = m.DocumentoFiscal(
                tipo='NFSE',
                cliente=self.cliente_aracaju,
                lancamento=lanc_fiscal,
                descricao='NFSE interna',
                valor=Decimal('500.00'),
                criado_por=self.admin,
            )
            doc_auth.numero = '2026000555'
            doc_auth.status = 'AUTORIZADA'
            doc_auth.autorizado_em = timezone.make_aware(datetime.datetime(2026, 10, 12, 10, 0))
            gs.write(doc_auth)
            gs.vincular_nfse_externa(
                self.admin,
                lanc_fiscal.pk,
                {
                    'numero': '2026000555',
                    'data_emissao': datetime.date(2026, 10, 12),
                    'competencia': datetime.date(2026, 10, 1),
                    'valor_bruto': Decimal('500.00'),
                    'municipio': 'Aracaju/SE',
                },
            )

            # Cada nota é faturada uma vez, inclusive a NFS-e interna autorizada.
            ind_out = executive.indicators(self.admin, datetime.date(2026, 10, 1), datetime.date(2026, 10, 31))
            self.assertEqual(ind_out['segmentacao']['servicos']['total'], Decimal('5000.00'))
            self.assertEqual(ind_out['segmentacao']['servicos']['recebido'], Decimal('0'))

            # Isolamento multi-tenant e bloqueio de perfil técnico
            with tenant_context(self.b):
                ind_b = executive.indicators(self.admin_b, datetime.date(2026, 10, 1), datetime.date(2026, 10, 31))
                self.assertEqual(ind_b['segmentacao']['servicos']['total'], Decimal('0'))
            self.client.force_login(self.users['TECNICO'])
            self.assertEqual(
                self.client.get(reverse('gestao:vincular_nfse_externa', args=[self.titulo_aracaju.pk])).status_code,
                403,
            )
