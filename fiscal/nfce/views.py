"""Private, tenant-scoped local readiness and NFC-e laboratory. No PDV UI edits."""
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError,ObjectDoesNotExist,PermissionDenied
from django.http import Http404,HttpResponseBadRequest,HttpResponseForbidden
from django.shortcuts import render,redirect,get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from platform_core.modules import require_capability
from platform_core.models import ConfiguracaoEmpresa,FilialEmpresa
from platform_core.context import current_organization
from fiscal.views import check_fields
from operacao import models as m
from . import services as s,forms
from . import configuration as preparation


@login_required
@never_cache
def configuracao(request, pk=None):
    import re
    from django.contrib import messages
    from django.utils import timezone
    from platform_core.access import effective_role
    from platform_core.context import tenant_context
    from fiscal.nfse.config_vault import get_nfse_config, save_nfse_config
    from fiscal.motors.nfse_gateway import sincronizar_certificado_nuvem_fiscal
    from .cert_vault import remove_certificate_a1, resolve_certificate_status, store_certificate_a1

    role = effective_role(request.user)
    if not request.user.is_authenticated or (role not in ('ADMIN', 'GESTOR') and not request.user.is_superuser and not request.user.is_staff):
        return HttpResponseForbidden('Configuração fiscal restrita a Administradores e Gestores desta organização.')

    if pk is not None:
        return redirect('operacao:fiscal_configuracao')

    org = current_organization() or getattr(request, 'organization', None)
    if not org and request.user.is_authenticated:
        from platform_core.models import OrganizationMembership
        membership = OrganizationMembership.objects.filter(
            user=request.user, status='ATIVO', organization__status='ATIVA'
        ).select_related('organization').first()
        if membership:
            org = membership.organization

    if not org:
        return redirect('platform_core:home')

    with tenant_context(org):
        empresa, _ = ConfiguracaoEmpresa.objects.get_or_create(organization=org)
        filial = FilialEmpresa.objects.filter(organization=org, ativo=True).first()
        if not filial:
            filial, _ = FilialEmpresa.objects.get_or_create(
                organization=org,
                codigo='MATRIZ',
                defaults={
                    'nome': org.razao_social or org.nome_fantasia or 'Matriz',
                    'cnpj': org.cnpj or '',
                    'ativo': True,
                },
            )

        ret_current = empresa.retencoes_informativas if isinstance(empresa.retencoes_informativas, dict) else {}
        nfce_params = ret_current.get('nfce') or ret_current.get('nfce_config') or {}

        if request.method == 'POST':
            acao = request.POST.get('acao', '').strip()
            if acao == 'remover_certificado':
                remove_certificate_a1(org, empresa)
                messages.info(request, 'Certificado Digital A1 desvinculado com sucesso.')
                return redirect('operacao:fiscal_configuracao')
            if acao == 'sincronizar_a1_nuvem_fiscal':
                try:
                    if 'nfse_motor' in request.POST:
                        save_nfse_config(
                            org,
                            empresa,
                            {
                                'motor': request.POST.get('nfse_motor', 'NFSE_NUVEM_FISCAL'),
                                'ambiente': request.POST.get('nfse_ambiente', 'HOMOLOGACAO'),
                                'municipio_ibge': request.POST.get('nfse_municipio_ibge') or request.POST.get('ibge', ''),
                                'municipio_nome': request.POST.get('municipio', ''),
                                'uf': request.POST.get('uf', ''),
                                'inscricao_municipal': request.POST.get('inscricao_municipal', ''),
                                'codigo_servico_padrao': request.POST.get('nfse_codigo_servico', '01.07.01'),
                                'codigo_tributacao_municipio': request.POST.get('nfse_codigo_tributacao_municipio', ''),
                                'aliquota_iss': request.POST.get('nfse_aliquota_iss', '5.00'),
                                'exigibilidade_iss': request.POST.get('nfse_exigibilidade_iss', '1'),
                                'retencao_iss': request.POST.get('nfse_retencao_iss', '1'),
                                'opcao_simples': request.POST.get('nfse_opcao_simples', '2'),
                                'regime_especial': request.POST.get('nfse_regime_especial', ''),
                                'serie_dps': request.POST.get('nfse_serie_dps', '1'),
                                'proximo_numero_dps': request.POST.get('nfse_proximo_numero_dps', '1'),
                                'natureza_operacao_nfse': request.POST.get('nfse_natureza_operacao', 'Prestação de Serviços'),
                            },
                            secrets_update={
                                'nuvem_fiscal_client_id': request.POST.get('nuvem_fiscal_client_id', ''),
                                'nuvem_fiscal_client_secret': request.POST.get('nuvem_fiscal_client_secret', ''),
                                'focus_nfe_token': request.POST.get('focus_nfe_token', ''),
                            },
                            filial=filial,
                        )
                    sync_ret = sincronizar_certificado_nuvem_fiscal(org, empresa=empresa, filial=filial)
                    messages.success(
                        request,
                        f"✅ Certificado A1 e cadastro fiscal sincronizados com a Nuvem Fiscal ({sync_ret['ambiente']}) às {sync_ret['carimbo']}.",
                    )
                except ValidationError as exc:
                    err_text = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
                    messages.error(request, f'❌ Falha ao sincronizar com Nuvem Fiscal: {err_text}')
                except Exception as exc:
                    messages.error(request, f'❌ Erro na comunicação com Nuvem Fiscal: {exc}')
                return redirect('operacao:fiscal_configuracao')

            csc_id = request.POST.get('csc_id', '').strip()
            csc_token = request.POST.get('csc_token', '').strip()
            ambiente = request.POST.get('ambiente', 'PRODUCAO').strip().upper()
            if ambiente not in ('PRODUCAO', 'HOMOLOGACAO'):
                ambiente = 'PRODUCAO'
            serie = re.sub(r'[^A-Za-z0-9_-]', '', request.POST.get('serie', '1').strip())[:10] or '1'
            try:
                proximo_numero = max(1, int(request.POST.get('proximo_numero', '1')))
            except (ValueError, TypeError):
                proximo_numero = 1

            inscricao_estadual = request.POST.get('inscricao_estadual', '').strip()[:30]
            inscricao_municipal = request.POST.get('inscricao_municipal', '').strip()[:30]
            crt = request.POST.get('crt', '1').strip()[:2] or '1'
            natureza_operacao = (request.POST.get('natureza_operacao', 'Venda a Consumidor Final').strip() or 'Venda a Consumidor Final')[:150]

            logradouro = request.POST.get('logradouro', '').strip()[:200]
            numero_end = request.POST.get('numero', '').strip()[:30]
            bairro = request.POST.get('bairro', '').strip()[:100]
            cep = re.sub(r'\D', '', request.POST.get('cep', '').strip())[:8]
            municipio = request.POST.get('municipio', '').strip()[:100]
            uf = re.sub(r'[^A-Za-z]', '', request.POST.get('uf', '').strip().upper())[:2]
            ibge = re.sub(r'\D', '', request.POST.get('ibge', '').strip())[:7]

            cert_file = request.FILES.get('certificado')
            cert_password = request.POST.get('certificado_senha', '').strip()

            # 1) Se enviou novo .pfx / .p12, valida senha e persiste no Cofre Criptografado
            if cert_file:
                try:
                    pfx_bytes = cert_file.read()
                    saved_cert = store_certificate_a1(
                        org,
                        empresa,
                        pfx_bytes,
                        cert_password,
                        filename=cert_file.name,
                        ambiente=ambiente,
                    )
                    empresa.refresh_from_db()
                    if saved_cert.get('expirado'):
                        messages.warning(request, f"⚠️ Atenção: O certificado enviado expirou em {saved_cert.get('valido_ate')}.")
                    else:
                        messages.success(
                            request,
                            f"✅ Certificado Digital A1 ({saved_cert.get('titular')}) validado e vinculado na nuvem! Válido até {saved_cert.get('valido_ate')}."
                        )
                except ValidationError as exc:
                    err_text = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
                    messages.error(request, f'❌ {err_text}')
                    return redirect('operacao:fiscal_configuracao')

            # 2) Atualiza dados cadastrais e parâmetros NFC-e preservando o certificado vinculado
            try:
                if logradouro or municipio or uf:
                    if logradouro:
                        org.endereco = (f"{logradouro}, {numero_end}".strip(', ') if numero_end else logradouro)[:255]
                    if municipio:
                        org.cidade = municipio[:100]
                    if uf:
                        org.uf = uf[:2]
                    org.save()

                empresa.inscricao_estadual = inscricao_estadual
                empresa.inscricao_municipal = inscricao_municipal
                empresa.crt = crt
                empresa.natureza_operacao = natureza_operacao

                ret = dict(empresa.retencoes_informativas) if isinstance(empresa.retencoes_informativas, dict) else {}
                prev_nfce = ret.get('nfce') if isinstance(ret.get('nfce'), dict) else {}
                existing_cert_dict = prev_nfce.get('certificado') if isinstance(prev_nfce.get('certificado'), dict) else {}

                cfg = {
                    'csc_id': csc_id,
                    'csc_token': csc_token,
                    'ambiente': ambiente,
                    'serie': serie,
                    'proximo_numero': proximo_numero,
                    'natureza_operacao': natureza_operacao,
                    'certificado': existing_cert_dict,
                    'endereco': {
                        'logradouro': logradouro,
                        'numero': numero_end,
                        'bairro': bairro,
                        'cep': cep,
                        'municipio': municipio,
                        'uf': uf,
                        'ibge': ibge,
                    },
                    'atualizado_em': timezone.localtime(timezone.now()).strftime('%d/%m/%Y %H:%M'),
                }
                ret['nfce'] = cfg
                ret['nfce_config'] = dict(cfg)
                empresa.retencoes_informativas = ret
                empresa.save()

                if filial:
                    changed_filial = False
                    if org.endereco and filial.endereco != org.endereco:
                        filial.endereco = org.endereco
                        changed_filial = True
                    if inscricao_estadual and filial.inscricao_estadual != inscricao_estadual:
                        filial.inscricao_estadual = inscricao_estadual
                        changed_filial = True
                    if inscricao_municipal and filial.inscricao_municipal != inscricao_municipal:
                        filial.inscricao_municipal = inscricao_municipal
                        changed_filial = True
                    if changed_filial:
                        filial.save()

                    end_publico = {
                        'logradouro': logradouro,
                        'numero': numero_end,
                        'bairro': bairro,
                        'cep': cep,
                    }
                    perfil = m.PerfilFiscalEstabelecimento.objects.filter(estabelecimento=filial).first()
                    if perfil:
                        if len(ibge) == 7:
                            perfil.municipio_ibge = ibge
                        if len(uf) == 2:
                            perfil.uf = uf
                        perfil.endereco_estruturado = end_publico
                        perfil._service_write = True
                        perfil.save()
                    elif len(ibge) == 7 and len(uf) == 2:
                        p_new = m.PerfilFiscalEstabelecimento(
                            estabelecimento=filial,
                            municipio_ibge=ibge,
                            uf=uf,
                            endereco_estruturado=end_publico,
                        )
                        p_new._service_write = True
                        p_new.save()

                    s_obj = m.SerieFiscal.objects.filter(
                        estabelecimento=filial,
                        tipo='NFCE',
                        ambiente=ambiente,
                        serie=serie,
                    ).first()
                    if s_obj is None:
                        s_obj = m.SerieFiscal(
                            estabelecimento=filial,
                            tipo='NFCE',
                            ambiente=ambiente,
                            serie=serie,
                            proximo_numero=proximo_numero,
                        )
                        s_obj._service_write = True
                        s_obj.save()
                    elif s_obj.proximo_numero != proximo_numero:
                        s_obj.proximo_numero = proximo_numero
                        s_obj._service_write = True
                        s_obj.save()

                if 'nfse_motor' in request.POST:
                    save_nfse_config(
                        org,
                        empresa,
                        {
                            'motor': request.POST.get('nfse_motor', 'NFSE_ADN'),
                            'ambiente': request.POST.get('nfse_ambiente', 'HOMOLOGACAO'),
                            'municipio_ibge': request.POST.get('nfse_municipio_ibge') or ibge,
                            'municipio_nome': municipio,
                            'uf': uf,
                            'inscricao_municipal': inscricao_municipal,
                            'codigo_servico_padrao': request.POST.get('nfse_codigo_servico', '01.07.01'),
                            'codigo_tributacao_municipio': request.POST.get('nfse_codigo_tributacao_municipio', ''),
                            'aliquota_iss': request.POST.get('nfse_aliquota_iss', '5.00'),
                            'exigibilidade_iss': request.POST.get('nfse_exigibilidade_iss', '1'),
                            'retencao_iss': request.POST.get('nfse_retencao_iss', '1'),
                            'opcao_simples': request.POST.get('nfse_opcao_simples', '2'),
                            'regime_especial': request.POST.get('nfse_regime_especial', ''),
                            'serie_dps': request.POST.get('nfse_serie_dps', '1'),
                            'proximo_numero_dps': request.POST.get('nfse_proximo_numero_dps', '1'),
                            'natureza_operacao_nfse': request.POST.get('nfse_natureza_operacao', 'Prestação de Serviços'),
                        },
                        secrets_update={
                            'nuvem_fiscal_client_id': request.POST.get('nuvem_fiscal_client_id', ''),
                            'nuvem_fiscal_client_secret': request.POST.get('nuvem_fiscal_client_secret', ''),
                            'focus_nfe_token': request.POST.get('focus_nfe_token', ''),
                            'limpar_credenciais_gateway': request.POST.get('limpar_credenciais_nfse') == '1',
                        },
                        filial=filial,
                    )
            except ValidationError as exc:
                err_text = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
                messages.error(request, f'Verifique os campos fiscais informados: {err_text}')
                return redirect('operacao:fiscal_configuracao')

            if not cert_file:
                messages.success(request, '✅ Configurações fiscais e Token CSC da NFC-e salvos com sucesso!')
            return redirect('operacao:fiscal_configuracao')

        # Dados consolidados para o formulário (GET)
        csc_id = nfce_params.get('csc_id') or ''
        csc_token = nfce_params.get('csc_token') or ''
        ambiente = nfce_params.get('ambiente') or 'PRODUCAO'
        serie = nfce_params.get('serie') or '1'
        proximo_numero = nfce_params.get('proximo_numero') or 1
        ie = empresa.inscricao_estadual or ''
        im = empresa.inscricao_municipal or ''
        crt = empresa.crt or '1'
        natureza_operacao = empresa.natureza_operacao or 'Venda a Consumidor Final'

        cert_info = resolve_certificate_status(org, empresa=empresa)

        end_info = nfce_params.get('endereco', {}) if isinstance(nfce_params.get('endereco'), dict) else {}
        perfil = m.PerfilFiscalEstabelecimento.objects.filter(estabelecimento=filial).first() if filial else None
        perfil_end = (getattr(perfil, 'endereco_estruturado', {}) or {}) if perfil else {}

        logradouro = end_info.get('logradouro') or perfil_end.get('logradouro') or (org.endereco or '')
        numero_end = end_info.get('numero') or perfil_end.get('numero') or ''
        bairro = end_info.get('bairro') or perfil_end.get('bairro') or ''
        cep = end_info.get('cep') or perfil_end.get('cep') or ''
        municipio = end_info.get('municipio') or (org.cidade or '')
        uf = end_info.get('uf') or (getattr(perfil, 'uf', '') if perfil else '') or (org.uf or '')
        ibge = end_info.get('ibge') or (getattr(perfil, 'municipio_ibge', '') if perfil else '')
        nfse_cfg = get_nfse_config(org, empresa=empresa, filial=filial)

        return render(request, 'fiscal/nfce/configuration.html', {
            'config': None,
            'org': org,
            'empresa': empresa,
            'filial': filial,
            'csc_id': csc_id,
            'csc_token': csc_token,
            'ambiente': ambiente,
            'serie': serie,
            'proximo_numero': proximo_numero,
            'inscricao_estadual': ie,
            'inscricao_municipal': im,
            'crt': crt,
            'natureza_operacao': natureza_operacao,
            'cert_info': cert_info,
            'logradouro': logradouro,
            'numero': numero_end,
            'bairro': bairro,
            'cep': cep,
            'municipio': municipio,
            'uf': uf,
            'ibge': ibge,
            'nfse_cfg': nfse_cfg,
        })


@login_required
@never_cache
def home(request):
    require_capability(request.user,'fiscal_consultar')
    org=current_organization();company=ConfiguracaoEmpresa.objects.first()
    state=[('CNPJ da organização',bool(org.cnpj)),('Razão social',bool(org.razao_social)),('Estabelecimento fiscal',FilialEmpresa.objects.exists()),('CRT',bool(company and company.crt)),('Regime tributário',bool(company and company.regime_tributario)),('Perfil de estabelecimento/SE',m.PerfilFiscalEstabelecimento.objects.filter(uf='SE').exists()),('Série NFC-e homologação',m.SerieFiscal.objects.filter(tipo='NFCE',ambiente='HOMOLOGACAO').exists()),('Configuração NFC-e homologação',m.ConfiguracaoNFCe.objects.exists())]
    proposals=m.ConfiguracaoFiscal.objects.filter(tipo='NFCE',ambiente='HOMOLOGACAO').exclude(proposta_documental={}).select_related('estabelecimento')
    return render(request,'fiscal/nfce/home.html',{'readiness':state,'proposals':proposals,'cadastros':forms.CADASTROS,'local_enabled':getattr(settings,'FISCAL_NFCE_LOCAL_ENABLED',False),
        'docs':m.DocumentoFiscal.objects.filter(tipo='NFCE',ambiente='HOMOLOGACAO',configuracao_fiscal__motor='NFCE_SVRS_HOM').order_by('-pk')})


@login_required
@never_cache
def cadastro(request,kind):
    if kind not in forms.CADASTROS:raise Http404()
    model,formclass=forms.CADASTROS[kind]
    require_capability(request.user,'fiscal_gerenciar_credenciais' if kind in ('referencia','vinculo') else 'fiscal_configurar')
    form=formclass(request.POST if request.method=='POST' else None)
    if request.method=='POST':
        try:
            check_fields(request,form.fields)
            if form.is_valid():
                values=dict(form.cleaned_data)
                if kind=='referencia':values['referencia']='cofre://'+str(values.pop('identificador'))
                s.cadastrar_local(request.user,model,**values)
                return redirect('operacao:nfce_home')
        except ValidationError as exc:form.add_error(None,exc)
    return render(request,'fiscal/nfce/form.html',{'form':form,'titulo':'Laboratório NFC-e: '+kind})


@login_required
@never_cache
def preparar(request):
    require_capability(request.user,'fiscal_emitir');form=forms.PrepararForm(request.POST if request.method=='POST' else None)
    if request.method=='POST':
        try:
            check_fields(request,form.fields)
            if form.is_valid():
                d=form.cleaned_data;doc=s.preparar(request.user,d['venda'].pk,d['configuracao'].pk,d['serie'].pk,d['credencial'].pk,d['regra'].pk)
                return redirect('operacao:nfce_detalhe',pk=doc.pk)
        except (ValidationError,ObjectDoesNotExist) as exc:
            form.add_error(None,exc if isinstance(exc,ValidationError) else 'Dados não pertencem à organização selecionada.')
    return render(request,'fiscal/nfce/form.html',{'form':form,'titulo':'Preparar NFC-e de venda finalizada'})


@login_required
@never_cache
def detalhe(request,pk):
    require_capability(request.user,'fiscal_consultar')
    doc=get_object_or_404(m.DocumentoFiscal,pk=pk,tipo='NFCE',ambiente='HOMOLOGACAO',configuracao_fiscal__motor='NFCE_SVRS_HOM')
    from .workflow import estado
    last=doc.solicitacoes_fiscais.order_by('-pk').first()
    return render(request,'fiscal/nfce/detail.html',{'doc':doc,'estado_operacional':estado(doc,last),'retorno_fiscal':s.resumo_retorno(request.user,last.pk) if last else None,'emitir_form':forms.SolicitarForm(),'cancelar_form':forms.CancelarForm(),
        'requests':doc.solicitacoes_fiscais.all(),'eventos':doc.eventos_fiscais.all(),'arquivos':m.Documento.objects.filter(fiscal=doc)})


@login_required
@never_cache
@require_POST
def solicitar(request,pk,operation):
    if operation not in ('EMITIR','CANCELAR'):raise Http404()
    require_capability(request.user,'fiscal_cancelar' if operation=='CANCELAR' else 'fiscal_emitir')
    doc=get_object_or_404(m.DocumentoFiscal,pk=pk,tipo='NFCE',ambiente='HOMOLOGACAO',configuracao_fiscal__motor='NFCE_SVRS_HOM')
    form=(forms.CancelarForm if operation=='CANCELAR' else forms.SolicitarForm)(request.POST)
    try:
        check_fields(request,form.fields)
        if not form.is_valid():return HttpResponseBadRequest('Solicitação inválida.')
        req=s.solicitar(request.user,doc.pk,form.cleaned_data['request_id'],operation,form.cleaned_data.get('motivo',''));s.processar(request.user,req.pk)
    except ValidationError as exc:return HttpResponseBadRequest('; '.join(exc.messages))
    return redirect('operacao:nfce_detalhe',pk=doc.pk)


@login_required
@never_cache
@require_POST
def reconciliar(request,pk):
    req=get_object_or_404(m.SolicitacaoFiscal,pk=pk,documento__ambiente='HOMOLOGACAO',documento__tipo='NFCE')
    require_capability(request.user,'fiscal_cancelar' if req.operacao=='CANCELAR' else 'fiscal_emitir')
    try:check_fields(request,[]);s.processar(request.user,req.pk)
    except ValidationError as exc:return HttpResponseBadRequest('; '.join(exc.messages))
    return redirect('operacao:nfce_detalhe',pk=req.documento_id)


@login_required
@never_cache
@require_POST
def danfe(request,pk):
    require_capability(request.user,'fiscal_consultar')
    get_object_or_404(m.DocumentoFiscal,pk=pk,tipo='NFCE',ambiente='HOMOLOGACAO',configuracao_fiscal__motor='NFCE_SVRS_HOM')
    from .danfe import gerar
    try:check_fields(request,[]);file=gerar(request.user,pk)
    except ValidationError as exc:return HttpResponseBadRequest('; '.join(exc.messages))
    return redirect('operacao:documento_arquivo',pk=file.pk)
