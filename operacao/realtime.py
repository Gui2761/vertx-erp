"""Barramento em tempo real multi-tenant (SSE + PostgreSQL LISTEN/NOTIFY + Web Push VAPID)."""
from __future__ import annotations

import asyncio
import json
import logging
import select
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Any

from django.conf import settings
from django.db import IntegrityError, connection, connections, transaction
from django.utils import timezone

from platform_core.access import effective_role, has_erp_access, membership_for
from platform_core.context import current_organization, tenant_context

logger = logging.getLogger(__name__)

_PG_CHANNEL = 'vertyx_realtime'
_PUSH_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix='vertyx-push')

_PG_LISTENER_LOCK = threading.Lock()
_PG_LISTENER_THREAD: threading.Thread | None = None
_PG_LISTENER_ACTIVE = False


class RealtimeHub:
    """Hub em memória thread/asyncio-safe para despertar streams SSE no processo."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[int, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}

    @asynccontextmanager
    async def subscribe(self, org_id: int):
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        entry = (loop, queue)
        with self._lock:
            self._subscribers.setdefault(org_id, set()).add(entry)
        ensure_pg_listener_started()
        try:
            yield queue
        finally:
            with self._lock:
                bucket = self._subscribers.get(org_id)
                if bucket:
                    bucket.discard(entry)
                    if not bucket:
                        self._subscribers.pop(org_id, None)

    def notify_local(self, org_id: int, event_id: int) -> None:
        with self._lock:
            entries = list(self._subscribers.get(org_id, ()))
        for loop, queue in entries:
            if loop.is_closed():
                continue
            try:
                loop.call_soon_threadsafe(_enqueue_nowait, queue, event_id)
            except RuntimeError:
                pass


def _enqueue_nowait(queue: asyncio.Queue, event_id: int) -> None:
    if queue.full():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        queue.put_nowait(event_id)
    except asyncio.QueueFull:
        pass


realtime_hub = RealtimeHub()


def is_pg_listener_active() -> bool:
    return _PG_LISTENER_ACTIVE


def _pg_listener_worker() -> None:
    """Thread dedicada de PostgreSQL LISTEN/NOTIFY para fan-out cross-worker no Fly.io."""
    global _PG_LISTENER_ACTIVE
    import psycopg2
    from psycopg2.extensions import ISOLATION_LEVEL_AUTOCOMMIT

    while True:
        from platform_core.lifecycle import is_draining
        if is_draining():
            break
        conn = None
        try:
            params = dict(connection.get_connection_params())
            params.setdefault('keepalives', 1)
            params.setdefault('keepalives_idle', 30)
            params.setdefault('keepalives_interval', 10)
            params.setdefault('keepalives_count', 3)
            conn = psycopg2.connect(**params)
            conn.set_isolation_level(ISOLATION_LEVEL_AUTOCOMMIT)
            cur = conn.cursor()
            cur.execute(f'LISTEN {_PG_CHANNEL};')
            _PG_LISTENER_ACTIVE = True
            last_ping = time.monotonic()

            while not is_draining():
                readable, _, _ = select.select([conn], [], [], 10.0)
                if readable:
                    conn.poll()
                    while conn.notifies:
                        note = conn.notifies.pop(0)
                        try:
                            data = json.loads(note.payload or '{}')
                            org_id = int(data.get('org_id') or 0)
                            ev_id = int(data.get('event_id') or 0)
                            if org_id:
                                realtime_hub.notify_local(org_id, ev_id)
                        except (ValueError, TypeError, json.JSONDecodeError):
                            pass
                elif time.monotonic() - last_ping >= 45.0:
                    cur.execute('SELECT 1;')
                    last_ping = time.monotonic()
        except Exception as exc:
            _PG_LISTENER_ACTIVE = False
            logger.debug('PostgreSQL LISTEN desconectado (%s); fallback watermark ativo.', exc)
            if not is_draining():
                time.sleep(5.0)
        finally:
            _PG_LISTENER_ACTIVE = False
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


def ensure_pg_listener_started() -> None:
    global _PG_LISTENER_THREAD
    if getattr(settings, '_RUNNING_TESTS', False) or 'test' in __import__('sys').argv:
        return
    if connection.vendor != 'postgresql':
        return
    with _PG_LISTENER_LOCK:
        if _PG_LISTENER_THREAD is not None and _PG_LISTENER_THREAD.is_alive():
            return
        _PG_LISTENER_THREAD = threading.Thread(
            target=_pg_listener_worker,
            name='vertyx-pg-listen',
            daemon=True,
        )
        _PG_LISTENER_THREAD.start()


def _send_web_push_batch(org_id: int, event_data: dict[str, Any], recipient_user_ids: list[int]) -> None:
    if not getattr(settings, 'OUTBOUND_NOTIFICATIONS_ENABLED', True) or getattr(settings, 'VERTYX_ENV', '') == 'homologacao':
        return
    vapid_private = (getattr(settings, 'VAPID_PRIVATE_KEY', '') or '').strip()
    if not vapid_private or not recipient_user_ids:
        return
    try:
        from pywebpush import webpush, WebPushException
    except ImportError:
        return

    from platform_core.models import Organization
    from .realtime_models import PushSubscription

    try:
        org = Organization.objects.filter(pk=org_id, status='ATIVA').first()
        if not org:
            return

        vapid_claims = {'sub': getattr(settings, 'VAPID_SUBJECT', 'mailto:suporte@vertyxerp.com.br')}
        payload_bytes = json.dumps(event_data, ensure_ascii=False)

        with tenant_context(org):
            subs = list(
                PushSubscription.objects.filter(
                    usuario_id__in=recipient_user_ids,
                    usuario__is_active=True,
                    ativo=True,
                )
            )
            for sub in subs:
                try:
                    webpush(
                        subscription_info={
                            'endpoint': sub.endpoint,
                            'keys': {'p256dh': sub.p256dh, 'auth': sub.auth},
                        },
                        data=payload_bytes,
                        vapid_private_key=vapid_private,
                        vapid_claims=vapid_claims,
                        ttl=120,
                    )
                    sub.ultimo_envio_em = timezone.now()
                    sub.save(update_fields=['ultimo_envio_em'])
                except WebPushException as exc:
                    status_code = getattr(getattr(exc, 'response', None), 'status_code', None)
                    if status_code in (404, 410):
                        sub.ativo = False
                        sub.save(update_fields=['ativo'])
                    else:
                        logger.debug('Web Push não entregue (%s): %s', status_code, exc)
                except Exception as exc:
                    logger.debug('Erro inesperado ao enviar Web Push: %s', exc)
    finally:
        # Encerra conexões da thread do executor para evitar vazamento de sockets e bloqueio no DROP DATABASE.
        if threading.current_thread() is not threading.main_thread():
            connections.close_all()


def _compute_push_recipient_ids(org, event) -> list[int]:
    """Resolve explicitamente quais usuários elegíveis recebem Web Push (respeitando isolamento/contrato)."""
    from platform_core.models import OrganizationMembership

    candidates: set[int] = set(int(uid) for uid in (event.target_user_ids or []) if uid)
    roles = list(event.target_roles or [])
    if roles:
        members = OrganizationMembership.objects.filter(
            organization=org,
            status='ATIVO',
            user__is_active=True,
            role__in=roles,
            erp_accesses__erp__code='assistencia',
            erp_accesses__enabled=True,
        ).values_list('user_id', 'role')
        for uid, role in members:
            if role in ('TECNICO', 'CLIENTE', 'PAINEL', 'PAINEL_TV', 'VENDEDOR', 'PDV'):
                continue
            if role in ('SECRETARIO_SAUDE', 'SUPERVISOR_CONTRATO', 'DIRETOR_HOSPITAL', 'GERENTE_UBS'):
                continue  # Perfis contratuais recebem somente se estiverem no escopo explícito (target_user_ids)
            candidates.add(uid)

    if not candidates:
        return []

    authorized: list[int] = []
    with tenant_context(org):
        from .contract_governance import CONTRACTING_ROLES, allowed_contract_ids, allowed_unit_ids
        from .technician_access import calls_for
        from ordens.services import visiveis

        memberships = OrganizationMembership.objects.filter(
            organization=org,
            status='ATIVO',
            user__is_active=True,
            user_id__in=candidates,
            erp_accesses__erp__code='assistencia',
            erp_accesses__enabled=True,
        ).select_related('user')

        for mem in memberships:
            usr = mem.user
            role = mem.role
            if role == 'TECNICO':
                if event.ordem_id and not visiveis(usr, destinos=True).filter(pk=event.ordem_id).exists():
                    continue
                if event.chamado_id and not event.ordem_id and not calls_for(usr).filter(pk=event.chamado_id).exists():
                    continue
                authorized.append(usr.pk)
            elif role in CONTRACTING_ROLES:
                if event.contrato_id and event.contrato_id not in allowed_contract_ids(usr):
                    continue
                if event.unidade_id and event.unidade_id not in allowed_unit_ids(usr):
                    continue
                authorized.append(usr.pk)
            else:
                authorized.append(usr.pk)
    return authorized


def _emit_pg_notify(org_id: int, event_id: int) -> None:
    if connection.vendor != 'postgresql':
        return
    try:
        payload = json.dumps({'org_id': org_id, 'event_id': event_id})
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_notify(%s, %s);', [_PG_CHANNEL, payload])
    except Exception as exc:
        logger.debug('pg_notify indisponível (%s)', exc)


def emit_realtime_event(
    *,
    organization=None,
    dedup_key: str,
    event_type: str,
    title: str,
    message: str = '',
    link: str = '',
    ordem_id: int | None = None,
    chamado_id: int | None = None,
    contrato_id: int | None = None,
    unidade_id: int | None = None,
    target_user_ids: list[int] | tuple[int, ...] = (),
    target_roles: list[str] | tuple[str, ...] = (),
    priority: str = 'NORMAL',
    payload: dict[str, Any] | None = None,
):
    """Persiste evento deduplicado e desperta clientes locais, outros workers e Web Push após commit."""
    from .realtime_models import RealtimeEvent

    org = organization or current_organization()
    if org is None or not dedup_key:
        return None

    clean_key = dedup_key[:180]
    clean_users = sorted({int(uid) for uid in target_user_ids if uid})
    clean_roles = sorted({str(r) for r in target_roles if r})

    try:
        with transaction.atomic():
            ev, created = RealtimeEvent.objects.get_or_create(
                organization=org,
                dedup_key=clean_key,
                defaults={
                    'event_type': event_type[:50],
                    'ordem_id': ordem_id,
                    'chamado_id': chamado_id,
                    'contrato_id': contrato_id,
                    'unidade_id': unidade_id,
                    'target_user_ids': clean_users,
                    'target_roles': clean_roles,
                    'title': (title or 'Atualização VERTYX')[:180],
                    'message': message or '',
                    'link': (link or '')[:255],
                    'priority': (priority or 'NORMAL')[:20],
                    'payload': payload or {},
                },
            )
    except IntegrityError:
        ev = RealtimeEvent.objects.filter(organization=org, dedup_key=clean_key).first()
        created = False

    if ev is None or not created:
        return ev

    org_id = org.pk
    ev_id = ev.pk
    push_payload = {
        'title': ev.title,
        'body': ev.message or 'Nova atualização operacional no VERTYX.',
        'url': ev.link or '/tecnico/',
        'tag': ev.dedup_key,
        'event_id': ev.pk,
        'event_type': ev.event_type,
    }
    has_vapid = bool((getattr(settings, 'VAPID_PRIVATE_KEY', '') or '').strip())
    push_users = _compute_push_recipient_ids(org, ev) if has_vapid else []

    def _after_commit() -> None:
        realtime_hub.notify_local(org_id, ev_id)
        _emit_pg_notify(org_id, ev_id)
        if push_users:
            _PUSH_EXECUTOR.submit(_send_web_push_batch, org_id, push_payload, push_users)

    transaction.on_commit(_after_commit)
    return ev


def latest_cursor_for_org(org) -> int:
    from .realtime_models import RealtimeEvent

    if org is None:
        return 0
    with tenant_context(org):
        last_id = RealtimeEvent.objects.filter(organization=org).order_by('-id').values_list('id', flat=True).first()
        return int(last_id or 0)


def _event_to_dict(ev) -> dict[str, Any]:
    return {
        'id': ev.pk,
        'dedup_key': ev.dedup_key,
        'event_type': ev.event_type,
        'ordem_id': ev.ordem_id,
        'chamado_id': ev.chamado_id,
        'contrato_id': ev.contrato_id,
        'unidade_id': ev.unidade_id,
        'title': ev.title,
        'message': ev.message,
        'link': ev.link,
        'priority': ev.priority,
        'created_at': timezone.localtime(ev.created_at).isoformat(),
    }


def fetch_authorized_delta(user_id: int, org_id: int, since_id: int | None = None, limit: int = 50) -> dict[str, Any]:
    """Consulta eventos desde `since_id` aplicando estritamente escopo de empresa, contrato, unidade e OS."""
    from django.contrib.auth import get_user_model
    from platform_core.models import Organization
    from .models import Notificacao
    from .realtime_models import RealtimeEvent

    User = get_user_model()
    org = Organization.objects.filter(pk=org_id, status='ATIVA').first()
    usr = User.objects.filter(pk=user_id, is_active=True).first()
    if org is None or usr is None:
        return {'authorized': False, 'cursor': int(since_id or 0), 'events': [], 'unread_notifications': 0}

    with tenant_context(org):
        mem = membership_for(usr, org)
        if mem is None or not has_erp_access(usr, org, code='assistencia'):
            return {'authorized': False, 'cursor': int(since_id or 0), 'events': [], 'unread_notifications': 0}

        role = mem.role
        unread_count = Notificacao.objects.filter(
            usuario=usr,
            lida_em__isnull=True,
            resolvida_em__isnull=True,
        ).count()

        if since_id is None:
            cursor = latest_cursor_for_org(org)
            return {
                'authorized': True,
                'cursor': cursor,
                'events': [],
                'unread_notifications': unread_count,
                'role': role,
            }

        raw_events = list(
            RealtimeEvent.objects.filter(organization=org, id__gt=since_id).order_by('id')[:limit]
        )
        if not raw_events:
            return {
                'authorized': True,
                'cursor': int(since_id),
                'events': [],
                'unread_notifications': unread_count,
                'role': role,
            }

        next_cursor = max(int(since_id), raw_events[-1].pk)

        visible_orders: set[int] | None = None
        visible_calls: set[int] | None = None
        allowed_contracts: set[int] | None = None
        allowed_units: set[int] | None = None

        from .contract_governance import CONTRACTING_ROLES, allowed_contract_ids, allowed_unit_ids

        if role == 'TECNICO':
            from ordens.services import visiveis
            from .technician_access import calls_for

            visible_orders = set(visiveis(usr, destinos=True).values_list('pk', flat=True))
            visible_calls = set(calls_for(usr).values_list('pk', flat=True))
        elif role in CONTRACTING_ROLES:
            allowed_contracts = allowed_contract_ids(usr)
            allowed_units = allowed_unit_ids(usr)

        filtered: list[dict[str, Any]] = []
        for ev in raw_events:
            t_users = set(ev.target_user_ids or [])
            t_roles = set(ev.target_roles or [])
            allowed = False

            if role == 'TECNICO':
                if ev.ordem_id and ev.ordem_id in (visible_orders or set()):
                    allowed = True
                elif ev.chamado_id and not ev.ordem_id and ev.chamado_id in (visible_calls or set()):
                    allowed = True
                elif usr.pk in t_users and not ev.ordem_id and not ev.chamado_id:
                    allowed = True
            elif role in CONTRACTING_ROLES:
                if ev.contrato_id and ev.contrato_id in (allowed_contracts or set()):
                    unit_ok = not ev.unidade_id or ev.unidade_id in (allowed_units or set())
                    role_ok = (role in t_roles) or (usr.pk in t_users)
                    allowed = unit_ok and role_ok
            elif role in ('PAINEL', 'PAINEL_TV', 'CLIENTE', 'VENDEDOR', 'PDV'):
                allowed = (usr.pk in t_users) and (ev.event_type.startswith('notificacao.'))
            else:
                if usr.pk in t_users or role in t_roles:
                    allowed = True
                elif role in ('ADMIN', 'GESTOR', 'GERENTE_ASSISTENCIA', 'PLANEJADOR', 'ATENDIMENTO') and ev.event_type.startswith(('os.', 'chamado.')):
                    allowed = True

            if allowed:
                filtered.append(_event_to_dict(ev))

        return {
            'authorized': True,
            'cursor': next_cursor,
            'events': filtered,
            'unread_notifications': unread_count,
            'role': role,
        }
