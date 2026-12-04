"""Controle de ciclo de vida do processo para Zero Downtime Deployment e higiene de conexões."""
from __future__ import annotations

import logging
import os
import signal
import threading
import time

from django.db import close_old_connections, connection

logger = logging.getLogger('vertyx.operations')

_DRAIN_EVENT = threading.Event()
_SIGNAL_LOCK = threading.Lock()
_SIGNALS_REGISTERED = False
_STARTED_AT = time.monotonic()


def is_draining() -> bool:
    """Retorna True quando a instância iniciou desligamento gracioso (SIGTERM/SIGINT)."""
    return _DRAIN_EVENT.is_set()


def begin_drain(reason: str = 'SIGTERM') -> None:
    """Marca a instância como indisponível para novas conexões (/health/ready/ -> 503)."""
    already = _DRAIN_EVENT.is_set()
    _DRAIN_EVENT.set()
    if not already:
        logger.warning(
            'instance_drain_started reason=%s pid=%s uptime_s=%.1f',
            reason,
            os.getpid(),
            max(0.0, time.monotonic() - _STARTED_AT),
        )


def reset_drain() -> None:
    """Restaura estado ativo (utilizado em testes automatizados)."""
    _DRAIN_EVENT.clear()


def uptime_seconds() -> float:
    return round(max(0.0, time.monotonic() - _STARTED_AT), 2)


def close_stale_connections() -> None:
    """Fecha conexões obsoletas ou com falha em threads assíncronas/SSE no PostgreSQL."""
    from django.db import connections

    try:
        if connection.vendor == 'postgresql':
            for conn in connections.all(initialized_only=True):
                if not getattr(conn, 'in_atomic_block', False):
                    conn.close_if_unusable_or_obsolete()
    except Exception as exc:
        logger.debug('close_stale_connections_error=%s', type(exc).__name__)


def ensure_signal_handlers() -> None:
    """Encadeia SIGTERM/SIGINT no thread principal para ativar drain antes do encerramento."""
    global _SIGNALS_REGISTERED
    if threading.current_thread() is not threading.main_thread():
        return
    with _SIGNAL_LOCK:
        if _SIGNALS_REGISTERED:
            return
        for sig_num in (signal.SIGTERM, signal.SIGINT):
            try:
                prev_handler = signal.getsignal(sig_num)

                def _make_handler(previous, sig_name: str):
                    def _handler(signum, frame):
                        begin_drain(reason=sig_name)
                        if callable(previous) and previous not in (signal.SIG_DFL, signal.SIG_IGN):
                            previous(signum, frame)
                        elif previous == signal.SIG_DFL and signum == signal.SIGINT:
                            raise KeyboardInterrupt
                    return _handler

                sig_name = 'SIGTERM' if sig_num == signal.SIGTERM else 'SIGINT'
                signal.signal(sig_num, _make_handler(prev_handler, sig_name))
            except (ValueError, OSError, RuntimeError):
                pass
        _SIGNALS_REGISTERED = True
