from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.views import generic
from contas.permissions import PerfilRequeridoMixin
from django.db import transaction
from platform_core.audit import previous_values, record_write

from clientes.models import Unidade
from .forms import EquipamentoForm, CategoriaForm
from .models import CategoriaEquipamento, Equipamento


class EquipamentoListView(LoginRequiredMixin, generic.ListView):
    model = Equipamento
    template_name = "equipamentos/equipamento_list.html"
    context_object_name = "equipamentos"
    paginate_by = 20

    def dispatch(self, request, *args, **kwargs):
        from django.core.exceptions import PermissionDenied
        from operacao.contract_governance import is_contracting_role
        from platform_core.access import effective_role
        if is_contracting_role(request.user) or effective_role(request.user) == 'CLIENTE':
            raise PermissionDenied('Use o Portal Contratual para consultar os equipamentos autorizados.')
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        qs = Equipamento.objects.select_related("cliente", "unidade", "categoria")
        from operacao.technician_access import scoped_records
        qs = scoped_records(self.request.user, qs, 'equipamento')
        busca = self.request.GET.get("q")
        if busca:
            qs = qs.filter(nome__icontains=busca) | qs.filter(codigo_interno__icontains=busca) | qs.filter(
                numero_serie__icontains=busca
            )
        cliente_id = self.request.GET.get("cliente")
        if cliente_id:
            qs = qs.filter(cliente_id=cliente_id)
        categoria_id = self.request.GET.get("categoria")
        if categoria_id:
            qs = qs.filter(categoria_id=categoria_id)
        situacao = self.request.GET.get("situacao")
        if situacao:
            qs = qs.filter(situacao_operacional=situacao)
        return qs.order_by("nome")

    def get_context_data(self, **kwargs):
        from platform_core.access import effective_role
        ctx = super().get_context_data(**kwargs)
        ctx["categorias"] = CategoriaEquipamento.objects.all()
        role = effective_role(self.request.user)
        ctx["can_create_equipamento"] = role in ("ADMIN", "GESTOR", "GERENTE_ASSISTENCIA", "TECNICO")
        if role == "TECNICO":
            from operacao.technician_access import technician_scope
            ctx["can_create_equipamento"] = bool(technician_scope(self.request.user)["client_ids"])
        return ctx


class EquipamentoDetailView(LoginRequiredMixin, generic.DetailView):
    model = Equipamento
    template_name = "equipamentos/equipamento_detail.html"
    context_object_name = "equipamento"

    def dispatch(self, request, *args, **kwargs):
        from django.core.exceptions import PermissionDenied
        from operacao.contract_governance import is_contracting_role
        from platform_core.access import effective_role
        if is_contracting_role(request.user) or effective_role(request.user) == 'CLIENTE':
            raise PermissionDenied('Use o Portal Contratual para consultar os equipamentos autorizados.')
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        from operacao.technician_access import scoped_records
        return scoped_records(self.request.user, super().get_queryset(), 'equipamento')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        from operacao.history import related, equipment_timeline
        ctx.update(related(self.request.user, self.object.cliente, self.object))
        ctx['timeline'] = equipment_timeline(self.request.user, self.object)
        return ctx


class EquipamentoCreateView(LoginRequiredMixin, PerfilRequeridoMixin, generic.CreateView):
    perfis_permitidos = ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'TECNICO')
    model = Equipamento
    form_class = EquipamentoForm
    template_name = "equipamentos/equipamento_form.html"

    def dispatch(self, request, *args, **kwargs):
        from django.core.exceptions import PermissionDenied
        from platform_core.access import effective_role
        if request.user.is_authenticated and effective_role(request.user) == 'TECNICO':
            from operacao.technician_access import autorizar_cliente_unidade_tecnico, technician_scope
            scope = technician_scope(request.user)
            if not scope['client_ids']:
                raise PermissionDenied('Técnico sem cliente ou contrato autorizado para cadastrar equipamento.')
            cid = request.POST.get('cliente') if request.method == 'POST' else request.GET.get('cliente')
            uid = request.POST.get('unidade') if request.method == 'POST' else request.GET.get('unidade')
            if request.method == 'POST' and (not cid or not str(cid).isdigit()):
                raise PermissionDenied('Selecione um cliente autorizado para o técnico.')
            if cid:
                if not str(cid).isdigit():
                    raise PermissionDenied('Cliente inválido.')
                if uid and not str(uid).isdigit():
                    raise PermissionDenied('Unidade inválida.')
                autorizar_cliente_unidade_tecnico(
                    request.user,
                    cliente_id=int(cid),
                    unidade_id=int(uid) if uid else None,
                )
        return super().dispatch(request, *args, **kwargs)

    def get_initial(self):
        initial = super().get_initial()
        for param, key in [('cliente', 'cliente'), ('unidade', 'unidade'), ('codigo', 'codigo_interno'), ('codigo_interno', 'codigo_interno')]:
            val = (self.request.GET.get(param) or '').strip()
            if val:
                initial[key] = val
        return initial

    def get_form(self, form_class=None):
        from platform_core.access import effective_role
        form = super().get_form(form_class)
        if effective_role(self.request.user) == 'TECNICO':
            from operacao.technician_access import authorized_units_queryset, scoped_records
            form.fields['cliente'].queryset = scoped_records(
                self.request.user, form.fields['cliente'].queryset.filter(ativo=True), 'cliente'
            )
            cid = self.request.POST.get('cliente') or self.request.GET.get('cliente') or getattr(form.initial.get('cliente'), 'pk', form.initial.get('cliente'))
            if cid and str(cid).isdigit():
                form.fields['unidade'].queryset = authorized_units_queryset(self.request.user, cliente_id=int(cid))
            else:
                form.fields['unidade'].queryset = Unidade.objects.none()
        return form

    @transaction.atomic
    def form_valid(self, form):
        from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
        from django.utils.http import url_has_allowed_host_and_scheme
        from operacao.contract_governance import autorizar_cadastro_equipamento
        from platform_core.access import effective_role

        cliente_obj = form.cleaned_data.get('cliente')
        unidade_obj = form.cleaned_data.get('unidade')
        if effective_role(self.request.user) == 'TECNICO':
            autorizar_cadastro_equipamento(
                self.request.user,
                cliente_id=cliente_obj.pk if cliente_obj else None,
                unidade_id=unidade_obj.pk if unidade_obj else None,
            )
        self.object = form.save(commit=False)
        self.object.save()
        self.object.gerar_qr_code(base_url=self.request.build_absolute_uri("/").rstrip("/"))
        self.object.save()
        messages.success(self.request, "Equipamento cadastrado com sucesso.")
        record_write(self.request, self.object, {})
        next_url = (self.request.POST.get('next') or self.request.GET.get('next') or '').strip()
        if next_url and next_url.startswith('/') and url_has_allowed_host_and_scheme(next_url, allowed_hosts={self.request.get_host()}):
            parsed = urlparse(next_url)
            params = dict(parse_qsl(parsed.query))
            params['cliente'] = str(self.object.cliente_id)
            if self.object.unidade_id:
                params['created_unidade'] = str(self.object.unidade_id)
            params['created_equipamento'] = str(self.object.pk)
            return redirect(urlunparse(parsed._replace(query=urlencode(params))))
        return redirect("equipamentos:equipamento_detail", pk=self.object.pk)


class EquipamentoUpdateView(LoginRequiredMixin, PerfilRequeridoMixin, generic.UpdateView):
    perfis_permitidos = ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA')
    model = Equipamento
    form_class = EquipamentoForm
    template_name = "equipamentos/equipamento_form.html"

    @transaction.atomic
    def form_valid(self, form):
        previous = previous_values(form)
        response = super().form_valid(form)
        record_write(self.request, self.object, previous)
        return response

    def get_success_url(self):
        messages.success(self.request, "Equipamento atualizado com sucesso.")
        return reverse_lazy("equipamentos:equipamento_detail", kwargs={"pk": self.object.pk})


class EquipamentoQrRedirectView(EquipamentoDetailView):
    """
    Destino do QR Code impresso na etiqueta. Exige login: quem escanear
    sem ter conta/permissão no sistema não acessa a ficha.
    """

    model = Equipamento
    slug_field = "codigo_publico"
    slug_url_kwarg = "codigo_publico"
    template_name = "equipamentos/equipamento_detail.html"
    context_object_name = "equipamento"

    def dispatch(self, request, *args, **kwargs):
        return generic.DetailView.dispatch(self, request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        from django.http import Http404
        from platform_core.access import effective_role
        from operacao.contract_governance import is_contracting_role
        if is_contracting_role(request.user):
            return redirect('operacao:contrato_equipamentos')
        if effective_role(request.user) == 'CLIENTE':
            from operacao.permissions import portal_clients
            row = get_object_or_404(Equipamento.objects.filter(cliente_id__in=portal_clients(request.user)), codigo_publico=kwargs['codigo_publico'])
            return redirect('operacao:portal_equipamento', codigo_publico=row.codigo_publico)
        try:
            return super().get(request, *args, **kwargs)
        except Http404:
            role = effective_role(request.user)
            can_create = role in ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'TECNICO')
            if role == 'TECNICO':
                from operacao.technician_access import technician_scope
                can_create = bool(technician_scope(request.user)['client_ids'])
            return render(
                request,
                'equipamentos/qr_nao_encontrado.html',
                {'codigo_publico': kwargs['codigo_publico'], 'can_create': can_create},
                status=404,
            )

@login_required
def etiqueta(request, pk):
    from platform_core.access import require_erp
    require_erp(request.user, roles=['ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'TECNICO', 'ESTOQUE'])
    row = get_object_or_404(Equipamento, pk=pk)
    return render(request, 'equipamentos/etiqueta.html', {'equipamento': row})


@login_required
def unidades_por_cliente(request):
    """Endpoint simples usado via HTMX para popular o combo de unidades."""
    from django.core.exceptions import PermissionDenied
    from operacao.contract_governance import is_contracting_role
    from platform_core.access import effective_role
    if is_contracting_role(request.user) or effective_role(request.user) == 'CLIENTE':
        raise PermissionDenied('Acesso restrito aos colaboradores internos da operação.')
    cliente_id = request.GET.get("cliente")
    if cliente_id and cliente_id.isdigit():
        if effective_role(request.user) == 'TECNICO':
            from operacao.technician_access import authorized_units_queryset
            unidades = authorized_units_queryset(request.user, cliente_id=int(cliente_id))
        else:
            unidades = Unidade.objects.filter(cliente_id=cliente_id, ativo=True)
    else:
        unidades = []
    return JsonResponse(
        {"unidades": [{"id": u.id, "nome": u.nome} for u in unidades]}
    )


class CategoriaCreateView(LoginRequiredMixin, PerfilRequeridoMixin, generic.CreateView):
    perfis_permitidos = ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA')
    model = CategoriaEquipamento
    form_class = CategoriaForm
    template_name = 'ordens/form.html'
    extra_context = {'titulo': 'Nova categoria de equipamento'}
    success_url = reverse_lazy('equipamentos:equipamento_list')

    @transaction.atomic
    def form_valid(self, form):
        previous = previous_values(form)
        response = super().form_valid(form)
        record_write(self.request, self.object, previous)
        return response


class CategoriaUpdateView(LoginRequiredMixin, PerfilRequeridoMixin, generic.UpdateView):
    perfis_permitidos = ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA')
    model = CategoriaEquipamento
    form_class = CategoriaForm
    template_name = 'ordens/form.html'
    success_url = reverse_lazy('equipamentos:equipamento_list')
    extra_context = {'titulo': 'Editar categoria de equipamento'}

    @transaction.atomic
    def form_valid(self, form):
        previous = previous_values(form)
        response = super().form_valid(form)
        record_write(self.request, self.object, previous)
        return response
