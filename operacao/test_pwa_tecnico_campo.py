"""Testes de campo do PWA Técnico (Demanda 2): UBS, Equipamento, Leitor QR, OS sem chamado e isolamento."""
import uuid
from decimal import Decimal
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from clientes.models import Cliente, Unidade
from contas.models import Tecnico
from equipamentos.models import CategoriaEquipamento, Equipamento
from gestao import models as g
from ordens import services as os_services
from ordens.models import HistoricoStatusOS, OrdemServico, Status
from platform_core.context import tenant_context

from .test_block2 import Block2Fixtures


class PwaTecnicoCampoTests(Block2Fixtures, TestCase):
    def setUp(self):
        self.setup_operations()
        with tenant_context(self.a):
            self.alex = self.users['TECNICO']
            self.alex_tech = self.da['tech']
            self.categoria = self.da['equipment'].categoria
            self.cliente_aut = self.da['customer']
            self.ubs_aut = self.da['unit']
            self.contrato_aut = g.Contrato.objects.create(
                numero='CTR-ALEX-01',
                cliente=self.cliente_aut,
                data_inicial=self.today,
                data_final=self.today + timezone.timedelta(days=365),
                valor=Decimal('2500.00'),
            )
            g.ContratoUnidade.objects.create(contrato=self.contrato_aut, unidade=self.ubs_aut)

            # OS inicial vinculando contrato autorizado ao Alex + equipamento pré-existente sem UBS
            self.os_inicial = OrdemServico.objects.create(
                cliente=self.cliente_aut,
                unidade=self.ubs_aut,
                contrato=self.contrato_aut,
                equipamento=self.da['equipment'],
                tecnico=self.alex_tech,
                defeito='Preventiva inicial contrato Alex',
            )
            self.eq_sem_ubs = Equipamento.objects.create(
                nome='Bomba Infusão Sem UBS',
                cliente=self.cliente_aut,
                unidade=None,
                categoria=self.categoria,
                numero_serie='BMB-001',
            )

            # Escopo NÃO autorizado na mesma empresa A (outro cliente / contrato e UBS restrita de outro contrato)
            self.cliente_bloqueado = Cliente.objects.create(
                nome_razao_social='Hospital Privado Fora Escopo',
                cpf_cnpj='99111222000188',
            )
            self.ubs_bloqueada_cli = Unidade.objects.create(
                cliente=self.cliente_bloqueado,
                nome='Ala Restrita',
            )
            self.eq_bloqueado = Equipamento.objects.create(
                nome='Tomógrafo Fora Escopo',
                cliente=self.cliente_bloqueado,
                unidade=self.ubs_bloqueada_cli,
                categoria=self.categoria,
            )
            self.ubs_outro_contrato = Unidade.objects.create(
                cliente=self.cliente_aut,
                nome='UBS De Outro Contrato',
            )
            self.eq_outro_contrato = Equipamento.objects.create(
                nome='Autoclave Outro Contrato',
                cliente=self.cliente_aut,
                unidade=self.ubs_outro_contrato,
                categoria=self.categoria,
            )

            # Técnico sem vínculo nenhum
            self.tec_sem_escopo = self.user('tec-sem-escopo', self.a, 'TECNICO')
            Tecnico.objects.create(nome='Sem Escopo', usuario=self.tec_sem_escopo, ativo=True)

    def test_pwa_tecnico_botoes_cadastros_qr_e_os_em_campo_preservando_escopo(self):
        with tenant_context(self.a):
            self.client.force_login(self.alex)
            self.assertFalse(self.alex.is_administrador)
            self.assertFalse(self.alex.is_gestor)

            # 1) Telas do PWA exibem botões de criação para o técnico (sem perfil ADMIN/GESTOR)
            resp_pwa = self.client.get(reverse('operacao:tecnico'))
            self.assertEqual(resp_pwa.status_code, 200)
            self.assertContains(resp_pwa, reverse('ordens:criar'))
            self.assertContains(resp_pwa, reverse('equipamentos:equipamento_create'))

            resp_os_lista = self.client.get(reverse('ordens:lista'))
            self.assertEqual(resp_os_lista.status_code, 200)
            self.assertContains(resp_os_lista, reverse('ordens:criar'))
            self.assertContains(resp_os_lista, self.os_inicial.numero)

            resp_cli_det = self.client.get(reverse('clientes:cliente_detail', args=[self.cliente_aut.pk]))
            self.assertEqual(resp_cli_det.status_code, 200)
            self.assertContains(resp_cli_det, reverse('clientes:unidade_create'))
            self.assertContains(resp_cli_det, reverse('equipamentos:equipamento_create'))

            resp_eq_list = self.client.get(reverse('equipamentos:equipamento_list'))
            self.assertEqual(resp_eq_list.status_code, 200)
            self.assertContains(resp_eq_list, reverse('equipamentos:equipamento_create'))

            resp_qr = self.client.get(reverse('operacao:mobile_qr'))
            self.assertEqual(resp_qr.status_code, 200)
            self.assertContains(resp_qr, reverse('equipamentos:equipamento_create'))

            resp_qr_miss = self.client.get(reverse('equipamentos:equipamento_qr', args=[uuid.uuid4()]))
            self.assertEqual(resp_qr_miss.status_code, 404)
            self.assertContains(resp_qr_miss, reverse('equipamentos:equipamento_create'), status_code=404)

            # 2) Cadastro de nova UBS vinculada a cliente/contrato autorizado, retornando para /ordens/nova/
            resp_unit = self.client.post(
                reverse('clientes:unidade_create'),
                {
                    'cliente': self.cliente_aut.pk,
                    'contrato': self.contrato_aut.pk,
                    'nome': 'UBS Campo Nova',
                    'tipo': 'UBS',
                    'ativo': 'on',
                    'next': '/ordens/nova/',
                },
            )
            self.assertEqual(resp_unit.status_code, 302)
            ubs_nova = Unidade.objects.get(cliente=self.cliente_aut, nome='UBS Campo Nova')
            self.assertIn(f'created_unidade={ubs_nova.pk}', resp_unit['Location'])
            self.assertTrue(g.ContratoUnidade.objects.filter(contrato=self.contrato_aut, unidade=ubs_nova).exists())

            # 3) Cadastro de equipamento completo e rápido inline (com e sem vínculo UBS)
            resp_eq = self.client.post(
                reverse('equipamentos:equipamento_create'),
                {
                    'cliente': self.cliente_aut.pk,
                    'unidade': ubs_nova.pk,
                    'categoria': self.categoria.pk,
                    'nome': 'Centrífuga Campo 01',
                    'numero_serie': 'CNT-900',
                    'situacao_operacional': 'OK',
                    'next': '/ordens/nova/',
                },
            )
            self.assertEqual(resp_eq.status_code, 302)
            eq_novo = Equipamento.objects.get(cliente=self.cliente_aut, nome='Centrífuga Campo 01')
            self.assertIn(f'created_equipamento={eq_novo.pk}', resp_eq['Location'])

            resp_quick = self.client.post(
                reverse('ordens:equipamento_rapido'),
                {
                    'cliente_id': self.cliente_aut.pk,
                    'unidade_id': ubs_nova.pk,
                    'nome': 'Desfibrilador Sem UBS Inline',
                    'vincular_unidade': '0',
                },
            )
            self.assertEqual(resp_quick.status_code, 200)
            eq_inline_id = resp_quick.json()['equipamento']['id']
            self.assertIsNone(resp_quick.json()['equipamento']['unidade_id'])

            # 4) GET /ordens/nova/ carrega escopo autorizado incluindo eq_sem_ubs + botão de UBS + rascunho JS
            resp_form = self.client.get(reverse('ordens:criar'), {'cliente': self.cliente_aut.pk, 'created_unidade': ubs_nova.pk})
            self.assertEqual(resp_form.status_code, 200)
            self.assertContains(resp_form, self.eq_sem_ubs.nome)
            self.assertContains(resp_form, 'btn-nova-unidade-campo')
            self.assertContains(resp_form, 'btn-novo-equipamento-campo')
            self.assertContains(resp_form, 'btn-toggle-equipamento-rapido')
            self.assertNotContains(resp_form, self.cliente_bloqueado.nome_razao_social)
            self.assertNotContains(resp_form, self.ubs_outro_contrato.nome)
            self.assertNotContains(resp_form, self.eq_outro_contrato.nome)

            # 5) Abrir nova OS em campo sem chamado prévio selecionando equipamento ainda sem UBS + regularizar depois
            resp_os = self.client.post(
                reverse('ordens:criar'),
                {
                    'cliente': self.cliente_aut.pk,
                    'contrato': self.contrato_aut.pk,
                    'unidade': ubs_nova.pk,
                    'equipamento': self.eq_sem_ubs.pk,
                    'tipo_atendimento': 'CORRETIVA',
                    'prioridade': 'ALTA',
                    'tecnico': self.alex_tech.pk,
                    'defeito': 'Alarme contínuo em bomba de infusão na UBS Campo Nova',
                },
            )
            self.assertEqual(resp_os.status_code, 302)
            nova_os = OrdemServico.objects.order_by('-pk').first()
            self.assertEqual(nova_os.cliente_id, self.cliente_aut.pk)
            self.assertEqual(nova_os.unidade_id, ubs_nova.pk)
            self.assertEqual(nova_os.equipamento_id, self.eq_sem_ubs.pk)
            self.assertEqual(nova_os.tecnico_id, self.alex_tech.pk)
            self.assertTrue(nova_os.equipamento_vinculo_pendente)
            self.assertEqual(HistoricoStatusOS.objects.filter(ordem=nova_os).first().origem, 'PWA')

            # Regulariza vínculo posteriormente na OS dentro do escopo do técnico
            resp_reg = self.client.post(
                reverse('ordens:regularizar_vinculo', args=[nova_os.pk]),
                {'equipamento_id': eq_inline_id, 'vincular_unidade': '1'},
            )
            self.assertEqual(resp_reg.status_code, 302)
            nova_os.refresh_from_db()
            eq_reg = Equipamento.objects.get(pk=eq_inline_id)
            self.assertEqual(nova_os.equipamento_id, eq_reg.pk)
            self.assertEqual(eq_reg.unidade_id, ubs_nova.pk)
            self.assertFalse(nova_os.equipamento_vinculo_pendente)

            # OS inicialmente atribuída continua funcionando normalmente
            os_services.iniciar(self.alex, self.os_inicial.pk, {'resultado': 'NEGADA'})
            self.os_inicial.refresh_from_db()
            self.assertEqual(self.os_inicial.status, Status.EXECUCAO)

    def test_servidor_bloqueia_operacoes_tecnico_fora_de_escopo_e_outra_organizacao(self):
        with tenant_context(self.b):
            cliente_b = self.db['customer']
            ubs_b = self.db['unit']
            eq_b = self.db['equipment']

        with tenant_context(self.a):
            self.client.force_login(self.alex)

            # Rotas administrativas continuam proibidas
            self.assertEqual(self.client.get(reverse('clientes:cliente_create')).status_code, 403)
            self.assertEqual(self.client.get(reverse('clientes:unidade_update', args=[self.ubs_aut.pk])).status_code, 403)
            self.assertEqual(self.client.get(reverse('equipamentos:equipamento_update', args=[self.da['equipment'].pk])).status_code, 403)

            # Cliente privado fora de escopo -> 403 em UBS, Equipamento, Equipamento Rápido e OS
            self.assertEqual(
                self.client.post(reverse('clientes:unidade_create'), {'cliente': self.cliente_bloqueado.pk, 'nome': 'Invasora'}).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(reverse('equipamentos:equipamento_create'), {'cliente': self.cliente_bloqueado.pk, 'nome': 'Invader'}).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(reverse('ordens:equipamento_rapido'), {'cliente_id': self.cliente_bloqueado.pk, 'nome': 'Invader'}).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse('ordens:criar'),
                    {'cliente': self.cliente_bloqueado.pk, 'unidade': self.ubs_bloqueada_cli.pk, 'defeito': 'Bloqueado'},
                ).status_code,
                403,
            )

            # Unidade / equipamento de OUTRO contrato mesmo dentro do mesmo cliente -> 403
            self.assertEqual(
                self.client.post(
                    reverse('equipamentos:equipamento_create'),
                    {'cliente': self.cliente_aut.pk, 'unidade': self.ubs_outro_contrato.pk, 'categoria': self.categoria.pk, 'nome': 'X'},
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse('ordens:criar'),
                    {
                        'cliente': self.cliente_aut.pk,
                        'unidade': self.ubs_outro_contrato.pk,
                        'tipo_atendimento': 'CORRETIVA',
                        'prioridade': 'NORMAL',
                        'defeito': 'Unidade de outro contrato',
                    },
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse('ordens:criar'),
                    {
                        'cliente': self.cliente_aut.pk,
                        'unidade': self.ubs_aut.pk,
                        'equipamento': self.eq_outro_contrato.pk,
                        'tipo_atendimento': 'CORRETIVA',
                        'prioridade': 'NORMAL',
                        'defeito': 'Equipamento de outro contrato',
                    },
                ).status_code,
                403,
            )

            # Outra organização (Org B) completamente bloqueada
            self.assertEqual(
                self.client.post(reverse('clientes:unidade_create'), {'cliente': cliente_b.pk, 'nome': 'Org B'}).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(reverse('ordens:criar'), {'cliente': cliente_b.pk, 'unidade': ubs_b.pk, 'equipamento': eq_b.pk, 'defeito': 'Cross tenant'}).status_code,
                403,
            )
            resp_ajax = self.client.get(reverse('equipamentos:unidades_por_cliente'), {'cliente': cliente_b.pk})
            self.assertEqual(resp_ajax.json()['unidades'], [])

            # Técnico sem nenhum cliente/contrato autorizado é bloqueado nas telas de criação
            self.client.force_login(self.tec_sem_escopo)
            self.assertEqual(self.client.get(reverse('ordens:criar')).status_code, 403)
            self.assertEqual(self.client.get(reverse('clientes:unidade_create')).status_code, 403)
            self.assertEqual(self.client.get(reverse('equipamentos:equipamento_create')).status_code, 403)
