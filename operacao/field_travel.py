from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from contas.models import Tecnico
from gestao.services import audit, write
from ordens.models import HistoricoStatusOS, STATUS_ENCERRADOS_OS, StatusAtividadeTecnica
from platform_core.access import effective_role, has_erp_access
from platform_core.context import current_organization
from platform_core.feature_flags import feature_enabled

from .field_travel_models import DeslocamentoEntreUnidades


FLAG = 'deslocamento_entre_ubs'
MENSAGEM = 'Inicie o deslocamento em Meus atendimentos antes de abrir uma OS de outra unidade.'


def habilitado(user):
    org = current_organization()
    return bool(
        org and user.is_authenticated and user.is_active and effective_role(user) == 'TECNICO'
        and has_erp_access(user, org, code='assistencia')
        and feature_enabled(FLAG, user=user, organization=org)
    )


def unidade_da_os(ordem):
    return ordem.unidade_id or (ordem.equipamento.unidade_id if ordem.equipamento_id else None)


def ultima_conclusao(user):
    status = StatusAtividadeTecnica.ATIVIDADE_CONCLUIDA
    return HistoricoStatusOS.objects.filter(
        usuario=user, registrado_em__date=timezone.localdate(), status_atividade_novo=status,
    ).exclude(status_atividade_anterior=status).select_related(
        'ordem__unidade', 'ordem__equipamento__unidade',
    ).order_by('-registrado_em', '-pk').first()


def estado(user):
    if not habilitado(user):
        return {}
    aberto = DeslocamentoEntreUnidades.objects.filter(
        usuario=user, chegou_em__isnull=True,
    ).select_related('unidade_origem').first()
    if aberto:
        return {'aberto': aberto}
    evento = ultima_conclusao(user)
    if not evento or not unidade_da_os(evento.ordem):
        return {}
    if DeslocamentoEntreUnidades.objects.filter(evento_origem=evento).exists():
        return {}
    unidade = evento.ordem.unidade if evento.ordem.unidade_id else evento.ordem.equipamento.unidade
    return {'origem_evento': evento, 'unidade': unidade}


def filtrar_ordens(user, qs, contexto=None):
    contexto = estado(user) if contexto is None else contexto
    unidade = contexto.get('unidade')
    if unidade is None:
        return qs
    return qs.filter(
        Q(unidade=unidade) | Q(unidade__isnull=True, equipamento__unidade=unidade)
        | Q(status__in=STATUS_ENCERRADOS_OS)
    )


def conferir_unidade(user, ordem):
    if ordem.status in STATUS_ENCERRADOS_OS:
        return
    unidade = estado(user).get('unidade')
    if unidade is not None and unidade_da_os(ordem) != unidade.pk:
        raise PermissionDenied(MENSAGEM)


def _travar_tecnico(user):
    if not habilitado(user):
        raise PermissionDenied('Registro de deslocamento indisponível para este técnico.')
    if not Tecnico.objects.select_for_update().filter(usuario=user, ativo=True).order_by('pk').first():
        raise PermissionDenied('Perfil técnico ativo necessário.')


@transaction.atomic
def iniciar(user, evento_id):
    _travar_tecnico(user)
    anterior = DeslocamentoEntreUnidades.objects.filter(usuario=user, evento_origem_id=evento_id).first()
    if anterior:
        return anterior
    contexto = estado(user)
    evento = contexto.get('origem_evento')
    if not evento or evento.pk != evento_id:
        raise ValidationError('Não há uma saída pendente para essa atividade. Atualize Meus atendimentos.')
    trecho = write(DeslocamentoEntreUnidades(
        usuario=user, evento_origem=evento, unidade_origem=contexto['unidade'], saiu_em=timezone.now(),
    ))
    audit(user, 'DESLOCAMENTO_UBS_INICIADO', trecho, {'os_origem': evento.ordem_id})
    return trecho


def _registrar_chegada(user, trecho, ordem=None):
    if not trecho.chegou_em:
        trecho.chegou_em = timezone.now()
        write(trecho)
        audit(user, 'DESLOCAMENTO_UBS_CHEGADA', trecho, {})
    if ordem and not trecho.ordem_destino_id:
        trecho.ordem_destino = ordem
        write(trecho)
        audit(user, 'DESLOCAMENTO_UBS_VINCULADO', trecho, {'os_destino': ordem.pk})
    return trecho


@transaction.atomic
def chegar(user, trecho_id):
    _travar_tecnico(user)
    trecho = DeslocamentoEntreUnidades.objects.select_for_update().filter(pk=trecho_id, usuario=user).first()
    if not trecho:
        raise PermissionDenied('Deslocamento não disponível para este técnico.')
    return _registrar_chegada(user, trecho)


@transaction.atomic
def vincular_destino(user, ordem, *, iniciar_atendimento=False):
    if not habilitado(user):
        return
    _travar_tecnico(user)
    qs = DeslocamentoEntreUnidades.objects.select_for_update().filter(usuario=user)
    trecho = qs.filter(chegou_em__isnull=True).first()
    if trecho is None:
        trecho = qs.filter(chegou_em__date=timezone.localdate()).order_by('-chegou_em').first()
    if not trecho or trecho.ordem_destino_id:
        return
    destino = unidade_da_os(ordem)
    if destino == trecho.unidade_origem_id:
        return
    if destino is None and (not trecho.chegou_em or ordem.cliente_id == trecho.unidade_origem.cliente_id):
        return
    if trecho.chegou_em or iniciar_atendimento:
        _registrar_chegada(user, trecho, ordem)
