from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.views import generic
from contas.permissions import PerfilRequeridoMixin
from django.db import transaction
from platform_core.audit import previous_values, record_write

from .forms import ClienteForm, ContatoFormSet, UnidadeForm
from .models import Cliente, Unidade


class ClienteListView(LoginRequiredMixin, generic.ListView):
    model = Cliente
    template_name = "clientes/cliente_list.html"
    context_object_name = "clientes"
    paginate_by = 20

    def dispatch(self, request, *args, **kwargs):
        from django.core.exceptions import PermissionDenied
        from operacao.contract_governance import is_contracting_role
        from platform_core.access import effective_role
        if is_contracting_role(request.user) or effective_role(request.user) == 'CLIENTE':
            raise PermissionDenied('Use o Portal Contratual para visualizar suas unidades autorizadas.')
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        qs = Cliente.objects.all()
        from operacao.technician_access import scoped_records
        qs = scoped_records(self.request.user, qs, 'cliente')
        busca = self.request.GET.get("q")
        if busca:
            qs = qs.filter(nome_razao_social__icontains=busca) | qs.filter(nome_fantasia__icontains=busca) | qs.filter(cpf_cnpj__icontains=busca)
        situacao = self.request.GET.get("situacao")
        if situacao == "ativos":
            qs = qs.filter(ativo=True)
        elif situacao == "inativos":
            qs = qs.filter(ativo=False)
        return qs


class ClienteDetailView(LoginRequiredMixin, generic.DetailView):
    model = Cliente
    template_name = "clientes/cliente_detail.html"
    context_object_name = "cliente"

    def dispatch(self, request, *args, **kwargs):
        from django.core.exceptions import PermissionDenied
        from operacao.contract_governance import is_contracting_role
        from platform_core.access import effective_role
        if is_contracting_role(request.user) or effective_role(request.user) == 'CLIENTE':
            raise PermissionDenied('Use o Portal Contratual para visualizar suas unidades autorizadas.')
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        from operacao.technician_access import scoped_records
        return scoped_records(self.request.user, super().get_queryset(), 'cliente')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["unidades"] = self.object.unidades.all()
        ctx["contatos"] = self.object.contatos.all()
        ctx["equipamentos"] = self.object.equipamentos.all() if hasattr(self.object, "equipamentos") else []
        role = getattr(getattr(self.request, 'membership', None), 'role', '')
        ctx['is_admin_or_gestor'] = role in ('ADMIN', 'GESTOR')
        ctx['can_create_unidade'] = ctx['is_admin_or_gestor']
        ctx['can_create_equipamento'] = role in ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA')
        if role == 'TECNICO':
            from operacao.technician_access import scoped_records, technician_scope
            ctx['unidades'] = scoped_records(self.request.user, self.object.unidades.all(), 'unidade')
            ctx['equipamentos'] = scoped_records(self.request.user, self.object.equipamentos.all(), 'equipamento')
            ctx['contatos'] = []
            in_scope = self.object.pk in technician_scope(self.request.user)['client_ids']
            ctx['can_create_unidade'] = in_scope
            ctx['can_create_equipamento'] = in_scope
        from operacao.history import related
        ctx.update(related(self.request.user, self.object))
        return ctx


class ClienteCreateView(LoginRequiredMixin, PerfilRequeridoMixin, generic.CreateView):
    perfis_permitidos = ('ADMIN', 'GESTOR','PDV','VENDEDOR')
    model = Cliente
    form_class = ClienteForm
    template_name = "clientes/cliente_form.html"

    def dispatch(self, request, *args, **kwargs):
        from operacao.seller_access import is_seller
        from platform_core.modules import require_capability
        if request.user.is_authenticated and is_seller(request.user):
            require_capability(request.user, 'pdv_cliente_cadastrar')
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs=super().get_form_kwargs();kwargs['user']=self.request.user;return kwargs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        if self.request.POST:
            ctx["contato_formset"] = ContatoFormSet(self.request.POST, instance=ctx['form'].instance)
        else:
            ctx["contato_formset"] = ContatoFormSet(instance=ctx['form'].instance)
        return ctx

    @transaction.atomic
    def form_valid(self, form):
        ctx = self.get_context_data(form=form)
        contato_formset = ctx["contato_formset"]
        if contato_formset.is_valid():
            previous = previous_values(form)
            self.object = form.save()
            contato_formset.instance = self.object
            contato_formset.save()
            record_write(self.request, self.object, previous)
            messages.success(self.request, "Cliente cadastrado com sucesso.")
            from operacao.seller_access import is_seller
            if is_seller(self.request.user):
                return redirect("operacao:pdv_home")
            return redirect("clientes:cliente_detail", pk=self.object.pk)
        return self.render_to_response(self.get_context_data(form=form))


class ClienteUpdateView(LoginRequiredMixin, PerfilRequeridoMixin, generic.UpdateView):
    perfis_permitidos = ('ADMIN', 'GESTOR')
    model = Cliente
    form_class = ClienteForm
    template_name = "clientes/cliente_form.html"

    def get_form_kwargs(self):
        kwargs=super().get_form_kwargs();kwargs['user']=self.request.user;return kwargs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        if self.request.POST:
            ctx["contato_formset"] = ContatoFormSet(self.request.POST, instance=self.object)
        else:
            ctx["contato_formset"] = ContatoFormSet(instance=self.object)
        return ctx

    @transaction.atomic
    def form_valid(self, form):
        ctx = self.get_context_data()
        contato_formset = ctx["contato_formset"]
        if contato_formset.is_valid():
            previous = previous_values(form)
            self.object = form.save()
            contato_formset.instance = self.object
            contato_formset.save()
            record_write(self.request, self.object, previous)
            messages.success(self.request, "Cliente atualizado com sucesso.")
            return redirect("clientes:cliente_detail", pk=self.object.pk)
        return self.render_to_response(self.get_context_data(form=form))


class UnidadeCreateView(LoginRequiredMixin, PerfilRequeridoMixin, generic.CreateView):
    perfis_permitidos = ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'TECNICO')
    model = Unidade
    form_class = UnidadeForm
    template_name = "clientes/unidade_form.html"

    def dispatch(self, request, *args, **kwargs):
        from django.core.exceptions import PermissionDenied
        from platform_core.access import effective_role
        if request.user.is_authenticated and effective_role(request.user) == 'TECNICO':
            from operacao.technician_access import autorizar_cliente_unidade_tecnico, technician_scope
            if not technician_scope(request.user)['client_ids']:
                raise PermissionDenied('Técnico sem cliente ou contrato autorizado para cadastrar unidade.')
            cid = request.POST.get('cliente') if request.method == 'POST' else request.GET.get('cliente')
            if request.method == 'POST' and (not cid or not str(cid).isdigit()):
                raise PermissionDenied('Selecione um cliente autorizado para o técnico.')
            if cid:
                if not str(cid).isdigit():
                    raise PermissionDenied('Cliente inválido.')
                ctr = request.POST.get('contrato') or request.GET.get('contrato')
                autorizar_cliente_unidade_tecnico(
                    request.user,
                    cliente_id=int(cid),
                    contrato_id=int(ctr) if ctr and str(ctr).isdigit() else None,
                )
        return super().dispatch(request, *args, **kwargs)

    def get_form(self, form_class=None):
        from platform_core.access import effective_role
        form = super().get_form(form_class)
        if effective_role(self.request.user) == 'TECNICO':
            from operacao.technician_access import scoped_records
            form.fields['cliente'].queryset = scoped_records(
                self.request.user, form.fields['cliente'].queryset.filter(ativo=True), 'cliente'
            )
        return form

    @transaction.atomic
    def form_valid(self, form):
        from platform_core.access import effective_role
        if effective_role(self.request.user) == 'TECNICO':
            from operacao.technician_access import autorizar_cliente_unidade_tecnico
            cliente_obj = form.cleaned_data.get('cliente')
            raw_ctr = self.request.POST.get('contrato') or self.request.GET.get('contrato')
            autorizar_cliente_unidade_tecnico(
                self.request.user,
                cliente_id=cliente_obj.pk if cliente_obj else None,
                contrato_id=int(raw_ctr) if raw_ctr and str(raw_ctr).isdigit() else None,
            )
        previous = previous_values(form)
        response = super().form_valid(form)
        raw_ctr = self.request.POST.get('contrato') or self.request.GET.get('contrato')
        if raw_ctr and str(raw_ctr).isdigit():
            from gestao.models import Contrato, ContratoUnidade
            ctr = Contrato.objects.filter(pk=int(raw_ctr), cliente=self.object.cliente).first()
            if ctr and ContratoUnidade.objects.filter(contrato=ctr).exists():
                ContratoUnidade.objects.get_or_create(contrato=ctr, unidade=self.object)
        record_write(self.request, self.object, previous)
        return response

    def get_initial(self):
        initial = super().get_initial()
        cliente_id = self.request.GET.get("cliente")
        if cliente_id:
            initial["cliente"] = cliente_id
        return initial

    def get_success_url(self):
        from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
        from django.utils.http import url_has_allowed_host_and_scheme
        messages.success(self.request, "Unidade cadastrada com sucesso.")
        next_url = (self.request.POST.get('next') or self.request.GET.get('next') or '').strip()
        if next_url and next_url.startswith('/') and url_has_allowed_host_and_scheme(next_url, allowed_hosts={self.request.get_host()}):
            parsed = urlparse(next_url)
            params = dict(parse_qsl(parsed.query))
            params['cliente'] = str(self.object.cliente_id)
            params['created_unidade'] = str(self.object.pk)
            return urlunparse(parsed._replace(query=urlencode(params)))
        return reverse_lazy("clientes:cliente_detail", kwargs={"pk": self.object.cliente_id})


class UnidadeUpdateView(LoginRequiredMixin, PerfilRequeridoMixin, generic.UpdateView):
    perfis_permitidos = ('ADMIN', 'GESTOR')
    model = Unidade
    form_class = UnidadeForm
    template_name = "clientes/unidade_form.html"

    @transaction.atomic
    def form_valid(self, form):
        previous = previous_values(form)
        response = super().form_valid(form)
        record_write(self.request, self.object, previous)
        return response

    def get_success_url(self):
        messages.success(self.request, "Unidade atualizada com sucesso.")
        return reverse_lazy("clientes:cliente_detail", kwargs={"pk": self.object.cliente_id})
