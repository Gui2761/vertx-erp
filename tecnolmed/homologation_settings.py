"""Homologação comercial com R2 opcional e sem envios reais.

Selecionar explicitamente via DJANGO_SETTINGS_MODULE no serviço de testes.
Não cria banco, usuários, credenciais ou chave clínica.
"""
from .settings import *  # noqa: F403,F401
from copy import deepcopy

# Ambiente explicitamente isolado de produção.
VERTYX_ENV = 'homologacao'
OFFICIAL_VERTYX_DOMAINS = [
    'homologacao.vertyxerp.com.br',
    'homolog.vertyxerp.com.br',
    'vertyx-erp-homologacao.fly.dev',
]
_FORBIDDEN_PROD_HOSTS = {
    'vertyxerp.com.br',
    'www.vertyxerp.com.br',
    'app.vertyxerp.com.br',
    'vertyx-erp.fly.dev',
    'tecnolmed-erp.onrender.com',
    'vertyx-erp.onrender.com',
}
ALLOWED_HOSTS = [h for h in ALLOWED_HOSTS if h not in _FORBIDDEN_PROD_HOSTS]
for _dom in OFFICIAL_VERTYX_DOMAINS:
    if _dom not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(_dom)
CSRF_TRUSTED_ORIGINS = [
    o for o in CSRF_TRUSTED_ORIGINS
    if not any(o.endswith(f'://{p}') for p in _FORBIDDEN_PROD_HOSTS)
]
for _dom in OFFICIAL_VERTYX_DOMAINS:
    _orig = f'https://{_dom}'
    if _orig not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(_orig)

# Evaluate here too: importing this module directly must remain safe even when
# base settings were imported by a different entry point.
PRIVATE_STORAGE = homologation_storage(config)
FILE_UPLOADS_ENABLED = PRIVATE_STORAGE['BACKEND'] != 'platform_core.uploads.DisabledStorage'
STORAGES = deepcopy(STORAGES)
STORAGES['default'] = deepcopy(PRIVATE_STORAGE)
STORAGES['default']['OPTIONS']['location'] = 'media'
PRIVATE_STORAGE['OPTIONS']['location'] = 'private'
if not FILE_UPLOADS_ENABLED:
    FILE_UPLOAD_HANDLERS = ['platform_core.uploads.DisabledUploadHandler']
MIDDLEWARE = [*MIDDLEWARE, 'platform_core.uploads.DisabledUploadsMiddleware']
TEMPLATES = deepcopy(TEMPLATES)
TEMPLATES[0]['OPTIONS']['context_processors'].append('platform_core.uploads.upload_context')

# Bloqueios rigorosos contra efeitos externos reais de produção em Homologação
ALLOW_PRODUCTION_EXTERNAL_CALLS = False
OUTBOUND_NOTIFICATIONS_ENABLED = False
EMAIL_BACKEND = 'django.core.mail.backends.dummy.EmailBackend'
FISCAL_SIMULATION_ENABLED = False
FISCAL_NFCE_LOCAL_ENABLED = False
FISCAL_NFSE_ADN_LIVE = False
FISCAL_NFSE_GATEWAY_LIVE = False
VAPID_PUBLIC_KEY = ''
VAPID_PRIVATE_KEY = ''
SESSION_COOKIE_NAME = 'vertyx_homologacao_sessionid'
CSRF_COOKIE_NAME = 'vertyx_homologacao_csrftoken'
COMMERCIAL_DEMO_ENABLED = True
