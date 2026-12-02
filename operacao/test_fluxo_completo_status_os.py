"""Testes completos do fluxo estendido de status de OS (Web, PWA Técnico, Portais, PDFs, Estoque/Compras e SSE)."""
import asyncio
import copy
import datetime
import io
import json
import tempfile
from decimal import Decimal
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from clientes.models import Cliente, Unidade
from contas.models import Tecnico, Usuario
from equipamentos.models import CategoriaEquipamento, Equipamento, SituacaoOperacional
from gestao import models as g, services as gs
from ordens import services as os_services
from ordens.models import (
    AtendimentoOS,
    CondicaoEquipamentoOS,
    HistoricoStatusOS,
    OrdemServico,
    Status,
    StatusAtividadeTecnica,
    TermoEquipamentoOS,
)
from platform_core.context import clear_org_cache, tenant_context
from platform_core.models import (
    ERPCatalog,
    ERPProductModule,
    MembershipERP,
    Organization,
    OrganizationERP,
    OrganizationMembership,
)
from platform_core.saas_models import AjusteModuloSaaS
from platform_core.tests import sample_signature

from . import contract_workday as cw, dashboard, os_workflow, planning_services, services as ops
from .contract_governance import (
    autorizar_os_contratante,
    conceder_vinculo_contrato,
    indicadores_secretario,
)
from .forms import NecessidadePecaForm
from .models import Chamado, Compra, Deposito, ItemCompra, NecessidadePecaOS, Notificacao
from .realtime import fetch_authorized_delta


def _fake_jpeg(name='evidencia.jpg'):
    img = Image.new('RGB', (120, 90), color=(30, 90, 150))
    buf = io.BytesIO()
    img.save(buf, format='JPEG')
    return SimpleUploadedFile(name, buf.getvalue(), content_type='image/jpeg')


class FluxoCompletoStatusOSTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        clear_org_cache()
        self.addCleanup(clear_org_cache)
        self.addCleanup(cache.clear)
        self._tmp_private = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_private.cleanup)
        ov = self.settings(PRIVATE_MEDIA_ROOT=self._tmp_private.name)
        ov.enable()
        self.addCleanup(ov.disable)
        self.erp, _ = ERPCatalog.objects.get_or_create(
            code='assistencia',
            defaults={'name': 'Assistência Técnica & Gestão'},
        )
        for mod in ('assistencia', 'pwa_tecnico', 'operacional', 'contratos', 'produtos', 'estoque_basico', 'estoque_completo', 'compras', 'relatorios_basicos'):
            ERPProductModule.objects.get_or_create(
                erp=self.erp,
                code=mod,
                defaults={'name': mod.title(), 'active': True},
            )

        self.org_a = Organization.objects.create(
            slug='fluxo-os-org-a',
            razao_social='ORG A ENGENHARIA CLINICA LTDA',
            nome_fantasia='Org A Clínica',
            cnpj='11222333000181',
        )
        self.org_b = Organization.objects.create(
            slug='fluxo-os-org-b',
            razao_social='ORG B ISOLADA LTDA',
            nome_fantasia='Org B Isolada',
            cnpj='11444777000161',
        )
        for org in (self.org_a, self.org_b):
            OrganizationERP.objects.get_or_create(organization=org, erp=self.erp, defaults={'enabled': True})
            for mod in ('assistencia', 'pwa_tecnico', 'operacional', 'contratos', 'produtos', 'estoque_basico', 'estoque_completo', 'compras', 'relatorios_basicos'):
                AjusteModuloSaaS.objects.get_or_create(
                    organization=org,
                    codigo=mod,
                    defaults={'modo': AjusteModuloSaaS.Modo.ALLOW},
                )

        def mk_user(username, org, role):
            u = Usuario.objects.create_user(username=username, password='123', email=f'{username}@vtx.test', first_name=username.title(), perfil=role)
            mem = OrganizationMembership.objects.create(organization=org, user=u, role=role, status='ATIVO')
            MembershipERP.objects.create(membership=mem, erp=self.erp, enabled=True)
            return u

        self.admin = mk_user('admin_a', self.org_a, 'ADMIN')
        self.gerente_ass = mk_user('ger_ass_a', self.org_a, 'GERENTE_ASSISTENCIA')
        self.estoque_user = mk_user('est_a', self.org_a, 'ESTOQUE')
        self.tec_user = mk_user('tec_a', self.org_a, 'TECNICO')
        self.sup_user = mk_user('sup_a', self.org_a, 'SUPERVISOR_CONTRATO')
        self.ubs_user = mk_user('ubs_a', self.org_a, 'GERENTE_UBS')
        self.sec_user = mk_user('sec_a', self.org_a, 'SECRETARIO_SAUDE')
        self.admin_b = mk_user('admin_b', self.org_b, 'ADMIN')

        with tenant_context(self.org_a):
            self.tecnico = Tecnico.objects.create(nome='Técnico Lucas', usuario=self.tec_user, telefone='79999990001', registro_profissional='CRT-SE 1020')
            self.cliente = Cliente.objects.create(nome_razao_social='Prefeitura Municipal Modelo', cpf_cnpj='27142058000126', cidade='Aracaju', uf='SE', responsavel='Sec. Saúde')
            self.ubs = Unidade.objects.create(cliente=self.cliente, nome='UBS Santa Maria', tipo='UBS', endereco='Rua A, 100', cidade='Aracaju', uf='SE', responsavel_local='Enf. Carla')
            self.cat = CategoriaEquipamento.objects.create(nome='Laboratório & Vacina')
            self.equipamento = Equipamento.objects.create(
                nome='Câmara Fria de Vacinas 280L',
                categoria=self.cat,
                cliente=self.cliente,
                unidade=self.ubs,
                patrimonio='PAT-9001',
                numero_serie='SN-CF-7788',
                fabricante='Elber',
                modelo='CSV-280',
            )
            self.contrato = g.Contrato.objects.create(
                numero='CT-SAUDE-01/2026',
                cliente=self.cliente,
                data_inicial=timezone.localdate() - datetime.timedelta(days=10),
                data_final=timezone.localdate() + datetime.timedelta(days=365),
                sla_horas=24,
                valor=Decimal('15000.00'),
            )
            g.ContratoUnidade.objects.create(contrato=self.contrato, unidade=self.ubs)
            g.ContratoEquipamento.objects.create(contrato=self.contrato, equipamento=self.equipamento)
            conceder_vinculo_contrato(self.admin, usuario_id=self.sec_user.pk, contrato_id=self.contrato.pk, papel='SECRETARIO_SAUDE', todas_unidades=True)
            conceder_vinculo_contrato(self.admin, usuario_id=self.sup_user.pk, contrato_id=self.contrato.pk, papel='SUPERVISOR_CONTRATO', todas_unidades=True)
            conceder_vinculo_contrato(self.admin, usuario_id=self.ubs_user.pk, contrato_id=self.contrato.pk, papel='GERENTE_UBS', unidades_ids=[self.ubs.pk])

            self.deposito = Deposito.objects.create(nome='Depósito Central', endereco='Rua B, 200')
            self.fornecedor = g.Fornecedor.objects.create(nome='RefriPeças Ltda')
            self.peca = g.Peca.objects.create(
                sku='COMP-12V',
                descricao='Compressor Hermético 1/3HP R134a',
                unidade_medida='UN',
                custo_aquisicao=Decimal('680.00'),
                preco_venda=Decimal('950.00'),
                fornecedor=self.fornecedor,
                estoque_minimo=Decimal('1'),
            )
            self.ordem = OrdemServico.objects.create(
                cliente=self.cliente,
                unidade=self.ubs,
                equipamento=self.equipamento,
                contrato=self.contrato,
                tecnico=self.tecnico,
                contrato_sla_horas=24,
                defeito='Equipamento sem refrigeração na sala de vacinas',
            )
            self.chamado = Chamado.objects.create(
                cliente=self.cliente,
                unidade=self.ubs,
                equipamento=self.equipamento,
                contrato=self.contrato,
                tecnico=self.tecnico,
                titulo='Câmara fria fora da faixa térmica',
                descricao='Temperatura acima de 8C',
                criado_por=self.ubs_user,
            )
            self.chamado.ordem = self.ordem
            self.chamado.status = 'CONVERTIDO'
            self.chamado._service_write = True
            self.chamado.save()

    def _login(self, user, org=None):
        org = org or self.org_a
        self.client.force_login(user)
        sess = self.client.session
        sess['organization_id'] = org.pk
        sess.save()

    def test_1_todos_13_status_e_separacao_3_eixos_sem_auto_encerrar(self):
        esperados = {
            'ABERTA': 'Aberta',
            'AUTORIZADA': 'Autorizada',
            'DESLOCAMENTO': 'Em deslocamento',
            'EXECUCAO': 'Em atendimento',
            'AG_PECA': 'Aguardando peças',
            'AG_APROVACAO': 'Aguardando autorização',
            'EQ_RETIRADO': 'Equipamento retirado para manutenção',
            'EM_BANCADA': 'Em manutenção na bancada',
            'AG_DEVOLUCAO': 'Aguardando devolução',
            'ATIVIDADE_CONCLUIDA': 'Atividade concluída',
            'EQ_DEVOLVIDO': 'Equipamento devolvido',
            'SEM_REPARO': 'Sem possibilidade de reparo',
            'CANCELADA': 'Cancelada',
        }
        labels = dict(Status.choices)
        for code, label in esperados.items():
            self.assertIn(code, Status.values)
            self.assertEqual(labels[code], label)

        with tenant_context(self.org_a):
            # Autorização -> Deslocamento -> Atendimento -> Conclusão da atividade mantendo OS aberta e equipamento INOPERANTE
            os_workflow.transicionar_status(self.gerente_ass, self.ordem.pk, target_status=Status.AUTORIZADA, observacoes='Autorizado despacho imediato')
            os_workflow.transicionar_status(self.tec_user, self.ordem.pk, target_status=Status.DESLOCAMENTO, observacoes='Saída da base para UBS')
            os_services.iniciar(self.tec_user, self.ordem.pk, {'resultado': 'NEGADA'})

            visita = os_workflow.concluir_atividade_tecnica(
                self.tec_user,
                self.ordem.pk,
                condicao_equipamento=CondicaoEquipamentoOS.INOPERANTE,
                status_os_destino=Status.ATIVIDADE_CONCLUIDA,
                possui_pendencia_reparo=True,
                servico_executado='Inspeção elétrica e diagnóstico de compressor queimado',
                pendencias='Aguardar decisão de retirada ou troca do compressor',
                observacoes='Visita 1 concluída; equipamento permanece inoperante.',
            )
            self.ordem.refresh_from_db()
            self.equipamento.refresh_from_db()
            self.assertEqual(visita.status_atividade, StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA)
            # Os 3 eixos são independentes: atividade concluída NÃO encerrou a OS e NÃO mudou equipamento para OK
            self.assertEqual(self.ordem.status, Status.ATIVIDADE_CONCLUIDA)
            self.assertEqual(self.ordem.status_atividade, StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA)
            self.assertEqual(self.ordem.condicao_equipamento, CondicaoEquipamentoOS.INOPERANTE)
            self.assertEqual(self.equipamento.situacao_operacional, SituacaoOperacional.INOPERANTE)
            self.assertNotIn(self.ordem.status, ['FINALIZADA', 'APROVADA', 'FATURADA', 'CANCELADA'])

    def test_2_regras_2_3_termos_retirada_devolucao_pdf_fotos_assinatura_e_bloqueio_regra7(self):
        with tenant_context(self.org_a):
            os_services.iniciar(self.tec_user, self.ordem.pk, {'resultado': 'NEGADA'})
            # Regra 2: tentar ir direto para EQ_RETIRADO sem termo assinado é bloqueado
            with self.assertRaises(ValidationError):
                os_workflow.transicionar_status(self.tec_user, self.ordem.pk, target_status=Status.EQ_RETIRADO, observacoes='Sem termo')

        # Emissão do Termo de Retirada pelo PWA/Web com foto, patrimônio, série, acessórios, estado de conservação e assinatura
        self._login(self.tec_user)
        resp_ret = self.client.post(
            reverse('ordens:termo_equipamento', args=[self.ordem.pk, 'RETIRADA']),
            {
                'equipamento_nome': self.equipamento.nome,
                'patrimonio': 'PAT-9001',
                'numero_serie': 'SN-CF-7788',
                'marca_modelo': 'Elber CSV-280',
                'acessorios': 'Cabo AC, 2 sensores de temperatura, chave porta',
                'estado_geral': 'BOM',
                'estado_conservacao': 'Carcaça sem amassados, pequenos riscos laterais, visor íntegro',
                'condicao_equipamento': 'INOPERANTE',
                'destino_manutencao': 'Bancada Técnica Central',
                'motivo_ou_observacoes': 'Retirado para substituição de compressor em bancada.',
                'nova_foto': _fake_jpeg('retirada.jpg'),
                'nova_foto_descricao': 'Equipamento antes da retirada na UBS',
                'responsavel_nome': 'Enf. Carla Souza',
                'responsavel_cargo': 'Gerente da UBS',
                'responsavel_documento': 'COREN-SE 55412',
                'assinatura_responsavel': sample_signature(),
                'assinatura_tecnico': sample_signature(),
                'concluir_atividade_apos_termo': 'on',
            },
        )
        self.assertEqual(resp_ret.status_code, 302)

        with tenant_context(self.org_a):
            self.ordem.refresh_from_db()
            self.equipamento.refresh_from_db()
            self.assertEqual(self.ordem.status, Status.EQ_RETIRADO)
            self.assertTrue(self.ordem.equipamento_retirado)
            self.assertFalse(self.ordem.equipamento_devolvido)
            self.assertEqual(self.equipamento.situacao_cadastro, 'MANUTENCAO')
            termo_ret = self.ordem.termos_equipamento.get(tipo='RETIRADA')
            self.assertEqual(termo_ret.patrimonio, 'PAT-9001')
            self.assertEqual(termo_ret.numero_serie, 'SN-CF-7788')
            self.assertEqual(len(termo_ret.fotos_ids), 1)

            # Regra 7: mesmo encerrando atividade ou indo para bancada, não permite finalizar OS enquanto retirado!
            with self.assertRaises(ValidationError):
                os_services.preparar(self.tec_user, self.ordem.pk, {'resultado': 'NEGADA'})

            # Vai para bancada e depois aguardando devolução
            os_workflow.transicionar_status(self.tec_user, self.ordem.pk, target_status=Status.EM_BANCADA, observacoes='Equipamento aberto na bancada')
            os_workflow.transicionar_status(self.tec_user, self.ordem.pk, target_status=Status.AG_DEVOLUCAO, condicao_equipamento=CondicaoEquipamentoOS.OK, observacoes='Reparo concluído em bancada; testes 24h aprovados')

            # Tentativa de devolução sem Termo de Entrega é bloqueada
            with self.assertRaises(ValidationError):
                os_workflow.transicionar_status(self.tec_user, self.ordem.pk, target_status=Status.EQ_DEVOLVIDO, observacoes='Sem termo')

        # Download do PDF do Termo de Retirada pelo técnico e pela UBS (isolado do Tenant B)
        pdf_ret_resp = self.client.get(reverse('ordens:termo_pdf', args=[self.ordem.pk, termo_ret.pk]))
        self.assertEqual(pdf_ret_resp.status_code, 200)
        self.assertTrue(pdf_ret_resp.content.startswith(b'%PDF-'))

        self._login(self.ubs_user)
        pdf_ubs_resp = self.client.get(reverse('operacao:contrato_os_termo_pdf', args=[self.ordem.pk, termo_ret.pk]))
        self.assertEqual(pdf_ubs_resp.status_code, 200)
        self.assertTrue(pdf_ubs_resp.content.startswith(b'%PDF-'))

        self._login(self.admin_b, org=self.org_b)
        self.assertEqual(self.client.get(reverse('ordens:termo_pdf', args=[self.ordem.pk, termo_ret.pk])).status_code, 404)

        # Emissão do Termo de Entrega / Devolução (Regra 3)
        self._login(self.tec_user)
        resp_ent = self.client.post(
            reverse('ordens:termo_equipamento', args=[self.ordem.pk, 'ENTREGA']),
            {
                'equipamento_nome': self.equipamento.nome,
                'patrimonio': 'PAT-9001',
                'numero_serie': 'SN-CF-7788',
                'marca_modelo': 'Elber CSV-280',
                'acessorios': 'Cabo AC, 2 sensores de temperatura, chave porta',
                'estado_geral': 'BOM',
                'estado_conservacao': 'Equipamento limpo, íntegro e higienizado para devolução',
                'condicao_equipamento': 'OK',
                'destino_manutencao': 'UBS Santa Maria - Sala de Vacinas',
                'motivo_ou_observacoes': 'Equipamento devolvido em perfeito funcionamento a 4.1C.',
                'responsavel_nome': 'Enf. Carla Souza',
                'responsavel_cargo': 'Gerente da UBS',
                'assinatura_responsavel': sample_signature(),
                'assinatura_tecnico': sample_signature(),
                'concluir_atividade_apos_termo': 'on',
            },
        )
        self.assertEqual(resp_ent.status_code, 302)

        with tenant_context(self.org_a):
            self.ordem.refresh_from_db()
            self.equipamento.refresh_from_db()
            self.assertEqual(self.ordem.status, Status.EQ_DEVOLVIDO)
            self.assertFalse(self.ordem.equipamento_retirado)
            self.assertTrue(self.ordem.equipamento_devolvido)
            self.assertEqual(self.equipamento.situacao_operacional, SituacaoOperacional.FUNCIONANDO)
            termo_ent = self.ordem.termos_equipamento.get(tipo='ENTREGA')
            self.assertEqual(termo_ent.termo_retirada_origem_id, termo_ret.pk)

            # Verifica indicadores de custódia (Regra 12): já não está nem retirado nem aguardando devolução
            kpis = os_workflow.indicadores_custodia_os(OrdemServico.objects.all())
            self.assertEqual(kpis['equipamentos_retirados'], 0)
            self.assertEqual(kpis['aguardando_devolucao'], 0)

        pdf_ent_resp = self.client.get(reverse('ordens:termo_pdf', args=[self.ordem.pk, termo_ent.pk]))
        self.assertEqual(pdf_ent_resp.status_code, 200)
        self.assertTrue(pdf_ent_resp.content.startswith(b'%PDF-'))

    def test_3_regras_4_6_7_pecas_previsao_compras_estoque_e_multiplas_visitas(self):
        previsao = timezone.localdate() + datetime.timedelta(days=5)
        with tenant_context(self.org_a):
            # Visita 1 em campo solicita peça necessária com previsão
            os_services.iniciar(self.tec_user, self.ordem.pk, {'resultado': 'NEGADA'})
            form_peca = NecessidadePecaForm({
                'peca': self.peca.pk,
                'deposito': self.deposito.pk,
                'quantidade': '1.000',
                'urgencia': 'URGENTE',
                'previsao_atendimento': previsao.isoformat(),
                'observacoes': 'Compressor em curto na bancada',
            })
            self.assertTrue(form_peca.is_valid(), form_peca.errors)
            need = ops.necessidade_peca(self.tec_user, self.ordem.pk, form_peca)

            self.ordem.refresh_from_db()
            self.chamado.refresh_from_db()
            self.assertEqual(self.ordem.status, Status.AG_PECA)
            self.assertEqual(self.chamado.status, 'AG_PECA')
            self.assertEqual(self.ordem.previsao_atendimento, previsao)

            # Conclui visita 1 mantendo pendência de peças
            os_workflow.concluir_atividade_tecnica(
                self.tec_user,
                self.ordem.pk,
                condicao_equipamento=CondicaoEquipamentoOS.INOPERANTE,
                status_os_destino=Status.ATIVIDADE_CONCLUIDA,  # Regra 7: mantida em AG_PECA pois há peça em aberto!
                possui_pendencia_reparo=True,
                servico_executado='Diagnóstico elétrico inicial',
                observacoes='Necessita substituição do compressor',
            )
            self.ordem.refresh_from_db()
            self.assertEqual(self.ordem.status, Status.AG_PECA)

            # Regra 4: Estoque gera compra herdando previsão de atendimento e recebe no estoque
            compra = ops.comprar_necessidade(self.estoque_user, need.pk)
            self.assertEqual(compra.previsao_recebimento, previsao)
            ops.compra_acao(self.admin, compra.pk, 'aprovar')
            ops.compra_acao(self.admin, compra.pk, 'pedir')
            item_compra = compra.itens.get()
            ops.receber_compra(self.estoque_user, compra.pk, [{'item_id': item_compra.pk, 'quantidade': 1}], '12345678-1234-5678-1234-567812345678')
            self.assertTrue(Notificacao.objects.filter(usuario=self.tec_user, chave__startswith=f'peca-recebida:{need.pk}:').exists())

            # Enquanto NecessidadePecaOS estiver aberta, não pode encerrar OS definitivamente (Regra 7)
            with self.assertRaises(ValidationError):
                os_services.preparar(self.tec_user, self.ordem.pk, {'resultado': 'NEGADA'})

            # Resolve necessidade e inicia Visita #2 (Regra 6: múltiplos atendimentos na mesma OS)
            ops.resolver_necessidade(self.estoque_user, need.pk, 'Peça entregue e aplicada na bancada/OS')
            visita2 = os_workflow.iniciar_nova_visita(
                self.tec_user,
                self.ordem.pk,
                tipo_visita='RETORNO',
                condicao_equipamento=CondicaoEquipamentoOS.INOPERANTE,
                observacoes='Retorno para instalação do compressor novo',
            )
            self.assertEqual(visita2.sequencia, 2)
            self.assertEqual(AtendimentoOS.objects.filter(ordem=self.ordem).count(), 2)
            self.ordem.refresh_from_db()
            self.ordem.diagnostico = 'Compressor queimado'
            self.ordem.servico_executado = 'Substituição de compressor e carga de gás R134a'
            self.ordem.condicao_equipamento = CondicaoEquipamentoOS.OK
            self.ordem.condicao_final = 'OK'
            self.ordem.possui_pendencia_reparo = False
            self.ordem.save()

            conf = os_services.preparar(self.tec_user, self.ordem.pk, {'resultado': 'NEGADA'})
            sig_raw = sample_signature().split(',', 1)[1]
            os_services.finalizar(
                self.tec_user,
                self.ordem.pk,
                conf.pk,
                {'nome': 'Enf. Carla', 'cargo': 'Gerente UBS', 'imagem': sig_raw, 'imagem_tecnico': sig_raw},
            )
            self.ordem.refresh_from_db()
            self.assertEqual(self.ordem.status, Status.FINALIZADA)

    def test_4_regra_7_sem_reparo_com_equipamento_retirado_nao_encerra_e_jornada_contratual(self):
        with tenant_context(self.org_a):
            cw.Config.objects.create(contrato=self.contrato, habilitada=True, exigir_inicio=True, tarifas={'Assistência técnica': '100.00'})
            jornada = cw.start(self.tec_user, self.ordem.pk, origin='Base Aracaju', gps={'resultado': 'NEGADA'})
            cw.event(self.tec_user, jornada.pk, 'CHEGADA', gps={'resultado': 'NEGADA'})

            os_services.iniciar(self.tec_user, self.ordem.pk, {'resultado': 'NEGADA'})
            # Em execução ativa, jornada contratual ainda bloqueia FIM
            with self.assertRaises(ValidationError):
                cw.event(self.tec_user, jornada.pk, 'FIM', gps={'resultado': 'NEGADA'})

            # Concluir atividade em campo mantendo OS em Aguardando autorização -> libera jornada sem encerrar OS!
            os_workflow.concluir_atividade_tecnica(
                self.tec_user,
                self.ordem.pk,
                condicao_equipamento=CondicaoEquipamentoOS.INOPERANTE,
                status_os_destino=Status.AG_APROVACAO,
                possui_pendencia_reparo=True,
                servico_executado='Teste preliminar',
                observacoes='Necessita autorização da prefeitura para retirada.',
            )
            cw.event(self.tec_user, jornada.pk, 'FIM', gps={'resultado': 'NEGADA'})
            jornada.refresh_from_db()
            self.assertIsNotNone(jornada.fim)

            # Contratante autoriza no Portal -> status AUTORIZADA
            autorizar_os_contratante(self.sup_user, self.chamado.pk, observacao='Autorizada execução e eventual retirada.')
            self.ordem.refresh_from_db()
            self.assertEqual(self.ordem.status, Status.AUTORIZADA)

            # Simula retirada autorizada pela gerência/contrato seguida de Sem possibilidade de reparo -> continua aguardando devolução!
            os_workflow.emitir_termo_equipamento(
                self.gerente_ass,
                self.ordem.pk,
                'RETIRADA',
                {
                    'equipamento_nome': self.equipamento.nome,
                    'patrimonio': 'PAT-9001',
                    'numero_serie': 'SN-CF-7788',
                    'marca_modelo': 'Elber CSV-280',
                    'acessorios': 'Cabo força',
                    'estado_geral': 'REGULAR',
                    'estado_conservacao': 'Placa oxidada',
                    'condicao_equipamento': 'INOPERANTE',
                    'destino_manutencao': 'Bancada Central',
                    'motivo_ou_observacoes': 'Análise em bancada',
                    'fotos_selecionadas': [],
                    'responsavel_nome': 'Enf. Carla',
                    'responsavel_cargo': 'Gerente UBS',
                    'responsavel_documento': '',
                    'assinatura_responsavel': sample_signature(),
                    'assinatura_tecnico': sample_signature(),
                    'concluir_atividade_apos_termo': False,
                },
            )
            os_workflow.transicionar_status(
                self.gerente_ass,
                self.ordem.pk,
                target_status=Status.SEM_REPARO,
                condicao_equipamento=CondicaoEquipamentoOS.DESATIVADO,
                observacoes='Placa controladora descontinuada e gabinete comprometido; emitir laudo de baixa.',
            )
            self.ordem.refresh_from_db()
            self.assertEqual(self.ordem.status, Status.SEM_REPARO)
            self.assertTrue(self.ordem.aguardando_devolucao)
            with self.assertRaises(ValidationError):
                os_services.preparar(self.gerente_ass, self.ordem.pk, {'resultado': 'NEGADA'})

    def test_5_permissoes_historico_indicadores_e_realtime_sse_20s_isolamento(self):
        with tenant_context(self.org_a):
            cursor_tech = fetch_authorized_delta(self.tec_user.pk, self.org_a.pk)['cursor']
            cursor_ubs = fetch_authorized_delta(self.ubs_user.pk, self.org_a.pk)['cursor']
            cursor_b = fetch_authorized_delta(self.admin_b.pk, self.org_b.pk)['cursor']

            # Prefeitura (Gerente UBS) não pode executar transições internas da assistência
            with self.assertRaises(PermissionDenied):
                os_workflow.transicionar_status(self.ubs_user, self.ordem.pk, target_status=Status.EM_BANCADA, observacoes='Tentativa indevida')

            # Dispara mudança de status pela assistência
            os_workflow.transicionar_status(
                self.gerente_ass,
                self.ordem.pk,
                target_status=Status.AUTORIZADA,
                condicao_equipamento=CondicaoEquipamentoOS.RESTRICAO,
                observacoes='Liberada equipe para atendimento prioritário',
            )
            delta_tech = fetch_authorized_delta(self.tec_user.pk, self.org_a.pk, since_id=cursor_tech)
            delta_ubs = fetch_authorized_delta(self.ubs_user.pk, self.org_a.pk, since_id=cursor_ubs)
            delta_b = fetch_authorized_delta(self.admin_b.pk, self.org_b.pk, since_id=cursor_b)

            self.assertTrue(any(ev['ordem_id'] == self.ordem.pk and ev['event_type'] == 'os.status_alterado' for ev in delta_tech['events']))
            self.assertTrue(any(ev['ordem_id'] == self.ordem.pk and 'Autorizada' in ev['title'] for ev in delta_ubs['events']))
            self.assertEqual(delta_b['events'], [])  # Isolamento estrito entre organizações

            # Histórico cronológico completo (Regra 9) + KPIs de custódia (Regra 12)
            timeline = os_workflow.historico_cronologico_os(self.ordem)
            self.assertTrue(any('Autorizada' in item['titulo'] and 'Liberada equipe' in item['observacoes'] for item in timeline))

            dash_kpis = dashboard.indicators(self.admin)
            self.assertTrue(any(card[0] == 'Equipamentos retirados' for card in dash_kpis['operational_cards']))
            sec_kpis = indicadores_secretario(self.sec_user, contrato_id=self.contrato.pk)
            self.assertIn('custodia', sec_kpis)
            self.assertIn('aguardando_pecas', sec_kpis['custodia'])

        # Verifica PWA do técnico, Web detalhe, Portal Contratual (sem vazamento de fornecedor/preço) e SSE 20s fallback
        self._login(self.tec_user)
        resp_pwa = self.client.get(reverse('operacao:tecnico'))
        self.assertEqual(resp_pwa.status_code, 200)
        self.assertContains(resp_pwa, 'Retirados p/ Manut.')
        self.assertContains(resp_pwa, 'Aguardando Devolução')

        self._login(self.ubs_user)
        resp_portal = self.client.get(reverse('operacao:contrato_chamado_detalhe', args=[self.chamado.pk]))
        self.assertEqual(resp_portal.status_code, 200)
        self.assertContains(resp_portal, 'Histórico Cronológico da OS')
        self.assertNotContains(resp_portal, 'RefriPeças')
        self.assertNotContains(resp_portal, '680.00')

        # Verifica sincronização alternativa 20s (/realtime/updates/) respeitando escopo
        resp_updates = self.client.get(reverse('operacao:realtime_updates'), {'since': cursor_ubs})
        self.assertEqual(resp_updates.status_code, 200)
        payload = resp_updates.json()
        self.assertTrue(any(ev['ordem_id'] == self.ordem.pk for ev in payload['events']))

        # Verifica SSE ASGI em tempo real ao mudar status de OS
        from django.core.asgi import get_asgi_application
        asgi_app = get_asgi_application()
        self._login(self.tec_user)
        cookie_hdr = '; '.join(f'{k}={v.value}' for k, v in self.client.cookies.items()).encode('latin-1')

        async def check_sse_status():
            chunk_queue: asyncio.Queue[bytes] = asyncio.Queue()
            disconnect_ev = asyncio.Event()
            sent_request = False

            async def receive():
                nonlocal sent_request
                if not sent_request:
                    sent_request = True
                    return {'type': 'http.request', 'body': b'', 'more_body': False}
                await disconnect_ev.wait()
                return {'type': 'http.disconnect'}

            async def send(message):
                if message['type'] == 'http.response.body' and message.get('body'):
                    await chunk_queue.put(message['body'])

            scope = {
                'type': 'http',
                'asgi': {'version': '3.0'},
                'http_version': '1.1',
                'method': 'GET',
                'scheme': 'http',
                'path': '/realtime/stream/',
                'raw_path': b'/realtime/stream/',
                'query_string': f'since={cursor_tech}'.encode('latin-1'),
                'headers': [(b'host', b'testserver'), (b'accept', b'text/event-stream'), (b'cookie', cookie_hdr)],
                'client': ('127.0.0.1', 55556),
                'server': ('testserver', 80),
            }
            server_task = asyncio.create_task(asgi_app(scope, receive, send))
            first = await asyncio.wait_for(chunk_queue.get(), timeout=5.0)
            self.assertIn(b'event: connected', first)

            def push_status_change():
                with tenant_context(self.org_a):
                    os_workflow.transicionar_status(
                        self.gerente_ass,
                        self.ordem.pk,
                        target_status=Status.DESLOCAMENTO,
                        observacoes='Equipe em deslocamento imediato',
                    )

            await asyncio.to_thread(push_status_change)
            collected = b''
            for _ in range(6):
                chunk = await asyncio.wait_for(chunk_queue.get(), timeout=5.0)
                collected += chunk
                if b'event: vertyx_update' in collected and b'os.status_alterado' in collected:
                    break
            self.assertIn(b'os.status_alterado', collected)
            disconnect_ev.set()
            try:
                await asyncio.wait_for(server_task, timeout=2.0)
            except asyncio.TimeoutError:
                server_task.cancel()

        asyncio.run(check_sse_status())

    def test_6_regra_13_preservacao_os_existentes_e_legadas(self):
        with tenant_context(self.org_a):
            legada = OrdemServico.objects.create(
                cliente=self.cliente,
                unidade=self.ubs,
                equipamento=self.equipamento,
                tecnico=self.tecnico,
                defeito='OS legada pré-migração',
                diagnostico='Troca de fusível',
                servico_executado='Fusível substituído',
            )
            os_services.iniciar(self.tec_user, legada.pk, {'resultado': 'NEGADA'})
            legada.refresh_from_db()
            conf = os_services.preparar(self.tec_user, legada.pk, {'resultado': 'NEGADA'})
            sig_raw = sample_signature().split(',', 1)[1]
            ass = os_services.finalizar(self.tec_user, legada.pk, conf.pk, {'nome': 'Enf. Carla', 'cargo': 'Gerente', 'imagem': sig_raw})
            legada.refresh_from_db()
            self.assertEqual(legada.status, Status.FINALIZADA)
            self.assertFalse(legada.possui_pendencias_abertas)

        self._login(self.admin)
        det = self.client.get(reverse('ordens:detalhe', args=[legada.pk]))
        self.assertEqual(det.status_code, 200)
        self.assertContains(det, 'Histórico Cronológico Completo')
        pdf_resp = self.client.get(reverse('ordens:pdf', args=[legada.pk, ass.pk]))
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertTrue(pdf_resp.content.startswith(b'%PDF-'))
