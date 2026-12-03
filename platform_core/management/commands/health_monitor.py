"""Monitoramento contínuo de disponibilidade, latência, SSL e alertas administrativos."""
from __future__ import annotations

import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlsplit

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


def probe_http_endpoint(url: str, *, timeout: float = 8.0, max_latency_ms: int = 2500) -> dict:
    start = time.monotonic()
    req = urllib.request.Request(url, headers={'User-Agent': 'VERTYX-Monitor/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            latency_ms = round((time.monotonic() - start) * 1000, 1)
            raw = resp.read().decode('utf-8', errors='replace')
            body = {}
            try:
                body = json.loads(raw)
            except Exception:
                pass
            healthy = (200 <= resp.status < 300) and latency_ms <= max_latency_ms
            return {
                'url': url,
                'ok': healthy,
                'status_code': resp.status,
                'latency_ms': latency_ms,
                'degraded_latency': latency_ms > max_latency_ms,
                'payload': body,
                'error': '' if healthy else (f'latency>{max_latency_ms}ms' if latency_ms > max_latency_ms else f'status={resp.status}'),
            }
    except urllib.error.HTTPError as exc:
        latency_ms = round((time.monotonic() - start) * 1000, 1)
        return {
            'url': url,
            'ok': False,
            'status_code': exc.code,
            'latency_ms': latency_ms,
            'degraded_latency': False,
            'payload': {},
            'error': f'HTTP {exc.code}',
        }
    except Exception as exc:
        latency_ms = round((time.monotonic() - start) * 1000, 1)
        return {
            'url': url,
            'ok': False,
            'status_code': 0,
            'latency_ms': latency_ms,
            'degraded_latency': False,
            'payload': {},
            'error': f'{type(exc).__name__}: {exc}',
        }


def check_ssl_expiry_days(hostname: str, *, port: int = 443, timeout: float = 5.0) -> dict:
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((hostname, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=hostname) as ssock:
                cert = ssock.getpeercert()
        not_after_str = cert.get('notAfter', '')
        expires_at = datetime.strptime(not_after_str, '%b %d %H:%M:%S %Y %Z').replace(tzinfo=timezone.utc)
        days_left = round((expires_at - datetime.now(timezone.utc)).total_seconds() / 86400, 1)
        return {
            'host': hostname,
            'ok': days_left > 0,
            'days_remaining': days_left,
            'expires_at': expires_at.isoformat(),
            'error': '',
        }
    except Exception as exc:
        return {
            'host': hostname,
            'ok': False,
            'days_remaining': 0,
            'expires_at': '',
            'error': f'{type(exc).__name__}: {exc}',
        }


def dispatch_admin_alert(summary: str, details: dict, webhook_url: str = '') -> bool:
    target = (webhook_url or os.environ.get('ALERT_WEBHOOK_URL', '') or '').strip()
    if target:
        parsed = urlsplit(target)
        if parsed.scheme in ('https', 'http') and parsed.hostname:
            payload = json.dumps({'text': summary, 'details': details}, ensure_ascii=False).encode('utf-8')
            req = urllib.request.Request(
                target,
                data=payload,
                headers={'Content-Type': 'application/json', 'User-Agent': 'VERTYX-Monitor/1.0'},
                method='POST',
            )
            try:
                with urllib.request.urlopen(req, timeout=5.0):
                    return True
            except Exception:
                return False

    if getattr(settings, 'OUTBOUND_NOTIFICATIONS_ENABLED', False) and getattr(settings, 'VERTYX_ENV', '') == 'producao':
        recipients = [e.strip() for e in (os.environ.get('ADMIN_ALERT_EMAILS', '') or '').split(',') if '@' in e]
        if recipients:
            try:
                from django.core.mail import send_mail
                send_mail(
                    subject='[VERTYX MONITOR] Alerta de Infraestrutura',
                    message=f'{summary}\n\n{json.dumps(details, indent=2, ensure_ascii=False)}',
                    from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@vertyxerp.com.br'),
                    recipient_list=recipients,
                    fail_silently=True,
                )
                return True
            except Exception:
                pass
    return False


class Command(BaseCommand):
    help = 'Executa checagem sintética de disponibilidade, latência, SSL e alerta administrativo.'

    def add_arguments(self, parser):
        parser.add_argument('--target', action='append', default=[], help='URL HTTP para sondagem.')
        parser.add_argument('--ssl-host', action='append', default=[], help='Hostname TLS/SSL para verificar expiração.')
        parser.add_argument('--max-latency-ms', type=int, default=2500)
        parser.add_argument('--min-ssl-days', type=int, default=14)
        parser.add_argument('--timeout', type=float, default=8.0)
        parser.add_argument('--fail-on-error', action='store_true', default=True)

    def handle(self, *args, **options):
        targets = options['target'] or []
        ssl_hosts = options['ssl_host'] or []
        max_lat = int(options['max_latency_ms'])
        min_ssl_days = int(options['min_ssl_days'])
        timeout = float(options['timeout'])

        endpoints = [probe_http_endpoint(url, timeout=timeout, max_latency_ms=max_lat) for url in targets]
        ssl_checks = [check_ssl_expiry_days(host, timeout=timeout) for host in ssl_hosts]

        failures = []
        for ep in endpoints:
            if not ep['ok']:
                failures.append(f"{ep['url']}: {ep['error']} ({ep['latency_ms']}ms)")
        for sc in ssl_checks:
            if not sc['ok'] or sc['days_remaining'] < min_ssl_days:
                failures.append(f"SSL {sc['host']}: dias restantes={sc['days_remaining']} ({sc['error']})")

        report = {
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'endpoints': endpoints,
            'ssl': ssl_checks,
            'healthy': not bool(failures),
            'failures': failures,
        }
        self.stdout.write(json.dumps(report, ensure_ascii=False))

        if failures:
            dispatch_admin_alert(f'[ALERTA VERTYX] {len(failures)} falha(s) de monitoramento: ' + '; '.join(failures), report)
            if options['fail_on_error']:
                raise CommandError('; '.join(failures))
        return json.dumps(report, ensure_ascii=False)
