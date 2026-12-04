"""Endpoints de saúde (legacy /health/, liveness /health/live/, readiness /health/ready/)."""
from django.conf import settings
from django.db import DatabaseError, close_old_connections, connection
from django.http import JsonResponse
from django.views.decorators.http import require_safe

from .lifecycle import is_draining, uptime_seconds
from .logging_utils import operation_failure


def _nocache(response: JsonResponse) -> JsonResponse:
    response['Cache-Control'] = 'no-store'
    return response


def _check_database() -> None:
    with connection.cursor() as cursor:
        cursor.execute('SELECT 1')
        cursor.fetchone()


def _pending_migrations_count() -> int | None:
    try:
        from django.db.migrations.executor import MigrationExecutor
        executor = MigrationExecutor(connection)
        plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
        return len(plan)
    except Exception:
        return None


@require_safe
def health(request):
    """Health check compatível com contratos existentes (/health/)."""
    if is_draining():
        return _nocache(JsonResponse({'status': 'unavailable'}, status=503))
    try:
        _check_database()
    except DatabaseError as exc:
        operation_failure('health_database_failed', exc)
        return _nocache(JsonResponse({'status': 'unavailable'}, status=503))
    return _nocache(JsonResponse({'status': 'ok'}))


@require_safe
def health_live(request):
    """Liveness probe: confirma que o processo ASGI/HTTP está responsivo sem bloquear no banco."""
    env_name = getattr(settings, 'VERTYX_ENV', 'producao')
    return _nocache(
        JsonResponse(
            {
                'status': 'live',
                'alive': True,
                'env': env_name,
                'uptime_s': uptime_seconds(),
            }
        )
    )


@require_safe
def health_ready(request):
    """Readiness probe para Blue-Green/Rolling Deploy na Fly.io e load balancers."""
    env_name = getattr(settings, 'VERTYX_ENV', 'producao')
    release = getattr(settings, 'APP_RELEASE', 'dev')

    if is_draining():
        return _nocache(
            JsonResponse(
                {
                    'status': 'draining',
                    'ready': False,
                    'env': env_name,
                    'release': release,
                    'checks': {'database': 'skipped_draining', 'draining': True},
                },
                status=503,
            )
        )

    db_status = 'ok'
    try:
        _check_database()
    except DatabaseError as exc:
        # Tenta descartar apenas conexão SSL obsoleta uma única vez antes de falhar readiness.
        try:
            if not getattr(connection, 'in_atomic_block', False):
                close_old_connections()
                connection.close_if_unusable_or_obsolete()
            _check_database()
        except DatabaseError as retry_exc:
            operation_failure('health_ready_database_failed', retry_exc)
            return _nocache(
                JsonResponse(
                    {
                        'status': 'unavailable',
                        'ready': False,
                        'env': env_name,
                        'release': release,
                        'checks': {'database': 'error', 'draining': False},
                    },
                    status=503,
                )
            )
        except Exception:
            operation_failure('health_ready_database_failed', exc)
            return _nocache(
                JsonResponse(
                    {
                        'status': 'unavailable',
                        'ready': False,
                        'env': env_name,
                        'release': release,
                        'checks': {'database': 'error', 'draining': False},
                    },
                    status=503,
                )
            )

    checks = {'database': db_status, 'draining': False}
    check_migrations = str(request.GET.get('migrations') or '').strip() in ('1', 'true', 'yes')
    if check_migrations:
        pending = _pending_migrations_count()
        checks['migrations_pending'] = pending
        if pending is None or pending > 0:
            return _nocache(
                JsonResponse(
                    {
                        'status': 'migrations_pending',
                        'ready': False,
                        'env': env_name,
                        'release': release,
                        'checks': checks,
                    },
                    status=503,
                )
            )

    return _nocache(
        JsonResponse(
            {
                'status': 'ready',
                'ready': True,
                'env': env_name,
                'release': release,
                'checks': checks,
            }
        )
    )
