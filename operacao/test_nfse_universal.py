"""Suite abrangente de validação do Motor Universal NFS-e (SEFIN Nacional + Nuvem Fiscal + Focus NFe + Vault Multi-Tenant)."""
from __future__ import annotations

import base64
import gzip
import io
import json
import tempfile
import uuid
from decimal import Decimal
from unittest.mock import patch

from cryptography.hazmat.primitives.serialization import NoEncryption, pkcs12
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from fiscal.nfce.cert_vault import persist_certificate_bundle
from fiscal.nfse.adn import ClienteADN, URL_SEFIN_HOMOLOGACAO, URL_SEFIN_PRODUCAO
from fiscal.nfse.config_vault import (
    get_nfse_config,
    resolve_tenant_nfse_secrets,
    save_nfse_config,
)
from fiscal.nfse.contingencia import (
    emitir_nfse_com_contingencia,
    sincronizar_nfse_contingencia,
)
from fiscal.nfse.service import (
    cancelar_nfse_universal,
    consultar_nfse_universal,
    emitir_nfse_universal,
)
from fiscal.nfse.signature import verificar_assinatura_dps
from operacao import models as m
from operacao.test_nfse_adn import gerar_certificado_teste
from platform_core.context import tenant_context
from platform_core.models import (
    ConfiguracaoEmpresa,
    ERPCatalog,
    FilialEmpresa,
    MembershipERP,
    Organization,
    OrganizationERP,
    OrganizationMembership,
)


class _FakeHTTPResponse:
    def __init__(self, status: int, body: bytes | dict | str):
        self._status = status
        if isinstance(body, dict):
            self._body = json.dumps(body).encode('utf-8')
        elif isinstance(body, str):
            self._body = body.encode('utf-8')
        else:
            self._body = body

    def getcode(self) -> int:
        return self._status

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _gzip_b64(text_or_bytes: str | bytes) -> str:
    raw = text_or_bytes.encode('utf-8') if isinstance(text_or_bytes, str) else text_or_bytes
    return base64.b64encode(gzip.compress(raw)).decode('ascii')


class UniversalNFSeTests(TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        storage_ov = override_settings(PRIVATE_MEDIA_ROOT=self.tempdir.name, PRIVATE_STORAGE=None)
        storage_ov.enable()
        self.addCleanup(storage_ov.disable)
        cert_dir_p1 = patch('fiscal.nfce.cert_vault._cert_dir', return_value=self.tempdir.name)
        cert_dir_p2 = patch('fiscal.nfse.config_vault._cert_dir', return_value=self.tempdir.name)
        cert_dir_p1.start()
        cert_dir_p2.start()
        self.addCleanup(cert_dir_p1.stop)
        self.addCleanup(cert_dir_p2.stop)

        from django.contrib.auth import get_user_model
        User = get_user_model()
        self.user, _ = User.objects.get_or_create(username='nfse_univ_admin', defaults={'password': 'pwd'})
        self.other_user, _ = User.objects.get_or_create(username='nfse_univ_other', defaults={'password': 'pwd'})

        self.org_a, _ = Organization.objects.get_or_create(
            slug='tecnolmed-univ-test',
            defaults={
                'razao_social': 'TECNOLMED GESTAO CLINICA LTDA',
                'nome_fantasia': 'Tecnolmed',
                'cnpj': '39966868000186',
                'cidade': 'Aracaju',
                'uf': 'SE',
                'endereco': 'Rua Simeão Aguiar, 100',
            },
        )
        self.org_b, _ = Organization.objects.get_or_create(
            slug='clinica-outra-univ-test',
            defaults={
                'razao_social': 'CLINICA BETA SAUDE LTDA',
                'nome_fantasia': 'Beta Saúde',
                'cnpj': '11444777000161',
                'cidade': 'São Paulo',
                'uf': 'SP',
            },
        )

        erp, _ = ERPCatalog.objects.get_or_create(code='assistencia', defaults={'name': 'Assistência', 'active': True})

        with tenant_context(self.org_a):
            OrganizationERP.objects.get_or_create(organization=self.org_a, erp=erp, defaults={'enabled': True})
            mem_a, _ = OrganizationMembership.objects.get_or_create(user=self.user, organization=self.org_a, defaults={'role': 'ADMIN'})
            MembershipERP.objects.get_or_create(membership=mem_a, erp=erp, defaults={'enabled': True})
            self.emp_a, _ = ConfiguracaoEmpresa.objects.get_or_create(organization=self.org_a)
            self.filial_a, _ = FilialEmpresa.objects.get_or_create(
                organization=self.org_a,
                codigo='MATRIZ',
                defaults={
                    'nome': 'Matriz Aracaju',
                    'cnpj': '39966868000186',
                    'inscricao_municipal': '9988776',
                    'endereco': 'Rua A, 100',
                    'ativo': True,
                },
            )
            from clientes.models import Cliente
            self.cliente_a = Cliente.objects.create(
                nome_razao_social='Hospital São Lucas Ltda',
                cpf_cnpj='13000111000199',
                email='faturamento@hospitalsaolucas.com.br',
                endereco='Av. Tancredo Neves, 2500',
                numero='2500',
                bairro='Jardins',
                cidade='Aracaju',
                uf='SE',
                cep='49025-100',
            )

        with tenant_context(self.org_b):
            OrganizationERP.objects.get_or_create(organization=self.org_b, erp=erp, defaults={'enabled': True})
            mem_b, _ = OrganizationMembership.objects.get_or_create(user=self.other_user, organization=self.org_b, defaults={'role': 'ADMIN'})
            MembershipERP.objects.get_or_create(membership=mem_b, erp=erp, defaults={'enabled': True})
            ConfiguracaoEmpresa.objects.get_or_create(organization=self.org_b)
            FilialEmpresa.objects.get_or_create(
                organization=self.org_b,
                codigo='MATRIZ',
                defaults={'nome': 'Filial Beta', 'cnpj': '11444777000161', 'ativo': True},
            )

    def test_sefin_endpoints_oficiais_producao_homologacao(self):
        c_hom = ClienteADN('HOMOLOGACAO')
        c_prod = ClienteADN('PRODUCAO')
        self.assertEqual(c_hom.base_url, URL_SEFIN_HOMOLOGACAO)
        self.assertEqual(c_prod.base_url, URL_SEFIN_PRODUCAO)
        self.assertIn('/SefinNacional', c_prod.base_url)

    def test_motor_adn_live_producao_usa_vault_a1_xmldsig_mtls_e_cancela(self):
        priv_key, cert = gerar_certificado_teste()
        requests_captured = []

        def fake_urlopen(req, context=None, timeout=30):
            body_bytes = req.data or b''
            requests_captured.append({
                'url': req.full_url,
                'method': req.get_method(),
                'body': json.loads(body_bytes.decode('utf-8')) if body_bytes else {},
                'has_ssl_ctx': context is not None,
            })
            if req.full_url.endswith('/SefinNacional/nfse'):
                nfse_xml = (
                    '<?xml version="1.0" encoding="utf-8"?>'
                    '<NFSe xmlns="http://www.sped.fazenda.gov.br/nfse" versao="1.00">'
                    '<infNFSe Id="NFS2800308123996686800018600001000000000000015999">'
                    '<nNFSe>159</nNFSe>'
                    '</infNFSe></NFSe>'
                )
                return _FakeHTTPResponse(200, {
                    'chaveAcesso': '2800308123996686800018600001000000000000015999',
                    'protocolo': 'SEFIN-PROD-00159',
                    'nfseXmlGZipB64': _gzip_b64(nfse_xml),
                })
            if '/danfse/' in req.full_url:
                return _FakeHTTPResponse(200, b'%PDF-1.4\n%fake-danfse-oficial\n%%EOF')
            if req.full_url.endswith('/eventos'):
                return _FakeHTTPResponse(200, {
                    'protocolo': 'EVT-CANC-9911',
                    'mensagem': 'Evento e101101 registrado com sucesso.',
                })
            raise AssertionError(f'URL inesperada: {req.full_url}')

        with tenant_context(self.org_a):
            persist_certificate_bundle(self.org_a, self.emp_a, cert, priv_key, ambiente='PRODUCAO')
            save_nfse_config(
                self.org_a,
                self.emp_a,
                {
                    'motor': 'NFSE_ADN',
                    'ambiente': 'PRODUCAO',
                    'municipio_ibge': '2800308',
                    'municipio_nome': 'Aracaju',
                    'uf': 'SE',
                    'inscricao_municipal': '9988776',
                    'codigo_servico_padrao': '01.07.01',
                    'aliquota_iss': '3.50',
                    'opcao_simples': '2',
                },
                filial=self.filial_a,
            )

            with override_settings(FISCAL_NFSE_ADN_LIVE=True), patch('urllib.request.urlopen', side_effect=fake_urlopen):
                res = emitir_nfse_universal(
                    self.user,
                    self.filial_a,
                    cliente=self.cliente_a,
                    descricao='Manutenção corretiva em autoclave hospitalar',
                    valor=Decimal('1500.00'),
                )
                doc = res['documento']
                self.assertEqual(doc.status, 'AUTORIZADA')
                self.assertEqual(doc.numero, '159')
                self.assertEqual(doc.protocolo, 'SEFIN-PROD-00159')
                self.assertTrue(doc.chave.startswith('2800308123996686'))

                # Verifica DPS enviada com XMLDSig válido, ambiente Produção (1) e alíquota 3.50
                req_dps = requests_captured[0]
                self.assertEqual(req_dps['url'], f'{URL_SEFIN_PRODUCAO}/nfse')
                self.assertTrue(req_dps['has_ssl_ctx'])
                dps_xml = gzip.decompress(base64.b64decode(req_dps['body']['dpsXmlGZipB64']))
                self.assertIn(b'<tpAmb>1</tpAmb>', dps_xml)
                self.assertIn(b'<pAliq>3.50</pAliq>', dps_xml)
                self.assertTrue(verificar_assinatura_dps(dps_xml, tag_alvo='infDPS'))

                # Cancelamento oficial e101101
                canc = cancelar_nfse_universal(
                    self.user,
                    doc.pk,
                    'Cancelamento solicitado pelo hospital por revisão de empenho.',
                )
                self.assertEqual(canc['status'], 'CANCELADA')
                doc.refresh_from_db()
                self.assertEqual(doc.status, 'CANCELADA')
                req_evt = [r for r in requests_captured if r['url'].endswith('/eventos')][0]
                evt_xml = gzip.decompress(base64.b64decode(req_evt['body']['pedidoRegistroEventoXmlGZipB64']))
                self.assertIn(b'<e101101>', evt_xml)
                self.assertTrue(verificar_assinatura_dps(evt_xml, tag_alvo='infPedReg'))

    def test_motor_adn_exige_certificado_a1_quando_live(self):
        with tenant_context(self.org_a):
            save_nfse_config(
                self.org_a,
                self.emp_a,
                {
                    'motor': 'NFSE_ADN',
                    'ambiente': 'PRODUCAO',
                    'municipio_ibge': '2800308',
                    'uf': 'SE',
                },
                filial=self.filial_a,
            )
            with override_settings(FISCAL_NFSE_ADN_LIVE=True):
                with self.assertRaises(ValidationError) as ctx:
                    emitir_nfse_universal(
                        self.user,
                        self.filial_a,
                        cliente=self.cliente_a,
                        descricao='Serviço sem A1',
                        valor=Decimal('200.00'),
                    )
                self.assertIn('Certificado Digital A1', '; '.join(ctx.exception.messages))

    def test_nuvem_fiscal_vault_isolamento_e_ciclo_completo(self):
        priv_key, cert = gerar_certificado_teste()
        chamadas = []

        def fake_urlopen(req, context=None, timeout=30):
            url = req.full_url
            method = req.get_method()
            chamadas.append((method, url))
            if 'auth.nuvemfiscal.com.br/oauth/token' in url:
                return _FakeHTTPResponse(200, {'access_token': 'tok_nvf_mock', 'expires_in': 3600})
            if url.endswith('/empresas/39966868000186') and method == 'GET':
                return _FakeHTTPResponse(200, {'cpf_cnpj': '39966868000186'})
            if url.endswith('/empresas/39966868000186/certificado') and method == 'PUT':
                return _FakeHTTPResponse(200, {'ok': True})
            if url.endswith('/nfse/dps') and method == 'POST':
                return _FakeHTTPResponse(201, {
                    'id': 'nfs_3a99001122',
                    'status': 'autorizada',
                    'numero': '202600042',
                    'codigo_verificacao': 'ABCD9988',
                    'chave': '2800308223996686800018600001000000000042',
                })
            if url.endswith('/nfse/nfs_3a99001122/xml'):
                return _FakeHTTPResponse(200, b'<NFSe><nNFSe>202600042</nNFSe></NFSe>')
            if url.endswith('/nfse/nfs_3a99001122/pdf'):
                return _FakeHTTPResponse(200, b'%PDF-1.4\n%nuvem-fiscal-danfse\n%%EOF')
            if url.endswith('/nfse/nfs_3a99001122/cancelamento') and method == 'POST':
                return _FakeHTTPResponse(200, {'id': 'canc_777', 'status': 'pendente'})
            raise AssertionError(f'Chamada inesperada: {method} {url}')

        with tenant_context(self.org_a):
            persist_certificate_bundle(self.org_a, self.emp_a, cert, priv_key, ambiente='HOMOLOGACAO')
            cfg_sanitized = save_nfse_config(
                self.org_a,
                self.emp_a,
                {
                    'motor': 'NFSE_NUVEM_FISCAL',
                    'ambiente': 'HOMOLOGACAO',
                    'municipio_ibge': '3550308',
                    'municipio_nome': 'São Paulo',
                    'uf': 'SP',
                    'inscricao_municipal': '1122334',
                    'aliquota_iss': '2.00',
                },
                secrets_update={
                    'nuvem_fiscal_client_id': 'nvf_id_super_secreto_a',
                    'nuvem_fiscal_client_secret': 'nvf_sec_super_secreto_a',
                },
                filial=self.filial_a,
            )
            self.assertTrue(cfg_sanitized['has_nuvem_fiscal_credentials'])
            self.assertNotIn('nvf_sec_super_secreto_a', json.dumps(cfg_sanitized))
            self.emp_a.refresh_from_db()
            self.assertNotIn('nvf_sec_super_secreto_a', json.dumps(self.emp_a.retencoes_informativas))

            with override_settings(FISCAL_NFSE_GATEWAY_LIVE=True), patch('urllib.request.urlopen', side_effect=fake_urlopen):
                res = emitir_nfse_universal(
                    self.user,
                    self.filial_a,
                    cliente=self.cliente_a,
                    descricao='Consultoria técnica em engenharia clínica',
                    valor=Decimal('2500.00'),
                )
                doc = res['documento']
                self.assertEqual(doc.status, 'AUTORIZADA')
                self.assertEqual(doc.numero, '202600042')
                self.assertTrue(any('/certificado' in u for _, u in chamadas))

                canc = cancelar_nfse_universal(
                    self.user,
                    doc.pk,
                    'Erro de preenchimento de valor contratual na solicitação.',
                )
                self.assertEqual(canc['status'], 'CANCELADA')
                doc.refresh_from_db()
                self.assertEqual(doc.status, 'CANCELADA')

        # Isolamento multi-tenant estrito: Org B NÃO herda segredos da Org A
        with tenant_context(self.org_b):
            sec_b = resolve_tenant_nfse_secrets(self.org_b)
            self.assertEqual(sec_b['nuvem_fiscal_client_id'], '')
            self.assertEqual(sec_b['nuvem_fiscal_client_secret'], '')

    def test_focus_nfe_municipal_processando_consulta_danfse_e_cancelamento(self):
        def fake_urlopen(req, context=None, timeout=30):
            url = req.full_url
            method = req.get_method()
            auth = req.headers.get('Authorization', '')
            self.assertTrue(auth.startswith('Basic '))
            if '/v2/nfse?ref=' in url and method == 'POST':
                return _FakeHTTPResponse(202, {'status': 'processando_autorizacao'})
            if '/v2/nfse/VERTYX-' in url and method == 'GET':
                return _FakeHTTPResponse(200, {
                    'status': 'autorizado',
                    'numero': '8841',
                    'codigo_verificacao': 'FOCUS-VER-8841',
                    'chave_nfse': 'FOCUSCHAVE8841',
                    'caminho_xml_nota_fiscal': '/arquivos/8841.xml',
                    'caminho_danfse': '/arquivos/8841.pdf',
                })
            if url.endswith('/arquivos/8841.xml'):
                return _FakeHTTPResponse(200, b'<nfse><numero>8841</numero></nfse>')
            if url.endswith('/arquivos/8841.pdf'):
                return _FakeHTTPResponse(200, b'%PDF-1.4\n%focus-danfse-8841\n%%EOF')
            if '/v2/nfse/VERTYX-' in url and method == 'DELETE':
                return _FakeHTTPResponse(200, {'status': 'cancelado', 'protocolo': 'FCS-CANC-8841'})
            raise AssertionError(f'URL inesperada Focus: {method} {url}')

        with tenant_context(self.org_a):
            save_nfse_config(
                self.org_a,
                self.emp_a,
                {
                    'motor': 'NFSE_FOCUS_NFE',
                    'ambiente': 'HOMOLOGACAO',
                    'municipio_ibge': '4106902',
                    'municipio_nome': 'Curitiba',
                    'uf': 'PR',
                    'inscricao_municipal': '554433',
                    'aliquota_iss': '2.00',
                },
                secrets_update={'focus_nfe_token': 'tok_focus_privado_tenant_a'},
                filial=self.filial_a,
            )
            with override_settings(FISCAL_NFSE_GATEWAY_LIVE=True), patch('urllib.request.urlopen', side_effect=fake_urlopen):
                res = emitir_nfse_universal(
                    self.user,
                    self.filial_a,
                    cliente=self.cliente_a,
                    descricao='Calibração de desfibriladores',
                    valor=Decimal('900.00'),
                )
                doc = res['documento']
                self.assertEqual(doc.status, 'ENVIADA')

                cons = consultar_nfse_universal(self.user, doc.pk)
                self.assertEqual(cons['status'], 'AUTORIZADA')
                doc.refresh_from_db()
                self.assertEqual(doc.numero, '8841')
                self.assertEqual(doc.status, 'AUTORIZADA')

                canc = cancelar_nfse_universal(
                    self.user,
                    doc.pk,
                    'Solicitação duplicada no faturamento de março/2026.',
                )
                self.assertEqual(canc['status'], 'CANCELADA')

    def test_configuracao_e_hub_views_end_to_end_e_isolamento_http(self):
        self.client.force_login(self.user)
        sess = self.client.session
        sess['organization_id'] = self.org_a.pk
        sess.save()

        resp_post = self.client.post(
            reverse('operacao:fiscal_configuracao'),
            {
                'ambiente': 'HOMOLOGACAO',
                'serie': '1',
                'proximo_numero': '1',
                'inscricao_estadual': '123456',
                'inscricao_municipal': '9988776',
                'crt': '1',
                'natureza_operacao': 'Prestação de Serviços Técnicos',
                'ibge': '2800308',
                'municipio': 'Aracaju',
                'uf': 'SE',
                'nfse_motor': 'NFSE_NUVEM_FISCAL',
                'nfse_ambiente': 'SIMULACAO',
                'nfse_municipio_ibge': '2800308',
                'nfse_aliquota_iss': '2.50',
                'nfse_codigo_servico': '14.01.01',
                'nfse_opcao_simples': '2',
                'nfse_retencao_iss': '1',
                'nfse_serie_dps': '1',
                'nfse_proximo_numero_dps': '1',
                'nuvem_fiscal_client_id': 'client_id_secreto_ui',
                'nuvem_fiscal_client_secret': 'client_secret_secreto_ui',
            },
            follow=True,
        )
        self.assertEqual(resp_post.status_code, 200)
        self.assertNotContains(resp_post, 'client_secret_secreto_ui')

        with tenant_context(self.org_a):
            cfg = get_nfse_config(self.org_a, filial=self.filial_a)
            self.assertEqual(cfg['motor'], 'NFSE_NUVEM_FISCAL')
            self.assertEqual(cfg['aliquota_iss'], '2.50')
            self.assertTrue(cfg['has_nuvem_fiscal_credentials'])

        # Emissão via Hub em modo simulação
        resp_hub = self.client.post(
            reverse('operacao:fiscal_hub'),
            {
                'acao': 'emitir_nfse',
                'estabelecimento_id': self.filial_a.pk,
                'cliente_id': self.cliente_a.pk,
                'descricao': 'Serviço via Hub Fiscal Universal',
                'valor': '750.00',
                'aliquota_iss': '2.50',
                'codigo_servico': '14.01.01',
                'municipio': '2800308',
                'modo_nfse': 'REAL_CONFIGURADO',
                'regime_transicao': '2026_TESTE',
            },
            follow=True,
        )
        self.assertEqual(resp_hub.status_code, 200)

        with tenant_context(self.org_a):
            doc = m.DocumentoFiscal.objects.filter(tipo='NFSE').order_by('-pk').first()
            self.assertIsNotNone(doc)
            self.assertEqual(doc.status, 'AUTORIZADA')

        # Downloads DANFSE PDF e XML no tenant A
        r_pdf = self.client.get(reverse('operacao:nfse_danfse', args=[doc.pk]))
        self.assertEqual(r_pdf.status_code, 200)
        self.assertEqual(r_pdf['Content-Type'], 'application/pdf')
        self.assertTrue(r_pdf.content.startswith(b'%PDF-'))

        r_xml = self.client.get(reverse('operacao:nfse_xml', args=[doc.pk]))
        self.assertEqual(r_xml.status_code, 200)
        self.assertIn(b'xml', r_xml.content.lower())

        # Tenant B NÃO acessa DANFSE ou XML do Tenant A (404)
        self.client.force_login(self.other_user)
        sess_b = self.client.session
        sess_b['organization_id'] = self.org_b.pk
        sess_b.save()
        self.assertEqual(self.client.get(reverse('operacao:nfse_danfse', args=[doc.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('operacao:nfse_xml', args=[doc.pk])).status_code, 404)

    def test_contingencia_rps_e_sincronizacao_sem_nameerror(self):
        with tenant_context(self.org_a):
            res = emitir_nfse_com_contingencia(
                self.user,
                self.filial_a,
                cliente=self.cliente_a,
                codigo_servico='010701',
                municipio='2800308',
                descricao='Manutenção preventiva em foco cirúrgico',
                valor=Decimal('620.00'),
                usar_contingencia_direta=True,
                motivo_contingencia='Queda de link SEFIN Municipal',
            )
            doc = res['documento']
            self.assertEqual(doc.status, 'CONTINGENCIA')
            self.assertTrue(res['danfse_pdf'].startswith(b'%PDF-'))

            sync = sincronizar_nfse_contingencia(self.user, documento_id=doc.pk)
            self.assertEqual(sync['total_sincronizadas'], 1)
            doc.refresh_from_db()
            self.assertEqual(doc.status, 'AUTORIZADA')
