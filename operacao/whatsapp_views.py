"""Views multitenant para configuração, caixa de entrada e webhook oficial WhatsApp Cloud API."""
from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST

from clientes.models import Cliente
from ordens.models import OrdemServico
from platform_core.models import OrganizationMembership
from platform_core.modules import require_capability

from .models import Chamado
from .whatsapp_models import ConfiguracaoWhatsApp, WhatsAppConversa, WhatsAppMensagem
from .whatsapp_service import (
    INBOX_ROLES,
    atualizar_atendimento_conversa,
    enviar_mensagem_whatsapp,
    mask_secret,
    obter_ou_criar_conversa,
    processar_webhook_meta,
    salvar_configuracao_whatsapp,
    verificar_conexao_whatsapp,
    verificar_webhook_meta,
)


@login_required
@require_http_methods(['GET', 'POST'])
def configuracao_whatsapp(request):
    require_capability(request.user, 'config_empresa')
    org = request.organization
    cfg = ConfiguracaoWhatsApp.objects.filter(organization=org).first()
    webhook_url = request.build_absolute_uri(reverse('operacao:whatsapp_webhook'))

    if request.method == 'POST':
        action = (request.POST.get('action') or 'salvar').strip()
        try:
            if action == 'verificar':
                cfg = verificar_conexao_whatsapp(request.user)
                if cfg.status_conexao == 'CONECTADO':
                    messages.success(
                        request,
                        f'Número verificado na Meta Cloud API: {cfg.numero_exibicao} ({cfg.nome_exibicao or "OK"}).',
                    )
                else:
                    messages.error(request, f'Falha ao verificar conexão na Meta: {cfg.ultimo_erro}')
            else:
                cfg = salvar_configuracao_whatsapp(
                    request.user,
                    {
                        'ativo': request.POST.get('ativo') == 'on',
                        'waba_id': request.POST.get('waba_id', ''),
                        'phone_number_id': request.POST.get('phone_number_id', ''),
                        'numero_exibicao': request.POST.get('numero_exibicao', ''),
                        'nome_exibicao': request.POST.get('nome_exibicao', ''),
                        'verify_token': request.POST.get('verify_token', ''),
                        'access_token': request.POST.get('access_token', ''),
                        'app_secret': request.POST.get('app_secret', ''),
                    },
                )
                messages.success(request, 'Configuração WhatsApp Cloud API salva com isolamento para esta organização.')
            return redirect('operacao:whatsapp_config')
        except ValidationError as exc:
            messages.error(request, '; '.join(exc.messages))
            cfg = ConfiguracaoWhatsApp.objects.filter(organization=org).first()

    return render(
        request,
        'operacao/whatsapp_config.html',
        {
            'cfg': cfg,
            'webhook_url': webhook_url,
            'token_mask': mask_secret(org, cfg.access_token_cifrado) if cfg else '',
            'app_secret_mask': mask_secret(org, cfg.app_secret_cifrado) if cfg else '',
        },
    )


@login_required
@require_http_methods(['GET'])
def whatsapp_inbox(request):
    require_capability(request.user, 'whatsapp_atendimento')
    org = request.organization
    cfg = ConfiguracaoWhatsApp.objects.filter(organization=org).first()
    conversas = (
        WhatsAppConversa.objects.filter(organization=org)
        .select_related('atribuido_para', 'cliente', 'chamado', 'ordem', 'configuracao')
        .order_by('-ultima_mensagem_em', '-pk')
    )
    status_filter = (request.GET.get('status') or '').strip()
    if status_filter in dict(WhatsAppConversa.STATUS_CHOICES):
        conversas = conversas.filter(status=status_filter)
    busca = (request.GET.get('q') or '').strip()
    if busca:
        conversas = conversas.filter(
            Q(contato_nome__icontains=busca)
            | Q(contato_telefone__icontains=busca)
            | Q(wa_id__icontains=busca)
            | Q(cliente__nome_razao_social__icontains=busca)
        )

    conversas_list = list(conversas[:80])
    selected = None
    raw_cid = (request.GET.get('conversa') or '').strip()
    if raw_cid.isdigit():
        selected = get_object_or_404(
            WhatsAppConversa.objects.select_related('atribuido_para', 'cliente', 'chamado', 'ordem', 'configuracao'),
            pk=int(raw_cid),
            organization=org,
        )
    elif conversas_list:
        selected = conversas_list[0]

    mensagens = []
    if selected is not None:
        if selected.nao_lidas:
            selected.nao_lidas = 0
            selected.save(update_fields=['nao_lidas'])
        mensagens = list(selected.mensagens.select_related('enviada_por').order_by('criado_em', 'pk'))

    team_members = list(
        OrganizationMembership.objects.filter(
            organization=org,
            status='ATIVO',
            user__is_active=True,
            role__in=INBOX_ROLES,
            erp_accesses__erp__code='assistencia',
            erp_accesses__enabled=True,
        )
        .select_related('user')
        .distinct()
        .order_by('user__username')
    )
    clientes = list(Cliente.objects.filter(ativo=True).order_by('nome_razao_social')[:200])
    chamados = list(
        Chamado.objects.exclude(status__in=['CONCLUIDO', 'CANCELADO']).order_by('-pk')[:100]
    )
    ordens = list(
        OrdemServico.objects.exclude(status__in=['CANCELADA']).order_by('-pk')[:100]
    )

    if request.GET.get('format') == 'json' and selected is not None:
        return JsonResponse(
            {
                'conversa_id': selected.pk,
                'status': selected.status,
                'janela_24h_aberta': selected.janela_24h_aberta,
                'mensagens': [
                    {
                        'id': msg.pk,
                        'direcao': msg.direcao,
                        'tipo': msg.tipo,
                        'conteudo': msg.conteudo,
                        'status_entrega': msg.status_entrega,
                        'status_entrega_label': msg.get_status_entrega_display(),
                        'erro_codigo': msg.erro_codigo,
                        'erro_mensagem': msg.erro_mensagem,
                        'anexo_nome': msg.anexo_nome,
                        'anexo_url': reverse('operacao:whatsapp_anexo', args=[msg.pk]) if msg.anexo_arquivo else '',
                        'criado_em': msg.criado_em.isoformat(),
                    }
                    for msg in mensagens
                ],
            }
        )

    return render(
        request,
        'operacao/whatsapp_inbox.html',
        {
            'cfg': cfg,
            'conversas': conversas_list,
            'selected': selected,
            'mensagens': mensagens,
            'team_members': team_members,
            'clientes': clientes,
            'chamados': chamados,
            'ordens': ordens,
            'status_filter': status_filter,
            'busca': busca,
        },
    )


@login_required
@require_POST
def whatsapp_iniciar_conversa(request):
    require_capability(request.user, 'whatsapp_atendimento')
    org = request.organization
    raw_cli = (request.POST.get('cliente_id') or '').strip()
    raw_ch = (request.POST.get('chamado_id') or '').strip()
    raw_os = (request.POST.get('ordem_id') or '').strip()
    cliente = get_object_or_404(Cliente, pk=int(raw_cli)) if raw_cli.isdigit() else None
    chamado = get_object_or_404(Chamado, pk=int(raw_ch)) if raw_ch.isdigit() else None
    ordem = get_object_or_404(OrdemServico, pk=int(raw_os)) if raw_os.isdigit() else None
    template_nome = (request.POST.get('template_nome') or '').strip()
    template_idioma = (request.POST.get('template_idioma') or 'pt_BR').strip()
    raw_params = (request.POST.get('template_parametros') or '').strip()
    params = [p.strip() for p in raw_params.split('|') if p.strip()] if raw_params else []

    try:
        conversa = obter_ou_criar_conversa(
            request.user,
            cliente=cliente,
            wa_id=request.POST.get('wa_id', ''),
            contato_nome=request.POST.get('contato_nome', ''),
            chamado=chamado,
            ordem=ordem,
        )
        if template_nome:
            msg = enviar_mensagem_whatsapp(
                request.user,
                conversa.pk,
                template_nome=template_nome,
                template_idioma=template_idioma,
                template_parametros=params,
            )
            if msg.status_entrega == 'FALHA':
                messages.error(request, f'Falha no envio do template pela Meta: {msg.erro_mensagem}')
            else:
                messages.success(request, f'Conversa iniciada com {conversa}.')
        return redirect(f"{reverse('operacao:whatsapp_inbox')}?conversa={conversa.pk}")
    except ValidationError as exc:
        messages.error(request, '; '.join(exc.messages))
        return redirect('operacao:whatsapp_inbox')


@login_required
@require_POST
def whatsapp_responder(request, pk):
    require_capability(request.user, 'whatsapp_atendimento')
    conversa = get_object_or_404(WhatsAppConversa, pk=pk, organization=request.organization)
    raw_params = (request.POST.get('template_parametros') or '').strip()
    params = [p.strip() for p in raw_params.split('|') if p.strip()] if raw_params else []
    try:
        msg = enviar_mensagem_whatsapp(
            request.user,
            conversa.pk,
            texto=request.POST.get('conteudo', ''),
            template_nome=request.POST.get('template_nome', ''),
            template_idioma=request.POST.get('template_idioma', 'pt_BR'),
            template_parametros=params,
            anexo=request.FILES.get('anexo'),
        )
        if msg.status_entrega == 'FALHA':
            messages.error(request, f'Meta recusou ou falhou na entrega ({msg.erro_codigo}): {msg.erro_mensagem}')
        else:
            messages.success(request, 'Mensagem enviada pela Meta Cloud API.')
    except ValidationError as exc:
        messages.error(request, '; '.join(exc.messages))
    return redirect(f"{reverse('operacao:whatsapp_inbox')}?conversa={conversa.pk}")


@login_required
@require_POST
def whatsapp_vincular(request, pk):
    require_capability(request.user, 'whatsapp_atendimento')
    conversa = get_object_or_404(WhatsAppConversa, pk=pk, organization=request.organization)
    raw_cli = (request.POST.get('cliente_id') or '').strip()
    raw_ch = (request.POST.get('chamado_id') or '').strip()
    raw_os = (request.POST.get('ordem_id') or '').strip()
    cliente = get_object_or_404(Cliente, pk=int(raw_cli)) if raw_cli.isdigit() else None
    chamado = get_object_or_404(Chamado, pk=int(raw_ch)) if raw_ch.isdigit() else None
    ordem = get_object_or_404(OrdemServico, pk=int(raw_os)) if raw_os.isdigit() else None
    try:
        atualizar_atendimento_conversa(
            request.user,
            conversa.pk,
            cliente=cliente,
            chamado=chamado,
            ordem=ordem,
            atualizar_vinculos=True,
        )
        messages.success(request, 'Vínculos da conversa atualizados.')
    except ValidationError as exc:
        messages.error(request, '; '.join(exc.messages))
    return redirect(f"{reverse('operacao:whatsapp_inbox')}?conversa={conversa.pk}")


@login_required
@require_POST
def whatsapp_atribuir(request, pk):
    require_capability(request.user, 'whatsapp_atendimento')
    conversa = get_object_or_404(WhatsAppConversa, pk=pk, organization=request.organization)
    raw_uid = (request.POST.get('atribuido_para_id') or '').strip()
    assignee = None
    if raw_uid.isdigit():
        mem = get_object_or_404(
            OrganizationMembership.objects.select_related('user'),
            organization=request.organization,
            status='ATIVO',
            user_id=int(raw_uid),
        )
        assignee = mem.user
    status = (request.POST.get('status') or '').strip() or None
    try:
        atualizar_atendimento_conversa(
            request.user,
            conversa.pk,
            atribuido_para=assignee,
            status=status,
            atualizar_atribuicao=True,
        )
        messages.success(request, 'Atribuição e status atualizados.')
    except ValidationError as exc:
        messages.error(request, '; '.join(exc.messages))
    return redirect(f"{reverse('operacao:whatsapp_inbox')}?conversa={conversa.pk}")


@login_required
def whatsapp_anexo(request, msg_id):
    require_capability(request.user, 'whatsapp_atendimento')
    msg = get_object_or_404(
        WhatsAppMensagem.objects.select_related('conversa'),
        pk=msg_id,
        organization=request.organization,
    )
    if not msg.anexo_arquivo:
        raise Http404('Mensagem sem anexo armazenado.')
    handle = msg.anexo_arquivo.open('rb')
    response = FileResponse(handle, content_type=msg.anexo_mime or 'application/octet-stream')
    filename = (msg.anexo_nome or 'anexo').replace('"', '').replace('\n', '').replace('\r', '')
    response['Content-Disposition'] = f'inline; filename="{filename}"'
    return response


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def whatsapp_webhook(request):
    if request.method == 'GET':
        challenge = verificar_webhook_meta(
            request.GET.get('hub.mode'),
            request.GET.get('hub.verify_token'),
            request.GET.get('hub.challenge'),
        )
        if challenge is None:
            return HttpResponse('Verify token inválido.', status=403)
        return HttpResponse(challenge, content_type='text/plain', status=200)

    try:
        result = processar_webhook_meta(
            request.body,
            request.headers.get('X-Hub-Signature-256', ''),
        )
    except PermissionDenied:
        return JsonResponse({'erro': 'Assinatura do webhook inválida.'}, status=403)
    except ValidationError as exc:
        return JsonResponse({'erro': '; '.join(exc.messages)}, status=400)
    return JsonResponse({'status': 'ok', **result})
