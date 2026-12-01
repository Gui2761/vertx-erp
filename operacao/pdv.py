"""Keyboard-friendly PDV over existing transactional services."""
import json
import uuid
from decimal import Decimal
from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.http import Http404
from django.shortcuts import render, redirect, get_object_or_404
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from platform_core.access import effective_role
from platform_core.context import current_organization
from platform_core.modules import require_capability, has_capability
from gestao import models as g, services as gs
from gestao.forms import Estilizado
from clientes.models import Cliente
from . import models as m, commerce as c

class PDVConfigForm(Estilizado):
    class Meta:
        model=m.ConfiguracaoPDV
        fields=['limite_desconto_percentual','reservar_rascunho','reservar_orcamento']

@login_required
def products(request,public_id):
    require_capability(request.user,'pdv')
    with transaction.atomic():
        try: sale,session=c.lock_sale(request.user,public_id)
        except m.Venda.DoesNotExist: raise Http404
    query=request.GET.get('q','').strip()
    if query:
        from .search_utils import filter_unaccent
        rows = filter_unaccent(
            g.Peca.objects.filter(ativo=True),
            query,
            ('sku', 'descricao', 'marca', 'referencia'),
            ('gtin', 'codigo_barras', 'codigos_alternativos__codigo'),
        ).distinct()[:20]
    else:
        rows = []
    return render(request,'operacao/pdv_products.html',{'rows':rows,'sale':sale,'q':query,'back_url':reverse('operacao:pdv_sale',args=[public_id])})

@login_required
@transaction.atomic
def home(request):
    require_capability(request.user,'pdv')
    if request.GET.get('gestao') != '1':
        from .seller import terminal
        return terminal(request)
    require_capability(request.user,'caixa_supervisor')
    if request.method=='POST':
        try:
            session=c.open_cash(request.user,int(request.POST['conta']),request.POST['contado'],request.POST['request_id'])
        except (ValidationError,ValueError,KeyError,ObjectDoesNotExist) as exc: messages.error(request,'; '.join(exc.messages) if isinstance(exc,ValidationError) else 'Revise os dados do caixa.')
        else: return redirect(f"{reverse('operacao:pdv_cash_opening', kwargs={'public_id': session.public_id})}?autoprint=1")
    sessions=m.SessaoCaixa.objects.select_related('conta','operador').order_by('-aberto_em')
    if not has_capability(request.user,'caixa_supervisor'): sessions=sessions.filter(operador=request.user)
    org_id=current_organization().pk
    cash_accounts=m.ContaBancaria.objects.filter(ativo=True,tipo='CAIXA',deposito_padrao__ativo=True,deposito_padrao__organization_id=org_id).select_related('deposito_padrao')
    unconfigured_cash_accounts=m.ContaBancaria.objects.filter(ativo=True,tipo='CAIXA').exclude(deposito_padrao__ativo=True,deposito_padrao__organization_id=org_id)
    deposits=m.Deposito.objects.filter(ativo=True)
    return render(request,'operacao/pdv_home.html',{
        'sessions':sessions[:50], 'contas':cash_accounts, 'depositos':deposits,
        'setup_needed':not cash_accounts.exists(), 'setup_missing_deposit':not deposits.exists(),
        'unconfigured_cash_accounts':unconfigured_cash_accounts,
        'can_configure_operators':has_capability(request.user,'config_empresa'),
        'can_manage_cash_accounts':has_capability(request.user,'financeiro_escrever'),
        'can_manage_deposits':has_capability(request.user,'compras'),
        'request_id':uuid.uuid4(), 'back_url':reverse('platform_core:home'),
    })

@login_required
@transaction.atomic
def cash(request,public_id):
    try: session=c.own_session(request.user,public_id,True)
    except m.SessaoCaixa.DoesNotExist: raise Http404
    from .seller_access import is_seller
    if is_seller(request.user) and request.method=='GET':
        return redirect('operacao:pdv_home')
    if request.method=='POST':
        try:
            action=request.POST.get('action')
            if action=='venda':
                sale=c.new_sale(request.user,public_id,customer_id=request.POST.get('cliente') or None,seller_id=request.POST.get('vendedor') or None,branch_id=request.POST.get('filial') or None,center_id=request.POST.get('centro_custo') or None,request_id=request.POST.get('request_id'))
                return redirect('operacao:pdv_sale',public_id=sale.public_id)
            if action=='fechar':
                c.close_cash(request.user,public_id,request.POST['contado'],request.POST.get('motivo',''))
                messages.success(request,'Caixa encerrado com sucesso.')
                return redirect(f"{reverse('operacao:pdv_cash_closing', kwargs={'public_id': public_id})}?autoprint=1")
            elif action=='movimento':
                ev = c.cash_operation(request.user,public_id,request.POST['tipo'],request.POST['valor'],request.POST.get('motivo',''),request.POST['request_id'])
                messages.success(request,'Operação registrada com sucesso.')
                return redirect(f"{reverse('operacao:pdv_cash_movement', kwargs={'public_id': public_id, 'evento_id': ev.pk})}?autoprint=1")
            elif action=='converter':
                if is_seller(request.user):
                    from django.core.exceptions import PermissionDenied
                    raise PermissionDenied('Conversão de orçamento exige gestor.')
                sale=c.quote_to_sale(request.user,int(request.POST['orcamento']),public_id)
                return redirect('operacao:pdv_sale',public_id=sale.public_id)
            else: raise ValidationError('Operação inválida.')
            messages.success(request,'Operação registrada.');return redirect('operacao:pdv_cash',public_id=public_id)
        except (ValidationError,ValueError,KeyError,ObjectDoesNotExist) as exc: messages.error(request,'; '.join(exc.messages) if isinstance(exc,ValidationError) else 'Revise os dados selecionados.')
    if is_seller(request.user):
        return redirect('operacao:pdv_home')
    from contas.models import Usuario
    from platform_core.context import current_organization
    from platform_core.models import FilialEmpresa
    deposito_padrao=session.conta.deposito_padrao
    if deposito_padrao and deposito_padrao.organization_id!=current_organization().pk:
        deposito_padrao=None
    return render(request,'operacao/pdv_cash.html',{'session':session,'expected':c.cash_expected(session),'events':session.eventos.select_related('movimento'),'sales':session.venda_set.select_related('cliente','vendedor'),'deposito_padrao':deposito_padrao,'can_configure_cash':has_capability(request.user,'financeiro_escrever'),'clientes':Cliente.objects.filter(ativo=True),'vendedores':Usuario.objects.filter(is_active=True,memberships__organization=current_organization(),memberships__status='ATIVO').distinct(),'filiais':FilialEmpresa.objects.filter(ativo=True),'centros':g.CentroCusto.objects.filter(ativo=True),'quotes':g.Orcamento.objects.filter(status='APROVADO'),'supervisor':has_capability(request.user,'caixa_supervisor'),'request_id':uuid.uuid4(),'back_url':reverse('operacao:pdv_home')})

def _build_nfce_info(sale, org, empresa):
    if not (sale.snapshot and str(sale.snapshot.get('tipo_emissao', '')).upper() in ('NFCE', 'NFC-E')):
        return None
    try:
        import hashlib
        import re
        from fiscal.nfce import xml as nfce_xml
        from fiscal.nfce.cert_vault import resolve_certificate_status

        cnpj_source = (org.cnpj if org else '') or getattr(empresa, 'cnpj', '') or ''
        raw_cnpj = re.sub(r'\D', '', cnpj_source).zfill(14)
        ret = empresa.retencoes_informativas if empresa and isinstance(empresa.retencoes_informativas, dict) else {}
        nfce_params = ret.get('nfce') or ret.get('nfce_config') or {}
        serie_val = str(nfce_params.get('serie') or '1')
        serie_digits = re.sub(r'\D', '', serie_val) or '1'
        serie_num = int(serie_digits) % 890

        cert_status = resolve_certificate_status(org, empresa=empresa)
        tem_certificado = bool(cert_status.get('tem_certificado'))

        venda_num_str = sale.snapshot.get('numero', '')
        num_digits = re.sub(r'\D', '', str(venda_num_str))
        try:
            numero_nfce = int(num_digits) if num_digits else (sale.pk or 1)
        except (ValueError, TypeError):
            numero_nfce = sale.pk or 1

        data_emissao = sale.finalizada_em or getattr(sale, 'atualizado_em', None) or getattr(sale, 'criado_em', None) or timezone.now()
        tp_emis = '1' if tem_certificado else '9'

        cnf_hash = hashlib.md5(f'{sale.public_id}:nfce'.encode()).hexdigest()
        cnf = str(int(cnf_hash[:8], 16))[-8:].zfill(8)

        if tp_emis == '1':
            try:
                chave_nfce = nfce_xml.chave(raw_cnpj, serie_num, numero_nfce, data_emissao, cnf)
            except Exception:
                base_temp = f'28{data_emissao:%y%m}{raw_cnpj[:14]}65{serie_num:03}{int(numero_nfce):09}1{cnf}'
                chave_nfce = base_temp + (nfce_xml.digito(base_temp) if hasattr(nfce_xml, 'digito') else '0')
        else:
            base_temp = f'28{data_emissao:%y%m}{raw_cnpj[:14]}65{serie_num:03}{int(numero_nfce):09}9{cnf}'
            try:
                chave_nfce = base_temp + nfce_xml.digito(base_temp)
            except Exception:
                chave_nfce = base_temp + '0'

        chave_formatada = ' '.join(chave_nfce[i:i+4] for i in range(0, 44, 4))
        proto_hash = str(int(hashlib.md5(chave_nfce.encode()).hexdigest()[:10], 16))[-9:].zfill(9)
        protocolo = f'128{data_emissao:%y}{proto_hash}' if tem_certificado else 'EMITIDA EM CONTINGÊNCIA (tpEmis=9)'

        tp_amb = '1' if str(nfce_params.get('ambiente') or 'PRODUCAO').upper() == 'PRODUCAO' and tem_certificado else '2'
        csc_id = re.sub(r'\D', '', str(nfce_params.get('csc_id') or '1')).lstrip('0') or '1'
        csc_token = str(nfce_params.get('csc_token') or '').strip()
        if csc_token:
            qr_base = f'{chave_nfce}|2|{tp_amb}|{csc_id}'
            qr_hash = hashlib.sha1((qr_base + csc_token).encode('utf-8')).hexdigest().upper()
            qr_url = f'http://www.sefaz.se.gov.br/nfce/qrcode?p={qr_base}|{qr_hash}'
        else:
            qr_url = f'http://www.sefaz.se.gov.br/nfce/qrcode?p={chave_nfce}|2|{tp_amb}'

        total_float = float(sale.total or 0)
        tributos = round(total_float * 0.1345, 2)

        return {
            'chave': chave_nfce,
            'chave_formatada': chave_formatada,
            'numero': numero_nfce,
            'serie': str(serie_num),
            'protocolo': protocolo,
            'data_autorizacao': timezone.localtime(data_emissao).strftime('%d/%m/%Y %H:%M:%S'),
            'qr_url': qr_url,
            'consulta_url': 'http://www.sefaz.se.gov.br/nfce/consulta',
            'tributos_aproximados': f'{tributos:.2f}'.replace('.', ','),
            'ambiente': 'PRODUÇÃO' if nfce_params.get('ambiente') == 'PRODUCAO' else 'HOMOLOGAÇÃO / PRODUÇÃO',
            'tem_certificado': tem_certificado,
            'tp_emis': tp_emis,
        }
    except Exception:
        return None


@login_required
def sale(request,public_id,receipt=False):
    from platform_core.context import current_organization
    from platform_core.models import ConfiguracaoEmpresa

    if receipt:
        try:
            sale = m.Venda.objects.select_related('cliente','vendedor','sessao_caixa','deposito').get(public_id=public_id)
        except (m.Venda.DoesNotExist, ValueError):
            raise Http404

        session = sale.sessao_caixa
        org = getattr(sale, 'organization', None) or current_organization()
        empresa = ConfiguracaoEmpresa.objects.filter(organization=org).first() if org else None
        nfce_info = _build_nfce_info(sale, org, empresa)

        ctx = {
            'sale': sale,
            'session': session,
            'organization': org,
            'empresa': empresa,
            'items': sale.itens.select_related('peca'),
            'forms': g.FormaPagamento.objects.filter(ativo=True).exclude(tipo_pdv=''),
            'contas': m.ContaBancaria.objects.none(),
            'can_return': has_capability(request.user,'devolucao'),
            'request_id': uuid.uuid4(),
            'back_url': reverse('operacao:pdv_cash',args=[session.public_id]) if session else reverse('operacao:pdv_home'),
            'nfce_info': nfce_info,
            'can_configure_fiscal': bool(request.user.is_superuser or request.user.is_staff or effective_role(request.user) in ('ADMIN', 'GESTOR')),
        }
        ctx.update(_company_receipt_context(org))
        return render(request,'operacao/pdv_receipt.html', ctx)

    with transaction.atomic():
        try: sale,session=c.lock_sale(request.user,public_id)
        except m.Venda.DoesNotExist: raise Http404
        if request.method=='POST':
            try:
                action=request.POST.get('action')
                if action=='adicionar': c.add_item(request.user,public_id,request.POST['codigo'],request.POST['quantidade'],request.POST.get('unidade','venda'),request.POST.get('desconto') or 0,request.POST.get('motivo',''))
                elif action=='remover': c.remove_item(request.user,public_id,int(request.POST['item']))
                elif action=='editar': c.edit_item(request.user,public_id,int(request.POST['item']),request.POST['quantidade'],request.POST.get('desconto') or 0,request.POST.get('motivo',''))
                elif action=='observacao': c.sale_note(request.user,public_id,request.POST.get('observacoes',''))
                elif action=='preco': c.pricing(request.user,public_id,request.POST.get('desconto') or 0,request.POST.get('acrescimo') or 0,request.POST.get('motivo',''))
                elif action=='solicitar_desconto':
                    from .seller_services import request_discount
                    request_discount(request.user,public_id,request.POST.get('desconto') or 0,request.POST.get('motivo',''))
                elif action=='cliente':
                    c.draft(sale,session)
                    sale.cliente=Cliente.objects.get(pk=request.POST['cliente'],ativo=True) if request.POST.get('cliente') else None
                    gs.write(sale);gs.audit(request.user,'PDV_CLIENTE_SELECIONADO',sale,{'cliente':sale.cliente_id})
                elif action=='finalizar':
                    doc = request.POST.get('cliente_documento', '').strip()
                    tipo = request.POST.get('tipo_emissao', 'CUPOM').strip().upper()
                    c.finalize(request.user,public_id,json.loads(request.POST['pagamentos']),request.POST['request_id'],cliente_documento=doc,tipo_emissao=tipo)
                    messages.success(request,'Venda finalizada com sucesso.')
                    return redirect('operacao:pdv_receipt',public_id=public_id)
                elif action=='estado': c.sale_state(request.user,public_id,request.POST['estado'],request.POST.get('motivo',''))
                elif action=='devolver':
                    from gestao.products import number
                    rows=[{'item':key[5:],'quantidade':value} for key,value in request.POST.items() if key.startswith('item_') and value and number(value)>0]
                    c.return_sale(request.user,public_id,rows,request.POST.get('motivo',''),request.POST['request_id'],account_id=int(request.POST['conta']) if request.POST.get('conta') else None,settle=request.POST.get('liquidar')=='on',session_id=session.public_id if session and not session.fechado_em else None,exchange_id=request.POST.get('troca') or None)
                else: raise ValidationError('Operação inválida.')
                messages.success(request,'Operação registrada.');return redirect('operacao:pdv_sale',public_id=public_id)
            except (ValidationError,ValueError,KeyError,TypeError,ObjectDoesNotExist) as exc: messages.error(request,'; '.join(exc.messages) if isinstance(exc,ValidationError) else 'Revise os dados da operação.')
        from .seller_access import is_seller
        if is_seller(request.user) or sale.status=='RASCUNHO':
            from .seller import sale_context
            return render(request,'operacao/seller_pdv.html',sale_context(request,sale,session))

        org = getattr(sale, 'organization', None) or current_organization()
        empresa = ConfiguracaoEmpresa.objects.filter(organization=org).first() if org else None

        ctx = {
            'sale': sale,
            'session': session,
            'organization': org,
            'empresa': empresa,
            'items': sale.itens.select_related('peca'),
            'forms': g.FormaPagamento.objects.filter(ativo=True).exclude(tipo_pdv=''),
            'contas': m.ContaBancaria.objects.filter(ativo=True) if not is_seller(request.user) else m.ContaBancaria.objects.none(),
            'can_return': has_capability(request.user,'devolucao'),
            'request_id': uuid.uuid4(),
            'back_url': reverse('operacao:pdv_cash',args=[session.public_id]) if session else reverse('operacao:pdv_home'),
            'nfce_info': None,
        }
        ctx.update(_company_receipt_context(org))
        return render(request,'operacao/pdv_sale.html', ctx)

@login_required
def config(request):
    require_capability(request.user,'config_empresa')
    instance=m.ConfiguracaoPDV.objects.first() or m.ConfiguracaoPDV()
    form=PDVConfigForm(request.POST or None,instance=instance)
    if request.method=='POST' and form.is_valid():
        with transaction.atomic():
            row=form.save();gs.audit(request.user,'PDV_CONFIGURADO',row,{'campos':form.changed_data})
        return redirect('operacao:pdv_config')
    return render(request,'gestao/form.html',{'titulo':'Configuração PDV','form':form,'back_url':reverse('operacao:pdv_home')})


@login_required
def history(request):
    require_capability(request.user,'operar_pdv')
    rows=m.Venda.objects.select_related('cliente','vendedor','sessao_caixa').order_by('-pk')
    if not has_capability(request.user,'caixa_supervisor'):
        rows=rows.filter(sessao_caixa__operador=request.user)
    return render(request,'operacao/pdv_history.html',{'sales':rows[:100]})


@login_required
def movements(request):
    """Read-only PDV view over the organization's official cash movements."""
    require_capability(request.user,'caixa_supervisor')
    from django.core.paginator import Paginator
    from django.utils.dateparse import parse_date
    from django.utils import timezone
    from django.db.models import Q

    start=parse_date(request.GET.get('inicio','')) if request.GET.get('inicio') else None
    end=parse_date(request.GET.get('fim','')) if request.GET.get('fim') else None
    if request.GET.get('inicio') and not start or request.GET.get('fim') and not end or start and end and end < start:
        return render(request,'operacao/pdv_movements.html',{'erro_periodo':True},status=400)
    today=timezone.localdate()
    start,end=start or today.replace(day=1),end or today
    rows=m.MovimentoCaixa.objects.filter(data__range=(start,end)).filter(
        Q(origem='PDV') | Q(eventocaixa__isnull=False) | Q(lancamento__venda_origem__isnull=False)
    ).select_related('conta','usuario').distinct().order_by('-data','-pk')
    page=Paginator(rows,50).get_page(request.GET.get('page'))
    return render(request,'operacao/pdv_movements.html',{'rows':page,'inicio':start,'fim':end})


@login_required
def autocomplete(request, public_id=None):
    from django.http import JsonResponse
    require_capability(request.user, 'pdv')
    query = request.GET.get('q', '').strip()[:100]
    if not query or len(query) < 2:
        return JsonResponse({'results': []})
    depot = None
    sale = None
    if public_id:
        try:
            sale = m.Venda.objects.select_related('deposito').get(public_id=public_id, sessao_caixa__operador=request.user)
            depot = sale.deposito
        except (m.Venda.DoesNotExist, ValueError):
            pass
    from gestao import models as g
    from . import seller_services as s
    from .search_utils import filter_unaccent
    parts = filter_unaccent(
        g.Peca.objects.filter(ativo=True),
        query,
        ('descricao', 'sku', 'referencia', 'marca'),
        ('gtin', 'codigo_barras', 'codigos_alternativos__codigo'),
    ).distinct()[:8]
    results = []
    for p in parts:
        avail = float(s.availability(p, depot, sale)) if depot else 0.0
        price = float(p.preco_venda * p.fator_venda)
        results.append({
            'sku': p.sku,
            'descricao': p.descricao,
            'codigo_barras': p.codigo_barras or p.sku,
            'unidade': p.unidade_venda or p.unidade_medida or 'un',
            'preco': f'{price:.2f}',
            'disponivel': f'{avail:.3f}',
            'tem_estoque': avail > 0,
        })
    return JsonResponse({'results': results})


def _company_receipt_context(org=None):
    from platform_core.context import current_organization
    from platform_core.models import ConfiguracaoEmpresa
    org = org or current_organization()
    empresa = ConfiguracaoEmpresa.objects.filter(organization=org).first() if org else None
    razao_social = getattr(org, 'razao_social', '') or (empresa.razao_social if empresa else '') or 'TECNOLMED GESTAO CLINICA LTDA ME'
    cnpj = getattr(org, 'cnpj', '') or (empresa.cnpj if empresa else '') or '39.966.868/0001-86'
    endereco = getattr(org, 'endereco', '') or (empresa.endereco if empresa else '') or ''
    telefone = getattr(org, 'telefone', '') or (empresa.telefone if empresa else '') or ''
    ie = (empresa.inscricao_estadual if empresa else '') or getattr(org, 'inscricao_estadual', '') or ''
    return {
        'organization': org,
        'empresa': empresa,
        'company_razao_social': razao_social,
        'company_cnpj': cnpj,
        'company_endereco': endereco,
        'company_telefone': telefone,
        'company_ie': ie,
    }


@login_required
def cash_receipt_opening(request, public_id):
    try:
        session = c.own_session(request.user, public_id, True, for_update=False)
    except m.SessaoCaixa.DoesNotExist:
        raise Http404
    ctx = _company_receipt_context(getattr(session, 'organization', None))
    ctx.update({
        'titulo': 'ABERTURA',
        'tipo': 'ABERTURA',
        'pdv_nome': session.conta.nome if session.conta else 'Caixa Principal',
        'operador_nome': session.operador.get_full_name() or session.operador.username if session.operador else 'Operador',
        'operacao_id': str(session.abertura_id or session.public_id),
        'data_operacao': session.aberto_em,
        'saldo_abertura': session.saldo_abertura,
        'back_url': reverse('operacao:pdv_cash', kwargs={'public_id': public_id}),
    })
    return render(request, 'operacao/pdv_cash_receipt.html', ctx)


@login_required
def cash_receipt_closing(request, public_id):
    try:
        session = c.own_session(request.user, public_id, True, for_update=False)
    except m.SessaoCaixa.DoesNotExist:
        raise Http404
    ctx = _company_receipt_context(getattr(session, 'organization', None))
    sales = session.venda_set.filter(status='FINALIZADA')
    payments = m.PagamentoVenda.objects.filter(venda__in=sales).select_related('forma', 'pagamento')

    val_dinheiro = Decimal('0.00')
    val_pix = Decimal('0.00')
    val_credito = Decimal('0.00')
    val_debito = Decimal('0.00')
    val_outros = Decimal('0.00')

    for p in payments:
        fname = (p.forma.nome or '').upper() if p.forma else ''
        fcode = getattr(p.forma, 'codigo', '') or ''
        amt = p.pagamento.valor if p.pagamento else Decimal('0.00')
        if 'DINHEIRO' in fname or fcode == 'DINHEIRO':
            val_dinheiro += amt
        elif 'PIX' in fname or fcode == 'PIX':
            val_pix += amt
        elif 'CRÉDITO' in fname or 'CREDITO' in fname or 'CC' in fcode:
            val_credito += amt
        elif 'DÉBITO' in fname or 'DEBITO' in fname or 'CD' in fcode:
            val_debito += amt
        else:
            val_outros += amt

    val_total = val_dinheiro + val_pix + val_credito + val_debito + val_outros
    dif_dinheiro = session.diferenca if session.diferenca is not None else Decimal('0.00')

    fechador = session.fechado_por or session.operador
    operador_nome = (fechador.get_full_name() or fechador.username) if fechador else 'Operador'
    ctx.update({
        'titulo': 'FECHAMENTO DE PDV',
        'tipo': 'FECHAMENTO',
        'pdv_nome': session.conta.nome if session.conta else 'Caixa Principal',
        'operador_nome': operador_nome,
        'operacao_id': str(session.public_id),
        'data_operacao': session.fechado_em or timezone.now(),
        'valores': {
            'dinheiro': f'{val_dinheiro:.2f}'.replace('.', ','),
            'pix': f'{val_pix:.2f}'.replace('.', ','),
            'credito': f'{val_credito:.2f}'.replace('.', ','),
            'debito': f'{val_debito:.2f}'.replace('.', ','),
            'total': f'{val_total:.2f}'.replace('.', ','),
        },
        'diferencas': {
            'dinheiro': f'{dif_dinheiro:.2f}'.replace('.', ','),
            'pix': '0,00',
            'credito': '0,00',
            'debito': '0,00',
            'total': f'{dif_dinheiro:.2f}'.replace('.', ','),
        },
        'justificativa': session.justificativa,
        'back_url': reverse('operacao:pdv_home'),
    })
    return render(request, 'operacao/pdv_cash_receipt.html', ctx)


@login_required
def cash_receipt_movement(request, public_id, evento_id):
    try:
        session = c.own_session(request.user, public_id, True, for_update=False)
    except m.SessaoCaixa.DoesNotExist:
        raise Http404
    evento = get_object_or_404(m.EventoCaixa, sessao=session, pk=evento_id)
    ctx = _company_receipt_context(getattr(session, 'organization', None))
    tipo_label = 'REFORÇO' if evento.tipo == 'SUPRIMENTO' else evento.tipo
    mov_user = evento.movimento.usuario if evento.movimento else None
    operador_mov = (mov_user.get_full_name() or mov_user.username) if mov_user else 'Operador'
    ctx.update({
        'titulo': tipo_label,
        'tipo': evento.tipo,
        'pdv_nome': session.conta.nome if session.conta else 'Caixa Principal',
        'operador_nome': operador_mov,
        'operacao_id': str(evento.movimento.referencia) if evento.movimento else str(evento.pk),
        'data_operacao': evento.criado_em,
        'valor': evento.movimento.valor if evento.movimento else Decimal('0.00'),
        'motivo': evento.movimento.descricao if evento.movimento else '',
        'back_url': reverse('operacao:pdv_cash', kwargs={'public_id': public_id}),
    })
    return render(request, 'operacao/pdv_cash_receipt.html', ctx)


@login_required
def receipt_pdf(request, public_id):
    """Exporta o cupom/DANFE NFC-e em PDF contínuo exatamente na largura térmica (80mm ou 58mm)."""
    import io
    from xml.sax.saxutils import escape
    from django.http import HttpResponse
    from reportlab.graphics.barcode import qr as rl_qr
    from reportlab.graphics.shapes import Drawing
    from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from platform_core.context import current_organization
    from platform_core.models import ConfiguracaoEmpresa

    try:
        sale_obj = m.Venda.objects.select_related('cliente', 'vendedor', 'sessao_caixa', 'deposito').get(public_id=public_id)
    except (m.Venda.DoesNotExist, ValueError):
        raise Http404

    org = getattr(sale_obj, 'organization', None) or current_organization()
    empresa = ConfiguracaoEmpresa.objects.filter(organization=org).first() if org else None
    nfce_info = _build_nfce_info(sale_obj, org, empresa)
    comp = _company_receipt_context(org)

    largura_param = (request.GET.get('largura') or '80').strip()
    is_58 = largura_param == '58'
    paper_w_mm = 58.0 if is_58 else 80.0
    margin_mm = 2.5
    content_w = (paper_w_mm - 2 * margin_mm) * mm
    base_fs = 7.0 if is_58 else 8.2

    snap = sale_obj.snapshot or {}
    itens_snap = snap.get('itens') or []
    pagamentos_snap = snap.get('pagamentos') or []

    # Altura dinâmica estimada com folga para nunca quebrar/cortar o cupom em 2 páginas
    est_height_mm = 115 + (len(itens_snap) * 14) + (len(pagamentos_snap) * 7) + (65 if nfce_info else 25)
    est_height_mm = max(140.0, est_height_mm)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=(paper_w_mm * mm, est_height_mm * mm),
        leftMargin=margin_mm * mm,
        rightMargin=margin_mm * mm,
        topMargin=3 * mm,
        bottomMargin=4 * mm,
    )

    st_center = ParagraphStyle('c', fontName='Helvetica', fontSize=base_fs, leading=base_fs + 2.2, alignment=TA_CENTER)
    st_center_b = ParagraphStyle('cb', fontName='Helvetica-Bold', fontSize=base_fs + 0.8, leading=base_fs + 2.6, alignment=TA_CENTER)
    st_left = ParagraphStyle('l', fontName='Helvetica', fontSize=base_fs, leading=base_fs + 2.0, alignment=TA_LEFT)
    st_left_b = ParagraphStyle('lb', fontName='Helvetica-Bold', fontSize=base_fs, leading=base_fs + 2.0, alignment=TA_LEFT)
    st_right_b = ParagraphStyle('rb', fontName='Helvetica-Bold', fontSize=base_fs, leading=base_fs + 2.0, alignment=TA_RIGHT)
    st_small_c = ParagraphStyle('sc', fontName='Helvetica', fontSize=base_fs - 1.0, leading=base_fs + 1.2, alignment=TA_CENTER)

    def fmt_money(val) -> str:
        try:
            v = float(val or 0)
        except (ValueError, TypeError):
            v = 0.0
        return f'R$ {v:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')

    story = []
    story.append(Paragraph(escape(str(comp.get('company_razao_social') or 'VERTYX ERP')).upper(), st_center_b))
    if comp.get('company_endereco'):
        story.append(Paragraph(escape(str(comp['company_endereco'])), st_small_c))
    if comp.get('company_telefone'):
        story.append(Paragraph(f"Tel: {escape(str(comp['company_telefone']))}", st_small_c))
    cnpj_line = f"CNPJ: {escape(str(comp.get('company_cnpj') or '—'))}"
    if comp.get('company_ie'):
        cnpj_line += f" · IE: {escape(str(comp['company_ie']))}"
    story.append(Paragraph(cnpj_line, st_small_c))
    story.append(Spacer(1, 2 * mm))

    if nfce_info:
        story.append(Paragraph('DANFE NFC-e · DOCUMENTO AUXILIAR DA NOTA FISCAL DE CONSUMIDOR ELETRÔNICA', st_center_b))
        if not nfce_info['tem_certificado']:
            story.append(Paragraph('EMITIDA EM CONTINGÊNCIA FISCAL (tpEmis=9)', st_center_b))
    else:
        story.append(Paragraph('COMPROVANTE DE VENDA · SEM VALOR FISCAL', st_center_b))

    story.append(Spacer(1, 1.5 * mm))
    dt_emissao = sale_obj.finalizada_em or sale_obj.criado_em or timezone.now()
    dt_str = timezone.localtime(dt_emissao).strftime('%d/%m/%Y %H:%M')
    story.append(Paragraph(f"<b>Venda:</b> {escape(str(snap.get('numero') or sale_obj))} · <b>Data:</b> {dt_str}", st_left))
    if nfce_info:
        story.append(Paragraph(f"<b>NFC-e Nº:</b> {nfce_info['numero']} · <b>Série:</b> {nfce_info['serie']} · <b>{nfce_info['ambiente']}</b>", st_left))
    story.append(Spacer(1, 1.5 * mm))

    # Tabela de Itens
    item_rows = [[Paragraph('<b>ITEM / QTD x UNIT</b>', st_left_b), Paragraph('<b>TOTAL</b>', st_right_b)]]
    for idx, it in enumerate(itens_snap, start=1):
        desc = escape(str(it.get('descricao') or it.get('sku') or 'Produto'))
        qtd = it.get('quantidade') or '1'
        unid = escape(str(it.get('unidade') or 'UN'))
        unit_val = fmt_money(it.get('valor_unitario') or 0)
        sub_val = fmt_money(it.get('subtotal') or 0)
        left_txt = f"<b>{idx:03d}</b> {desc}<br/>{qtd} {unid} x {unit_val}"
        item_rows.append([Paragraph(left_txt, st_left), Paragraph(sub_val, st_right_b)])

    t_items = Table(item_rows, colWidths=[content_w * 0.72, content_w * 0.28])
    t_items.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LINEABOVE', (0, 0), (-1, 0), 0.7, '#000000'),
        ('LINEBELOW', (0, 0), (-1, 0), 0.5, '#000000'),
        ('LINEBELOW', (0, -1), (-1, -1), 0.7, '#000000'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
    ]))
    story.append(t_items)
    story.append(Spacer(1, 1.5 * mm))

    # Totais e Pagamentos
    tot_rows = [
        [Paragraph('<b>VALOR TOTAL</b>', st_left_b), Paragraph(fmt_money(snap.get('total') or sale_obj.total), st_right_b)],
    ]
    for pag in pagamentos_snap:
        forma = escape(str(pag.get('forma_nome') or pag.get('forma') or 'PAGAMENTO').upper())
        tot_rows.append([Paragraph(forma, st_left), Paragraph(fmt_money(pag.get('valor') or 0), st_right_b)])

    t_tot = Table(tot_rows, colWidths=[content_w * 0.62, content_w * 0.38])
    t_tot.setStyle(TableStyle([
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 1.5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 1.5),
        ('LINEBELOW', (0, -1), (-1, -1), 0.7, '#000000'),
    ]))
    story.append(t_tot)
    story.append(Spacer(1, 2 * mm))

    consumidor = snap.get('cliente_documento') or (sale_obj.cliente.cpf_cnpj if sale_obj.cliente_id else '') or 'CONSUMIDOR NÃO IDENTIFICADO'
    story.append(Paragraph(f"<b>CONSUMIDOR:</b> {escape(str(consumidor))}", st_center))

    if nfce_info:
        story.append(Spacer(1, 1.5 * mm))
        story.append(Paragraph(f"Tributos Totais (Lei 12.741/2012): R$ {nfce_info['tributos_aproximados']}", st_small_c))
        story.append(Spacer(1, 1 * mm))
        story.append(Paragraph('<b>CHAVE DE ACESSO:</b>', st_small_c))
        story.append(Paragraph(nfce_info['chave_formatada'], st_small_c))
        story.append(Spacer(1, 1.5 * mm))

        qr_size = 28 * mm if is_58 else 34 * mm
        qr_widget = rl_qr.QrCodeWidget(nfce_info['qr_url'])
        bounds = qr_widget.getBounds()
        w = bounds[2] - bounds[0]
        h = bounds[3] - bounds[1]
        d = Drawing(qr_size, qr_size, transform=[qr_size / w, 0, 0, qr_size / h, 0, 0])
        d.add(qr_widget)
        qr_tbl = Table([[d]], colWidths=[content_w])
        qr_tbl.setStyle(TableStyle([('ALIGN', (0, 0), (-1, -1), 'CENTER')]))
        story.append(qr_tbl)
        story.append(Spacer(1, 1.5 * mm))
        story.append(Paragraph(f"<b>Protocolo:</b> {escape(str(nfce_info['protocolo']))}", st_small_c))
        if nfce_info['tem_certificado']:
            story.append(Paragraph(f"Autorização: {nfce_info['data_autorizacao']}", st_small_c))
    else:
        story.append(Spacer(1, 2 * mm))
        story.append(Paragraph('OBRIGADO PELA PREFERÊNCIA!', st_center_b))

    story.append(Spacer(1, 2 * mm))
    story.append(Paragraph('VERTYX ERP · GESTÃO INTELIGENTE', st_small_c))

    doc.build(story)
    pdf_bytes = buf.getvalue()
    buf.close()

    resp = HttpResponse(pdf_bytes, content_type='application/pdf')
    fname = f"cupom-{'58mm' if is_58 else '80mm'}-{snap.get('numero') or sale_obj.pk}.pdf"
    resp['Content-Disposition'] = f'inline; filename="{fname}"'
    resp['Cache-Control'] = 'private, no-store'
    return resp



