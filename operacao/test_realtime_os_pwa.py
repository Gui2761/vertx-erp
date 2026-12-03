"""Testes completos de sincronização em tempo real (ASGI/SSE, Web Push, fallback 20s, SW, segurança e latência)."""
from __future__ import annotations

import asyncio
import json
import time
from decimal import Decimal
from unittest.mock import patch

from asgiref.sync import sync_to_async
from django.core.cache import cache
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from clientes.models import Cliente, Unidade
from contas.models import Tecnico
from equipamentos.models import CategoriaEquipamento, Equipamento
from gestao.models import Contrato, ContratoUnidade
from operacao.contract_governance import (
    abrir_chamado_unidade,
    conceder_vinculo_contrato,
    decidir_chamado_supervisor,
    despachar_assistencia,
    revogar_vinculo_contrato,
)
from operacao.models import Notificacao
from operacao.realtime import emit_realtime_event
from operacao.realtime_models import PushSubscription, RealtimeEvent
from platform_core.context import tenant_context
from platform_core.models import (
    ERPCatalog,
    MembershipERP,
    Organization,
    OrganizationERP,
    OrganizationMembership,
)


def _setup_tenant_actors(test_case):
    from django.contrib.auth import get_user_model

    from platform_core.models import (
        ERPCatalog,
        ERPProductModule,
        MembershipERP,
        Organization,
        OrganizationERP,
        OrganizationMembership,
    )
    from platform_core.saas_models import AjusteModuloSaaS

    User = get_user_model()
    erp, _ = ERPCatalog.objects.get_or_create(
        code='assistencia',
        defaults={'name': 'Assistência Técnica', 'active': True},
    )
    for mod_code in ('assistencia', 'pwa_tecnico', 'operacional', 'contratos'):
        ERPProductModule.objects.get_or_create(erp=erp, code=mod_code, defaults={'name': mod_code, 'active': True})
    org_a = Organization.objects.create(
        slug='rt-alpha-engenharia',
        razao_social='ALPHA ENGENHARIA CLINICA LTDA',
        nome_fantasia='Alpha Clínica',
        cnpj='11222333000181',
    )
    org_b = Organization.objects.create(
        slug='rt-beta-hospitalar',
        razao_social='BETA HOSPITALAR LTDA',
        nome_fantasia='Beta Hospitalar',
        cnpj='11444777000161',
    )

    def make_user(uname, role, org=org_a):
        u = User.objects.create_user(username=uname, password='pwd123')
        OrganizationERP.objects.get_or_create(organization=org, erp=erp, defaults={'enabled': True})
        mem = OrganizationMembership.objects.create(user=u, organization=org, role=role, status='ATIVO')
        MembershipERP.objects.create(membership=mem, erp=erp, enabled=True)
        return u

    test_case.org_a = org_a
    test_case.org_b = org_b
    for mod_code in ('assistencia', 'pwa_tecnico', 'operacional', 'contratos'):
        AjusteModuloSaaS.objects.get_or_create(
            organization=org_a, codigo=mod_code, defaults={'modo': AjusteModuloSaaS.Modo.ALLOW}
        )
    test_case.admin = make_user('rt_admin', 'ADMIN')
    test_case.gerente = make_user('rt_ger_ass', 'GERENTE_ASSISTENCIA')
    test_case.supervisor = make_user('rt_supervisor', 'SUPERVISOR_CONTRATO')
    test_case.gerente_ubs1 = make_user('rt_ubs1', 'GERENTE_UBS')
    test_case.gerente_ubs2 = make_user('rt_ubs2', 'GERENTE_UBS')
    test_case.tec1_user = make_user('rt_tec1', 'TECNICO')
    test_case.tec2_user = make_user('rt_tec2', 'TECNICO')
    test_case.org_b_admin = make_user('rt_b_admin', 'ADMIN', org=org_b)

    with tenant_context(org_a):
        test_case.tec1 = Tecnico.objects.create(nome='Técnico Um', usuario=test_case.tec1_user, ativo=True)
        test_case.tec2 = Tecnico.objects.create(nome='Técnico Dois', usuario=test_case.tec2_user, ativo=True)
        test_case.cliente = Cliente.objects.create(
            nome_razao_social='Prefeitura Teste Tempo Real',
            cpf_cnpj='27142058000126',
        )
        test_case.ubs1 = Unidade.objects.create(cliente=test_case.cliente, nome='UBS Centro RT', tipo='UBS')
        test_case.ubs2 = Unidade.objects.create(cliente=test_case.cliente, nome='UBS Norte RT', tipo='UBS')
        cat = CategoriaEquipamento.objects.create(nome='Autoclave')
        test_case.eq1 = Equipamento.objects.create(
            cliente=test_case.cliente,
            unidade=test_case.ubs1,
            categoria=cat,
            nome='Autoclave RT-1',
            numero_serie='RT-001',
        )
        today = timezone.localdate()
        test_case.contrato1 = Contrato.objects.create(
            numero='CT-RT-01',
            cliente=test_case.cliente,
            data_inicial=today,
            data_final=today + timezone.timedelta(days=180),
            valor=Decimal('25000.00'),
            sla_horas=4,
        )
        ContratoUnidade.objects.create(contrato=test_case.contrato1, unidade=test_case.ubs1)
        ContratoUnidade.objects.create(contrato=test_case.contrato1, unidade=test_case.ubs2)

        conceder_vinculo_contrato(
            test_case.admin,
            usuario_id=test_case.supervisor.pk,
            contrato_id=test_case.contrato1.pk,
            papel='SUPERVISOR_CONTRATO',
            todas_unidades=True,
        )
        conceder_vinculo_contrato(
            test_case.admin,
            usuario_id=test_case.gerente_ubs1.pk,
            contrato_id=test_case.contrato1.pk,
            papel='GERENTE_UBS',
            unidades_ids=[test_case.ubs1.pk],
        )
        conceder_vinculo_contrato(
            test_case.admin,
            usuario_id=test_case.gerente_ubs2.pk,
            contrato_id=test_case.contrato1.pk,
            papel='GERENTE_UBS',
            unidades_ids=[test_case.ubs2.pk],
        )


def _cookie_header_for(client) -> bytes:
    pairs = [f'{name}={morsel.value}' for name, morsel in client.cookies.items()]
    return '; '.join(pairs).encode('latin-1')


class RealtimeOSPwaEndToEndTests(TransactionTestCase):
    def setUp(self):
        from platform_core.context import clear_org_cache
        cache.clear()
        clear_org_cache()
        _setup_tenant_actors(self)

    def _login(self, user, org=None):
        self.client.force_login(user)
        sess = self.client.session
        sess['organization_id'] = (org or self.org_a).pk
        sess.save()

    def test_ponta_a_ponta_ubs_ate_app_tecnico_sse_asgi_e_medicao_latencia(self):
        """Valida ASGI/SSE real ponta a ponta: UBS abre -> Supervisor libera -> Assistência despacha -> Técnico recebe em ms."""
        from django.core.asgi import get_asgi_application

        asgi_app = get_asgi_application()
        self._login(self.tec1_user)
        cookie_hdr = _cookie_header_for(self.client)

        async def run_scenario():
            started_headers = {}
            chunk_queue: asyncio.Queue[bytes] = asyncio.Queue()
            disconnect_ev = asyncio.Event()

            scope = {
                'type': 'http',
                'asgi': {'version': '3.0'},
                'http_version': '1.1',
                'method': 'GET',
                'scheme': 'http',
                'path': '/realtime/stream/',
                'raw_path': b'/realtime/stream/',
                'query_string': b'since=0',
                'headers': [
                    (b'host', b'testserver'),
                    (b'accept', b'text/event-stream'),
                    (b'accept-encoding', b'gzip, deflate'),
                    (b'cookie', cookie_hdr),
                ],
                'client': ('127.0.0.1', 55555),
                'server': ('testserver', 80),
            }

            sent_request = False

            async def receive():
                nonlocal sent_request
                if not sent_request:
                    sent_request = True
                    return {'type': 'http.request', 'body': b'', 'more_body': False}
                await disconnect_ev.wait()
                return {'type': 'http.disconnect'}

            async def send(message):
                if message['type'] == 'http.response.start':
                    started_headers['status'] = message['status']
                    started_headers['headers'] = {
                        k.decode('latin-1').lower(): v.decode('latin-1')
                        for k, v in message.get('headers', [])
                    }
                elif message['type'] == 'http.response.body':
                    body = message.get('body', b'')
                    if body:
                        await chunk_queue.put(body)

            server_task = asyncio.create_task(asgi_app(scope, receive, send))

            # 1) Aguarda evento inicial SSE 'connected' sem compressão gzip
            first_chunk = await asyncio.wait_for(chunk_queue.get(), timeout=5.0)
            self.assertEqual(started_headers.get('status'), 200)
            self.assertIn('text/event-stream', started_headers['headers'].get('content-type', ''))
            self.assertNotIn('content-encoding', started_headers['headers'])
            self.assertEqual(started_headers['headers'].get('x-accel-buffering'), 'no')
            self.assertIn(b'event: connected', first_chunk)

            # 2) Fluxo completo: UBS abre -> Supervisor aprova -> Gerente Assistência despacha OS para Técnico 1
            def execute_workflow():
                try:
                    with tenant_context(self.org_a):
                        chamado = abrir_chamado_unidade(
                            self.gerente_ubs1,
                            contrato_id=self.contrato1.pk,
                            unidade_id=self.ubs1.pk,
                            titulo='Bomba de infusão com alarme crítico',
                            descricao='Sem energização na ala B',
                            equipamento_id=self.eq1.pk,
                            prioridade='URGENTE',
                        )
                        decidir_chamado_supervisor(self.supervisor, chamado.pk, 'aprovar')
                        t0 = time.perf_counter()
                        ordem = despachar_assistencia(
                            self.gerente,
                            chamado.pk,
                            tecnico_id=self.tec1.pk,
                            agendada_para=timezone.now() + timezone.timedelta(minutes=30),
                            agendada_ate=timezone.now() + timezone.timedelta(minutes=90),
                        )
                        return chamado.pk, ordem, t0
                finally:
                    connections.close_all()

            chamado_id, ordem, t0 = await sync_to_async(execute_workflow, thread_sensitive=False)()

            # 3) Mede o recebimento imediato no stream SSE aberto do técnico
            collected = b''
            deadline = time.perf_counter() + 5.0
            delivered_at = None
            while time.perf_counter() < deadline:
                if server_task.done() and chunk_queue.empty():
                    exc = server_task.exception() if not server_task.cancelled() else None
                    self.fail(f'server_task encerrou cedo (exc={exc!r}, headers={started_headers}, collected={collected!r})')
                remaining = max(0.05, min(0.5, deadline - time.perf_counter()))
                try:
                    chunk = await asyncio.wait_for(chunk_queue.get(), timeout=remaining)
                except asyncio.TimeoutError:
                    continue
                collected += chunk
                if ordem.numero.encode('utf-8') in collected and b'event: vertyx_update' in collected:
                    delivered_at = time.perf_counter()
                    break

            disconnect_ev.set()
            try:
                await asyncio.wait_for(server_task, timeout=2.0)
            except asyncio.TimeoutError:
                server_task.cancel()

            def _dump_events():
                try:
                    return list(RealtimeEvent.objects.filter(organization=self.org_a).values('id', 'dedup_key', 'event_type', 'ordem_id', 'target_user_ids'))
                finally:
                    connections.close_all()

            ev_dump = await sync_to_async(_dump_events, thread_sensitive=False)()
            self.assertIsNotNone(delivered_at, f'Evento da OS não chegou no stream SSE: headers={started_headers}, collected={collected!r}, events={ev_dump}')
            latency_ms = (delivered_at - t0) * 1000.0
            self.assertLess(latency_ms, 2000.0)
            print(f'[MEDICAO_SSE_ASGI] Entrega OS {ordem.numero} (chamado #{chamado_id}) ao PWA Técnico: {latency_ms:.2f} ms')
            return ordem, latency_ms

        ordem, latency_ms = asyncio.run(run_scenario())
        self.assertGreaterEqual(latency_ms, 0.0)

        # 4) Técnico consulta /tecnico/ e /ordens/ sem cache velho e /notificacoes/ funciona para todos os papéis
        self._login(self.tec1_user)
        tec_resp = self.client.get(reverse('operacao:tecnico'))
        self.assertEqual(tec_resp.status_code, 200)
        self.assertContains(tec_resp, ordem.numero)
        self.assertContains(tec_resp, 'data-vx-live-region="tecnico-demandas"')
        self.assertEqual(tec_resp['Cache-Control'], 'private, no-store')

        for actor in (self.gerente, self.supervisor, self.gerente_ubs1, self.tec1_user):
            self._login(actor)
            n_resp = self.client.get(reverse('operacao:notificacoes'))
            self.assertEqual(n_resp.status_code, 200, f'/notificacoes/ falhou para {actor.username}')

    def test_deduplicacao_reconciliacao_offline_e_web_push(self):
        """Garante zero duplicação, entrega após reconexão (?since=) e envio Web Push VAPID com limpeza 410."""
        # 1) Deduplicação estrita de eventos repetidos
        with tenant_context(self.org_a):
            ev1 = emit_realtime_event(
                organization=self.org_a,
                dedup_key='ordem:dedup-test:1',
                event_type='os.atribuida',
                title='OS D-01 atribuída',
                target_user_ids=[self.tec1_user.pk],
                target_roles=['TECNICO'],
            )
            ev2 = emit_realtime_event(
                organization=self.org_a,
                dedup_key='ordem:dedup-test:1',
                event_type='os.atribuida',
                title='OS D-01 atribuída DUPLICADA',
                target_user_ids=[self.tec1_user.pk],
                target_roles=['TECNICO'],
            )
            self.assertEqual(ev1.pk, ev2.pk)
            self.assertEqual(RealtimeEvent.objects.filter(dedup_key='ordem:dedup-test:1').count(), 1)
            cursor_before = ev1.pk

        # 2) Assinatura Web Push e envio simulando VAPID ativo (1 ativa + 1 expirada 410)
        self._login(self.tec1_user)
        sub_resp = self.client.post(
            reverse('operacao:push_subscribe'),
            data=json.dumps({
                'endpoint': 'https://fcm.googleapis.com/fcm/send/token-valido-123',
                'keys': {'p256dh': 'BPublicKeyDemo123', 'auth': 'AuthSecret123'},
            }),
            content_type='application/json',
        )
        self.assertEqual(sub_resp.status_code, 200)
        with tenant_context(self.org_a):
            PushSubscription.objects.create(
                usuario=self.tec1_user,
                endpoint='https://fcm.googleapis.com/fcm/send/token-expirado-410',
                p256dh='BOldKey',
                auth='OldAuth',
                ativo=True,
            )

        with override_settings(VAPID_PUBLIC_KEY='VAPID_PUB_DEMO', VAPID_PRIVATE_KEY='VAPID_PRIV_DEMO'):
            cfg_resp = self.client.get(reverse('operacao:push_config'))
            self.assertTrue(cfg_resp.json()['enabled'])

            calls = []

            class FakeResp:
                status_code = 410

            from pywebpush import WebPushException

            def fake_webpush(**kwargs):
                calls.append(kwargs)
                if 'token-expirado-410' in kwargs['subscription_info']['endpoint']:
                    raise WebPushException('Gone', response=FakeResp())

            with patch('pywebpush.webpush', side_effect=fake_webpush), patch('operacao.realtime._PUSH_EXECUTOR') as exec_mock:
                exec_mock.submit.side_effect = lambda fn, *a, **kw: fn(*a, **kw)
                with tenant_context(self.org_a):
                    chamado = abrir_chamado_unidade(
                        self.gerente_ubs1,
                        contrato_id=self.contrato1.pk,
                        unidade_id=self.ubs1.pk,
                        titulo='Monitor multiparâmetro offline',
                        descricao='Sem leitura de SpO2',
                        equipamento_id=self.eq1.pk,
                    )
                    decidir_chamado_supervisor(self.supervisor, chamado.pk, 'aprovar')
                    ordem = despachar_assistencia(self.gerente, chamado.pk, tecnico_id=self.tec1.pk)

            self.assertEqual(len(calls), 2)
            with tenant_context(self.org_a):
                self.assertFalse(
                    PushSubscription.objects.get(endpoint__contains='token-expirado-410').ativo
                )
                self.assertTrue(
                    PushSubscription.objects.get(endpoint__contains='token-valido-123').ativo
                )

        # 3) Ao abrir/retornar ao PWA (?since=cursor_before), recebe exatamente os eventos perdidos sem duplicatas
        upd_resp = self.client.get(reverse('operacao:realtime_updates'), {'since': cursor_before})
        self.assertEqual(upd_resp.status_code, 200)
        payload = upd_resp.json()
        event_ids = [item['id'] for item in payload['events']]
        self.assertEqual(len(event_ids), len(set(event_ids)))
        self.assertTrue(any(item.get('ordem_id') == ordem.pk for item in payload['events']))

    def test_isolamento_contratos_permissoes_e_revogacao_tempo_real(self):
        """Impede vazamento cross-tenant, entre técnicos, entre unidades/contratos e corta acesso após revogação."""
        with tenant_context(self.org_a):
            chamado = abrir_chamado_unidade(
                self.gerente_ubs1,
                contrato_id=self.contrato1.pk,
                unidade_id=self.ubs1.pk,
                titulo='Foco cirúrgico UBS1',
                descricao='Falha na fonte',
                equipamento_id=self.eq1.pk,
            )
            decidir_chamado_supervisor(self.supervisor, chamado.pk, 'aprovar')
            ordem = despachar_assistencia(self.gerente, chamado.pk, tecnico_id=self.tec1.pk)

        # Técnico 2 NÃO recebe OS do Técnico 1
        self._login(self.tec2_user)
        r_t2 = self.client.get(reverse('operacao:realtime_updates'), {'since': 0}).json()
        self.assertFalse(any(ev.get('ordem_id') == ordem.pk for ev in r_t2['events']))

        # Gerente da UBS 2 NÃO recebe chamado/OS da UBS 1
        self._login(self.gerente_ubs2)
        r_u2 = self.client.get(reverse('operacao:realtime_updates'), {'since': 0}).json()
        self.assertFalse(any(ev.get('chamado_id') == chamado.pk or ev.get('ordem_id') == ordem.pk for ev in r_u2['events']))

        # Organização B (outro tenant) NÃO recebe absolutamente nada da Organização A
        self._login(self.org_b_admin, org=self.org_b)
        r_ob = self.client.get(reverse('operacao:realtime_updates'), {'since': 0}).json()
        self.assertEqual(r_ob['events'], [])

        # Gerente da UBS 1 vê seu chamado antes da revogação, e perde acesso imediato após revogar vínculo
        self._login(self.gerente_ubs1)
        r_u1_before = self.client.get(reverse('operacao:realtime_updates'), {'since': 0}).json()
        self.assertTrue(any(ev.get('chamado_id') == chamado.pk for ev in r_u1_before['events']))

        with tenant_context(self.org_a):
            vinculo = self.gerente_ubs1.vinculos_contrato.get(contrato=self.contrato1, ativo=True)
            revogar_vinculo_contrato(self.supervisor, vinculo_id=vinculo.pk, motivo='Servidor remanejado')

        r_u1_after = self.client.get(reverse('operacao:realtime_updates'), {'since': 0}).json()
        self.assertFalse(any(ev.get('chamado_id') == chamado.pk or ev.get('ordem_id') == ordem.pk for ev in r_u1_after['events']))

    def test_service_workers_e_pwa_sem_cache_agressivo(self):
        """Valida ausência de cache agressivo no SW, headers corretos, Web Push e fallback de 20s no cliente JS."""
        from django.conf import settings
        from pathlib import Path

        base_dir = Path(settings.BASE_DIR)
        sw_main = (base_dir / 'static/pwa/sw.js').read_text(encoding='utf-8')
        sw_tec = (base_dir / 'static/pwa/tecnico-sw.js').read_text(encoding='utf-8')
        rt_js = (base_dir / 'static/js/vertyx-realtime.js').read_text(encoding='utf-8')

        for label, sw in (('sw.js', sw_main), ('tecnico-sw.js', sw_tec)):
            self.assertIn("'/realtime/'", sw, label)
            self.assertIn("cache: 'no-store'", sw, label)
            self.assertIn("url.pathname.startsWith('/static/')", sw, label)
            self.assertIn("addEventListener('push'", sw, label)
            self.assertIn("addEventListener('notificationclick'", sw, label)

        static_main_block = sw_main.split('STATIC_ASSETS = [', 1)[1].split('];', 1)[0]
        static_tec_block = sw_tec.split('STATIC_ASSETS = [', 1)[1].split('];', 1)[0]
        self.assertNotIn("'/'", static_main_block)
        self.assertNotIn("'/tecnico/'", static_tec_block)
        self.assertIn('20000', rt_js)
        self.assertIn('visibilitychange', rt_js)
        self.assertIn('AudioContext', rt_js)
        self.assertIn('showNotification', rt_js)
