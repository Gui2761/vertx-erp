"""Bateria completa de testes do módulo NFS-e reestruturado VERTYX (100% em homologação/simulação, zero emissão real)."""
from __future__ import annotations

import io
import json
import zipfile
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from clientes.models import Cliente, Unidade
from contas.models import Usuario
from equipamentos.models import CategoriaEquipamento, Equipamento
from fiscal.motors.nfse_adn import MotorNFSeADN
from fiscal.nfse.adn import RespostaADN
from fiscal.nfse.dps import dps_para_xml_bytes
from fiscal.nfse.lookups import consultar_cep, consultar_cnpj
from fiscal.nfse.service import (
    cancelar_nfse_universal,
    clonar_ou_corrigir_nfse,
    confirmar_e_transmitir_nfse,
    criar_ou_atualizar_rascunho_nfse,
    substituir_nfse_universal,
)
from fiscal.nfse.signature import assinar_xml_dps, verificar_assinatura_dps
from fiscal.nfse.tax_engine import calcular_tributos_nfse
from gestao import models as g
from operacao import models as m
from ordens.models import OrdemServico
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


def _dummy_urlopen_factory(responses: dict[str, tuple[int, dict]]):
    class _FakeResp:
        def __init__(self, code, data):
            self._code = code
            self._body = json.dumps(data).encode('utf-8')

        def getcode(self):
            return self._code

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _opener(req, timeout=5):
        url = req.full_url if hasattr(req, 'full_url') else str(req)
        for prefix, (code, payload) in responses.items():
            if prefix in url:
                return _FakeResp(code, payload)
        raise RuntimeError(f'Unexpected external URL in test: {url}')

    return _opener


def _generate_self_signed_cert():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'VERTYX Homologacao Teste')])
    now = timezone.now()
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    return key, cert


@override_settings(
    FISCAL_NFSE_ADN_LIVE=False,
    FISCAL_NFSE_GATEWAY_LIVE=False,
    FISCAL_SIMULATION_ENABLED=True,
)
class NFSeReestruturadoTests(TestCase):
    def setUp(self):
        self.erp_assist = ERPCatalog.objects.get(code='assistencia')
        self.erp_lojas = ERPCatalog.objects.get(code='comercio-pdv')
        self.erp_pub = ERPCatalog.objects.get(code='gestao-publica')

        # Empresa A (Assistência / Prestadora Técnica)
        self.org_a = Organization.objects.create(
            slug='empresa-a-nfse',
            razao_social='Tecnolmed Engenharia Clínica Teste LTDA',
            nome_fantasia='Tecnolmed Teste',
            cnpj='11402080000128',
            cidade='Aracaju',
            uf='SE',
            endereco='Av. Tancredo Neves, 100',
            email='fiscal@tecnolmed-teste.local',
        )
        with tenant_context(self.org_a):
            self.filial_a = FilialEmpresa.objects.create(
                organization=self.org_a,
                codigo='MATRIZ',
                nome='Matriz Aracaju',
                cnpj='11402080000128',
                inscricao_municipal='123456',
            )
            ConfiguracaoEmpresa.objects.create(
                organization=self.org_a,
                inscricao_municipal='123456',
                regime_tributario='SIMPLES_NACIONAL',
                crt='1',
            )
        OrganizationERP.objects.create(organization=self.org_a, erp=self.erp_assist, enabled=True)

        self.user_a = Usuario.objects.create_user('fiscal_admin_a', password='Strong-Test-Password-123!')
        self.mem_a = OrganizationMembership.objects.create(organization=self.org_a, user=self.user_a, role='ADMIN')
        MembershipERP.objects.create(membership=self.mem_a, erp=self.erp_assist, enabled=True)

        self.tecnico_a = Usuario.objects.create_user('tecnico_a', password='Strong-Test-Password-123!')
        self.mem_tec = OrganizationMembership.objects.create(organization=self.org_a, user=self.tecnico_a, role='TECNICO')
        MembershipERP.objects.create(membership=self.mem_tec, erp=self.erp_assist, enabled=True)

        # Empresa B (Varejo / Lojas - ERP diferente de assistência!)
        self.org_b = Organization.objects.create(
            slug='empresa-b-lojas',
            razao_social='Comércio Hospitalar Varejo B LTDA',
            cnpj='22333444000181',
            cidade='Estância',
            uf='SE',
        )
        with tenant_context(self.org_b):
            FilialEmpresa.objects.create(organization=self.org_b, codigo='MATRIZ', nome='Loja B', cnpj='22333444000181')
        OrganizationERP.objects.create(organization=self.org_b, erp=self.erp_lojas, enabled=True)
        self.user_b = Usuario.objects.create_user('fiscal_lojas_b', password='Strong-Test-Password-123!')
        self.mem_b = OrganizationMembership.objects.create(organization=self.org_b, user=self.user_b, role='ADMIN')
        MembershipERP.objects.create(membership=self.mem_b, erp=self.erp_lojas, enabled=True)

        # Empresa C (Pública - não deve acessar módulo empresarial /fiscal/)
        self.org_c = Organization.objects.create(slug='pref-c', razao_social='Prefeitura C', cnpj='13111222000123')
        OrganizationERP.objects.create(organization=self.org_c, erp=self.erp_pub, enabled=True)
        self.user_c = Usuario.objects.create_user('user_pub_c', password='Strong-Test-Password-123!')
        self.mem_c = OrganizationMembership.objects.create(organization=self.org_c, user=self.user_c, role='ADMIN')
        MembershipERP.objects.create(membership=self.mem_c, erp=self.erp_pub, enabled=True)

        with tenant_context(self.org_a):
            m.PerfilFiscalEstabelecimento.objects.create(
                organization=self.org_a,
                estabelecimento=self.filial_a,
                municipio_ibge='2800308',
                uf='SE',
                endereco_estruturado={'logradouro': 'Av Tancredo Neves', 'numero': '100', 'bairro': 'Inácio Barbosa', 'cep': '49040000'},
            )
            self.cliente_completo = Cliente.objects.create(
                organization=self.org_a,
                tipo_pessoa='PJ',
                nome_razao_social='Prefeitura Municipal de Estância',
                cpf_cnpj='13097050000180',
                endereco='Praça Barão do Rio Branco',
                numero='S/N',
                bairro='Centro',
                cidade='Estância',
                uf='SE',
                cep='49200000',
                codigo_municipio='2802106',
                email_fiscal='nfse@estancia.se.gov.br',
                orgao_publico=True,
                reter_iss_padrao=True,
            )
            self.cliente_incompleto = Cliente.objects.create(
                organization=self.org_a,
                tipo_pessoa='PJ',
                nome_razao_social='Clínica Incompleta LTDA',
                cpf_cnpj='33444555000181',
                cidade='Aracaju',
                uf='SE',
            )
            self.banco_a = m.ContaBancaria.objects.create(
                organization=self.org_a,
                nome='Banco do Brasil Principal',
                banco='Banco do Brasil',
                codigo_banco='001',
                agencia='1234-5',
                numero='56789-0',
                tipo_conta_bancaria='CORRENTE',
                titular='Tecnolmed Engenharia Clínica LTDA',
                cpf_cnpj_titular='11402080000128',
                chave_pix='11402080000128',
                tipo='BANCO',
            )
            self.contrato_a = g.Contrato.objects.create(
                organization=self.org_a,
                numero='0117/2026',
                cliente=self.cliente_completo,
                data_inicial=date(2026, 1, 1),
                data_final=date(2026, 12, 31),
                valor=Decimal('9000.00'),
                periodicidade_cobranca='MENSAL',
                objeto='Manutenção preventiva e corretiva de equipamentos médicos e odontológicos.',
                numero_pregao='022/2025',
                numero_licitacao='PE-022/2025',
                numero_empenho='2026NE00123',
                processo_administrativo='PA-884/2025',
                conta_bancaria_padrao=self.banco_a,
                reter_iss=True,
                aliquota_iss_padrao=Decimal('3.8700'),
                descricao_padrao_faturamento='Prestação de serviços contínuos de engenharia clínica nas UBSs.',
            )
            self.unidade_a = Unidade.objects.create(cliente=self.cliente_completo, nome='UBS Centro')
            self.cat_a = CategoriaEquipamento.objects.create(organization=self.org_a, nome='Monitorização')
            self.equip_a = Equipamento.objects.create(
                organization=self.org_a,
                cliente=self.cliente_completo,
                unidade=self.unidade_a,
                categoria=self.cat_a,
                nome='Monitor Multiparamétrico',
                numero_serie='SN-MON-001',
            )
            self.os_1 = OrdemServico.objects.create(
                organization=self.org_a,
                cliente=self.cliente_completo,
                unidade=self.unidade_a,
                equipamento=self.equip_a,
                contrato=self.contrato_a,
                defeito='Troca de sensor SpO2',
                status='FINALIZADA',
            )
            self.os_2 = OrdemServico.objects.create(
                organization=self.org_a,
                cliente=self.cliente_completo,
                unidade=self.unidade_a,
                equipamento=self.equip_a,
                contrato=self.contrato_a,
                defeito='Calibração preventiva e ensaio funcional',
                status='APROVADA',
            )

    def _login_a(self, user=None):
        u = user or self.user_a
        self.client.force_login(u)
        s = self.client.session
        s['organization_id'] = self.org_a.pk
        s.save()

    def test_01_deteccao_completa_vs_simplificada_e_edicao_nota_vs_permanente(self):
        self._login_a()
        self.assertTrue(self.cliente_completo.cadastro_fiscal_nfse_completo)
        self.assertFalse(self.cliente_incompleto.cadastro_fiscal_nfse_completo)

        # Cliente completo abre Simplificada automaticamente
        r_sim = self.client.get(reverse('operacao:nfse_nova') + f'?cliente={self.cliente_completo.pk}')
        self.assertEqual(r_sim.status_code, 200)
        self.assertEqual(r_sim.context['modo_tela'], 'SIMPLIFICADA')
        self.assertContains(r_sim, 'Editar dados completos')

        # Cliente incompleto abre Completa automaticamente com alerta dos campos pendentes
        r_inc = self.client.get(reverse('operacao:nfse_nova') + f'?cliente={self.cliente_incompleto.pk}')
        self.assertEqual(r_inc.status_code, 200)
        self.assertEqual(r_inc.context['modo_tela'], 'COMPLETA')
        self.assertContains(r_inc, 'Cadastro fiscal do cliente incompleto')

        # Edição somente na nota atual não altera cadastro permanente do Cliente
        with tenant_context(self.org_a):
            doc, erros, _ = criar_ou_atualizar_rascunho_nfse(
                self.user_a,
                self.filial_a,
                cliente=self.cliente_completo,
                dados_tomador={'email': 'temporario-nota@estancia.se.gov.br', 'numero': '999'},
                atualizar_cliente_permanente=False,
                dados_servico={'competencia': '2026-11-01', 'descricao': 'Teste pontual', 'codigo_tributacao_nacional': '14.01.01'},
                dados_tributos={'valor_servicos': '500.00', 'aliquota_iss': '2.00'},
            )
            self.assertEqual(erros, [])
            self.cliente_completo.refresh_from_db()
            self.assertEqual(self.cliente_completo.email_fiscal, 'nfse@estancia.se.gov.br')
            self.assertEqual(doc.detalhesnfse.tomador_snapshot['email'], 'temporario-nota@estancia.se.gov.br')
            self.assertEqual(doc.status, 'RASCUNHO')
            self.assertEqual(doc.numero, '')  # Rascunho não consome numeração!

            # Edição com atualizar_cliente_permanente=True persiste no Cliente
            criar_ou_atualizar_rascunho_nfse(
                self.user_a,
                self.filial_a,
                documento=doc,
                cliente=self.cliente_completo,
                dados_tomador={'email': 'novo-oficial@estancia.se.gov.br'},
                atualizar_cliente_permanente=True,
                dados_servico={'competencia': '2026-11-01', 'descricao': 'Teste permanente', 'codigo_tributacao_nacional': '14.01.01'},
                dados_tributos={'valor_servicos': '500.00', 'aliquota_iss': '2.00'},
            )
            self.cliente_completo.refresh_from_db()
            self.assertEqual(self.cliente_completo.email_fiscal, 'novo-oficial@estancia.se.gov.br')

    def test_02_fluxo_guiado_previa_sem_validade_e_confirmacao_explicita(self):
        self._login_a()
        # Hub não contém botão de transmissão instantânea sem conferência
        r_hub = self.client.get(reverse('operacao:fiscal_hub'))
        self.assertEqual(r_hub.status_code, 200)
        self.assertNotContains(r_hub, 'name="acao" value="emitir_nfse"')
        self.assertContains(r_hub, reverse('operacao:nfse_nova'))

        with tenant_context(self.org_a):
            doc, erros, _ = criar_ou_atualizar_rascunho_nfse(
                self.user_a,
                self.filial_a,
                cliente=self.cliente_completo,
                dados_servico={'competencia': '2026-11-01', 'descricao': 'Manutenção guiada', 'codigo_tributacao_nacional': '14.01.01'},
                dados_tributos={'valor_servicos': '1000.00', 'aliquota_iss': '3.00'},
                ambiente_override='SIMULACAO',
            )
            self.assertEqual(erros, [])
            with self.assertRaisesMessage(ValidationError, 'confirmação explícita'):
                confirmar_e_transmitir_nfse(self.user_a, doc.pk, confirmado=False)

        # Prévia na UI mostra banner obrigatório sem validade fiscal
        r_previa = self.client.get(reverse('operacao:nfse_previa', args=[doc.pk]))
        self.assertContains(r_previa, 'DOCUMENTO SEM VALIDADE FISCAL')

        # DANFSe de rascunho retorna PDF válido
        r_pdf = self.client.get(reverse('operacao:nfse_danfse', args=[doc.pk]))
        self.assertEqual(r_pdf.status_code, 200)
        self.assertTrue(r_pdf.content.startswith(b'%PDF-'))

        # Confirmação explícita via POST transmite em ambiente simulado
        req_id = r_previa.context['request_id']
        r_post = self.client.post(
            reverse('operacao:nfse_previa', args=[doc.pk]),
            {'acao': 'transmitir', 'confirmado': '1', 'request_id': req_id},
            follow=True,
        )
        self.assertEqual(r_post.status_code, 200)
        doc.refresh_from_db()
        self.assertEqual(doc.status, 'AUTORIZADA')
        self.assertTrue(bool(doc.numero))

    def test_03_consultas_automaticas_cnpj_e_cep(self):
        fake = _dummy_urlopen_factory({
            'brasilapi.com.br/api/cnpj/v1/11402080000128': (200, {
                'razao_social': 'TECNOLMED MOCKADA LTDA',
                'nome_fantasia': 'TECNOLMED',
                'descricao_tipo_de_logradouro': 'AVENIDA',
                'logradouro': 'TANCREDO NEVES',
                'numero': '100',
                'bairro': 'CENTRO',
                'cep': '49040000',
                'municipio': 'ARACAJU',
                'uf': 'SE',
                'codigo_municipio_ibge': '',
                'ddd_telefone_1': '7932110000',
                'email': 'contato@tecnolmed.com',
                'cnae_fiscal': '3312103',
                'opcao_pelo_simples': True,
            }),
            'viacep.com.br/ws/49040000/json/': (200, {
                'cep': '49040-000',
                'logradouro': 'Avenida Presidente Tancredo Neves',
                'bairro': 'Inácio Barbosa',
                'localidade': 'Aracaju',
                'uf': 'SE',
                'ibge': '2800308',
            }),
        })
        with patch('urllib.request.urlopen', side_effect=fake):
            res_cnpj = consultar_cnpj('11.402.080/0001-28')
            self.assertEqual(res_cnpj['razao_social'], 'TECNOLMED MOCKADA LTDA')
            self.assertEqual(res_cnpj['codigo_municipio'], '2800308')

            res_cep = consultar_cep('49040-000')
            self.assertEqual(res_cep['codigo_municipio'], '2800308')
            self.assertEqual(res_cep['municipio'], 'Aracaju')

        self._login_a()
        with patch('urllib.request.urlopen', side_effect=fake):
            resp_api = self.client.get(reverse('operacao:nfse_api_cep') + '?cep=49040000')
            self.assertEqual(resp_api.status_code, 200)
            self.assertEqual(resp_api.json()['dados']['codigo_municipio'], '2800308')

    def test_04_motor_tributario_tecnolmed_estancia_e_regimes_diferentes(self):
        with tenant_context(self.org_a):
            # Exemplo real anexo DANFSe Tecnolmed/Estância: R$ 9.000,00 | 3,87% | ISS Retido R$ 348,30 | Líq R$ 8.651,70
            calc = calcular_tributos_nfse(
                org=self.org_a,
                estabelecimento=self.filial_a,
                cliente=self.cliente_completo,
                contrato=self.contrato_a,
                valor_servicos='9000.00',
                aliquota_iss='3.87',
                iss_retido=True,
                aplicar_ibscbs=True,
                aliquota_ibs='0.10',
                aliquota_cbs='0.90',
            )
            self.assertEqual(calc['iss_apurado'], Decimal('348.30'))
            self.assertEqual(calc['valor_iss_retido'], Decimal('348.30'))
            self.assertEqual(calc['total_retencoes'], Decimal('348.30'))
            self.assertEqual(calc['valor_liquido'], Decimal('8651.70'))
            self.assertEqual(calc['valor_ibs'], Decimal('9.00'))
            self.assertEqual(calc['valor_cbs'], Decimal('81.00'))

            # Lucro Presumido com regra personalizada aplicando IRRF + CSRF + INSS
            regra_lp = m.ConfiguracaoTributariaNFSe.objects.create(
                organization=self.org_a,
                nome='Lucro Presumido Completo',
                regime_tributario='LUCRO_PRESUMIDO',
                aliquota_iss=Decimal('5.00'),
                iss_retido_padrao=False,
                aliquota_irrf=Decimal('1.50'),
                aliquota_inss=Decimal('11.00'),
                aliquota_pis=Decimal('0.65'),
                aliquota_cofins=Decimal('3.00'),
                aliquota_csll=Decimal('1.00'),
            )
            calc_lp = calcular_tributos_nfse(
                org=self.org_a,
                estabelecimento=self.filial_a,
                regra=regra_lp,
                valor_servicos='2000.00',
                iss_retido=False,
            )
            # IRRF 30,00 + INSS 220,00 + PIS 13,00 + COFINS 60,00 + CSLL 20,00 = 343,00 -> Líq 1657,00
            self.assertEqual(calc_lp['valor_irrf'], Decimal('30.00'))
            self.assertEqual(calc_lp['valor_inss'], Decimal('220.00'))
            self.assertEqual(calc_lp['total_retencoes'], Decimal('343.00'))
            self.assertEqual(calc_lp['valor_liquido'], Decimal('1657.00'))

            # MEI não apura ISS percentual separado nem retenções federais por padrão
            calc_mei = calcular_tributos_nfse(
                org=self.org_a,
                estabelecimento=self.filial_a,
                regime_tributario='MEI',
                valor_servicos='1000.00',
            )
            self.assertEqual(calc_mei['iss_apurado'], Decimal('0.00'))
            self.assertEqual(calc_mei['total_retencoes'], Decimal('0.00'))
            self.assertEqual(calc_mei['valor_liquido'], Decimal('1000.00'))

    def test_05_contratos_os_agrupadas_dados_bancarios_e_financeiro_completo(self):
        with tenant_context(self.org_a):
            # Vincula um lançamento mensal pré-existente ao contrato na competência 2026-11
            lanc_ctr = g.Lancamento.objects.create(
                organization=self.org_a,
                tipo='RECEBER',
                descricao='Fatura mensal Contrato 0117/2026',
                cliente=self.cliente_completo,
                contrato=self.contrato_a,
                competencia=date(2026, 11, 1),
                valor=Decimal('9000.00'),
                vencimento=date(2026, 12, 10),
                criado_por=self.user_a,
            )

            doc, erros, _ = criar_ou_atualizar_rascunho_nfse(
                self.user_a,
                self.filial_a,
                cliente=self.cliente_completo,
                contrato=self.contrato_a,
                ordens_ids=[self.os_1.pk, self.os_2.pk],
                conta_bancaria=self.banco_a,
                incluir_dados_bancarios=True,
                destino_dados_bancarios='DESCRICAO',
                dados_servico={
                    'competencia': '2026-11-01',
                    'periodo_inicio': '2026-11-01',
                    'periodo_fim': '2026-11-30',
                    'codigo_tributacao_nacional': '14.01.01',
                    'codigo_nbs': '120013100',
                    'descricao': 'Pregão 022/2025 · Contrato 0117/2026 · Serviços prestados nas UBSs.',
                },
                dados_tributos={'valor_servicos': '9000.00', 'aliquota_iss': '3.87', 'iss_retido': True},
                ambiente_override='SIMULACAO',
            )
            self.assertEqual(erros, [])
            self.assertEqual(doc.detalhesnfse.ordens_agrupadas.count(), 2)
            self.assertIn('Banco do Brasil', doc.descricao)
            self.assertIn('PIX: 11402080000128', doc.descricao)

            res = confirmar_e_transmitir_nfse(self.user_a, doc.pk, confirmado=True)
            doc = res['documento']
            self.assertEqual(doc.status, 'AUTORIZADA')

            # Garante vínculo automático com o lançamento existente do contrato sem duplicar e ajustando líquido!
            doc.refresh_from_db()
            lanc_ctr.refresh_from_db()
            self.assertEqual(doc.lancamento_id, lanc_ctr.pk)
            self.assertEqual(lanc_ctr.valor, Decimal('8651.70'))
            self.assertEqual(lanc_ctr.valor_bruto_fiscal, Decimal('9000.00'))
            self.assertEqual(lanc_ctr.valor_retencoes_fiscal, Decimal('348.30'))
            self.assertEqual(g.Lancamento.objects.filter(contrato=self.contrato_a, competencia=date(2026, 11, 1)).count(), 1)

            # Nova tentativa no mesmo mês dispara aviso de duplicidade
            _, _, avisos_dup = criar_ou_atualizar_rascunho_nfse(
                self.user_a,
                self.filial_a,
                cliente=self.cliente_completo,
                contrato=self.contrato_a,
                dados_servico={'competencia': '2026-11-01', 'descricao': 'Segunda nota', 'codigo_tributacao_nacional': '14.01.01'},
                dados_tributos={'valor_servicos': '100.00'},
                ambiente_override='SIMULACAO',
            )
            self.assertTrue(any('duplicidade' in a.lower() or 'já existe' in a.lower() for a in avisos_dup))

            # Baixa parcial protege contra cancelamento acidental da NFS-e!
            self._login_a()
            r_rec = self.client.post(
                reverse('operacao:nfse_acao', args=[doc.pk, 'receber']),
                {'valor_recebido': '2000.00'},
            )
            self.assertEqual(r_rec.status_code, 302)
            lanc_ctr.refresh_from_db()
            self.assertEqual(lanc_ctr.situacao, 'PARCIAL')
            self.assertEqual(lanc_ctr.saldo, Decimal('6651.70'))

            with self.assertRaisesMessage(ValidationError, 'já possui recebimento'):
                cancelar_nfse_universal(
                    self.user_a,
                    doc.pk,
                    'Cancelamento bloqueado pois há baixa parcial financeira.',
                )

    def test_06_rejeicao_persiste_sem_rollback_xmldsig_substituicao_e_bloqueio_prod(self):
        class _FakeADNRejeita:
            ambiente = 'HOMOLOGACAO'

            def emitir_dps(self, *args, **kwargs):
                return RespostaADN(sucesso=False, status_http=422, erros=['E145 - Inscrição Municipal incorreta'], mensagem='Rejeitado SEFIN')

        with tenant_context(self.org_a):
            doc, _, _ = criar_ou_atualizar_rascunho_nfse(
                self.user_a,
                self.filial_a,
                cliente=self.cliente_completo,
                dados_servico={'competencia': '2026-11-01', 'descricao': 'Teste rejeição', 'codigo_tributacao_nacional': '14.01.01'},
                dados_tributos={'valor_servicos': '600.00'},
                ambiente_override='HOMOLOGACAO',
            )
            with self.assertRaisesMessage(ValidationError, 'Inscrição Municipal incorreta'):
                confirmar_e_transmitir_nfse(
                    self.user_a,
                    doc.pk,
                    confirmado=True,
                    motor_override='NFSE_ADN',
                    cliente_adn=_FakeADNRejeita(),
                )
            # CRÍTICO: Rejeição persiste no banco (não foi perdida em rollback!)
            doc.refresh_from_db()
            self.assertEqual(doc.status, 'REJEITADA')
            self.assertIn('E145', doc.detalhesnfse.motivo_rejeicao)

            # Corrigir gera rascunho novo preservando a rejeitada no histórico
            doc_corr = clonar_ou_corrigir_nfse(self.user_a, doc)
            self.assertEqual(doc_corr.status, 'RASCUNHO')
            self.assertNotEqual(doc_corr.pk, doc.pk)

            # XMLDSig mantém C14N válido (pretty_print=False fix)
            key, cert = _generate_self_signed_cert()
            motor = MotorNFSeADN()
            dados_dps = motor.converter_para_dados_dps(doc_corr)
            xml_bytes = dps_para_xml_bytes(dados_dps)
            self.assertNotIn(b'<UF>', xml_bytes)
            xml_assinado = assinar_xml_dps(xml_bytes, key, cert)
            self.assertTrue(verificar_assinatura_dps(xml_assinado))

            # Em PRODUÇÃO com flags live desligadas, nunca permite simulação falsa
            doc_prod, _, _ = criar_ou_atualizar_rascunho_nfse(
                self.user_a,
                self.filial_a,
                cliente=self.cliente_completo,
                dados_servico={'competencia': '2026-11-01', 'descricao': 'Teste prod guard', 'codigo_tributacao_nacional': '14.01.01'},
                dados_tributos={'valor_servicos': '100.00'},
                ambiente_override='PRODUCAO',
            )
            with self.assertRaisesMessage(ValidationError, 'PRODUÇÃO bloqueada'):
                confirmar_e_transmitir_nfse(self.user_a, doc_prod.pk, confirmado=True, motor_override='NFSE_ADN')

            # Substituição de NFS-e autorizada atualiza original para SUBSTITUIDA
            doc_ok, _, _ = criar_ou_atualizar_rascunho_nfse(
                self.user_a,
                self.filial_a,
                cliente=self.cliente_completo,
                dados_servico={'competencia': '2026-10-01', 'descricao': 'Nota original', 'codigo_tributacao_nacional': '14.01.01'},
                dados_tributos={'valor_servicos': '700.00', 'aliquota_iss': '2.00'},
                ambiente_override='SIMULACAO',
            )
            confirmar_e_transmitir_nfse(self.user_a, doc_ok.pk, confirmado=True)
            doc_sub = clonar_ou_corrigir_nfse(self.user_a, doc_ok, substituir=True)
            res_sub = substituir_nfse_universal(
                self.user_a,
                doc_ok.pk,
                doc_sub.pk,
                'Substituição por correção de valor acordada com tomador.',
            )
            doc_ok.refresh_from_db()
            self.assertEqual(doc_ok.status, 'SUBSTITUIDA')
            self.assertEqual(res_sub['documento'].status, 'AUTORIZADA')
            self.assertEqual(res_sub['documento'].substitui_documento_id, doc_ok.pk)

    def test_07_painel_modelos_contabilidade_zip_e_arquitetura_multierp_isolada(self):
        with tenant_context(self.org_a):
            doc, _, _ = criar_ou_atualizar_rascunho_nfse(
                self.user_a,
                self.filial_a,
                cliente=self.cliente_completo,
                dados_servico={'competencia': '2026-11-01', 'descricao': 'Nota contábil', 'codigo_tributacao_nacional': '14.01.01'},
                dados_tributos={'valor_servicos': '400.00', 'aliquota_iss': '5.00'},
                ambiente_override='SIMULACAO',
            )
            confirmar_e_transmitir_nfse(self.user_a, doc.pk, confirmado=True)

        self._login_a()
        for url_name in ('operacao:nfse_painel', 'operacao:nfse_contratos', 'operacao:nfse_modelos', 'operacao:nfse_tributacao', 'operacao:nfse_contabilidade', 'operacao:nfse_notas'):
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 200, f'Falha em {url_name}')

        # Menu organizado contém os 11 itens sob Fiscal
        nav_labels = {
            link['label']
            for grp in self.client.get(reverse('operacao:nfse_painel')).context['executive_navigation']
            for link in grp['links']
        }
        for label in ('Painel fiscal', 'Nova NFS-e', 'Emissão simplificada', 'Faturamento de contratos', 'Notas emitidas', 'Rascunhos', 'Notas rejeitadas', 'Notas canceladas', 'Modelos de emissão', 'Configurações tributárias', 'Integrações fiscais'):
            self.assertIn(label, nav_labels)

        # Exportação ZIP contábil contém CSV + XML + PDF
        r_zip = self.client.get(reverse('operacao:nfse_contabilidade') + '?formato=zip')
        self.assertEqual(r_zip.status_code, 200)
        zf = zipfile.ZipFile(io.BytesIO(r_zip.content))
        names = zf.namelist()
        self.assertIn('resumo_contabil_nfse.csv', names)
        self.assertTrue(any(n.endswith('_DANFSe.pdf') for n in names))

        # Isolamento de perfis: Técnico NÃO pode acessar /fiscal/nfse/
        self._login_a(self.tecnico_a)
        self.assertEqual(self.client.get(reverse('operacao:nfse_painel')).status_code, 403)

        # Multi-ERP compartilhado: Empresa B (apenas comercio-pdv) PODE usar /fiscal/nfse/, mas NÃO vê doc da Empresa A (404)
        self.client.force_login(self.user_b)
        sb = self.client.session
        sb['organization_id'] = self.org_b.pk
        sb.save()
        self.assertEqual(self.client.get(reverse('operacao:nfse_painel')).status_code, 200)
        self.assertEqual(self.client.get(reverse('operacao:nfse_nova')).status_code, 200)
        self.assertEqual(self.client.get(reverse('operacao:nfse_previa', args=[doc.pk])).status_code, 404)

        # Empresa C (apenas gestao-publica) NÃO acessa módulo empresarial /fiscal/nfse/
        self.client.force_login(self.user_c)
        sc = self.client.session
        sc['organization_id'] = self.org_c.pk
        sc.save()
        self.assertEqual(self.client.get(reverse('operacao:nfse_painel')).status_code, 403)
