"""Testes multitenant completos da integração oficial WhatsApp Business Cloud API (Meta)."""
import datetime
import hashlib
import hmac
import json
import tempfile
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from platform_core.context import tenant_context

from .models import Chamado
from .test_block2 import Block2Fixtures
from .whatsapp_models import ConfiguracaoWhatsApp, WhatsAppConversa, WhatsAppMensagem


class WhatsAppCloudAPIMultitenantTests(Block2Fixtures, TestCase):
    def setUp(self):
        self.setup_operations()
        self.tmp_media = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_media.cleanup)
        override = self.settings(PRIVATE_MEDIA_ROOT=self.tmp_media.name)
        override.enable()
        self.addCleanup(override.disable)

        with tenant_context(self.a):
            self.atendente_a = self.user('atend-wa-a', self.a, 'ATENDIMENTO')
            self.ger_assist_a = self.user('ger-wa-a', self.a, 'GERENTE_ASSISTENCIA')

    def _sign_payload(self, secret: str, raw_body: bytes) -> str:
        return 'sha256=' + hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()

    def _configure_org_wa(self, admin_user, *, phone_number_id, waba_id, numero, nome, token, secret, verify_token):
        self.client.force_login(admin_user)
        resp_save = self.client.post(
            reverse('operacao:whatsapp_config'),
            {
                'action': 'salvar',
                'ativo': 'on',
                'waba_id': waba_id,
                'phone_number_id': phone_number_id,
                'numero_exibicao': numero,
                'nome_exibicao': nome,
                'access_token': token,
                'app_secret': secret,
                'verify_token': verify_token,
            },
        )
        self.assertEqual(resp_save.status_code, 302)

        with patch('operacao.whatsapp_service._meta_request') as mock_meta:
            mock_meta.return_value = (
                200,
                {
                    'id': phone_number_id,
                    'display_phone_number': numero,
                    'verified_name': nome,
                    'quality_rating': 'GREEN',
                },
            )
            resp_verify = self.client.post(
                reverse('operacao:whatsapp_config'),
                {'action': 'verificar'},
            )
            self.assertEqual(resp_verify.status_code, 302)
            mock_meta.assert_called_once()
            self.assertEqual(mock_meta.call_args.args[2], token)

    def test_duas_organizacoes_numeros_distintos_recebem_e_respondem_com_isolamento_total(self):
        # 1) Org A e Org B conectam seus próprios números comerciais via Configurações -> WhatsApp
        self._configure_org_wa(
            self.admin,
            phone_number_id='1001001001',
            waba_id='WABA-ORG-A',
            numero='+55 79 99100-0001',
            nome='Tecnolmed Assistência',
            token='TOKEN-SECRETO-ORG-A-XYZ',
            secret='APP-SECRET-A',
            verify_token='VERIFY-ORG-A',
        )
        self._configure_org_wa(
            self.admin_b,
            phone_number_id='2002002002',
            waba_id='WABA-ORG-B',
            numero='+55 11 99200-0002',
            nome='Empresa B Suporte',
            token='TOKEN-SECRETO-ORG-B-XYZ',
            secret='APP-SECRET-B',
            verify_token='VERIFY-ORG-B',
        )

        # Tokens cifrados em repouso (nunca armazenados em texto puro) e exibição de status/link wa.me
        with tenant_context(self.a):
            cfg_a = ConfiguracaoWhatsApp.objects.get()
            self.assertEqual(cfg_a.status_conexao, 'CONECTADO')
            self.assertEqual(cfg_a.link_atendimento, 'https://wa.me/5579991000001')
            self.assertNotIn('TOKEN-SECRETO-ORG-A-XYZ', cfg_a.access_token_cifrado)
            self.assertNotIn('APP-SECRET-A', cfg_a.app_secret_cifrado)

        # Outra organização não consegue sequestrar mesmo phone_number_id da Org A
        self.client.force_login(self.admin_b)
        resp_dup = self.client.post(
            reverse('operacao:whatsapp_config'),
            {
                'action': 'salvar',
                'ativo': 'on',
                'waba_id': 'WABA-X',
                'phone_number_id': '1001001001',
                'access_token': 'OUTRO',
            },
        )
        self.assertEqual(resp_dup.status_code, 200)
        self.assertContains(resp_dup, 'outra organização')

        # 2) Verificação oficial Webhook Meta (GET hub.challenge)
        resp_hub_ok = self.client.get(
            reverse('operacao:whatsapp_webhook'),
            {'hub.mode': 'subscribe', 'hub.verify_token': 'VERIFY-ORG-A', 'hub.challenge': 'CHALLENGE_9981'},
        )
        self.assertEqual(resp_hub_ok.status_code, 200)
        self.assertEqual(resp_hub_ok.content.decode(), 'CHALLENGE_9981')
        self.assertEqual(
            self.client.get(
                reverse('operacao:whatsapp_webhook'),
                {'hub.mode': 'subscribe', 'hub.verify_token': 'ERRADO', 'hub.challenge': 'X'},
            ).status_code,
            403,
        )

        # 3) Recebimento de mensagem via Webhook roteado estritamente pelo phone_number_id + HMAC
        self.client.logout()
        now_ts = str(int(timezone.now().timestamp()))
        payload_a = json.dumps({
            'object': 'whatsapp_business_account',
            'entry': [{
                'id': 'WABA-ORG-A',
                'changes': [{
                    'field': 'messages',
                    'value': {
                        'messaging_product': 'whatsapp',
                        'metadata': {'display_phone_number': '5579991000001', 'phone_number_id': '1001001001'},
                        'contacts': [{'profile': {'name': 'Maria Hospital Aracaju'}, 'wa_id': '5579988881111'}],
                        'messages': [{'from': '5579988881111', 'id': 'wamid.ORG_A_IN_1', 'timestamp': now_ts, 'type': 'text', 'text': {'body': 'Precisamos de suporte na autoclave da UBS'}}],
                    },
                }],
            }],
        }).encode('utf-8')
        # Rejeita assinatura inválida
        self.assertEqual(
            self.client.post(
                reverse('operacao:whatsapp_webhook'),
                data=payload_a,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256='sha256=invalida',
            ).status_code,
            403,
        )
        resp_in_a = self.client.post(
            reverse('operacao:whatsapp_webhook'),
            data=payload_a,
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256=self._sign_payload('APP-SECRET-A', payload_a),
        )
        self.assertEqual(resp_in_a.status_code, 200)

        payload_b = json.dumps({
            'object': 'whatsapp_business_account',
            'entry': [{
                'id': 'WABA-ORG-B',
                'changes': [{
                    'field': 'messages',
                    'value': {
                        'messaging_product': 'whatsapp',
                        'metadata': {'display_phone_number': '5511992000002', 'phone_number_id': '2002002002'},
                        'contacts': [{'profile': {'name': 'João Clínica SP'}, 'wa_id': '5511977772222'}],
                        'messages': [{'from': '5511977772222', 'id': 'wamid.ORG_B_IN_1', 'timestamp': now_ts, 'type': 'text', 'text': {'body': 'Orçamento monitor multiparamétrico'}}],
                    },
                }],
            }],
        }).encode('utf-8')
        resp_in_b = self.client.post(
            reverse('operacao:whatsapp_webhook'),
            data=payload_b,
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256=self._sign_payload('APP-SECRET-B', payload_b),
        )
        self.assertEqual(resp_in_b.status_code, 200)

        # Verifica isolamento na caixa de entrada no navegador e envio pelas duas empresas
        with tenant_context(self.a):
            conv_a = WhatsAppConversa.objects.get(wa_id='5579988881111')
        with tenant_context(self.b):
            conv_b = WhatsAppConversa.objects.get(wa_id='5511977772222')

        # Org A vê conversa A e não vê B; responde texto + anexo pela própria credencial TOKEN-SECRETO-ORG-A-XYZ
        self.client.force_login(self.atendente_a)
        resp_inbox_a = self.client.get(reverse('operacao:whatsapp_inbox'))
        self.assertEqual(resp_inbox_a.status_code, 200)
        self.assertContains(resp_inbox_a, 'Maria Hospital Aracaju')
        self.assertNotContains(resp_inbox_a, 'João Clínica SP')

        with patch('operacao.whatsapp_service._meta_request') as mock_send_a:
            mock_send_a.return_value = (200, {'messages': [{'id': 'wamid.ORG_A_OUT_1'}]})
            resp_reply_a = self.client.post(
                reverse('operacao:whatsapp_responder', args=[conv_a.pk]),
                {'conteudo': 'Olá Maria, equipe Tecnolmed já abriu atendimento.'},
            )
            self.assertEqual(resp_reply_a.status_code, 302)
            self.assertEqual(mock_send_a.call_args.args[1], '1001001001/messages')
            self.assertEqual(mock_send_a.call_args.args[2], 'TOKEN-SECRETO-ORG-A-XYZ')

        # Envio de anexo isolado por organização
        pdf_mock = SimpleUploadedFile('laudo.pdf', b'%PDF-1.4\n%%EOF', content_type='application/pdf')
        with patch('operacao.whatsapp_service._meta_request') as mock_media_a:
            mock_media_a.side_effect = [
                (200, {'id': 'MEDIA-A-99'}),
                (200, {'messages': [{'id': 'wamid.ORG_A_OUT_FILE'}]}),
            ]
            self.client.post(
                reverse('operacao:whatsapp_responder', args=[conv_a.pk]),
                {'conteudo': 'Segue laudo', 'anexo': pdf_mock},
            )
        with tenant_context(self.a):
            msg_anexo_a = WhatsAppMensagem.objects.get(wamid='wamid.ORG_A_OUT_FILE')
        self.assertEqual(self.client.get(reverse('operacao:whatsapp_anexo', args=[msg_anexo_a.pk])).status_code, 200)

        # Org B responde pelo navegador usando TOKEN-SECRETO-ORG-B-XYZ e está BLOQUEADA (404) para conversa/anexo de Org A
        self.client.force_login(self.admin_b)
        resp_inbox_b = self.client.get(reverse('operacao:whatsapp_inbox'))
        self.assertContains(resp_inbox_b, 'João Clínica SP')
        self.assertNotContains(resp_inbox_b, 'Maria Hospital Aracaju')
        self.assertEqual(self.client.get(reverse('operacao:whatsapp_inbox'), {'conversa': conv_a.pk}).status_code, 404)
        self.assertEqual(self.client.post(reverse('operacao:whatsapp_responder', args=[conv_a.pk]), {'conteudo': 'Invasão'}).status_code, 404)
        self.assertEqual(self.client.get(reverse('operacao:whatsapp_anexo', args=[msg_anexo_a.pk])).status_code, 404)

        with patch('operacao.whatsapp_service._meta_request') as mock_send_b:
            mock_send_b.return_value = (200, {'messages': [{'id': 'wamid.ORG_B_OUT_1'}]})
            self.client.post(
                reverse('operacao:whatsapp_responder', args=[conv_b.pk]),
                {'conteudo': 'Recebido João, seguiremos com a proposta.'},
            )
            self.assertEqual(mock_send_b.call_args.args[1], '2002002002/messages')
            self.assertEqual(mock_send_b.call_args.args[2], 'TOKEN-SECRETO-ORG-B-XYZ')

    def test_meta_janela_24h_template_erros_entrega_e_vinculo_cliente_chamado_os(self):
        self._configure_org_wa(
            self.admin,
            phone_number_id='3003003003',
            waba_id='WABA-TECNOLMED',
            numero='+55 79 99300-0003',
            nome='Assistência Tecnolmed',
            token='TOKEN-TECNOLMED',
            secret='SECRET-TECNOLMED',
            verify_token='VERIFY-TECNOLMED',
        )

        with tenant_context(self.a):
            chamado = Chamado.objects.create(
                cliente=self.da['customer'],
                unidade=self.da['unit'],
                equipamento=self.da['equipment'],
                titulo='Autoclave sem pressão',
                descricao='Parou durante ciclo',
                criado_por=self.admin,
            )
            cfg = ConfiguracaoWhatsApp.objects.get()
            # Conversa fora da janela de 24h da Meta (última interação cliente há 36h)
            conv = WhatsAppConversa.objects.create(
                configuracao=cfg,
                wa_id='5579999994444',
                contato_nome='Enf. Responsável UBS',
                contato_telefone='+5579999994444',
                ultima_mensagem_cliente_em=timezone.now() - datetime.timedelta(hours=36),
                ultima_mensagem_em=timezone.now() - datetime.timedelta(hours=36),
            )

        self.client.force_login(self.ger_assist_a)
        # Usuário não-admin não acessa Configurações -> WhatsApp
        self.assertEqual(self.client.get(reverse('operacao:whatsapp_config')).status_code, 403)

        # Vincula conversa ao Cliente, Chamado e OS e atribui responsável
        self.client.post(
            reverse('operacao:whatsapp_vincular', args=[conv.pk]),
            {'cliente_id': self.da['customer'].pk, 'chamado_id': chamado.pk, 'ordem_id': self.da['order'].pk},
        )
        self.client.post(
            reverse('operacao:whatsapp_atribuir', args=[conv.pk]),
            {'atribuido_para_id': self.atendente_a.pk, 'status': 'EM_ATENDIMENTO'},
        )
        with tenant_context(self.a):
            conv.refresh_from_db()
            self.assertEqual(conv.cliente_id, self.da['customer'].pk)
            self.assertEqual(conv.chamado_id, chamado.pk)
            self.assertEqual(conv.ordem_id, self.da['order'].pk)
            self.assertEqual(conv.atribuido_para_id, self.atendente_a.pk)
            self.assertFalse(conv.janela_24h_aberta)

        # Fora da janela de 24h: texto livre deve ser bloqueado sem chamar API Meta; template aprovado deve passar!
        with patch('operacao.whatsapp_service._meta_request') as mock_free:
            resp_free = self.client.post(
                reverse('operacao:whatsapp_responder', args=[conv.pk]),
                {'conteudo': 'Tentativa fora de janela 24h'},
                follow=True,
            )
            mock_free.assert_not_called()
            self.assertContains(resp_free, 'Janela de 24h')

        with patch('operacao.whatsapp_service._meta_request') as mock_tpl:
            mock_tpl.return_value = (200, {'messages': [{'id': 'wamid.TPL_1'}]})
            resp_tpl = self.client.post(
                reverse('operacao:whatsapp_responder', args=[conv.pk]),
                {'template_nome': 'atualizacao_os_tecnolmed', 'template_idioma': 'pt_BR', 'template_parametros': f'{self.da["order"].numero}|Em execução'},
                follow=True,
            )
            self.assertEqual(resp_tpl.status_code, 200)
            mock_tpl.assert_called_once()
            self.assertEqual(mock_tpl.call_args.kwargs['json_payload']['type'], 'template')

        # Erro assíncrono de entrega no webhook (status=failed) deve aparecer na conversa
        self.client.logout()
        st_payload = json.dumps({
            'entry': [{
                'changes': [{
                    'field': 'messages',
                    'value': {
                        'metadata': {'phone_number_id': '3003003003'},
                        'statuses': [{
                            'id': 'wamid.TPL_1',
                            'status': 'failed',
                            'errors': [{'code': 131026, 'title': 'Message undeliverable', 'error_data': {'details': 'Número sem WhatsApp ativo'}}],
                        }],
                    },
                }],
            }],
        }).encode('utf-8')
        resp_st = self.client.post(
            reverse('operacao:whatsapp_webhook'),
            data=st_payload,
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256=self._sign_payload('SECRET-TECNOLMED', st_payload),
        )
        self.assertEqual(resp_st.status_code, 200)

        self.client.force_login(self.atendente_a)
        resp_view = self.client.get(reverse('operacao:whatsapp_inbox'), {'conversa': conv.pk})
        self.assertContains(resp_view, 'Falha na entrega')
        self.assertContains(resp_view, '131026')
        self.assertContains(resp_view, 'Número sem WhatsApp ativo')

        # Técnico e Financeiro não acessam a caixa de entrada WhatsApp
        for blocked_user in (self.users['TECNICO'], self.users['FINANCEIRO']):
            self.client.force_login(blocked_user)
            self.assertEqual(self.client.get(reverse('operacao:whatsapp_inbox')).status_code, 403)
