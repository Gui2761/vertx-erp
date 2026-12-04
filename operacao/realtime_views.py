"""Views ASGI/SSE e API JSON para sincronização em tempo real de OS, chamados e Web Push."""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import DatabaseError, connection, connections
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from platform_core.access import effective_role, require_erp
from platform_core.context import current_organization
from platform_core.lifecycle import close_stale_connections, is_draining
from .realtime import (
    fetch_authorized_delta,
    is_pg_listener_active,
    latest_cursor_for_org,
    realtime_hub,
)
from .realtime_models import PushSubscription


def _format_sse(event_name: str, data: dict, event_id: int | None = None) -> bytes:
    lines = []
    if event_id is not None:
        lines.append(f'id: {event_id}')
    lines.append(f'event: {event_name}')
    lines.append(f'data: {json.dumps(data, ensure_ascii=False)}')
    return ('\n'.join(lines) + '\n\n').encode('utf-8')


def _parse_int_cursor(raw_value: str | None) -> int | None:
    if raw_value is None:
        return None
    raw_value = str(raw_value).strip()
    if not raw_value or not raw_value.isdigit():
        return None
    return int(raw_value)


def _safe_fetch_authorized_delta(user_id: int, org_id: int, since_id: int | None = None, limit: int = 50) -> dict:
    """Executa consulta threadpool fechando conexões obsoletas para evitar exaustão de pool no PostgreSQL."""
    close_stale_connections()
    try:
        return fetch_authorized_delta(user_id, org_id, since_id, limit=limit)
    except DatabaseError:
        time.sleep(0.05)
        close_stale_connections()
        return fetch_authorized_delta(user_id, org_id, since_id, limit=limit)
    finally:
        close_stale_connections()
        if (
            threading.current_thread() is not threading.main_thread()
            and not getattr(connection, 'in_atomic_block', False)
        ):
            connections.close_all()


async def realtime_stream(request):
    """Stream Server-Sent Events (SSE) nativo para entregas imediatas multi-tenant sem polling bloqueante."""
    if is_draining():
        return HttpResponse(status=503)
    if not await sync_to_async(lambda: request.user.is_authenticated)():
        return HttpResponse(status=401)

    org = getattr(request, 'organization', None)
    if org is None:
        return HttpResponse(status=403)

    user_id = request.user.pk
    org_id = org.pk
    last_id_param = request.GET.get('since') or request.headers.get('Last-Event-ID')
    initial_cursor = _parse_int_cursor(last_id_param)

    init_snap = await sync_to_async(_safe_fetch_authorized_delta, thread_sensitive=False)(
        user_id, org_id, initial_cursor
    )
    if not init_snap['authorized']:
        return HttpResponse(status=403)

    async def event_generator():
        cursor = int(init_snap['cursor'])
        last_heartbeat = time.monotonic()
        last_revocation_check = time.monotonic()
        fallback_interval = max(1.5, float(os.environ.get('REALTIME_SSE_FALLBACK_SECONDS', '4.0')))

        async with realtime_hub.subscribe(org_id) as queue:
            yield _format_sse(
                'connected',
                {
                    'cursor': cursor,
                    'unread_notifications': init_snap['unread_notifications'],
                    'server_time': timezone.localtime(timezone.now()).isoformat(),
                },
            )
            for item in init_snap['events']:
                yield _format_sse('vertyx_update', item, event_id=item['id'])

            try:
                while not is_draining():
                    # Sem PG LISTEN ativo (ex.: Transaction Pooler), verifica watermark em intervalo controlado;
                    # com PG LISTEN ativo, acorda imediatamente no notify e checa heartbeat/revogação a cada 15s.
                    timeout = 15.0 if is_pg_listener_active() else fallback_interval
                    woke_by_queue = False
                    try:
                        await asyncio.wait_for(queue.get(), timeout=min(timeout, 2.0) if not is_draining() else 0.1)
                        woke_by_queue = True
                        while not queue.empty():
                            queue.get_nowait()
                    except asyncio.TimeoutError:
                        pass

                    if is_draining():
                        break

                    now_mono = time.monotonic()
                    should_check_db = woke_by_queue or (
                        not is_pg_listener_active() and (now_mono - last_revocation_check >= fallback_interval)
                    ) or (now_mono - last_revocation_check >= 15.0)
                    if should_check_db:
                        last_revocation_check = now_mono
                        delta = await sync_to_async(_safe_fetch_authorized_delta, thread_sensitive=False)(
                            user_id, org_id, cursor
                        )
                        if not delta['authorized']:
                            yield _format_sse('revoked', {'reason': 'unauthorized'})
                            break
                        if delta['events']:
                            for item in delta['events']:
                                yield _format_sse('vertyx_update', item, event_id=item['id'])
                            cursor = max(cursor, int(delta['cursor']))
                            last_heartbeat = now_mono
                            continue
                        cursor = max(cursor, int(delta['cursor']))

                    if now_mono - last_heartbeat >= 15.0:
                        last_heartbeat = now_mono
                        yield b': keepalive\n\n'
                if is_draining():
                    yield b'retry: 1000\n' + _format_sse('reconnect', {'reason': 'deploy_drain'})
            except asyncio.CancelledError:
                return

    response = StreamingHttpResponse(event_generator(), content_type='text/event-stream; charset=utf-8')
    response['Cache-Control'] = 'no-cache, no-store, no-transform'
    response['X-Accel-Buffering'] = 'no'
    return response


@login_required
@require_GET
@never_cache
def realtime_updates(request):
    """Endpoint leve de fallback (20s) e reconciliação imediata ao abrir/retornar ao PWA."""
    require_erp(request.user)
    org = current_organization()
    since_id = _parse_int_cursor(request.GET.get('since'))
    snap = _safe_fetch_authorized_delta(request.user.pk, org.pk, since_id)
    if not snap['authorized']:
        return JsonResponse({'error': 'Acesso revogado ou não autorizado.'}, status=403)
    return JsonResponse({
        'cursor': snap['cursor'],
        'events': snap['events'],
        'unread_notifications': snap['unread_notifications'],
        'server_time': timezone.localtime(timezone.now()).isoformat(),
        'role': effective_role(request.user),
    })


@login_required
@require_GET
@never_cache
def push_config(request):
    """Retorna chave pública VAPID para ativação do Web Push no dispositivo."""
    require_erp(request.user)
    public_key = (getattr(settings, 'VAPID_PUBLIC_KEY', '') or '').strip()
    private_key = (getattr(settings, 'VAPID_PRIVATE_KEY', '') or '').strip()
    return JsonResponse({
        'enabled': bool(public_key and private_key),
        'public_key': public_key if (public_key and private_key) else '',
    })


@login_required
@require_POST
def push_subscribe(request):
    """Salva inscrição Web Push (endpoint + chaves ECDH) vinculada ao usuário e empresa."""
    require_erp(request.user)
    try:
        body = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'Payload inválido.'}, status=400)

    endpoint = (body.get('endpoint') or '').strip()
    keys = body.get('keys') or {}
    p256dh = (keys.get('p256dh') or '').strip()
    auth = (keys.get('auth') or '').strip()
    if not endpoint or not p256dh or not auth or not endpoint.startswith('https://'):
        return JsonResponse({'error': 'Inscrição push inválida.'}, status=400)

    import hashlib
    ep_hash = hashlib.sha256(endpoint.encode('utf-8')).hexdigest()
    ua = (request.META.get('HTTP_USER_AGENT') or '')[:255]
    sub, _ = PushSubscription.objects.update_or_create(
        usuario=request.user,
        endpoint_hash=ep_hash,
        defaults={
            'endpoint': endpoint,
            'p256dh': p256dh,
            'auth': auth,
            'user_agent': ua,
            'ativo': True,
        },
    )
    return JsonResponse({'ok': True, 'id': sub.pk})


@login_required
@require_POST
def push_unsubscribe(request):
    """Desativa inscrição Web Push do dispositivo atual."""
    require_erp(request.user)
    try:
        body = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        body = {}
    endpoint = (body.get('endpoint') or '').strip()
    qs = PushSubscription.objects.filter(usuario=request.user, ativo=True)
    if endpoint:
        import hashlib
        ep_hash = hashlib.sha256(endpoint.encode('utf-8')).hexdigest()
        qs = qs.filter(endpoint_hash=ep_hash)
    updated = qs.update(ativo=False)
    return JsonResponse({'ok': True, 'updated': updated})
