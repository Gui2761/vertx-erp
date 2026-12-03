import os
from platform_core.logging_utils import logging_config

bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"
workers = int(os.environ.get('WEB_CONCURRENCY', '2'))
worker_class = 'uvicorn_worker.UvicornWorker'
keepalive = 5
timeout = 60
graceful_timeout = 30
forwarded_allow_ips = '*'
accesslog = None  # URLs de conferência contêm tokens; não registrar access logs.
errorlog = '-'
capture_output = True
logconfig_dict = logging_config(os.environ.get('LOG_LEVEL', 'INFO'))


def _trigger_drain(reason: str) -> None:
    try:
        from platform_core.lifecycle import begin_drain
        begin_drain(reason=reason)
    except Exception:
        pass


def worker_int(worker):
    _trigger_drain('gunicorn_worker_int')


def worker_abort(worker):
    _trigger_drain('gunicorn_worker_abort')


def on_exit(server):
    _trigger_drain('gunicorn_on_exit')
