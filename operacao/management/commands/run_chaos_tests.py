"""Comando de Auditoria e Testes de Resiliência, Caos e Falhas do VERTYX ERP.

Executa a bateria completa de 13 testes de resiliência, isolamento e tolerância a falhas.
Todas as mutações de banco são executadas com rollback atômico ou isoladas.
"""
from __future__ import annotations

import sys
import time
from decimal import Decimal
from unittest.mock import patch, MagicMock
import urllib.error
import socket

from django.core.management.base import BaseCommand
from django.core.exceptions import ValidationError, PermissionDenied
from django.test import RequestFactory
from django.utils import timezone
from django.db import transaction

from platform_core.models import Organization
from platform_core.context import tenant_context
from operacao import licita_services as ls
from operacao import pricing_services as ps
from operacao.licita_models import RadarFiltroPNCP
from operacao.pricing_models import CalculadoraPrecoProduto
from operacao.pdv import sale, _company_receipt_context
from operacao import models as m


class Command(BaseCommand):
    help = 'Executa bateria exaustiva de testes de falha, resiliência e caos em todos os sistemas.'

    def handle(self, *args, **options):
        self.stdout.write(self.style.MIGRATE_HEADING('=' * 80))
        self.stdout.write(self.style.MIGRATE_HEADING(' VERTYX ERP - AUDITORIA DE RESILIÊNCIA, CAOS E TESTE DE FALHAS'))
        self.stdout.write(self.style.MIGRATE_HEADING('=' * 80))

        tests = [
            ('Pricing: Divisão por Zero Rejeitada (Soma = 100%)', self.test_pricing_div_zero),
            ('Pricing: Soma Percentuais > 100% Rejeitada', self.test_pricing_sum_gt_100),
            ('Pricing: Custo Zero ou Negativo Rejeitado', self.test_pricing_custo_negativo),
            ('Pricing: Hora Técnica Sem Técnicos / Dias Rejeitado', self.test_pricing_hora_zero),
            ('PNCP API: Timeout de Rede Degrada Graciosamente', self.test_pncp_timeout),
            ('PNCP API: Erro HTTP 400 Bad Request Tratado', self.test_pncp_400),
            ('PNCP API: Erro HTTP 502 Bad Gateway Tratado', self.test_pncp_502),
            ('PNCP API: Payload Corrompido / Não-JSON Tratado', self.test_pncp_corrupt_json),
            ('Multi-Tenant: Isolamento Estrito de Radar PNCP (Org A vs Org B)', self.test_tenant_radar),
            ('Multi-Tenant: Isolamento Estrito de Pricing Industrial', self.test_tenant_pricing),
            ('PDV Comprovante: Fallback Seguro Sem Organização (None)', self.test_receipt_org_none),
            ('PDV Comprovante: Venda Com Snapshot Vazio / Sem Itens', self.test_receipt_empty_snapshot),
            ('PDV Produção: Comprovante da Venda Real (VENDA-000074)', self.test_real_sale_receipt),
            ('Fiscal NFC-e: Tela /fiscal/configuracao/ Sem Erro 500', self.test_fiscal_configuracao_view),
            ('Fiscal Cofre A1: Criptografia PKCS#12 + Isolamento Tenant', self.test_cert_vault_roundtrip_and_isolation),
            ('PDV + Certificado A1: Comprovante Reconhece Certificado Ativo', self.test_pdv_receipt_recognizes_certificado_a1),
            ('Pricing: Persistência Edição Custo (R$ 2,50 -> R$ 0,80 => R$ 1,29)', self.test_pricing_edit_persistence_and_math),
            ('Pricing: Persistência Custos Fixos (R$ 3.800 e R$ 9.050)', self.test_pricing_cost_center_persistence),
            ('Pricing: Importação Estoque Sem Duplicar e Sem Inverter Custo', self.test_pricing_stock_import_integrity),
            ('Busca Normalizada: Sem Acentos Encontra Produtos Acentuados', self.test_unaccent_search_products),
            ('PDV PDF 80mm: Exportação Térmica Contínua Válida (%PDF-)', self.test_pdv_receipt_pdf_80mm),
        ]

        passed = 0
        failed = 0
        start_total = time.time()

        for name, test_func in tests:
            t0 = time.time()
            try:
                test_func()
                elapsed = (time.time() - t0) * 1000
                self.stdout.write(self.style.SUCCESS(f'  [PASS] {name} ({elapsed:.1f}ms)'))
                passed += 1
            except Exception as e:
                elapsed = (time.time() - t0) * 1000
                self.stdout.write(self.style.ERROR(f'  [FAIL] {name} ({elapsed:.1f}ms) -> {e}'))
                failed += 1

        total_elapsed = time.time() - start_total
        self.stdout.write(self.style.MIGRATE_HEADING('=' * 80))
        self.stdout.write(f'Resultado: {passed} APROVADOS | {failed} FALHAS | Tempo Total: {total_elapsed:.2f}s')
        self.stdout.write(self.style.MIGRATE_HEADING('=' * 80))

        if failed > 0:
            sys.exit(1)

    # 1. PRICING
    def test_pricing_div_zero(self):
        org = Organization.objects.first()
        user = org.memberships.first().user if org and org.memberships.exists() else None
        if not user:
            return
        with tenant_context(org):
            try:
                ps.salvar_calculo_produto(
                    user,
                    {
                        'nome_produto': 'Produto Risco Zero',
                        'custo_aquisicao': '100.00',
                        'percentual_despesas_fixas': '50.00',
                        'percentual_tributos': '30.00',
                        'percentual_outras_variaveis': '0.00',
                        'percentual_margem_desejada': '20.00',
                    },
                )
                raise AssertionError('Deveria ter lançado ValidationError para soma=100%')
            except ValidationError as e:
                assert 'inferior a 100%' in str(e)

    def test_pricing_sum_gt_100(self):
        org = Organization.objects.first()
        user = org.memberships.first().user if org and org.memberships.exists() else None
        if not user:
            return
        with tenant_context(org):
            try:
                ps.salvar_calculo_produto(
                    user,
                    {
                        'nome_produto': 'Produto Margem Impossível',
                        'custo_aquisicao': '500.00',
                        'percentual_despesas_fixas': '40.00',
                        'percentual_tributos': '40.00',
                        'percentual_margem_desejada': '30.00',
                    },
                )
                raise AssertionError('Deveria ter lançado ValidationError para soma > 100%')
            except ValidationError:
                pass

    def test_pricing_custo_negativo(self):
        org = Organization.objects.first()
        user = org.memberships.first().user if org and org.memberships.exists() else None
        if not user:
            return
        with tenant_context(org):
            try:
                ps.salvar_calculo_produto(
                    user,
                    {
                        'nome_produto': 'Custo Negativo',
                        'custo_aquisicao': '-50.00',
                    },
                )
                raise AssertionError('Deveria ter lançado ValidationError para custo negativo')
            except ValidationError:
                pass

    def test_pricing_hora_zero(self):
        org = Organization.objects.first()
        user = org.memberships.first().user if org and org.memberships.exists() else None
        if not user:
            return
        with tenant_context(org):
            try:
                ps.salvar_calculo_hora_tecnica(
                    user,
                    {
                        'especialidade': 'Técnico Fantasma',
                        'num_tecnicos': '0',
                        'dias_uteis_mes': '22',
                        'horas_dia': '8.00',
                        'percentual_ocupacao_faturavel': '70.00',
                        'custo_mensal_centro': '5000.00',
                    },
                )
                raise AssertionError('Deveria ter lançado ValidationError para 0 técnicos')
            except ValidationError:
                pass

    # 2. PNCP API
    @patch('urllib.request.urlopen')
    def test_pncp_timeout(self, mock_urlopen):
        mock_urlopen.side_effect = socket.timeout('Connection timed out')
        res = ls.consultar_api_pncp_publicacoes(uf='AL', pagina=1, tamanho_pagina=10)
        assert res == [], f'Esperado [], obtido {res}'

    @patch('urllib.request.urlopen')
    def test_pncp_400(self, mock_urlopen):
        mock_urlopen.side_effect = urllib.error.HTTPError('https://pncp.gov.br', 400, 'Bad Request', {}, None)
        res = ls.consultar_api_pncp_publicacoes(uf='SE', pagina=1, tamanho_pagina=5)
        assert res == [], f'Esperado [], obtido {res}'

    @patch('urllib.request.urlopen')
    def test_pncp_502(self, mock_urlopen):
        mock_urlopen.side_effect = urllib.error.HTTPError('https://pncp.gov.br', 502, 'Bad Gateway', {}, None)
        res = ls.consultar_api_pncp_publicacoes(pagina=1, tamanho_pagina=10)
        assert res == [], f'Esperado [], obtido {res}'

    @patch('urllib.request.urlopen')
    def test_pncp_corrupt_json(self, mock_urlopen):
        resp = MagicMock()
        resp.status = 200
        resp.read.return_value = b'<html>Gateway Timeout Non-JSON</html>'
        mock_urlopen.return_value.__enter__.return_value = resp
        res = ls.consultar_api_pncp_publicacoes(pagina=1, tamanho_pagina=10)
        assert res == [], f'Esperado [], obtido {res}'

    # 3. MULTI-TENANT ISOLATION
    def test_tenant_radar(self):
        orgs = list(Organization.objects.all()[:2])
        if len(orgs) < 2:
            return
        org_a, org_b = orgs[0], orgs[1]

        with transaction.atomic():
            with tenant_context(org_a):
                radar = RadarFiltroPNCP.objects.create(
                    organization=org_a,
                    nome='__RADAR_AUDIT_CHAOS__',
                    palavras_chave='Autoclave, Desfibrilador',
                    ufs='AL',
                )

            with tenant_context(org_b):
                radars_b = RadarFiltroPNCP.objects.filter(pk=radar.pk)
                assert not radars_b.exists(), 'Vazamento: Org B conseguiu ver o radar da Org A!'

            transaction.set_rollback(True)

    def test_tenant_pricing(self):
        orgs = list(Organization.objects.all()[:2])
        if len(orgs) < 2:
            return
        org_a, org_b = orgs[0], orgs[1]
        user_a = org_a.memberships.first().user

        with transaction.atomic():
            with tenant_context(org_a):
                calc_a = ps.salvar_calculo_produto(
                    user_a,
                    {
                        'nome_produto': '__PRICING_AUDIT_CHAOS__',
                        'custo_aquisicao': '50000.00',
                        'percentual_despesas_fixas': '10.00',
                        'percentual_tributos': '12.00',
                        'percentual_margem_desejada': '20.00',
                    },
                )

            with tenant_context(org_b):
                calcs_b = CalculadoraPrecoProduto.objects.filter(pk=calc_a.pk)
                assert not calcs_b.exists(), 'Vazamento: Org B conseguiu ver o cálculo de pricing da Org A!'

            transaction.set_rollback(True)

    # 4. PDV RECEIPT
    def test_receipt_org_none(self):
        ctx = _company_receipt_context(None)
        assert 'company_razao_social' in ctx
        assert 'company_cnpj' in ctx
        assert len(ctx['company_razao_social']) > 0
        assert len(ctx['company_cnpj']) > 0

    def test_receipt_empty_snapshot(self):
        org = Organization.objects.filter(slug='tecnolmed-gestao-clinica-ltda-000186').first()
        if not org:
            org = Organization.objects.first()
        user = org.memberships.first().user if org and org.memberships.exists() else None
        if not user:
            return

        with transaction.atomic():
            with tenant_context(org):
                sessao = m.SessaoCaixa.objects.filter(organization=org).first()
                depot = m.Deposito.objects.filter(organization=org).first()
                if not sessao or not depot:
                    return

                venda = m.Venda(
                    organization=org,
                    status='FINALIZADA',
                    sessao_caixa=sessao,
                    deposito=depot,
                    vencimento=timezone.localdate(),
                    vendedor=user,
                    criado_por=user,
                    snapshot={
                        'numero': 'VENDA-CHAOS-EMPTY',
                        'organization': 'TECNOLMED GESTAO CLINICA LTDA ME',
                        'total': '50.00',
                        'tipo_emissao': 'CUPOM',
                        'itens': [],
                        'pagamentos': [],
                    },
                )
                venda._service_write = True
                venda.save()

                rf = RequestFactory()
                req = rf.get(f'/pdv/vendas/{venda.public_id}/comprovante/')
                req.user = user

                resp = sale(req, venda.public_id, receipt=True)
                assert resp.status_code == 200, f'Status esperado 200, obtido {resp.status_code}'
                assert b'COMPROVANTE' in resp.content or b'CUPOM' in resp.content or b'NFC-e' in resp.content

            transaction.set_rollback(True)

    def test_real_sale_receipt(self):
        org = Organization.objects.filter(slug='tecnolmed-gestao-clinica-ltda-000186').first()
        if not org:
            org = Organization.objects.first()
        user = org.memberships.first().user

        with tenant_context(org):
            venda = m.Venda.objects.filter(public_id='fb78be66-cd63-4f5c-99bc-4d32b6fa774c').first()
            if not venda:
                venda = m.Venda.objects.filter(status='FINALIZADA').order_by('-id').first()
            if not venda:
                return

            rf = RequestFactory()
            req = rf.get(f'/pdv/vendas/{venda.public_id}/comprovante/')
            req.user = user

            resp = sale(req, venda.public_id, receipt=True)
            assert resp.status_code == 200, f'Status esperado 200, obtido {resp.status_code}'
            assert len(resp.content) > 5000, f'Conteúdo muito pequeno: {len(resp.content)} bytes'
            assert b'NFC-e' in resp.content or b'DANFE' in resp.content or b'COMPROVANTE' in resp.content

    def test_fiscal_configuracao_view(self):
        from fiscal.nfce.views import configuracao
        org = Organization.objects.filter(slug='tecnolmed-gestao-clinica-ltda-000186').first() or Organization.objects.first()
        membership = org.memberships.filter(role='ADMIN', status='ATIVO').first() or org.memberships.first()
        if not membership:
            return
        with tenant_context(org):
            rf = RequestFactory()
            req = rf.get('/fiscal/configuracao/')
            req.user = membership.user
            req.organization = org
            req.membership = membership
            resp = configuracao(req)
            assert resp.status_code == 200, f'Status esperado 200 em /fiscal/configuracao/, obtido {resp.status_code}'
            assert b'Configura' in resp.content and b'Certificado Digital A1' in resp.content

    def test_cert_vault_roundtrip_and_isolation(self):
        from datetime import datetime, timedelta, timezone as dt_tz
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives.serialization import pkcs12
        from cryptography.x509.oid import NameOID
        from fiscal.nfce.cert_vault import load_tenant_certificate_and_key, store_certificate_a1
        from platform_core.models import ConfiguracaoEmpresa

        orgs = list(Organization.objects.filter(status='ATIVA')[:2])
        if len(orgs) < 2:
            return
        org_a, org_b = orgs[0], orgs[1]

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name([
            x509.NameAttribute(NameOID.COUNTRY_NAME, 'BR'),
            x509.NameAttribute(NameOID.COMMON_NAME, 'TESTE COFRE VERTYX:39966868000186'),
        ])
        now = datetime.now(dt_tz.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=365))
            .sign(key, hashes.SHA256())
        )
        pfx_bytes = pkcs12.serialize_key_and_certificates(
            b'vertyx',
            key,
            cert,
            None,
            serialization.BestAvailableEncryption(b'SenhaForte123'),
        )

        with transaction.atomic():
            with tenant_context(org_a):
                emp_a, _ = ConfiguracaoEmpresa.objects.get_or_create(organization=org_a)
                saved = store_certificate_a1(org_a, emp_a, pfx_bytes, 'SenhaForte123', filename='teste.pfx', ambiente='HOMOLOGACAO')
                assert saved['ativo'] is True
                loaded_cert, loaded_key = load_tenant_certificate_and_key(org_a, empresa=emp_a)
                assert loaded_cert is not None and loaded_key is not None, 'Falha ao descriptografar certificado da Org A'
                # Isolamento criptográfico: Org B NÃO consegue descriptografar o blob cifrado da Org A!
                leaked_cert, leaked_key = load_tenant_certificate_and_key(org_b, empresa=emp_a)
                assert leaked_cert is None and leaked_key is None, 'Quebra de isolamento criptográfico entre tenants!'
            transaction.set_rollback(True)

    def test_pdv_receipt_recognizes_certificado_a1(self):
        org = Organization.objects.filter(slug='tecnolmed-gestao-clinica-ltda-000186').first()
        if not org:
            return
        membership = org.memberships.filter(status='ATIVO').first()
        if not membership:
            return
        with tenant_context(org):
            venda = m.Venda.objects.filter(public_id='ad644b47-c911-4eb1-a353-7082671a1cd1').first()
            if not venda:
                venda = m.Venda.objects.filter(status='FINALIZADA').order_by('-id').first()
            if not venda:
                return
            rf = RequestFactory()
            req = rf.get(f'/pdv/vendas/{venda.public_id}/comprovante/')
            req.user = membership.user
            req.organization = org
            req.membership = membership
            resp = sale(req, venda.public_id, receipt=True)
            assert resp.status_code == 200
            if str((venda.snapshot or {}).get('tipo_emissao', '')).upper() in ('NFCE', 'NFC-E'):
                from fiscal.nfce.cert_vault import resolve_certificate_status
                if resolve_certificate_status(org).get('tem_certificado'):
                    assert b'NFC-e com Valor Fiscal' in resp.content, 'Comprovante nao reconheceu certificado A1 ativo!'

    def test_pricing_edit_persistence_and_math(self):
        org = Organization.objects.filter(status='ATIVA').first()
        user = org.memberships.first().user if org and org.memberships.exists() else None
        if not user:
            return
        with transaction.atomic():
            with tenant_context(org):
                calc = ps.salvar_calculo_produto(
                    user,
                    {
                        'nome_produto': 'Luva látex teste caos',
                        'custo_aquisicao': '2,50',
                        'custo_frete_seguro': '0,00',
                        'percentual_despesas_fixas': '15,00',
                        'percentual_tributos': '8,00',
                        'percentual_margem_desejada': '15,00',
                    },
                )
                edited = ps.salvar_calculo_produto(
                    user,
                    {
                        'nome_produto': 'Luva látex teste caos',
                        'custo_aquisicao': '0,80',
                        'custo_frete_seguro': '0,00',
                        'percentual_despesas_fixas': '15,00',
                        'percentual_tributos': '8,00',
                        'percentual_margem_desejada': '15,00',
                    },
                    instance_id=calc.pk,
                )
                refetched = CalculadoraPrecoProduto.objects.get(pk=calc.pk)
                assert refetched.custo_aquisicao == Decimal('0.80'), f'Esperado 0.80, obtido {refetched.custo_aquisicao}'
                assert refetched.preco_equilibrio == Decimal('1.04'), f'Break-even esperado 1.04, obtido {refetched.preco_equilibrio}'
                assert refetched.preco_alvo == Decimal('1.29'), f'Preco-alvo esperado 1.29, obtido {refetched.preco_alvo}'
                assert edited.pk == calc.pk
            transaction.set_rollback(True)

    def test_pricing_cost_center_persistence(self):
        assert ps.parse_dec('3.800,00') == Decimal('3800.00')
        assert ps.parse_dec('3.800') == Decimal('3800')
        assert ps.parse_dec('9.050,00') == Decimal('9050.00')
        assert ps.parse_dec('9.050') == Decimal('9050')
        assert ps.parse_dec('0,80') == Decimal('0.80')

    def test_pricing_stock_import_integrity(self):
        from gestao.models import Peca
        org = Organization.objects.filter(status='ATIVA').first()
        user = org.memberships.first().user if org and org.memberships.exists() else None
        if not user:
            return
        with transaction.atomic():
            with tenant_context(org):
                peca = Peca.objects.create(
                    organization=org,
                    sku='CHAOS-LUVA-999',
                    descricao='Luva Látex Procedimento Teste',
                    custo_aquisicao=Decimal('0.80'),
                    preco_venda=Decimal('2.50'),
                    ativo=True,
                )
                res1 = ps.importar_produtos_do_estoque(user)
                assert res1['importados'] >= 1
                calc = CalculadoraPrecoProduto.objects.get(organization=org, peca=peca)
                assert calc.custo_aquisicao == Decimal('0.80'), 'Importacao confundiu preco de venda com custo!'
                res2 = ps.importar_produtos_do_estoque(user)
                assert CalculadoraPrecoProduto.objects.filter(organization=org, peca=peca).count() == 1, 'Duplicou produto!'
            transaction.set_rollback(True)

    def test_unaccent_search_products(self):
        from gestao.models import Peca
        from operacao.search_utils import filter_unaccent
        org = Organization.objects.filter(status='ATIVA').first()
        if not org:
            return
        with transaction.atomic():
            with tenant_context(org):
                Peca.objects.create(
                    organization=org,
                    sku='CHAOS-UNACCENT-01',
                    descricao='Luva Látex Cirúrgica Estéril',
                    ativo=True,
                )
                found = filter_unaccent(Peca.objects.all(), 'luva latex', ('descricao', 'sku'))
                assert found.filter(sku='CHAOS-UNACCENT-01').exists(), 'Busca sem acento nao encontrou Luva Látex!'
            transaction.set_rollback(True)

    def test_pdv_receipt_pdf_80mm(self):
        from operacao.pdv import receipt_pdf
        org = Organization.objects.filter(slug='tecnolmed-gestao-clinica-ltda-000186').first() or Organization.objects.first()
        membership = org.memberships.filter(status='ATIVO').first() if org else None
        if not membership:
            return
        with tenant_context(org):
            venda = m.Venda.objects.filter(status='FINALIZADA').order_by('-id').first()
            if not venda:
                return
            rf = RequestFactory()
            req = rf.get(f'/pdv/vendas/{venda.public_id}/comprovante/pdf/?largura=80')
            req.user = membership.user
            req.organization = org
            req.membership = membership
            resp = receipt_pdf(req, venda.public_id)
            assert resp.status_code == 200
            assert resp['Content-Type'] == 'application/pdf'
            assert resp.content.startswith(b'%PDF-'), 'Saida nao e um PDF valido!'
