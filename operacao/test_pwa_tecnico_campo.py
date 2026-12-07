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
            self.tecnico_novo = Tecnico.objects.create(nome='Sem Escopo', usuario=self.tec_sem_escopo, ativo=True)

    def test_tecnico_sem_escopo_cadastra_cliente_basico_e_abre_os(self):
        from platform_core.models import ERPProductModule, FeatureFlag

        ERPProductModule.objects.get_or_create(
            erp=self.erp, code='assistencia', defaults={'name': 'Assistencia'},
        )
        flag = FeatureFlag.objects.create(
            chave='os_cliente_basico_tecnico', nome='Cliente basico para OS',
        )
        flag.empresas_incluidas.add(self.a)
        self.client.force_login(self.tec_sem_escopo)
        cadastro_url = reverse('ordens:cliente_basico')
        os_url = reverse('ordens:criar')
        self.assertContains(self.client.get(os_url), cadastro_url)
        with tenant_context(self.a):
            self.cliente_bloqueado.cpf_cnpj = '45.723.174/0001-10'
            self.cliente_bloqueado.save(update_fields=['cpf_cnpj'])
        recusado = self.client.post(cadastro_url, {'cnpj': '45723174000110', 'nome_fantasia': 'Teste'})
        self.assertContains(recusado, 'CNPJ já cadastrado', status_code=400)
        invalido = self.client.post(cadastro_url, {'cnpj': '---', 'nome_fantasia': 'Teste'})
        self.assertEqual(invalido.status_code, 400)
        cadastro = self.client.post(cadastro_url, {'cnpj': '39.966.868/0001-86', 'nome_fantasia': 'Cliente Campo'})
        self.assertEqual(cadastro.status_code, 302, cadastro.content[:250])
        with tenant_context(self.a):
            cliente = Cliente.objects.get(cpf_cnpj='39966868000186')
            self.assertEqual(cliente.nome_fantasia, 'Cliente Campo')
            self.assertEqual(cliente.nome_razao_social, '')
            self.assertIn('nome_razao_social', dict(cliente.campos_fiscais_nfse_pendentes()))

        self.assertContains(self.client.get(cadastro.url), 'Cliente Campo')
        cadastro_equipamento = self.client.post(reverse('ordens:equipamento_rapido'), {
            'cliente_id': cliente.pk, 'nome': 'Equipamento em campo', 'categoria_id': self.categoria.pk,
        })
        self.assertEqual(cadastro_equipamento.status_code, 200)
        equipamento_id = cadastro_equipamento.json()['equipamento']['id']
        response = self.client.post(os_url, {
            'cliente': cliente.pk,
            'equipamento': equipamento_id,
            'tecnico': self.tecnico_novo.pk,
            'tipo_atendimento': 'CORRETIVA',
            'prioridade': 'ALTA',
            'defeito': 'Atendimento em campo',
        })
        self.assertEqual(response.status_code, 302, getattr(response.context['form'], 'errors', None) if response.context else None)
        with tenant_context(self.a):
            self.assertTrue(OrdemServico.objects.filter(
                cliente=cliente, equipamento_id=equipamento_id, tecnico=self.tecnico_novo,
            ).exists())
        self.client.force_login(self.alex)
        self.assertNotContains(self.client.get(os_url), 'Cliente Campo')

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

    def test_denys_tecnico_executor_tres_contratos_plano_empresarial_acesso_e_isolamento(self):
        from operacao.contract_governance import conceder_vinculo_contrato, revogar_vinculo_contrato
        from platform_core.models import OrganizationMembership
        from platform_core.saas_models import AssinaturaSaaS, PlanoSaaS
        from platform_core.saas_services import aplicar_modulos

        plan_empresarial = PlanoSaaS.objects.get(slug='empresarial')
        AssinaturaSaaS.objects.update_or_create(
            organization=self.a, defaults={'plano': plan_empresarial}
        )
        aplicar_modulos(self.a, plan_empresarial)

        with tenant_context(self.b):
            cliente_b = self.db['customer']
            ubs_b = self.db['unit']
            eq_b = self.db['equipment']
            ctr_b = g.Contrato.objects.create(
                numero='CTR-ORGB-01',
                cliente=cliente_b,
                data_inicial=self.today,
                data_final=self.today + timezone.timedelta(days=365),
                valor=Decimal('4000.00'),
            )
            tech_org_b = self.user('tech-org-b', self.b, 'TECNICO')
            Tecnico.objects.create(nome='Tech Org B', usuario=tech_org_b, ativo=True)
            conceder_vinculo_contrato(
                self.admin_b,
                usuario_id=tech_org_b.pk,
                contrato_id=ctr_b.pk,
                papel='TECNICO',
                todas_unidades=True,
            )

        with tenant_context(self.a):
            denyssontec = self.user('DENYSSONTEC', self.a, 'TECNICO')
            # Sem ficha Tecnico prévia nem OS/chamado/preventiva pré-atribuída; apenas vínculo como Técnico Executor
            mem_denys = OrganizationMembership.objects.get(user=denyssontec, organization=self.a)
            self.assertEqual(mem_denys.role, 'TECNICO')
            self.assertFalse(denyssontec.is_administrador)
            self.assertFalse(denyssontec.is_gestor)

            cli1 = Cliente.objects.create(nome_razao_social='FMS Município Alpha', cpf_cnpj='11222333000101')
            ubs1 = Unidade.objects.create(cliente=cli1, nome='UBS Alpha Centro', tipo='UBS')
            hosp1 = Unidade.objects.create(cliente=cli1, nome='Hospital Municipal Alpha', tipo='HOSPITAL')
            cli2 = Cliente.objects.create(nome_razao_social='FMS Município Beta', cpf_cnpj='11222333000102')
            ubs2 = Unidade.objects.create(cliente=cli2, nome='UBS Beta Sul', tipo='UBS')
            cli3 = Cliente.objects.create(nome_razao_social='FMS Município Gama', cpf_cnpj='11222333000103')
            ubs3 = Unidade.objects.create(cliente=cli3, nome='Hospital Gama Geral', tipo='HOSPITAL')
            cli_nao_autorizado = Cliente.objects.create(nome_razao_social='Cliente Sem Vínculo Delta', cpf_cnpj='11222333000104')
            ubs_nao_aut = Unidade.objects.create(cliente=cli_nao_autorizado, nome='UBS Delta', tipo='UBS')

            ctr1 = g.Contrato.objects.create(
                numero='CTR-EXEC-01',
                cliente=cli1,
                data_inicial=self.today,
                data_final=self.today + timezone.timedelta(days=365),
                valor=Decimal('10000.00'),
            )
            g.ContratoUnidade.objects.create(contrato=ctr1, unidade=ubs1)
            g.ContratoUnidade.objects.create(contrato=ctr1, unidade=hosp1)

            ctr2 = g.Contrato.objects.create(
                numero='CTR-EXEC-02',
                cliente=cli2,
                data_inicial=self.today,
                data_final=self.today + timezone.timedelta(days=365),
                valor=Decimal('12000.00'),
            )
            # Contrato 2 sem ContratoUnidade explícito (todas unidades ativas do cliente liberadas)

            ctr3 = g.Contrato.objects.create(
                numero='CTR-EXEC-03',
                cliente=cli3,
                data_inicial=self.today,
                data_final=self.today + timezone.timedelta(days=365),
                valor=Decimal('15000.00'),
            )
            g.ContratoUnidade.objects.create(contrato=ctr3, unidade=ubs3)

            ctr_outro = g.Contrato.objects.create(
                numero='CTR-FORA-04',
                cliente=cli_nao_autorizado,
                data_inicial=self.today,
                data_final=self.today + timezone.timedelta(days=365),
                valor=Decimal('8000.00'),
            )

            # Vincula DENYSSONTEC como Técnico Executor (papel='TECNICO') nos 3 contratos ativos
            v1 = conceder_vinculo_contrato(
                self.admin, usuario_id=denyssontec.pk, contrato_id=ctr1.pk, papel='TECNICO', todas_unidades=True
            )
            v2 = conceder_vinculo_contrato(
                self.admin, usuario_id=denyssontec.pk, contrato_id=ctr2.pk, papel='TECNICO', todas_unidades=True
            )
            v3 = conceder_vinculo_contrato(
                self.admin, usuario_id=denyssontec.pk, contrato_id=ctr3.pk, papel='TECNICO', todas_unidades=True
            )

            # 1) DENYSSONTEC acessa /ordens/nova/, /equipamentos/novo/, /clientes/unidades/nova/ e /tecnico/
            self.client.force_login(denyssontec)
            self.assertEqual(self.client.get(reverse('operacao:tecnico')).status_code, 200)

            resp_nova = self.client.get(reverse('ordens:criar'))
            self.assertEqual(resp_nova.status_code, 200)
            self.assertContains(resp_nova, 'CTR-EXEC-01')
            self.assertContains(resp_nova, 'CTR-EXEC-02')
            self.assertContains(resp_nova, 'CTR-EXEC-03')
            self.assertContains(resp_nova, ubs1.nome)
            self.assertContains(resp_nova, hosp1.nome)
            self.assertContains(resp_nova, ubs2.nome)
            self.assertContains(resp_nova, ubs3.nome)
            self.assertNotContains(resp_nova, 'CTR-FORA-04')
            self.assertNotContains(resp_nova, ubs_nao_aut.nome)

            resp_eq_get = self.client.get(reverse('equipamentos:equipamento_create'))
            self.assertEqual(resp_eq_get.status_code, 200)
            self.assertContains(resp_eq_get, cli1.nome_razao_social)
            self.assertNotContains(resp_eq_get, cli_nao_autorizado.nome_razao_social)

            self.assertEqual(self.client.get(reverse('clientes:unidade_create')).status_code, 200)

            # Cria equipamento em campo e abre OS em campo dentro do contrato autorizado
            resp_eq_post = self.client.post(
                reverse('equipamentos:equipamento_create'),
                {
                    'cliente': cli2.pk,
                    'unidade': ubs2.pk,
                    'categoria': self.categoria.pk,
                    'nome': 'Monitor Multiparametro Denysson',
                    'numero_serie': 'DEN-001',
                    'situacao_operacional': 'OK',
                },
            )
            self.assertEqual(resp_eq_post.status_code, 302)
            eq_criado = Equipamento.objects.get(cliente=cli2, nome='Monitor Multiparametro Denysson')

            resp_os_post = self.client.post(
                reverse('ordens:criar'),
                {
                    'cliente': cli1.pk,
                    'contrato': ctr1.pk,
                    'unidade': hosp1.pk,
                    'tipo_atendimento': 'CORRETIVA',
                    'prioridade': 'NORMAL',
                    'defeito': 'Verificação em campo contrato 1',
                },
            )
            self.assertEqual(resp_os_post.status_code, 302)
            os_criada = OrdemServico.objects.order_by('-pk').first()
            self.assertEqual(os_criada.contrato_id, ctr1.pk)
            self.assertEqual(os_criada.unidade_id, hosp1.pk)
            self.assertIsNotNone(os_criada.tecnico_id)
            self.assertEqual(os_criada.tecnico.usuario_id, denyssontec.pk)
            self.assertEqual(self.client.get(reverse('ordens:detalhe', args=[os_criada.pk])).status_code, 200)

            # Contrato fora de vínculo continua bloqueado (403)
            self.assertEqual(
                self.client.post(
                    reverse('ordens:criar'),
                    {
                        'cliente': cli_nao_autorizado.pk,
                        'contrato': ctr_outro.pk,
                        'unidade': ubs_nao_aut.pk,
                        'tipo_atendimento': 'CORRETIVA',
                        'prioridade': 'NORMAL',
                        'defeito': 'Tentativa fora do escopo',
                    },
                ).status_code,
                403,
            )

            # Vínculo restrito apenas à unidade ubs3 não libera ubs3_extra no contrato 3
            ubs3_extra = Unidade.objects.create(cliente=cli3, nome='UBS Gama Restrita', tipo='UBS')
            g.ContratoUnidade.objects.create(contrato=ctr3, unidade=ubs3_extra)
            v3 = conceder_vinculo_contrato(
                self.admin,
                usuario_id=denyssontec.pk,
                contrato_id=ctr3.pk,
                papel='TECNICO',
                unidades_ids=[ubs3.pk],
                todas_unidades=False,
            )
            self.assertEqual(
                self.client.post(
                    reverse('ordens:criar'),
                    {
                        'cliente': cli3.pk,
                        'contrato': ctr3.pk,
                        'unidade': ubs3_extra.pk,
                        'tipo_atendimento': 'CORRETIVA',
                        'prioridade': 'NORMAL',
                        'defeito': 'Unidade não marcada no vínculo',
                    },
                ).status_code,
                403,
            )

            # Cross-tenant da Org B usando sessão de DENYSSONTEC continua 403
            self.assertEqual(
                self.client.post(
                    reverse('equipamentos:equipamento_create'),
                    {'cliente': cliente_b.pk, 'unidade': ubs_b.pk, 'nome': 'Cross Tenant'},
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse('ordens:criar'),
                    {'cliente': cliente_b.pk, 'unidade': ubs_b.pk, 'equipamento': eq_b.pk, 'defeito': 'Cross'},
                ).status_code,
                403,
            )

            # 2) Revogando vínculo contratual de técnico sem OS/preventiva -> bloqueado com 403
            denys_rev = self.user('DENYSSONTEC-REV', self.a, 'TECNICO')
            v_rev = conceder_vinculo_contrato(
                self.admin, usuario_id=denys_rev.pk, contrato_id=ctr1.pk, papel='TECNICO', todas_unidades=True
            )
            self.client.force_login(denys_rev)
            self.assertEqual(self.client.get(reverse('ordens:criar')).status_code, 200)
            self.assertEqual(self.client.get(reverse('equipamentos:equipamento_create')).status_code, 200)
            revogar_vinculo_contrato(self.admin, v_rev.pk, motivo='Teste revogação')
            self.assertEqual(self.client.get(reverse('ordens:criar')).status_code, 403)
            self.assertEqual(self.client.get(reverse('equipamentos:equipamento_create')).status_code, 403)

            self.client.force_login(self.tec_sem_escopo)
            self.assertEqual(self.client.get(reverse('ordens:criar')).status_code, 403)
            self.assertEqual(self.client.get(reverse('equipamentos:equipamento_create')).status_code, 403)

            # 3) Usuário técnico da outra organização (Org B) nunca acessa rotas/recursos de TECNOLMED (Org A)
            self.client.force_login(tech_org_b)
            sess = self.client.session
            sess['organization_id'] = self.a.pk
            sess.save()
            self.assertEqual(
                self.client.post(
                    reverse('ordens:criar'),
                    {'cliente': cli1.pk, 'contrato': ctr1.pk, 'unidade': hosp1.pk, 'defeito': 'Invasão Org A'},
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse('equipamentos:equipamento_create'),
                    {'cliente': cli1.pk, 'unidade': hosp1.pk, 'categoria': self.categoria.pk, 'nome': 'Invasão Org A'},
                ).status_code,
                403,
            )
            self.assertEqual(self.client.get(reverse('clientes:cliente_detail', args=[cli1.pk])).status_code, 404)

            # Técnico sem vínculo em nenhuma outra org não consegue selecionar Org B
            self.client.force_login(self.tec_sem_escopo)
            self.assertEqual(
                self.client.post(
                    reverse('platform_core:select_organization'),
                    {'organization': str(self.b.public_id)},
                ).status_code,
                404,
            )
