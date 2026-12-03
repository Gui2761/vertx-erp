"""Testes de Alta Disponibilidade, Homologação Isolada, Feature Flags e Zero Downtime Deployment."""
from __future__ import annotations

import gzip
import importlib.util
import json
import os
import tempfile
import uuid
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.db import DatabaseError
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from clientes.models import Cliente
from equipamentos.models import CategoriaEquipamento, Equipamento
from fiscal.nfse.service import _dispatch_motor_emit, criar_ou_atualizar_rascunho_nfse
from gestao.models import Lancamento
from ordens.models import OrdemServico
from platform_core.context import tenant_context
from platform_core.feature_flags import feature_enabled, invalidate_feature_flag_cache
from platform_core.lifecycle import begin_drain, is_draining, reset_drain
from platform_core.management.commands.check_safe_migrations import inspect_migration_source as inspect_mig
from platform_core.management.commands.health_monitor import dispatch_admin_alert, probe_http_endpoint
from platform_core.models import (
    ERPCatalog,
    ERPProductModule,
    FeatureFlag,
    FilialEmpresa,
    MembershipERP,
    Organization,
    OrganizationERP,
    OrganizationMembership,
)
from platform_core.saas_billing import gerar_cobranca_pix
from platform_core.saas_models import (
    AdministradorPlataforma,
    AjusteModuloSaaS,
    AssinaturaSaaS,
    AuditoriaSaaS,
    PlanoSaaS,
)
from tecnolmed.deployment import configure_caches, resolve_vertyx_env


class EnvironmentIsolationTests(SimpleTestCase):
    def test_resolve_vertyx_env_respects_aliases_and_settings_module(self):
        env_hom = lambda k, default='': {'VERTYX_ENV': 'staging'}.get(k, default)
        env_prod = lambda k, default='': {'VERTYX_ENV': 'producao'}.get(k, default)
        self.assertEqual(resolve_vertyx_env(env_hom, False), 'homologacao')
        self.assertEqual(resolve_vertyx_env(env_prod, False), 'producao')
        self.assertEqual(
            resolve_vertyx_env(lambda k, default='': default, False, 'tecnolmed.homologation_settings'),
            'homologacao',
        )

    def test_homologation_settings_enforces_strict_isolation_and_kill_switches(self):
        from tecnolmed import homologation_settings

        self.assertEqual(homologation_settings.VERTYX_ENV, 'homologacao')
        self.assertFalse(homologation_settings.ALLOW_PRODUCTION_EXTERNAL_CALLS)
        self.assertFalse(homologation_settings.OUTBOUND_NOTIFICATIONS_ENABLED)
        self.assertFalse(homologation_settings.FISCAL_NFSE_ADN_LIVE)
        self.assertFalse(homologation_settings.FISCAL_NFSE_GATEWAY_LIVE)
        self.assertFalse(homologation_settings.FISCAL_SIMULATION_ENABLED)
        self.assertFalse(homologation_settings.FISCAL_NFCE_LOCAL_ENABLED)
        self.assertEqual(homologation_settings.EMAIL_BACKEND, 'django.core.mail.backends.dummy.EmailBackend')
        self.assertEqual(homologation_settings.VAPID_PRIVATE_KEY, '')
        self.assertEqual(homologation_settings.VAPID_PUBLIC_KEY, '')
        self.assertIn('homologacao.vertyxerp.com.br', homologation_settings.ALLOWED_HOSTS)
        self.assertNotIn('vertyxerp.com.br', homologation_settings.ALLOWED_HOSTS)
        self.assertNotIn('app.vertyxerp.com.br', homologation_settings.ALLOWED_HOSTS)

    def test_configure_caches_isolates_prefix_by_environment(self):
        cfg_redis = lambda k, default='': {'REDIS_URL': 'redis://redis.internal:6379/1'}.get(k, default)
        res = configure_caches(cfg_redis, 'producao')
        self.assertEqual(res['BACKEND'], 'django.core.cache.backends.redis.RedisCache')
        self.assertEqual(res['KEY_PREFIX'], 'vertyx:producao')


class HealthAndZeroDowntimeDrainTests(TestCase):
    def tearDown(self):
        reset_drain()
        super().tearDown()

    def test_liveness_and_readiness_separation_and_sigterm_drain(self):
        live_ok = self.client.get('/health/live/')
        self.assertEqual(live_ok.status_code, 200)
        self.assertTrue(live_ok.json()['alive'])
        self.assertEqual(live_ok['Cache-Control'], 'no-store')

        ready_ok = self.client.get('/health/ready/')
        self.assertEqual(ready_ok.status_code, 200)
        self.assertTrue(ready_ok.json()['ready'])
        self.assertEqual(ready_ok.json()['checks']['database'], 'ok')

        ready_mig = self.client.get('/health/ready/?migrations=1')
        self.assertEqual(ready_mig.status_code, 200)
        self.assertEqual(ready_mig.json()['checks']['migrations_pending'], 0)

        # Simula SIGTERM / drenagem graciosa na instância atual antes do desligamento
        begin_drain('SIGTERM_TEST')
        self.assertTrue(is_draining())

        # Liveness continua vivo para que o orquestrador aguarde o encerramento gracioso das conexões
        live_during_drain = self.client.get('/health/live/')
        self.assertEqual(live_during_drain.status_code, 200)

        # Readiness e health legado devolvem 503 imediatamente para o proxy parar de enviar tráfego novo
        ready_during_drain = self.client.get('/health/ready/')
        self.assertEqual(ready_during_drain.status_code, 503)
        self.assertFalse(ready_during_drain.json()['ready'])
        self.assertEqual(ready_during_drain.json()['status'], 'draining')

        legacy_during_drain = self.client.get('/health/')
        self.assertEqual(legacy_during_drain.status_code, 503)

    def test_liveness_survives_transient_database_failure(self):
        with patch('platform_core.health.connection.cursor', side_effect=DatabaseError('simulated')):
            live = self.client.get('/health/live/')
            ready = self.client.get('/health/ready/')
        self.assertEqual(live.status_code, 200)
        self.assertEqual(ready.status_code, 503)
        self.assertEqual(ready.json()['checks']['database'], 'error')


class FeatureFlagAndKillSwitchTests(TestCase):
    def setUp(self):
        invalidate_feature_flag_cache()
        User = get_user_model()
        self.erp = ERPCatalog.objects.get(code='assistencia')
        self.org_a = Organization.objects.create(slug='ff-org-a', razao_social='Empresa Alpha LTDA', cnpj='11402080000128')
        self.org_b = Organization.objects.create(slug='ff-org-b', razao_social='Empresa Beta LTDA', cnpj='22333444000181')
        OrganizationERP.objects.create(organization=self.org_a, erp=self.erp, enabled=True)
        OrganizationERP.objects.create(organization=self.org_b, erp=self.erp, enabled=True)

        with tenant_context(self.org_a):
            self.filial_a1 = FilialEmpresa.objects.create(organization=self.org_a, codigo='F01', nome='Filial Centro')
            self.filial_a2 = FilialEmpresa.objects.create(organization=self.org_a, codigo='F02', nome='Filial Norte')

        self.plan_pro = PlanoSaaS.objects.create(
            erp=self.erp, slug='ff-plan-pro', nome='Plano Pro FF', preco=Decimal('299.00'), modulos=['assistencia', 'pwa_tecnico', 'contratos'], ativo=True,
        )
        AssinaturaSaaS.objects.create(organization=self.org_b, plano=self.plan_pro, status=AssinaturaSaaS.Status.ACTIVE)

        self.user_admin = User.objects.create_user(username='ff_saas_admin', password='x', is_active=True)
        AdministradorPlataforma.objects.create(user=self.user_admin, active=True, created_by=self.user_admin)
        self.user_beta = User.objects.create_user(username='ff_user_beta', password='x', is_active=True)

    def tearDown(self):
        invalidate_feature_flag_cache()
        super().tearDown()

    def test_granular_scopes_and_instant_kill_switch_without_redeploy(self):
        flag = FeatureFlag.objects.create(
            chave='novo-fluxo-nfse-v2',
            nome='Novo Fluxo NFS-e v2',
            habilitada_global=False,
            ambientes=['local', 'homologacao'],
        )
        flag.filiais_incluidas.add(self.filial_a1)
        flag.planos_incluidos.add(self.plan_pro)
        flag.usuarios_incluidos.add(self.user_beta)

        self.assertTrue(feature_enabled('novo-fluxo-nfse-v2', organization=self.org_a, branch=self.filial_a1, env='homologacao'))
        self.assertFalse(feature_enabled('novo-fluxo-nfse-v2', organization=self.org_a, branch=self.filial_a2, env='homologacao'))
        # Org B habilitada pelo plano PRO
        self.assertTrue(feature_enabled('novo-fluxo-nfse-v2', organization=self.org_b, env='homologacao'))
        # Bloqueada em ambiente não autorizado
        self.assertFalse(feature_enabled('novo-fluxo-nfse-v2', organization=self.org_b, env='producao'))

        # Kill switch instantâneo pelo painel SaaS (sem redeploy)
        client = Client()
        client.force_login(self.user_admin)
        page = client.get(reverse('platform_core:saas_feature_flags'), secure=True)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'novo-fluxo-nfse-v2')
        self.assertContains(page, self.filial_a1.nome)
        resp = client.post(reverse('platform_core:saas_feature_flag_emergency', args=[flag.pk]), secure=True)
        self.assertEqual(resp.status_code, 302)

        self.assertFalse(feature_enabled('novo-fluxo-nfse-v2', organization=self.org_a, branch=self.filial_a1, env='homologacao'))
        self.assertFalse(feature_enabled('novo-fluxo-nfse-v2', user=self.user_beta, organization=self.org_a, env='local'))
        self.assertTrue(AuditoriaSaaS.objects.filter(action='FEATURE_FLAG_KILL_SWITCH', record=f'feature_flag:{flag.chave}').exists())


class SafeMigrationValidatorTests(SimpleTestCase):
    def test_blocks_destructive_migrations_and_accepts_expand_phase(self):
        unsafe = '''
from django.db import migrations, models
class Migration(migrations.Migration):
    operations = [
        migrations.RemoveField(model_name='ordemservico', name='campo_antigo'),
        migrations.AddField(model_name='ordemservico', name='novo_obrigatorio', field=models.CharField(max_length=20)),
        migrations.DeleteModel(name='ModeloAntigo'),
    ]
'''
        issues = inspect_mig(unsafe, 'ordens/migrations/9999_unsafe.py')
        codes = {i.code for i in issues}
        self.assertIn('DESTRUCTIVE_REMOVEFIELD', codes)
        self.assertIn('ADDFIELD_NOT_NULL_NO_DEFAULT', codes)
        self.assertIn('DESTRUCTIVE_DELETEMODEL', codes)

        safe_expand = '''
from django.db import migrations, models
class Migration(migrations.Migration):
    operations = [
        migrations.AddField(model_name='ordemservico', name='novo_opcional', field=models.CharField(max_length=20, null=True, blank=True)),
        migrations.AddField(model_name='ordemservico', name='novo_com_default', field=models.BooleanField(default=False)),
    ]
'''
        self.assertEqual(inspect_mig(safe_expand, 'ordens/migrations/9998_safe.py'), [])


class BackupAndMonitoringTests(TestCase):
    def test_backup_creation_verification_and_corruption_detection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            raw_out = call_command('backup_db', output_dir=tmpdir, retention=5, skip_remote=True)
            info = json.loads(raw_out)
            self.assertEqual(info['status'], 'success')
            self.assertTrue(os.path.exists(info['path']))

            verified_out = call_command('verify_backup', file=info['path'], min_records=1)
            verified = json.loads(verified_out)
            self.assertEqual(verified['status'], 'verified')
            self.assertEqual(verified['sha256'], info['sha256'])

            # Corrompe bytes do backup e exige detecção imediata
            with open(info['path'], 'wb') as f:
                f.write(b'corrupted-not-gzip')
            with self.assertRaises(CommandError):
                call_command('verify_backup', file=info['path'])

    def test_monitoring_probe_and_admin_alert_dispatch(self):
        with patch('urllib.request.urlopen') as mock_open:
            mock_resp = mock_open.return_value.__enter__.return_value
            mock_resp.status = 500
            mock_resp.read.return_value = b'{"status":"error"}'
            res = probe_http_endpoint('https://vertyxerp.com.br/health/ready/', max_latency_ms=2500)
            self.assertFalse(res['ok'])

            mock_resp.status = 200
            mock_resp.read.return_value = b'{"text":"ok"}'
            sent = dispatch_admin_alert('[TESTE] Falha simulada', {'endpoint': 'ready'}, webhook_url='https://hooks.example.test/vertyx')
            self.assertTrue(sent)


class LiveOverlapAndFailoverSimulationTests(TestCase):
    """Simulação de deploy em andamento, queda de instância e rollback sem perda de dados."""

    def setUp(self):
        User = get_user_model()
        self.erp = ERPCatalog.objects.get(code='assistencia')
        for mod_code in ('assistencia', 'pwa_tecnico', 'operacional', 'contratos'):
            ERPProductModule.objects.get_or_create(erp=self.erp, code=mod_code, defaults={'name': mod_code, 'active': True})
        self.org = Organization.objects.get(slug='tecnolmed')
        OrganizationERP.objects.get_or_create(organization=self.org, erp=self.erp, defaults={'enabled': True})
        for mod_code in ('assistencia', 'pwa_tecnico', 'operacional', 'contratos'):
            AjusteModuloSaaS.objects.get_or_create(
                organization=self.org, codigo=mod_code, defaults={'modo': AjusteModuloSaaS.Modo.ALLOW}
            )
        self.user = User.objects.create_user(username='sim_gerente', password='secret123', is_active=True)
        mem, _ = OrganizationMembership.objects.get_or_create(
            organization=self.org, user=self.user, defaults={'role': 'ADMIN', 'status': 'ATIVO'},
        )
        MembershipERP.objects.get_or_create(membership=mem, erp=self.erp, defaults={'enabled': True})

        with tenant_context(self.org):
            self.filial = FilialEmpresa.objects.create(
                organization=self.org, codigo='SIM01', nome='Matriz Simulada', cnpj='11402080000128',
            )
            self.cliente = Cliente.objects.create(
                organization=self.org,
                nome_razao_social='Prefeitura Simulada LTDA',
                cpf_cnpj='13097050000180',
                cidade='Aracaju',
                uf='SE',
                codigo_municipio='2800308',
                cep='49010000',
                endereco='Av. Barão de Maruim',
                numero='100',
                bairro='Centro',
            )
            self.categoria = CategoriaEquipamento.objects.create(organization=self.org, nome='Hospitalar HA')
            self.equip = Equipamento.objects.create(
                organization=self.org,
                cliente=self.cliente,
                categoria=self.categoria,
                nome='Autoclave Zero Downtime',
                numero_serie='SN-HA-01',
            )

    def tearDown(self):
        reset_drain()
        super().tearDown()

    def test_simulated_bluegreen_transition_preserves_session_os_nfse_and_rollback_safety(self):
        # 1. Sessão persistida em banco compartilhado: usuário loga na "Instância Blue"
        client_instancia_a = Client()
        client_instancia_a.force_login(self.user)
        session = client_instancia_a.session
        session['organization_id'] = self.org.pk
        session.save()
        session_key = session.session_key

        # 2. Instância Blue abre uma OS durante início do deploy e Instância Blue entra em drenagem (SIGTERM)
        resp_home_a = client_instancia_a.get('/health/ready/')
        self.assertEqual(resp_home_a.status_code, 200)

        with tenant_context(self.org):
            os_obj = OrdemServico.objects.create(
                organization=self.org,
                cliente=self.cliente,
                equipamento=self.equip,
                defeito='Simulação de abertura durante deploy Blue-Green',
                status='ABERTA',
            )
            # 3. Instância Blue entra em drain -> /health/ready/ vai para 503
            begin_drain('SIMULATED_BLUE_DRAIN')
            self.assertEqual(client_instancia_a.get('/health/ready/').status_code, 503)

            # 4. Proxy chaveia tráfego para "Instância Green" (novo Client compartilhando mesmo session_key de DB!)
            reset_drain()  # representa nova instância Green saudável
            client_instancia_b = Client()
            client_instancia_b.cookies['sessionid'] = session_key
            self.assertEqual(client_instancia_b.get('/health/ready/').status_code, 200)

            # Usuário permanece autenticado na Instância B sem queda de sessão e acessa OS criada durante transição
            resp_updates = client_instancia_b.get(reverse('operacao:realtime_updates'))
            self.assertEqual(resp_updates.status_code, 200)
            self.assertTrue(OrdemServico.objects.filter(pk=os_obj.pk, status='ABERTA').exists())

            # 5. Criação de rascunho NFS-e + registro financeiro durante transição + bloqueio estrito no ambiente de Homologação
            doc_draft, errs, _ = criar_ou_atualizar_rascunho_nfse(
                self.user,
                self.filial,
                cliente=self.cliente,
                ordens_ids=[os_obj.pk],
                dados_servico={'descricao': 'Manutenção preventiva durante deploy', 'codigo_tributacao_nacional': '14.01.01'},
                dados_tributos={'valor_servicos': Decimal('950.00'), 'aliquota_iss': Decimal('2.00')},
                ambiente_override='PRODUCAO',
            )
            self.assertEqual(doc_draft.status, 'RASCUNHO')

            lanc = Lancamento.objects.create(
                organization=self.org,
                tipo='RECEBER',
                descricao='Faturamento durante deploy Blue-Green',
                cliente=self.cliente,
                valor=Decimal('950.00'),
                vencimento=timezone.localdate() + timedelta(days=10),
                ordem=os_obj,
                criado_por=self.user,
            )

            with override_settings(VERTYX_ENV='homologacao', VAPID_PUBLIC_KEY='', VAPID_PRIVATE_KEY='', OUTBOUND_NOTIFICATIONS_ENABLED=False):
                with self.assertRaises(ValidationError) as exc:
                    _dispatch_motor_emit('NFSE_ADN', 'PRODUCAO', None, user=self.user)
                self.assertIn('Homologação', str(exc.exception))
                push_cfg = client_instancia_b.get(reverse('operacao:push_config'))
                self.assertEqual(push_cfg.status_code, 200)
                self.assertFalse(push_cfg.json()['enabled'])

            # 6. Simulação de rollback da aplicação (dados gravados preservados integralmente após retorno)
            self.assertTrue(OrdemServico.objects.filter(pk=os_obj.pk).exists())
            self.assertEqual(doc_draft.__class__.objects.get(pk=doc_draft.pk).valor, Decimal('950.00'))
            self.assertTrue(Lancamento.objects.filter(pk=lanc.pk, valor=Decimal('950.00')).exists())
