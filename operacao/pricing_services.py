"""Serviços transacionais e inteligência do VERTYX Market & Pricing."""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Avg, Max, Min, Q
from django.utils import timezone

from gestao.models import Peca
from operacao.pricing_models import (
    CalculadoraHoraTecnica,
    CalculadoraPrecoProduto,
    CentroCustoRateio,
    HistoricoCalculoPreco,
    PesquisaPrecoConcorrente,
    SimulacaoLanceEdital,
)
from platform_core.context import current_organization

ZERO = Decimal('0.00')


def parse_int_id(val) -> int | None:
    if val is None or val == '':
        return None
    digits = re.sub(r'\D', '', str(val).strip())
    return int(digits) if digits else None


def parse_dec(val, default='0.00') -> Decimal:
    if val is None or val == '':
        return Decimal(default)
    if isinstance(val, (int, float, Decimal)):
        return Decimal(str(val))
    s = str(val).strip().replace('R$', '').replace(' ', '')
    if not s:
        return Decimal(default)
    if ',' in s:
        # Formato brasileiro com vírgula decimal: "1.250,50" -> "1250.50" ou "0,80" -> "0.80"
        s = s.replace('.', '').replace(',', '.')
    elif re.fullmatch(r'[1-9]\d{0,2}(?:\.\d{3})+', s):
        # Milhar brasileiro digitado sem centavos: "3.800" -> "3800", "9.050" -> "9050"
        s = s.replace('.', '')
    try:
        return Decimal(s)
    except InvalidOperation:
        return Decimal(default)


def inicializar_centros_custo_padrao(user) -> list[CentroCustoRateio]:
    """Garante a existência dos três centros de custo do ERP (Loja, Assistência e Compartilhados)."""
    org = current_organization()
    if not org:
        return []
    existentes = {cc.codigo: cc for cc in CentroCustoRateio.objects.filter(organization=org)}
    padroes = [
        (
            CentroCustoRateio.CodigoCentro.LOJA,
            'Loja (Produtos, Insumos & Balcão)',
            Decimal('40.00'),
            Decimal('8500.00'),
            'Aluguel de loja, energia, equipe comercial, estoque, fretes e RT farmacêutica/médica.',
        ),
        (
            CentroCustoRateio.CodigoCentro.ASSISTENCIA,
            'Assistência Técnica (Eng. Clínica & Manutenção)',
            Decimal('40.00'),
            Decimal('13500.00'),
            'Equipe técnica, encargos, galpão de oficina, RT biomédica, veículos, ferramentas e calibração periódica.',
        ),
        (
            CentroCustoRateio.CodigoCentro.COMPARTILHADO,
            'Compartilhado (Administrativo, Fiscal & Gestão)',
            Decimal('20.00'),
            Decimal('5000.00'),
            'Contabilidade, assessoria jurídica, sistemas de TI, diretoria e pró-labore.',
        ),
    ]
    criados = []
    for cod, nome, pct, custo, obs in padroes:
        if cod not in existentes:
            cc = CentroCustoRateio(
                organization=org,
                codigo=cod,
                nome=nome,
                percentual_rateio=pct,
                custo_fixo_mensal=custo,
                observacoes=obs,
            )
            cc.save()
            criados.append(cc)
            registrar_log_pricing(user, 'CENTRO_CUSTO_CRIADO', f'Centro de custo {nome} inicializado.', {'codigo': cod})
    return list(CentroCustoRateio.objects.filter(organization=org).order_by('codigo'))


def inicializar_especialidades_padrao(user) -> list[CalculadoraHoraTecnica]:
    """Garante a existência das especialidades técnicas padrão da Engenharia Clínica."""
    org = current_organization()
    if not org:
        return []

    padroes = [
        (
            'Engenheiro Clínico / Biomédico RT',
            1,
            22,
            Decimal('8.00'),
            Decimal('60.00'),
            Decimal('8500.00'),
            Decimal('12.00'),
            Decimal('25.00'),
        ),
        (
            'Técnico em Equipamentos Biomédicos / Hospitalares',
            2,
            22,
            Decimal('8.00'),
            Decimal('65.00'),
            Decimal('13000.00'),
            Decimal('12.00'),
            Decimal('25.00'),
        ),
        (
            'Auxiliar Técnico de Manutenção & Calibração',
            1,
            22,
            Decimal('8.00'),
            Decimal('70.00'),
            Decimal('4200.00'),
            Decimal('12.00'),
            Decimal('20.00'),
        ),
    ]

    criados = []
    for esp, n_tec, dias, h_dia, ocup, custo, trib, marg in padroes:
        existente = CalculadoraHoraTecnica.objects.filter(organization=org, especialidade=esp).first()
        if not existente:
            h = CalculadoraHoraTecnica(
                organization=org,
                especialidade=esp,
                num_tecnicos=n_tec,
                dias_uteis_mes=dias,
                horas_dia=h_dia,
                percentual_ocupacao_faturavel=ocup,
                custo_mensal_centro=custo,
                percentual_tributos=trib,
                percentual_margem=marg,
            )
            h.full_clean()
            h.save()
            criados.append(h)
            registrar_log_pricing(
                user,
                'HORA_TECNICA_CALCULADA',
                f'Especialidade técnica padrão inicializada: {esp} (Sugerido: R$ {h.hora_sugerida:,.2f}/h)',
                {'hora_id': h.pk, 'sugerido': str(h.hora_sugerida)},
            )
        else:
            criados.append(existente)
    return list(CalculadoraHoraTecnica.objects.filter(organization=org).order_by('especialidade'))


def registrar_log_pricing(user, tipo: str, descricao: str, detalhes: dict | None = None) -> HistoricoCalculoPreco:
    org = current_organization()
    hist = HistoricoCalculoPreco(
        organization=org,
        usuario=user,
        tipo_registro=tipo,
        descricao=descricao[:255],
        detalhes_json=detalhes or {},
    )
    hist._service_write = True
    hist.save()
    return hist


def salvar_calculo_produto(user, data: dict, instance_id: int | None = None) -> CalculadoraPrecoProduto:
    from gestao.services import write as gs_write

    org = current_organization()
    clean_id = parse_int_id(instance_id) if instance_id is not None else parse_int_id(data.get('produto_id'))
    calc = CalculadoraPrecoProduto.objects.filter(organization=org, pk=clean_id).first() if clean_id else None
    if not calc:
        calc = CalculadoraPrecoProduto(organization=org)

    calc.nome_produto = (data.get('nome_produto') or '').strip()
    calc.sku_referencia = (data.get('sku_referencia') or '').strip()
    calc.marca = (data.get('marca') or calc.marca or '').strip()
    calc.modelo = (data.get('modelo') or calc.modelo or '').strip()

    peca_id = parse_int_id(data.get('peca_id'))
    if peca_id:
        calc.peca = Peca.objects.filter(organization=org, pk=peca_id).first()
    elif not calc.peca_id and calc.sku_referencia:
        calc.peca = Peca.objects.filter(organization=org, sku__iexact=calc.sku_referencia).first()

    calc.custo_aquisicao = parse_dec(data.get('custo_aquisicao'))
    calc.custo_frete_seguro = parse_dec(data.get('custo_frete_seguro'))
    calc.percentual_despesas_fixas = parse_dec(data.get('percentual_despesas_fixas'), '15.00')
    calc.percentual_tributos = parse_dec(data.get('percentual_tributos'), '8.00')
    calc.percentual_outras_variaveis = parse_dec(data.get('percentual_outras_variaveis'), '0.00')
    calc.percentual_margem_desejada = parse_dec(data.get('percentual_margem_desejada'), '15.00')
    if 'observacoes' in data:
        calc.observacoes = (data.get('observacoes') or '').strip()

    calc.full_clean()
    calc.save()

    # Sincroniza custo de aquisição (e opcionalmente preço-alvo) no Estoque sem confundir preço de venda com custo
    if calc.peca_id and calc.peca:
        peca_changed = False
        if str(data.get('sincronizar_custo_estoque', '1')) == '1' and calc.custo_aquisicao > ZERO:
            if calc.peca.custo_aquisicao != calc.custo_aquisicao:
                calc.peca.custo_aquisicao = calc.custo_aquisicao
                peca_changed = True
        if str(data.get('aplicar_preco_alvo_estoque', '0')) == '1' and calc.preco_alvo > ZERO:
            if calc.peca.preco_venda != calc.preco_alvo:
                calc.peca.preco_venda = calc.preco_alvo
                peca_changed = True
        if peca_changed:
            gs_write(calc.peca)

    registrar_log_pricing(
        user,
        'PRODUTO_PRECIFICADO',
        f'Precificação calculada para {calc.nome_produto} (Alvo: R$ {calc.preco_alvo:,.2f}, Break-even: R$ {calc.preco_equilibrio:,.2f})',
        {
            'produto_id': calc.pk,
            'custo_base': str(calc.custo_base),
            'preco_alvo': str(calc.preco_alvo),
            'preco_equilibrio': str(calc.preco_equilibrio),
        },
    )
    return calc


def salvar_calculo_hora_tecnica(user, data: dict, instance_id: int | None = None) -> CalculadoraHoraTecnica:
    org = current_organization()
    hora = CalculadoraHoraTecnica.objects.filter(organization=org, pk=instance_id).first() if instance_id else None
    if not hora:
        hora = CalculadoraHoraTecnica(organization=org)

    hora.especialidade = (data.get('especialidade') or '').strip()
    val_tec = data.get('num_tecnicos') if data.get('num_tecnicos') is not None else data.get('numero_tecnicos')
    hora.num_tecnicos = int(val_tec) if val_tec is not None and str(val_tec).strip() != '' else 1
    val_dias = data.get('dias_uteis_mes') if data.get('dias_uteis_mes') is not None else data.get('dias_trabalhados_mes')
    hora.dias_uteis_mes = int(val_dias) if val_dias is not None and str(val_dias).strip() != '' else 22
    hora.horas_dia = parse_dec(data.get('horas_dia'), '8.00')
    hora.percentual_ocupacao_faturavel = parse_dec(data.get('percentual_ocupacao_faturavel'), '65.00')
    hora.custo_mensal_centro = parse_dec(data.get('custo_mensal_centro'))
    hora.percentual_tributos = parse_dec(data.get('percentual_tributos'), '12.00')
    hora.percentual_margem = parse_dec(data.get('percentual_margem'), '25.00')

    hora.full_clean()
    hora.save()

    registrar_log_pricing(
        user,
        'HORA_TECNICA_CALCULADA',
        f'Hora técnica da especialidade {hora.especialidade}: Custo R$ {hora.custo_por_hora:,.2f}/h · Sugerido R$ {hora.hora_sugerida:,.2f}/h',
        {
            'hora_id': hora.pk,
            'horas_faturaveis': str(hora.horas_faturaveis_mes),
            'custo_hora': str(hora.custo_por_hora),
            'hora_sugerida': str(hora.hora_sugerida),
        },
    )
    return hora


def salvar_pesquisa_concorrente(user, data: dict) -> PesquisaPrecoConcorrente:
    org = current_organization()
    produto_id = data.get('produto_calculo_id')
    prod = CalculadoraPrecoProduto.objects.filter(organization=org, pk=produto_id).first() if produto_id else None

    pesq = PesquisaPrecoConcorrente(
        organization=org,
        produto_calculo=prod,
        descricao_item=(data.get('descricao_item') or (prod.nome_produto if prod else '')).strip(),
        concorrente_fornecedor=(data.get('concorrente_fornecedor') or '').strip(),
        municipio=(data.get('municipio') or 'Aracaju').strip(),
        uf=(data.get('uf') or 'SE').strip().upper()[:2],
        canal=data.get('canal') or PesquisaPrecoConcorrente.CanalPreco.VAREJO,
        preco_identificado=parse_dec(data.get('preco_identificado')),
        data_coleta=data.get('data_coleta') or timezone.localdate(),
        link_fonte=(data.get('link_fonte') or '').strip(),
        observacoes=(data.get('observacoes') or '').strip(),
    )
    pesq.full_clean()
    pesq.save()

    registrar_log_pricing(
        user,
        'PESQUISA_CONCORRENCIA_REGISTRADA',
        f'Preço coletado para {pesq.descricao_item} em {pesq.concorrente_fornecedor}: R$ {pesq.preco_identificado:,.2f}',
        {'pesquisa_id': pesq.pk},
    )
    return pesq


def salvar_simulacao_lance(user, data: dict, instance_id: int | None = None) -> SimulacaoLanceEdital:
    org = current_organization()
    sim = SimulacaoLanceEdital.objects.filter(organization=org, pk=instance_id).first() if instance_id else None
    if not sim:
        sim = SimulacaoLanceEdital(organization=org)

    sim.titulo_edital = (data.get('titulo_edital') or '').strip()
    sim.orgao_comprador = (data.get('orgao_comprador') or '').strip()
    sim.objeto_resumo = (data.get('objeto_resumo') or '').strip()
    sim.custos_pecas_equipamentos = parse_dec(data.get('custos_pecas_equipamentos'))
    sim.horas_tecnicas_estimadas = parse_dec(data.get('horas_tecnicas_estimadas'))

    hora_id = data.get('calculadora_hora_id')
    if hora_id:
        sim.calculadora_hora = CalculadoraHoraTecnica.objects.filter(organization=org, pk=hora_id).first()
        if sim.calculadora_hora and not data.get('custo_hora_aplicado'):
            sim.custo_hora_aplicado = sim.calculadora_hora.custo_por_hora

    if data.get('custo_hora_aplicado'):
        sim.custo_hora_aplicado = parse_dec(data.get('custo_hora_aplicado'))

    sim.custos_deslocamento_logistica = parse_dec(data.get('custos_deslocamento_logistica'))
    sim.outras_despesas_diretas = parse_dec(data.get('outras_despesas_diretas'))
    sim.percentual_taxa_risco = parse_dec(data.get('percentual_taxa_risco'), '5.00')
    sim.percentual_tributos = parse_dec(data.get('percentual_tributos'), '8.00')
    sim.percentual_margem_minima = parse_dec(data.get('percentual_margem_minima'), '15.00')

    if data.get('lance_simulado_disputa'):
        sim.lance_simulado_disputa = parse_dec(data.get('lance_simulado_disputa'))

    sim.full_clean()
    sim.save()

    registrar_log_pricing(
        user,
        'SIMULACAO_LANCE_SALVA',
        f'Simulação {sim.titulo_edital} atualizada: Piso Sustentável R$ {sim.piso_sem_lucro:,.2f} · Lance Sugerido R$ {sim.lance_com_margem:,.2f}',
        {
            'simulacao_id': sim.pk,
            'custo_total': str(sim.custo_total_composto),
            'piso': str(sim.piso_sem_lucro),
            'lance_com_margem': str(sim.lance_com_margem),
            'lance_atual': str(sim.lance_simulado_disputa or '0.00'),
            'abaixo_piso': sim.lance_abaixo_do_piso,
        },
    )
    return sim


def resumo_kpis_pricing() -> dict:
    org = current_organization()
    if not org:
        return {}

    prods = CalculadoraPrecoProduto.objects.filter(organization=org)
    total_prods = prods.count()
    horas = CalculadoraHoraTecnica.objects.filter(organization=org)
    total_especialidades = horas.count()
    total_horas_faturaveis = sum((h.horas_faturaveis_mes for h in horas), ZERO)

    simulacoes = SimulacaoLanceEdital.objects.filter(organization=org)
    total_simulacoes = simulacoes.count()
    simulacoes_abaixo_piso = sum(1 for s in simulacoes if s.lance_abaixo_do_piso)

    pesquisas = PesquisaPrecoConcorrente.objects.filter(organization=org)
    total_pesquisas = pesquisas.count()

    return {
        'total_produtos_calculados': total_prods,
        'total_especialidades_tecnicas': total_especialidades,
        'total_horas_faturaveis_mes': total_horas_faturaveis,
        'total_simulacoes_lance': total_simulacoes,
        'simulacoes_em_alerta_piso': simulacoes_abaixo_piso,
        'total_pesquisas_concorrentes': total_pesquisas,
    }


@transaction.atomic
def importar_produtos_do_estoque(user, atualizar_custos_existentes: bool = False) -> dict:
    """Importa todos os produtos ativos do Estoque para a planilha de precificação sem duplicar.

    Regra estrita de negócio:
    - `custo_aquisicao` vem EXCLUSIVAMENTE de `peca.custo_aquisicao` (nunca transforma `preco_venda` em custo!).
    - `peca.preco_venda` é mantido apenas como referência comercial via vínculo `calc.peca`.
    - Produtos já precificados (mesmo `peca_id`, `sku` ou descrição exata) não são duplicados.
    """
    from operacao.search_utils import normalize_search_text

    org = current_organization()
    if not org:
        raise ValidationError('Selecione uma organização ativa para importar o estoque.')

    pecas = list(Peca.objects.filter(organization=org, ativo=True).order_by('descricao'))
    existentes = list(CalculadoraPrecoProduto.objects.filter(organization=org).select_related('peca'))

    by_peca_id = {c.peca_id: c for c in existentes if c.peca_id}
    by_sku = {c.sku_referencia.strip().upper(): c for c in existentes if c.sku_referencia and c.sku_referencia.strip()}
    by_norm_name = {normalize_search_text(c.nome_produto): c for c in existentes if c.nome_produto}

    importados = 0
    vinculados = 0
    ignorados = 0

    for p in pecas:
        sku_clean = (p.sku or '').strip()
        sku_key = sku_clean.upper()
        name_key = normalize_search_text(p.descricao)

        match = (
            by_peca_id.get(p.pk)
            or (by_sku.get(sku_key) if sku_key else None)
            or (by_norm_name.get(name_key) if name_key else None)
        )

        # Regra estrita: custo de aquisição vem apenas do custo do estoque, jamais do preço de venda!
        custo_estoque = p.custo_aquisicao if p.custo_aquisicao is not None and p.custo_aquisicao >= ZERO else ZERO
        unid = p.unidade_venda or p.unidade_medida or 'UN'

        if match is not None:
            changed = False
            if match.peca_id != p.pk:
                match.peca = p
                changed = True
            if not match.sku_referencia and sku_clean:
                match.sku_referencia = sku_clean[:80]
                changed = True
            if atualizar_custos_existentes and custo_estoque > ZERO and match.custo_aquisicao != custo_estoque:
                match.custo_aquisicao = custo_estoque
                changed = True
            if changed:
                match.full_clean()
                match.save()
                vinculados += 1
            else:
                ignorados += 1
            continue

        novo = CalculadoraPrecoProduto(
            organization=org,
            peca=p,
            nome_produto=(p.descricao or sku_clean or 'Produto sem descrição')[:200],
            sku_referencia=sku_clean[:80],
            marca=(p.marca or p.fabricante or '')[:100],
            modelo=(p.referencia or '')[:100],
            custo_aquisicao=custo_estoque,
            custo_frete_seguro=ZERO,
            percentual_despesas_fixas=Decimal('15.00'),
            percentual_tributos=Decimal('8.00'),
            percentual_outras_variaveis=Decimal('0.00'),
            percentual_margem_desejada=Decimal('15.00'),
            observacoes=f'Importado do Estoque · Unid: {unid} · Ref. Comercial Venda: R$ {(p.preco_venda or ZERO):.2f}',
        )
        novo.full_clean()
        novo.save()
        by_peca_id[p.pk] = novo
        if sku_key:
            by_sku[sku_key] = novo
        if name_key:
            by_norm_name[name_key] = novo
        importados += 1

    registrar_log_pricing(
        user,
        'PRODUTO_PRECIFICADO',
        f'Importação do Estoque concluída: {importados} novos produtos importados, {vinculados} vinculados, {ignorados} já precificados.',
        {
            'importados': importados,
            'vinculados': vinculados,
            'ignorados': ignorados,
            'total_estoque': len(pecas),
        },
    )
    return {
        'importados': importados,
        'vinculados': vinculados,
        'ignorados': ignorados,
        'total_estoque': len(pecas),
    }


def coletar_referencias_regionais_produto(user, produto_id: int) -> dict:
    """Consulta referências públicas regionais (PNCP / Compras.gov.br / DF-e SEFAZ) para o produto."""
    from operacao.search_utils import normalize_search_text
    from platform_core.security_services import validate_safe_public_url

    org = current_organization()
    clean_id = parse_int_id(produto_id)
    calc = CalculadoraPrecoProduto.objects.filter(organization=org, pk=clean_id).select_related('peca').first()
    if not calc:
        raise ValidationError('Produto não localizado na planilha de precificação.')

    termo_norm = normalize_search_text(calc.nome_produto)
    palavras = [w for w in termo_norm.split() if len(w) >= 3][:3]
    termo_busca = ' '.join(palavras) or calc.nome_produto[:40]
    coletados = []

    # 1. Tenta consultar API Pública Oficial de Atas do PNCP (Governo Federal - SE/AL/Nordeste)
    try:
        from datetime import timedelta
        hoje = timezone.localdate()
        ini = (hoje - timedelta(days=365)).strftime('%Y%m%d')
        fim = hoje.strftime('%Y%m%d')
        params = urllib.parse.urlencode({
            'dataInicial': ini,
            'dataFinal': fim,
            'pagina': 1,
            'tamanhoPagina': 10,
        })
        pncp_atas_url = f'https://pncp.gov.br/api/consulta/v1/atas?{params}'
        validate_safe_public_url(pncp_atas_url)
        req = urllib.request.Request(
            pncp_atas_url,
            headers={'Accept': 'application/json', 'User-Agent': 'VERTYX-ERP-MarketPricing/1.0'},
        )
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read().decode('utf-8'))
                for row in (payload.get('data') or []):
                    obj_txt = normalize_search_text(row.get('objetoContratacao') or '')
                    val = row.get('valorTotalEstimado') or row.get('valorGlobal')
                    if palavras and all(p in obj_txt for p in palavras[:2]) and val:
                        preco_dec = parse_dec(val)
                        if Decimal('0.05') <= preco_dec <= Decimal('500000.00'):
                            coletados.append({
                                'fornecedor': (row.get('nomeOrgao') or 'Ata Pública PNCP')[:150],
                                'municipio': (row.get('municipioNome') or 'Aracaju')[:100],
                                'uf': (row.get('uf') or org.uf or 'SE')[:2],
                                'canal': PesquisaPrecoConcorrente.CanalPreco.CONTRATO_PUBLICO,
                                'preco': preco_dec,
                                'fonte': f"PNCP Ata {row.get('numeroControlePNCPAta', '')}"[:250],
                            })
                            if len(coletados) >= 2:
                                break
    except Exception:
        pass

    # 2. Consulta histórico real de Notas Fiscais Recebidas (DF-e SEFAZ) ou Compras na organização
    if not coletados:
        try:
            from operacao.models import ItemCompra
            from operacao.search_utils import filter_unaccent
            compras_qs = ItemCompra.objects.filter(compra__organization=org).select_related('compra__fornecedor', 'peca')
            if calc.peca_id:
                compras_qs = compras_qs.filter(peca_id=calc.peca_id)
            else:
                compras_qs = filter_unaccent(compras_qs, termo_busca, ('descricao', 'peca__descricao'))
            for ic in compras_qs.order_by('-pk')[:2]:
                if ic.valor_unitario and ic.valor_unitario > ZERO:
                    forn_nome = ic.compra.fornecedor.nome if ic.compra and ic.compra.fornecedor else 'Fornecedor NF-e/Compra'
                    coletados.append({
                        'fornecedor': f'{forn_nome} (Última Compra/NF-e)'[:150],
                        'municipio': org.cidade or 'Aracaju',
                        'uf': (org.uf or 'SE')[:2],
                        'canal': PesquisaPrecoConcorrente.CanalPreco.ATACADO,
                        'preco': ic.valor_unitario,
                        'fonte': f'Histórico Fiscal/Compras ERP #{ic.compra_id}',
                    })
        except Exception:
            pass

    # 3. Se não houver ata pública exata nem NF-e de entrada, registra referência comercial atual do próprio catálogo
    #    para habilitar comparação imediata de margem reversa na tabela (sem inventar dados fictícios de terceiros)
    if not coletados and calc.peca and calc.peca.preco_venda and calc.peca.preco_venda > ZERO:
        ja_tem_ref = PesquisaPrecoConcorrente.objects.filter(
            organization=org,
            produto_calculo=calc,
            concorrente_fornecedor__icontains='Tabela Comercial Atual',
        ).exists()
        if not ja_tem_ref:
            coletados.append({
                'fornecedor': 'Tabela Comercial Atual (Ref. Balcão / PDV NFC-e)',
                'municipio': org.cidade or 'Aracaju',
                'uf': (org.uf or 'SE')[:2],
                'canal': PesquisaPrecoConcorrente.CanalPreco.VAREJO,
                'preco': calc.peca.preco_venda,
                'fonte': f'Catálogo Estoque SKU {calc.peca.sku}',
            })

    salvos = 0
    for item in coletados:
        pesq = PesquisaPrecoConcorrente(
            organization=org,
            produto_calculo=calc,
            descricao_item=calc.nome_produto[:200],
            concorrente_fornecedor=item['fornecedor'],
            municipio=item['municipio'],
            uf=item['uf'],
            canal=item['canal'],
            preco_identificado=item['preco'],
            data_coleta=timezone.localdate(),
            link_fonte=item['fonte'],
        )
        pesq.full_clean()
        pesq.save()
        salvos += 1

    if salvos:
        registrar_log_pricing(
            user,
            'PESQUISA_CONCORRENCIA_REGISTRADA',
            f'Coleta regional executada para {calc.nome_produto}: {salvos} referência(s) vinculada(s).',
            {'produto_id': calc.pk, 'salvos': salvos},
        )
    return {'salvos': salvos, 'termo': termo_busca, 'produto': calc.nome_produto}
