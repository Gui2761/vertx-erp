"""Testes de integração, segurança e isolamento para OS prática/UBS e Governança Contratual Multi-Tenant."""
from __future__ import annotations

import base64
import tempfile
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from clientes.models import Cliente, Unidade
from contas.models import Tecnico
from equipamentos.models import CategoriaEquipamento, Equipamento, SituacaoOperacional
from gestao.models import Contrato, ContratoUnidade
from operacao.contract_governance import (
    abrir_chamado_unidade,
    aceitar_unidade,
    conceder_vinculo_contrato,
    decidir_chamado_supervisor,
    despachar_assistencia,
    revogar_vinculo_contrato,
)
from operacao.models import Chamado, Notificacao
from ordens import services as os_services
from ordens.models import OrdemServico, Status
from platform_core.context import tenant_context
from platform_core.models import (
    ERPCatalog,
    MembershipERP,
    Organization,
    OrganizationERP,
    OrganizationMembership,
)


PNG_1X1_B64 = (
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='
)


def _dummy_sig_data_url():
    return PNG_1X1_B64


class ContratoGovernancaOSUbsTests(TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        storage_ov = override_settings(PRIVATE_MEDIA_ROOT=self.tempdir.name, PRIVATE_STORAGE=None)
        storage_ov.enable()
        self.addCleanup(storage_ov.disable)

        from django.contrib.auth import get_user_model
        User = get_user_model()

        self.erp, _ = ERPCatalog.objects.get_or_create(
            code='assistencia', defaults={'name': 'Assistência Técnica', 'active': True}
        )
        # Organizacao genérica (zero dependência de TECNOLMED)
        self.org = Organization.objects.create(
            slug='alpha-eng-servicos',
            razao_social='ALPHA ENGENHARIA E SERVIÇOS HOSPITALARES LTDA',
            nome_fantasia='Alpha Engenharia Clínica',
            cnpj='11222333000181',
        )
        self.other_org = Organization.objects.create(
            slug='beta-saude-ltda',
            razao_social='BETA MANUTENÇÃO LTDA',
            nome_fantasia='Beta Saúde',
            cnpj='11444777000161',
        )

        def make_user(uname, role, org=self.org):
            u = User.objects.create_user(username=uname, password='pwd123')
            OrganizationERP.objects.get_or_create(organization=org, erp=self.erp, defaults={'enabled': True})
            mem = OrganizationMembership.objects.create(user=u, organization=org, role=role, status='ATIVO')
            MembershipERP.objects.create(membership=mem, erp=self.erp, enabled=True)
            return u

        self.admin = make_user('alpha_admin', 'ADMIN')
        self.gerente_ass = make_user('alpha_ger_ass', 'GERENTE_ASSISTENCIA')
        self.tec_user = make_user('alpha_tec', 'TECNICO')
        self.secretario = make_user('pref_secretario', 'SECRETARIO_SAUDE')
        self.supervisor = make_user('pref_supervisor', 'SUPERVISOR_CONTRATO')
        self.diretor_hosp = make_user('hosp_diretor', 'DIRETOR_HOSPITAL')
        self.gerente_ubs = make_user('ubs_gerente', 'GERENTE_UBS')
        self.other_admin = make_user('beta_admin', 'ADMIN', org=self.other_org)
        self.other_supervisor = make_user('beta_supervisor', 'SUPERVISOR_CONTRATO', org=self.other_org)

        with tenant_context(self.org):
            self.tecnico = Tecnico.objects.create(nome='Carlos Executor', usuario=self.tec_user, ativo=True)
            self.cliente = Cliente.objects.create(
                nome_razao_social='Prefeitura Municipal de Vitória',
                cpf_cnpj='27142058000126',
            )
            self.hosp = Unidade.objects.create(cliente=self.cliente, nome='Hospital Municipal Central', tipo='HOSPITAL')
            self.ubs1 = Unidade.objects.create(cliente=self.cliente, nome='UBS Vila Rubim', tipo='UBS')
            self.ubs2 = Unidade.objects.create(cliente=self.cliente, nome='UBS São Pedro', tipo='UBS')
            self.categoria = CategoriaEquipamento.objects.create(nome='Câmara de Vacinas')
            self.eq_ubs1 = Equipamento.objects.create(
                cliente=self.cliente,
                unidade=self.ubs1,
                categoria=self.categoria,
                nome='Câmara Indrel UBS1',
                numero_serie='IND-001',
            )
            self.eq_sem_ubs = Equipamento.objects.create(
                cliente=self.cliente,
                unidade=None,
                categoria=self.categoria,
                nome='Monitor Multiparamétrico Estoque Cliente',
                numero_serie='MON-999',
            )
            self.eq_hosp = Equipamento.objects.create(
                cliente=self.cliente,
                unidade=self.hosp,
                categoria=self.categoria,
                nome='Tomógrafo Hospitalar',
                situacao_operacional=SituacaoOperacional.INOPERANTE,
            )
            today = timezone.localdate()
            self.contrato_1 = Contrato.objects.create(
                numero='CT-SAUDE-01/2026',
                cliente=self.cliente,
                data_inicial=today - timezone.timedelta(days=10),
                data_final=today + timezone.timedelta(days=300),
                valor=Decimal('25000.00'),
                sla_horas=24,
            )
            ContratoUnidade.objects.create(contrato=self.contrato_1, unidade=self.hosp)
            ContratoUnidade.objects.create(contrato=self.contrato_1, unidade=self.ubs1)

            self.contrato_2 = Contrato.objects.create(
                numero='CT-SAUDE-02/2026',
                cliente=self.cliente,
                data_inicial=today - timezone.timedelta(days=10),
                data_final=today + timezone.timedelta(days=300),
                valor=Decimal('10000.00'),
                sla_horas=12,
            )
            ContratoUnidade.objects.create(contrato=self.contrato_2, unidade=self.ubs2)

            # Concede vínculos explícitos por contrato e unidade
            conceder_vinculo_contrato(self.admin, usuario_id=self.secretario.pk, contrato_id=self.contrato_1.pk, papel='SECRETARIO_SAUDE', todas_unidades=True)
            conceder_vinculo_contrato(self.admin, usuario_id=self.supervisor.pk, contrato_id=self.contrato_1.pk, papel='SUPERVISOR_CONTRATO', todas_unidades=True)
            conceder_vinculo_contrato(self.admin, usuario_id=self.diretor_hosp.pk, contrato_id=self.contrato_1.pk, papel='DIRETOR_HOSPITAL', unidades_ids=[self.hosp.pk])
            conceder_vinculo_contrato(self.admin, usuario_id=self.gerente_ubs.pk, contrato_id=self.contrato_1.pk, papel='GERENTE_UBS', unidades_ids=[self.ubs1.pk])

        with tenant_context(self.other_org):
            c_other = Cliente.objects.create(nome_razao_social='Outra Prefeitura', cpf_cnpj='00000000000191')
            today = timezone.localdate()
            ct_other = Contrato.objects.create(
                numero='CT-BETA-01',
                cliente=c_other,
                data_inicial=today,
                data_final=today + timezone.timedelta(days=100),
                valor=Decimal('5000.00'),
            )
            conceder_vinculo_contrato(self.other_admin, usuario_id=self.other_supervisor.pk, contrato_id=ct_other.pk, papel='SUPERVISOR_CONTRATO', todas_unidades=True)

    def _login(self, user, org=None):
        self.client.force_login(user)
        sess = self.client.session
        sess['organization_id'] = (org or self.org).pk
        sess.save()

    def test_abertura_os_sem_equipamento_e_sem_vinculo_ubs_mais_regularizacao_e_pdf_auvo(self):
        self._login(self.gerente_ass)
        # 1) Abrir OS para UBS1 sem nenhum equipamento vinculado
        resp = self.client.post(
            reverse('ordens:criar'),
            {
                'cliente': self.cliente.pk,
                'unidade': self.ubs1.pk,
                'contrato': self.contrato_1.pk,
                'equipamento': '',
                'tipo_atendimento': 'CORRETIVA',
                'prioridade': 'ALTA',
                'tecnico': self.tecnico.pk,
                'defeito': 'Verificar vazamento na câmara fria da sala de vacinas',
            },
        )
        self.assertEqual(resp.status_code, 302)
        with tenant_context(self.org):
            os_sem_eq = OrdemServico.objects.order_by('-pk').first()
            self.assertIsNotNone(os_sem_eq)
            self.assertIsNone(os_sem_eq.equipamento)
            self.assertTrue(os_sem_eq.equipamento_vinculo_pendente)
            self.assertEqual(os_sem_eq.contrato_sla_horas, 24)

            # 2) Regularizar posteriormente vinculando equipamento ainda sem UBS
            os_services.regularizar_vinculo_equipamento_os(
                self.gerente_ass,
                os_sem_eq.pk,
                equipamento_id=self.eq_sem_ubs.pk,
                vincular_na_unidade=True,
            )
            os_sem_eq.refresh_from_db()
            self.eq_sem_ubs.refresh_from_db()
            self.assertEqual(os_sem_eq.equipamento_id, self.eq_sem_ubs.pk)
            self.assertEqual(self.eq_sem_ubs.unidade_id, self.ubs1.pk)
            self.assertFalse(os_sem_eq.equipamento_vinculo_pendente)

            # 3) Executa atendimento até assinatura dupla e valida geração PDF padrão Auvo
            os_services.iniciar(self.tec_user, os_sem_eq.pk, {'resultado': 'NEGADA', 'latitude': None, 'longitude': None, 'precisao': None})
            os_sem_eq.refresh_from_db()
            os_sem_eq.diagnostico = 'Sensor descalibrado'
            os_sem_eq.servico_executado = 'Calibração de termostato e vedação de porta'
            os_sem_eq.materiais = '2 borrachas de vedação'
            os_sem_eq.save()
            conf = os_services.preparar(self.tec_user, os_sem_eq.pk, {'resultado': 'NEGADA', 'latitude': None, 'longitude': None, 'precisao': None})
            ass = os_services.finalizar(
                self.tec_user,
                os_sem_eq.pk,
                conf.pk,
                {
                    'nome': 'Adenilza Enfermeira',
                    'cargo': 'Gerente UBS',
                    'imagem': _dummy_sig_data_url(),
                    'imagem_tecnico': _dummy_sig_data_url(),
                },
            )

        pdf_resp = self.client.get(reverse('ordens:pdf', args=[os_sem_eq.pk, ass.pk]))
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertTrue(pdf_resp.content.startswith(b'%PDF-'))

        # 4) Equipamento explicitamente de OUTRA unidade (Hospital) continua bloqueado na UBS1
        with tenant_context(self.org):
            os_err = OrdemServico(
                cliente=self.cliente,
                unidade=self.ubs1,
                equipamento=self.eq_hosp,
                defeito='Teste conflito unidade',
            )
            with self.assertRaises(ValidationError):
                os_err.full_clean()

    def test_cadastro_rapido_equipamento_inline_na_os(self):
        self._login(self.gerente_ass)
        resp = self.client.post(
            reverse('ordens:equipamento_rapido'),
            {
                'cliente_id': self.cliente.pk,
                'unidade_id': self.ubs1.pk,
                'nome': 'Autoclave Cristófoli 21L',
                'numero_serie': 'CR-2026',
                'patrimonio': 'PAT-77',
                'vincular_unidade': '0',  # Também permite criar sem vínculo UBS
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['equipamento']['nome'], 'Autoclave Cristófoli 21L')
        self.assertIsNone(data['equipamento']['unidade_id'])

    def test_fluxo_completo_6_etapas_sla_notificacoes_e_aceite_eletronico(self):
        with tenant_context(self.org):
            # Etapa 1: Gerente UBS abre chamado (sem equipamento prévio)
            chamado = abrir_chamado_unidade(
                self.gerente_ubs,
                contrato_id=self.contrato_1.pk,
                unidade_id=self.ubs1.pk,
                titulo='Falta de refrigeração câmara fria',
                descricao='Temperatura subiu para +9C',
                equipamento_id=None,
                prioridade='ALTA',
            )
            self.assertEqual(chamado.status, 'EM_ANALISE_SUPERVISOR')
            self.assertTrue(chamado.equipamento_vinculo_pendente)
            self.assertTrue(Notificacao.objects.filter(usuario=self.supervisor, chave=f'ctr-chamado:{chamado.pk}:analise').exists())

            # Etapa 2a: Supervisor devolve -> SLA pausa
            with patch('operacao.contract_governance.timezone.now', return_value=timezone.now() + timezone.timedelta(hours=1)):
                decidir_chamado_supervisor(self.supervisor, chamado.pk, 'devolver', 'Informar tombamento ou setor exato')
                chamado.refresh_from_db()
                self.assertEqual(chamado.status, 'DEVOLVIDO_UNIDADE')
                self.assertIsNotNone(chamado.sla_pausado_em)
                prazo_antes = chamado.prazo

            # Etapa 2b: Gerente UBS reenvia após pausa e Supervisor aprova -> Assistência é notificada
            from operacao.contract_governance import reenviar_chamado_unidade
            with patch('operacao.contract_governance.timezone.now', return_value=timezone.now() + timezone.timedelta(hours=3)):
                reenviar_chamado_unidade(self.gerente_ubs, chamado.pk, descricao='Sala de Vacina 02 · Câmara sem etiqueta')
                chamado.refresh_from_db()
                self.assertEqual(chamado.status, 'EM_ANALISE_SUPERVISOR')
                self.assertIsNone(chamado.sla_pausado_em)
                self.assertGreater(chamado.sla_pausado_segundos, 3500)
                self.assertGreater(chamado.prazo, prazo_antes)

            decidir_chamado_supervisor(self.supervisor, chamado.pk, 'aprovar', 'Autorizado atendimento imediato')
            chamado.refresh_from_db()
            self.assertEqual(chamado.status, 'APROVADO_CONTRATO')
            self.assertTrue(Notificacao.objects.filter(usuario=self.gerente_ass, chave=f'ctr-chamado:{chamado.pk}:assistencia').exists())

            # Etapa 3: Gerente Assistência designa técnico -> OS aberta mesmo sem equipamento
            ordem = despachar_assistencia(self.gerente_ass, chamado.pk, tecnico_id=self.tecnico.pk)
            chamado.refresh_from_db()
            self.assertEqual(chamado.status, 'CONVERTIDO')
            self.assertEqual(ordem.tecnico_id, self.tecnico.pk)

            # Etapa 4: Técnico executa e finaliza OS -> Chamado aguarda Aceite da Unidade
            os_services.iniciar(self.tec_user, ordem.pk, {'resultado': 'NEGADA', 'latitude': None, 'longitude': None, 'precisao': None})
            ordem.refresh_from_db()
            ordem.diagnostico = 'Relé térmico desarmado'
            ordem.servico_executado = 'Substituição do relé e testes por 1h'
            ordem.save()
            conf = os_services.preparar(self.tec_user, ordem.pk, {'resultado': 'NEGADA', 'latitude': None, 'longitude': None, 'precisao': None})
            os_services.finalizar(
                self.tec_user,
                ordem.pk,
                conf.pk,
                {'nome': 'Enf. Ana', 'cargo': 'Coordenadora', 'imagem': _dummy_sig_data_url(), 'imagem_tecnico': _dummy_sig_data_url()},
            )
            chamado.refresh_from_db()
            self.assertEqual(chamado.status, 'AG_ACEITE_UNIDADE')
            self.assertTrue(Notificacao.objects.filter(usuario=self.gerente_ubs, chave=f'ctr-chamado:{chamado.pk}:aceite-pendente').exists())

            # Etapa 5 e 6: Gerente UBS realiza Aceite Eletrônico -> ACEITO_FINALIZADO + OS APROVADA
            aceitar_unidade(
                self.gerente_ubs,
                chamado.pk,
                decisao='aceitar',
                nome_responsavel='Maria Gerente UBS',
                cargo_responsavel='Gerente da UBS Vila Rubim',
                observacao='Equipamento normalizado em 4.2C',
            )
            chamado.refresh_from_db()
            ordem.refresh_from_db()
            self.assertEqual(chamado.status, 'ACEITO_FINALIZADO')
            self.assertTrue(len(chamado.aceite_hash) == 64)
            self.assertEqual(ordem.status, Status.APROVADA)

    def test_isolamento_backend_perfis_prefeitura_e_revogacao_imediata(self):
        with tenant_context(self.org):
            ch_hosp = abrir_chamado_unidade(
                self.diretor_hosp,
                contrato_id=self.contrato_1.pk,
                unidade_id=self.hosp.pk,
                titulo='Tomógrafo com erro no gantry',
                descricao='Falha E-42',
                equipamento_id=self.eq_hosp.pk,
            )

        # 1) Prefeitura NÃO acessa nenhuma tela/API interna da empresa contratada
        rotas_internas = [
            '/clientes/',
            f'/clientes/{self.cliente.pk}/',
            '/equipamentos/',
            f'/equipamentos/{self.eq_hosp.pk}/',
            '/estoque/',
            '/estoque/fornecedores/',
            '/financeiro/',
            '/orcamentos/',
            '/fiscal/hub/',
            '/contas/tecnicos/',
            '/compras/',
            '/pesquisa/?q=Alpha',
            '/pdv/',
        ]
        for u in (self.secretario, self.supervisor, self.diretor_hosp, self.gerente_ubs):
            self._login(u)
            for rota in rotas_internas:
                r = self.client.get(rota)
                self.assertIn(r.status_code, (403, 404), msg=f'Rota {rota} vazou para {u.username}: {r.status_code}')

        # 2) Gerente da UBS1 NÃO vê chamado do Hospital nem pode abrir chamado na UBS2 / Contrato 2
        self._login(self.gerente_ubs)
        self.assertEqual(self.client.get(reverse('operacao:contrato_chamado_detalhe', args=[ch_hosp.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('operacao:contrato_dashboard')).status_code, 403)

        r_fora = self.client.post(
            reverse('operacao:contrato_chamado_novo'),
            {
                'contrato_id': self.contrato_2.pk,
                'unidade_id': self.ubs2.pk,
                'titulo': 'Tentativa cross-contract',
                'descricao': 'Não deve permitir',
            },
        )
        self.assertEqual(r_fora.status_code, 200)  # render com mensagem de erro, NÃO criou chamado!
        with tenant_context(self.org):
            self.assertFalse(Chamado.objects.filter(titulo='Tentativa cross-contract').exists())

        # 3) Secretário de Saúde visualiza Dashboard Gerencial e CSV sem expor dados internos
        self._login(self.secretario)
        r_dash = self.client.get(reverse('operacao:contrato_dashboard'))
        self.assertEqual(r_dash.status_code, 200)
        self.assertContains(r_dash, 'Equipamentos Parados')
        r_csv = self.client.get(reverse('operacao:contrato_dashboard_csv'))
        self.assertEqual(r_csv.status_code, 200)
        self.assertIn(ch_hosp.numero.encode(), r_csv.content)
        self.assertNotIn(b'Carlos Executor', r_csv.content)

        # 4) Isolamento entre organizações SaaS: Supervisor da Beta NÃO acessa chamado da Alpha
        self._login(self.other_supervisor, org=self.other_org)
        self.assertEqual(self.client.get(reverse('operacao:contrato_chamado_detalhe', args=[ch_hosp.pk])).status_code, 404)

        # 5) Revogação imediata de acesso de servidor municipal
        with tenant_context(self.org):
            ch_ubs1 = abrir_chamado_unidade(
                self.gerente_ubs,
                contrato_id=self.contrato_1.pk,
                unidade_id=self.ubs1.pk,
                titulo='Chamado antes da troca de gestor',
                descricao='Teste revogação',
            )
            vinculo = self.gerente_ubs.vinculos_contrato.filter(ativo=True).first()
            revogar_vinculo_contrato(self.supervisor, vinculo.pk, 'Servidora exonerada da UBS')

        self._login(self.gerente_ubs)
        self.assertEqual(self.client.get(reverse('operacao:contrato_chamado_detalhe', args=[ch_ubs1.pk])).status_code, 404)

    def test_login_e_home_redirecionam_perfis_contratantes_para_portal_e_admin_ve_atalhos(self):
        # Secretário vai ao Dashboard SLA; Supervisor/Diretor/Gerente UBS vão ao Portal Contratual
        self._login(self.secretario)
        r_sec = self.client.get('/vertyx/')
        self.assertRedirects(r_sec, reverse('operacao:contrato_dashboard'), fetch_redirect_response=False)

        for usr in (self.supervisor, self.diretor_hosp, self.gerente_ubs):
            self._login(usr)
            r_home = self.client.get('/vertyx/')
            self.assertRedirects(r_home, reverse('operacao:contrato_portal'), fetch_redirect_response=False)

        # Admin vê atalhos de Portal Contratual e Acessos ao Contrato no menu operacional
        self._login(self.admin)
        r_portal_admin = self.client.get(reverse('operacao:contrato_portal'))
        self.assertEqual(r_portal_admin.status_code, 200)
        self.assertContains(r_portal_admin, '/contrato-portal/acessos/')
