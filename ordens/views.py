import base64
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST, require_http_methods
from django.utils import timezone
from . import services
from .forms import (
    OrdemForm, GeoForm, FotoForm, AssinaturaForm, ReabrirForm,
    TransicaoStatusForm, ConcluirAtividadeForm, NovaVisitaForm, TermoEquipamentoForm,
)
from .models import (
    OrdemServico, Foto, Conferencia, Assinatura, Status,
    StatusAtividadeTecnica, TermoEquipamentoOS, STATUS_ENCERRADOS_OS,
)
from platform_core.logging_utils import operation_failure


def ordem_permitida(request, pk):
    ordem = get_object_or_404(OrdemServico, pk=pk)
    services.autorizar(request.user, ordem)
    return ordem


def erro(exc):
    return HttpResponseBadRequest('; '.join(exc.messages))


def token_conferencia(conferencia):
    return signing.dumps({'id': conferencia.pk, 'usuario': conferencia.usuario_id, 'ordem': conferencia.ordem_id}, salt='ordens.conferencia')


def ler_token(token, user, ordem):
    payload = signing.loads(token, salt='ordens.conferencia', max_age=1800)
    if payload['usuario'] != user.pk or payload['ordem'] != ordem.pk:
        raise signing.BadSignature()
    return payload['id']


@login_required
def lista(request):
    from django.core.paginator import Paginator
    from operacao.os_workflow import indicadores_custodia_os
    base_qs = services.visiveis(request.user)
    custodia = indicadores_custodia_os(base_qs)
    qs = base_qs
    if request.GET.get('status') in Status.values:
        qs = qs.filter(status=request.GET['status'])
    if request.GET.get('status_atividade') in StatusAtividadeTecnica.values:
        qs = qs.filter(status_atividade=request.GET['status_atividade'])
    if request.GET.get('grupo') == 'abertas':
        qs = qs.filter(status__in=['ABERTA', 'AUTORIZADA', 'AGENDADA'])
    if request.GET.get('grupo') == 'andamento':
        qs = qs.filter(status__in=[
            'EXECUCAO', 'DESLOCAMENTO', 'AG_PECA', 'AG_CLIENTE', 'AG_APROVACAO',
            'EQ_RETIRADO', 'EM_BANCADA', 'AG_DEVOLUCAO', 'ATIVIDADE_CONCLUIDA',
            'EQ_DEVOLVIDO', 'SEM_REPARO', 'AG_ACEITE_UNIDADE',
        ])
    cust = request.GET.get('custodia')
    if cust == 'retirados':
        qs = qs.exclude(status=Status.CANCELADA).filter(Q(equipamento_retirado=True, equipamento_devolvido=False) | Q(status=Status.EQ_RETIRADO))
    elif cust == 'manutencao':
        qs = qs.filter(status__in=[Status.EXECUCAO, Status.EM_BANCADA])
    elif cust == 'bancada':
        qs = qs.exclude(status=Status.CANCELADA).filter(Q(status=Status.EM_BANCADA) | Q(em_manutencao_bancada=True))
    elif cust == 'devolucao':
        qs = qs.exclude(status=Status.CANCELADA).filter(Q(status=Status.AG_DEVOLUCAO) | Q(aguardando_devolucao=True, equipamento_devolvido=False))
    elif cust == 'pecas':
        from operacao.os_workflow import filtrar_os_aguardando_pecas
        qs = filtrar_os_aguardando_pecas(qs)
    if request.GET.get('atrasadas') == '1':
        qs = qs.filter(prazo__lt=timezone.now()).exclude(status__in=['FINALIZADA', 'APROVADA', 'FATURADA', 'CANCELADA'])
    from operacao.field_travel import estado
    deslocamento = estado(request.user)
    page = Paginator(qs, 20).get_page(request.GET.get('page'))
    role = effective_role(request.user) if 'effective_role' in dir() else None
    from platform_core.access import effective_role as _eff_role
    from operacao.technician_access import technician_scope as _tech_scope
    is_gestor = services.gestor(request.user)
    from operacao.technician_access import pode_cadastrar_cliente_em_campo
    can_create_os = is_gestor or (
        _eff_role(request.user) == 'TECNICO'
        and (bool(_tech_scope(request.user)['client_ids']) or pode_cadastrar_cliente_em_campo(request.user))
    )
    return render(request, 'ordens/lista.html', {
        'ordens': page,
        'page_obj': page,
        'deslocamento_ubs': deslocamento,
        'gestor': is_gestor,
        'can_create_os': can_create_os,
        'status_choices': Status.choices,
        'atividade_choices': StatusAtividadeTecnica.choices,
        'custodia': custodia,
    })


def _form_context_extras(user):
    from clientes.models import Unidade
    from equipamentos.models import CategoriaEquipamento, Equipamento
    from gestao.models import Contrato
    from platform_core.access import effective_role

    is_gestor = services.gestor(user)
    if is_gestor:
        unidades = list(Unidade.objects.filter(ativo=True).values('id', 'nome', 'cliente_id', 'tipo'))
        contratos_qs = Contrato.objects.exclude(status__in=['SUSPENSO', 'ENCERRADO']).prefetch_related('unidades')
        equipamentos = list(Equipamento.objects.values('id', 'nome', 'cliente_id', 'unidade_id'))
        can_quick = True
        can_unit = True
    elif effective_role(user) == 'TECNICO':
        from operacao.technician_access import (
            authorized_contract_unit_ids,
            authorized_equipments_queryset,
            authorized_units_queryset,
            technician_scope,
        )
        scope = technician_scope(user)
        unidades = list(authorized_units_queryset(user).values('id', 'nome', 'cliente_id', 'tipo'))
        contratos_qs = Contrato.objects.filter(pk__in=scope['contract_ids']).exclude(
            status__in=['SUSPENSO', 'ENCERRADO']
        ).prefetch_related('unidades')
        equipamentos = list(
            authorized_equipments_queryset(user, include_unlinked=True).values('id', 'nome', 'cliente_id', 'unidade_id')
        )
        has_scope = bool(scope['client_ids'])
        can_quick = has_scope
        can_unit = has_scope
    else:
        unidades, contratos_qs, equipamentos = [], Contrato.objects.none(), []
        can_quick = False
        can_unit = False

    if not is_gestor and effective_role(user) == 'TECNICO':
        contratos = []
        for c in contratos_qs:
            c_allowed = authorized_contract_unit_ids(user, c.pk)
            contratos.append({
                'id': c.pk,
                'numero': c.numero,
                'cliente_id': c.cliente_id,
                'unidades': sorted(c_allowed) if c_allowed is not None else list(c.unidades.values_list('pk', flat=True)),
            })
    else:
        contratos = [
            {'id': c.pk, 'numero': c.numero, 'cliente_id': c.cliente_id, 'unidades': list(c.unidades.values_list('pk', flat=True))}
            for c in contratos_qs
        ]
    return {
        'opcoes_os_json': {'unidades': unidades, 'contratos': contratos, 'equipamentos': equipamentos},
        'can_quick_equipment': can_quick,
        'can_create_unit': can_unit,
        'categorias_equipamento': list(CategoriaEquipamento.objects.all()),
    }


@login_required
@require_http_methods(['GET', 'POST'])
def cliente_basico(request):
    from urllib.parse import urlencode

    from clientes.models import Cliente
    from django.urls import reverse
    from operacao.technician_access import pode_cadastrar_cliente_em_campo, technician_scope
    from platform_core.audit import record_write
    from platform_core.validators import formatted_cnpj
    from .forms import ClienteBasicoOSForm

    if not pode_cadastrar_cliente_em_campo(request.user):
        raise PermissionDenied('Cadastro rápido de cliente indisponível para este técnico.')

    form = ClienteBasicoOSForm(request.POST if request.method == 'POST' else None)
    if request.method == 'POST' and form.is_valid():
        cnpj = form.cleaned_data['cnpj']
        with transaction.atomic():
            existentes = list(Cliente.objects.filter(cpf_cnpj__in={cnpj, formatted_cnpj(cnpj)})[:2])
            if existentes:
                cliente = existentes[0]
                criado = False
            else:
                cliente, criado = Cliente.objects.get_or_create(
                    cpf_cnpj=cnpj, defaults={'nome_fantasia': form.cleaned_data['nome_fantasia']}
                )
            if criado:
                record_write(request, cliente, {})
            elif len(existentes) > 1 or not cliente.ativo or cliente.pk not in technician_scope(request.user)['client_ids']:
                form.add_error('cnpj', 'CNPJ já cadastrado. Solicite à administração a liberação do cliente para o atendimento.')
                return render(request, 'ordens/cliente_basico.html', {'form': form}, status=400)
        return redirect(reverse('ordens:criar') + '?' + urlencode({'cliente': cliente.pk}))

    return render(request, 'ordens/cliente_basico.html', {'form': form}, status=400 if request.method == 'POST' else 200)


@login_required
@require_http_methods(['GET', 'POST'])
def criar(request):
    from contas.models import Tecnico
    from clientes.models import Cliente
    from gestao.models import Contrato
    from operacao.technician_access import (
        authorized_equipments_queryset,
        authorized_units_queryset,
        autorizar_cliente_unidade_tecnico,
        has_disabled_technician_profile,
        resolve_field_technician_profile,
        pode_cadastrar_cliente_em_campo,
        scoped_records,
        technician_scope,
    )
    from platform_core.access import effective_role, require_erp

    require_erp(request.user)
    is_gestor = services.gestor(request.user)
    role = effective_role(request.user)
    if not is_gestor and role != 'TECNICO':
        raise PermissionDenied('Você não tem autorização para abrir Ordem de Serviço.')

    tech_profile = None
    cadastro_basico = not is_gestor and pode_cadastrar_cliente_em_campo(request.user)
    initial = {}
    for key in ('cliente', 'unidade', 'contrato', 'equipamento'):
        val = (request.GET.get(key) or '').strip()
        if val.isdigit():
            initial[key] = int(val)
    if (request.GET.get('created_unidade') or '').isdigit():
        initial['unidade'] = int(request.GET['created_unidade'])
    if (request.GET.get('created_equipamento') or '').isdigit():
        initial['equipamento'] = int(request.GET['created_equipamento'])

    if not is_gestor:
        scope = technician_scope(request.user)
        if has_disabled_technician_profile(request.user) or (not scope['client_ids'] and not cadastro_basico):
            raise PermissionDenied('Técnico sem cliente ou contrato autorizado para abrir OS em campo.')
        tech_profile = resolve_field_technician_profile(request.user, create_if_missing=False)
        if tech_profile:
            initial['tecnico'] = tech_profile.pk
        if request.method == 'POST':
            raw_cid = request.POST.get('cliente')
            if not raw_cid or not str(raw_cid).isdigit():
                raise PermissionDenied('Selecione um cliente autorizado para o técnico.')
            raw_uid = request.POST.get('unidade')
            raw_ctrid = request.POST.get('contrato')
            raw_eqid = request.POST.get('equipamento')
            autorizar_cliente_unidade_tecnico(
                request.user,
                cliente_id=int(raw_cid),
                unidade_id=int(raw_uid) if raw_uid and str(raw_uid).isdigit() else None,
                contrato_id=int(raw_ctrid) if raw_ctrid and str(raw_ctrid).isdigit() else None,
            )
            if raw_eqid and str(raw_eqid).isdigit():
                if not authorized_equipments_queryset(
                    request.user,
                    cliente_id=int(raw_cid),
                    unidade_id=int(raw_uid) if raw_uid and str(raw_uid).isdigit() else None,
                    include_unlinked=True,
                ).filter(pk=int(raw_eqid)).exists():
                    raise PermissionDenied('Equipamento fora do escopo autorizado para este técnico.')

    form = OrdemForm(request.POST or None, initial=initial if request.method == 'GET' else None)
    if not is_gestor:
        form.fields['cliente'].queryset = scoped_records(
            request.user, Cliente.objects.filter(ativo=True), 'cliente'
        )
        form.fields['unidade'].queryset = authorized_units_queryset(request.user)
        form.fields['contrato'].queryset = Contrato.objects.filter(pk__in=scope['contract_ids'])
        form.fields['equipamento'].queryset = authorized_equipments_queryset(
            request.user, include_unlinked=True
        )
        if tech_profile:
            form.fields['tecnico'].queryset = Tecnico.objects.filter(pk=tech_profile.pk)
            form.fields['tecnico'].initial = tech_profile.pk
        else:
            form.fields['tecnico'].queryset = Tecnico.objects.none()
            form.fields['tecnico'].required = False
        form.fields['auxiliares'].queryset = Tecnico.objects.none()

    if request.method == 'POST' and form.is_valid():
        try:
            ordem = services.criar(request.user, form)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            return redirect('ordens:detalhe', pk=ordem.pk)
    from operacao.field_travel import estado

    return render(request, 'ordens/form.html', {
        'form': form, 'titulo': 'Nova Ordem de Serviço', 'cadastro_basico': cadastro_basico,
        'deslocamento_ubs': estado(request.user), **_form_context_extras(request.user),
    })


@login_required
def detalhe(request, pk):
    ordem = ordem_permitida(request, pk)
    from equipamentos.models import Equipamento
    from operacao.forms import NecessidadePecaForm
    from operacao.models import Deposito
    from operacao.os_workflow import historico_cronologico_os
    from platform_core.access import effective_role

    assinaturas = ordem.assinaturas.select_related('conferencia').order_by('-ciclo')
    assinatura = assinaturas.filter(ciclo=ordem.ciclo).first()
    dados = assinatura.conferencia.dados if assinatura else services.snapshot(ordem, ordem.localizacoes.filter(ciclo=ordem.ciclo, evento='FINAL').last())
    is_gestor = services.gestor(request.user)
    eq_disponiveis = []
    if ordem.equipamento_vinculo_pendente or not ordem.equipamento_id:
        if is_gestor:
            eq_disponiveis = list(Equipamento.objects.filter(cliente=ordem.cliente).order_by('nome'))
        else:
            from operacao.technician_access import authorized_equipments_queryset
            eq_disponiveis = list(
                authorized_equipments_queryset(
                    request.user,
                    cliente_id=ordem.cliente_id,
                    unidade_id=ordem.unidade_id,
                    include_unlinked=True,
                ).order_by('nome')
            )

    atendimentos = list(ordem.atendimentos.select_related('tecnico', 'usuario_responsavel').order_by('sequencia'))
    termos_equipamento = list(ordem.termos_equipamento.select_related('usuario_registro', 'tecnico').order_by('emitido_em', 'pk'))
    timeline_cronologica = historico_cronologico_os(ordem)
    necessidades_abertas = list(ordem.necessidades_pecas.select_related('peca', 'deposito', 'compra').order_by('-pk'))
    tem_necessidade_peca_aberta = any(item.resolvida_em is None for item in necessidades_abertas)

    bloqueio_encerramento = ''
    try:
        services.validar_pode_encerrar(ordem)
        pode_encerrar = ordem.status in (Status.EXECUCAO, Status.ATIVIDADE_CONCLUIDA, Status.EQ_DEVOLVIDO, Status.SEM_REPARO)
    except ValidationError as exc:
        pode_encerrar = False
        bloqueio_encerramento = '; '.join(exc.messages)

    role = effective_role(request.user)
    is_gestor = services.gestor(request.user)
    status_permitidos = [
        (code, label)
        for code, label in Status.choices
        if code not in (Status.FINALIZADA, Status.AG_ACEITE_UNIDADE)
        and (is_gestor or code not in (Status.AUTORIZADA, Status.AGENDADA, Status.APROVADA, Status.FATURADA, Status.CANCELADA))
    ]
    transicao_form = TransicaoStatusForm(initial={
        'status_os': ordem.status,
        'condicao_equipamento': ordem.condicao_equipamento or ordem.condicao_final or '',
        'previsao_atendimento': ordem.previsao_atendimento,
        'possui_pendencia_reparo': ordem.possui_pendencia_reparo,
    })
    transicao_form.fields['status_os'].choices = status_permitidos

    visita_form = NovaVisitaForm(initial={'condicao_equipamento': ordem.condicao_equipamento or ordem.condicao_final or ''})
    concluir_form = ConcluirAtividadeForm(initial={
        'condicao_equipamento': ordem.condicao_equipamento or ordem.condicao_final or 'INOPERANTE',
        'possui_pendencia_reparo': True if (ordem.equipamento_retirado or necessidades_abertas) else False,
    })
    depot_default = Deposito.objects.filter(ativo=True).order_by('pk').first()
    necessidade_form = NecessidadePecaForm(initial={'deposito': depot_default.pk} if depot_default else None)

    return render(request, 'ordens/detalhe.html', {
        'ordem': ordem,
        'dados': dados,
        'assinatura': assinatura,
        'assinaturas': assinaturas,
        'gestor': is_gestor,
        'pode_regularizar_vinculo': is_gestor or (role == 'TECNICO' and not (ordem.status in STATUS_ENCERRADOS_OS)),
        'role': role,
        'foto_form': FotoForm(),
        'reabrir_form': ReabrirForm(),
        'equipamentos_regularizacao': eq_disponiveis,
        'atendimentos': atendimentos,
        'termos_equipamento': termos_equipamento,
        'timeline_cronologica': timeline_cronologica,
        'necessidades_abertas': necessidades_abertas,
        'tem_necessidade_peca_aberta': tem_necessidade_peca_aberta,
        'transicao_form': transicao_form,
        'visita_form': visita_form,
        'concluir_form': concluir_form,
        'necessidade_form': necessidade_form,
        'pode_encerrar': pode_encerrar,
        'bloqueio_encerramento': bloqueio_encerramento,
        'pode_conferir_finalizar': pode_encerrar and ordem.status in (Status.EXECUCAO, Status.ATIVIDADE_CONCLUIDA, Status.EQ_DEVOLVIDO, Status.SEM_REPARO),
        'os_encerrada': ordem.status in STATUS_ENCERRADOS_OS,
    })


@login_required
@require_http_methods(['GET', 'POST'])
def editar(request, pk):
    ordem = ordem_permitida(request, pk)
    if ordem.status in ['FINALIZADA', 'APROVADA', 'FATURADA', 'CANCELADA']:
        return HttpResponseBadRequest('Reabra a OS antes de editar.')
    form = OrdemForm(instance=ordem, operacional=not services.gestor(request.user))
    if request.method == 'POST':
        try:
            ordem, form = services.editar(request.user, pk, request.POST)
        except ValidationError as exc:
            return erro(exc)
        if form is None:
            return redirect('ordens:detalhe', pk=pk)
    return render(request, 'ordens/form.html', {'form': form, 'titulo': f'Editar {ordem.numero}', 'ordem': ordem, **_form_context_extras(request.user)})


@login_required
@require_POST
@transaction.atomic
def equipamento_rapido(request):
    """Cadastro rápido inline de equipamento durante a abertura da OS (sem exigir vínculo prévio à UBS)."""
    from clientes.models import Cliente, Unidade
    from equipamentos.models import CategoriaEquipamento, Equipamento
    from operacao.contract_governance import autorizar_cadastro_equipamento

    cliente_id = request.POST.get('cliente_id')
    unidade_id = request.POST.get('unidade_id') or None
    nome = (request.POST.get('nome') or '').strip()
    if not cliente_id or not nome:
        return JsonResponse({'erro': 'Cliente e nome do equipamento são obrigatórios.'}, status=400)

    try:
        autorizar_cadastro_equipamento(request.user, cliente_id=int(cliente_id), unidade_id=int(unidade_id) if unidade_id else None)
    except (PermissionDenied, ValidationError, ValueError) as exc:
        msg = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
        return JsonResponse({'erro': msg or 'Sem permissão para cadastrar equipamento.'}, status=403)

    cliente = get_object_or_404(Cliente, pk=cliente_id)
    unidade = None
    if unidade_id and request.POST.get('vincular_unidade', '1') == '1':
        unidade = get_object_or_404(Unidade, pk=unidade_id, cliente=cliente)

    cat_id = request.POST.get('categoria_id')
    if cat_id:
        categoria = get_object_or_404(CategoriaEquipamento, pk=cat_id)
    else:
        categoria, _ = CategoriaEquipamento.objects.get_or_create(nome='Geral / Assistência Técnica')

    eq = Equipamento.objects.create(
        cliente=cliente,
        unidade=unidade,
        categoria=categoria,
        nome=nome[:150],
        numero_serie=(request.POST.get('numero_serie') or '').strip()[:100],
        patrimonio=(request.POST.get('patrimonio') or '').strip()[:80],
    )
    return JsonResponse({
        'equipamento': {
            'id': eq.pk,
            'nome': eq.nome,
            'cliente_id': eq.cliente_id,
            'unidade_id': eq.unidade_id,
        }
    })


@login_required
@require_POST
def regularizar_vinculo(request, pk):
    """Permite regularizar posteriormente o vínculo Equipamento ↔ UBS/Unidade na OS."""
    try:
        eq_id = request.POST.get('equipamento_id')
        un_id = request.POST.get('unidade_id')
        services.regularizar_vinculo_equipamento_os(
            request.user,
            pk,
            equipamento_id=int(eq_id) if eq_id else None,
            unidade_id=int(un_id) if un_id else None,
            vincular_na_unidade=request.POST.get('vincular_unidade', '1') == '1',
        )
    except (ValidationError, PermissionDenied, ValueError) as exc:
        return erro(exc) if isinstance(exc, ValidationError) else HttpResponseBadRequest(str(exc))
    return redirect('ordens:detalhe', pk=pk)


@login_required
@require_POST
def iniciar(request, pk):
    ordem_permitida(request, pk)
    form = GeoForm(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest(form.errors.as_json())
    try:
        services.iniciar(request.user, pk, form.cleaned_data)
    except ValidationError as exc:
        return erro(exc)
    return redirect('ordens:detalhe', pk=pk)


@login_required
@require_POST
def foto_adicionar(request, pk):
    ordem = ordem_permitida(request, pk)
    form = FotoForm(request.POST, request.FILES)
    if not form.is_valid():
        return render(request, 'ordens/form.html', {'form': form, 'titulo': 'Adicionar foto', 'ordem': ordem}, status=400)
    try:
        services.adicionar_foto(request.user, pk, form.cleaned_data)
    except ValidationError as exc:
        return erro(exc)
    except OSError as exc:
        operation_failure('photo_upload_failed', exc)
        return HttpResponse('Armazenamento indisponível. Tente novamente.', status=503)
    return redirect('ordens:detalhe', pk=pk)


@login_required
def foto(request, pk, foto_id):
    ordem = ordem_permitida(request, pk)
    item = get_object_or_404(Foto, pk=foto_id, ordem=ordem)
    try:
        response = FileResponse(item.arquivo.open('rb'), content_type='image/jpeg')
    except OSError as exc:
        operation_failure('photo_download_failed', exc)
        return HttpResponse('Arquivo indisponível. Tente novamente.', status=503)
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def mostrar_conferencia(request, conferencia, form=None, status=200):
    token = token_conferencia(conferencia)
    form = form or AssinaturaForm(initial={'token': token})
    return render(request, 'ordens/conferencia.html', {'ordem': conferencia.ordem, 'dados': conferencia.dados, 'form': form}, status=status)


@login_required
@require_POST
def preparar(request, pk):
    ordem_permitida(request, pk)
    form = GeoForm(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest(form.errors.as_json())
    try:
        conferencia = services.preparar(request.user, pk, form.cleaned_data)
    except ValidationError as exc:
        return erro(exc)
    return redirect('ordens:conferencia', pk=pk, token=token_conferencia(conferencia))


@login_required
def conferencia(request, pk, token):
    ordem = ordem_permitida(request, pk)
    try:
        cid = ler_token(token, request.user, ordem)
    except signing.BadSignature:
        return HttpResponseBadRequest('Conferência inválida ou expirada. Volte à OS e tente novamente.')
    item = get_object_or_404(Conferencia, pk=cid, ordem=ordem, usuario=request.user)
    if ordem.status not in (Status.EXECUCAO, Status.ATIVIDADE_CONCLUIDA, Status.EQ_DEVOLVIDO, Status.SEM_REPARO) or item.revisao != ordem.revisao or item.ciclo != ordem.ciclo:
        return HttpResponseBadRequest('A OS mudou. Faça uma nova conferência.')
    return mostrar_conferencia(request, item)


@login_required
@require_POST
def finalizar(request, pk):
    ordem = ordem_permitida(request, pk)
    form = AssinaturaForm(request.POST)
    try:
        cid = ler_token(request.POST.get('token', ''), request.user, ordem)
    except (signing.BadSignature, KeyError, TypeError):
        return HttpResponseBadRequest('Conferência inválida ou expirada.')
    item = get_object_or_404(Conferencia, pk=cid, ordem=ordem, usuario=request.user)
    if not form.is_valid():
        return mostrar_conferencia(request, item, form, status=400)
    try:
        services.finalizar(request.user, pk, cid, form.cleaned_data)
    except ValidationError as exc:
        return erro(exc)
    return redirect('ordens:detalhe', pk=pk)


@login_required
@require_POST
def reabrir(request, pk):
    ordem = ordem_permitida(request, pk)
    services.autorizar(request.user, ordem, administrativo=True)
    form = ReabrirForm(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest(form.errors.as_json())
    try:
        services.reabrir(request.user, pk, form.cleaned_data['justificativa'])
    except ValidationError as exc:
        return erro(exc)
    return redirect('ordens:detalhe', pk=pk)


@login_required
def assinatura_imagem(request, pk, assinatura_id):
    ordem = ordem_permitida(request, pk)
    assinatura = get_object_or_404(Assinatura, pk=assinatura_id, ordem=ordem)
    raw_data = assinatura.imagem.split(',', 1)[-1] if ',' in assinatura.imagem else assinatura.imagem
    response = HttpResponse(base64.b64decode(raw_data), content_type='image/png')
    response['Cache-Control'] = 'private, no-store'
    return response


@login_required
def pdf(request, pk, assinatura_id):
    from .reports import gerar_pdf
    from platform_core.uploads import UploadsDisabled, disabled_response
    ordem = ordem_permitida(request, pk)
    assinatura = get_object_or_404(Assinatura.objects.select_related('conferencia'), pk=assinatura_id, ordem=ordem)
    try:
        conteudo = gerar_pdf(assinatura)
    except UploadsDisabled:
        return disabled_response(request, 'O comprovante PDF não está disponível nesta homologação sem armazenamento permanente. A OS e a assinatura permanecem registradas no banco.')
    except (ValidationError, OSError) as exc:
        operation_failure('pdf_generation_failed', exc)
        return HttpResponse('Não foi possível gerar o comprovante: verifique a integridade e a disponibilidade dos arquivos.', status=409)
    response = HttpResponse(conteudo, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{ordem.numero}-v{assinatura.ciclo}.pdf"'
    response['Cache-Control'] = 'private, no-store'
    return response


@login_required
@require_POST
def transicionar(request, pk):
    ordem = ordem_permitida(request, pk)
    form = TransicaoStatusForm(request.POST)
    is_gestor = services.gestor(request.user)
    form.fields['status_os'].choices = [
        (c, l) for c, l in Status.choices
        if c not in (Status.FINALIZADA, Status.AG_ACEITE_UNIDADE)
        and (is_gestor or c not in (Status.AUTORIZADA, Status.AGENDADA, Status.APROVADA, Status.FATURADA, Status.CANCELADA))
    ]
    if not form.is_valid():
        messages.error(request, '; '.join(f'{k}: {", ".join(v)}' for k, v in form.errors.items()))
        return redirect('ordens:detalhe', pk=pk)

    target = form.cleaned_data['status_os']
    if target == Status.EQ_RETIRADO and not ordem.termos_equipamento.filter(tipo='RETIRADA').exists():
        messages.info(request, 'Emita o Termo de Retirada com fotos, acessórios e assinatura da unidade para concluir a retirada.')
        return redirect('ordens:termo_equipamento', pk=pk, tipo='RETIRADA')
    if target == Status.EQ_DEVOLVIDO and not ordem.termos_equipamento.filter(tipo='ENTREGA').exists():
        messages.info(request, 'Emita o Termo de Entrega com assinatura do responsável para concluir a devolução.')
        return redirect('ordens:termo_equipamento', pk=pk, tipo='ENTREGA')

    from operacao.os_workflow import transicionar_status
    try:
        transicionar_status(
            request.user,
            pk,
            target_status=target,
            status_atividade=form.cleaned_data.get('status_atividade') or None,
            condicao_equipamento=form.cleaned_data.get('condicao_equipamento') or None,
            previsao_atendimento=form.cleaned_data.get('previsao_atendimento'),
            possui_pendencia_reparo=form.cleaned_data.get('possui_pendencia_reparo'),
            observacoes=form.cleaned_data['observacoes'],
            exigir_observacao=True,
        )
        messages.success(request, f'Status da {ordem.numero} atualizado com sucesso.')
    except (ValidationError, PermissionDenied) as exc:
        msg = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
        if 'Termo de Retirada' in msg:
            messages.warning(request, msg)
            return redirect('ordens:termo_equipamento', pk=pk, tipo='RETIRADA')
        if 'Termo de Entrega' in msg:
            messages.warning(request, msg)
            return redirect('ordens:termo_equipamento', pk=pk, tipo='ENTREGA')
        messages.error(request, msg)
    return redirect('ordens:detalhe', pk=pk)


@login_required
@require_POST
def nova_visita(request, pk):
    ordem_permitida(request, pk)
    form = NovaVisitaForm(request.POST)
    if not form.is_valid():
        messages.error(request, '; '.join(f'{k}: {", ".join(v)}' for k, v in form.errors.items()))
        return redirect('ordens:detalhe', pk=pk)
    from operacao.os_workflow import iniciar_nova_visita
    try:
        visita = iniciar_nova_visita(
            request.user,
            pk,
            tipo_visita=form.cleaned_data['tipo_visita'],
            condicao_equipamento=form.cleaned_data.get('condicao_equipamento') or '',
            observacoes=form.cleaned_data['observacoes'],
        )
        messages.success(request, f'Atendimento / Visita #{visita.sequencia} iniciada na OS.')
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))
    return redirect('ordens:detalhe', pk=pk)


@login_required
@require_POST
def concluir_atividade(request, pk):
    ordem_permitida(request, pk)
    form = ConcluirAtividadeForm(request.POST)
    if not form.is_valid():
        messages.error(request, '; '.join(f'{k}: {", ".join(v)}' for k, v in form.errors.items()))
        return redirect('ordens:detalhe', pk=pk)
    from operacao.os_workflow import concluir_atividade_tecnica
    try:
        visita = concluir_atividade_tecnica(
            request.user,
            pk,
            condicao_equipamento=form.cleaned_data['condicao_equipamento'],
            status_os_destino=form.cleaned_data['status_os_destino'],
            possui_pendencia_reparo=form.cleaned_data.get('possui_pendencia_reparo', False),
            diagnostico=form.cleaned_data.get('diagnostico', ''),
            servico_executado=form.cleaned_data['servico_executado'],
            pendencias=form.cleaned_data.get('pendencias', ''),
            deslocamento_km=form.cleaned_data.get('deslocamento_km'),
            observacoes=form.cleaned_data['observacoes'],
        )
        messages.success(request, f'Atividade #{visita.sequencia} concluída; a OS permanece aberta em acompanhamento.')
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))
    return redirect('ordens:detalhe', pk=pk)


@login_required
@require_http_methods(['GET', 'POST'])
def termo_equipamento(request, pk, tipo):
    tipo_upper = (tipo or '').upper()
    if tipo_upper not in ('RETIRADA', 'ENTREGA'):
        return HttpResponseBadRequest('Tipo de termo inválido.')
    ordem = ordem_permitida(request, pk)
    if ordem.status in STATUS_ENCERRADOS_OS:
        return HttpResponseBadRequest('OS encerrada não aceita emissão de termos.')

    retirada_ant = ordem.termos_equipamento.filter(tipo='RETIRADA').order_by('-pk').first()
    eq = ordem.equipamento
    initial = {
        'equipamento_nome': eq.nome if eq else 'Equipamento da OS',
        'patrimonio': (retirada_ant.patrimonio if retirada_ant else '') or (eq.patrimonio or eq.codigo_interno if eq else ''),
        'numero_serie': (retirada_ant.numero_serie if retirada_ant else '') or (eq.numero_serie if eq else ''),
        'marca_modelo': (retirada_ant.marca_modelo if retirada_ant else '') or (f'{eq.fabricante} {eq.modelo}'.strip() if eq else ''),
        'acessorios': retirada_ant.acessorios if (tipo_upper == 'ENTREGA' and retirada_ant) else '',
        'condicao_equipamento': ordem.condicao_equipamento or ('INOPERANTE' if tipo_upper == 'RETIRADA' else 'OK'),
        'destino_manutencao': 'Bancada / Laboratório de Manutenção' if tipo_upper == 'RETIRADA' else (str(ordem.unidade) if ordem.unidade else str(ordem.cliente)),
        'responsavel_nome': (ordem.unidade.responsavel_local if ordem.unidade and ordem.unidade.responsavel_local else '') or ordem.cliente.responsavel or '',
        'fotos_selecionadas': [str(f.pk) for f in ordem.fotos.order_by('-pk')[:4]],
    }
    form = TermoEquipamentoForm(request.POST or None, request.FILES or None, ordem=ordem, initial=initial)
    if request.method == 'POST' and form.is_valid():
        from operacao.os_workflow import emitir_termo_equipamento
        try:
            termo = emitir_termo_equipamento(request.user, pk, tipo_upper, form.cleaned_data)
            messages.success(request, f'{termo.get_tipo_display()} ({termo.numero_termo}) emitido com PDF assinado.')
            return redirect('ordens:detalhe', pk=pk)
        except (ValidationError, PermissionDenied) as exc:
            form.add_error(None, '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))

    from operacao.contract_workday import config
    cfg = config(ordem)
    return render(request, 'ordens/termo_form.html', {
        'ordem': ordem,
        'tipo': tipo_upper,
        'titulo': 'Termo de Retirada de Equipamento' if tipo_upper == 'RETIRADA' else 'Termo de Entrega / Devolução de Equipamento',
        'form': form,
        'retirada_anterior': retirada_ant,
        'exigir_tecnico': bool(cfg and cfg.exigir_inicio),
    })


@login_required
def termo_pdf(request, pk, termo_id):
    ordem = ordem_permitida(request, pk)
    termo = get_object_or_404(TermoEquipamentoOS, pk=termo_id, ordem=ordem)
    from operacao.os_workflow import gerar_termo_pdf
    from platform_core.uploads import UploadsDisabled, disabled_response
    try:
        conteudo = gerar_termo_pdf(termo)
    except UploadsDisabled:
        return disabled_response(request, 'Armazenamento indisponível para PDF neste ambiente.')
    except (ValidationError, OSError) as exc:
        operation_failure('termo_pdf_failed', exc)
        return HttpResponse('Não foi possível emitir o PDF do termo; verifique a integridade dos dados.', status=409)
    response = HttpResponse(conteudo, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{termo.numero_termo}.pdf"'
    response['Cache-Control'] = 'private, no-store'
    return response
