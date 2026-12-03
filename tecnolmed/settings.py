"""
Configurações do projeto TECNOLMED Gestão Clínica (ERP de assistência técnica).
"""
from pathlib import Path
from decouple import config, Csv
from django.core.exceptions import ImproperlyConfigured
from .deployment import (
    configure_caches,
    homologation_storage,
    postgres_database,
    resolve_vertyx_env,
    upload_storage,
    validate_public_settings,
)

BASE_DIR = Path(__file__).resolve().parent.parent

MUNICIPAL_HEALTH_ENCRYPTION_KEY = config('MUNICIPAL_HEALTH_ENCRYPTION_KEY', default='')

RENDER_EXTERNAL_HOSTNAME = config("RENDER_EXTERNAL_HOSTNAME", default=None)
FLY_APP_NAME = config("FLY_APP_NAME", default=None)
DEBUG = config("DEBUG", default=not bool(RENDER_EXTERNAL_HOSTNAME or FLY_APP_NAME), cast=bool)
VERTYX_ENV = resolve_vertyx_env(config, DEBUG, config("DJANGO_SETTINGS_MODULE", default=""))
APP_RELEASE = config("FLY_IMAGE_REF", default=config("RELEASE_SHA", default="dev"))
SECRET_KEY = config("SECRET_KEY", default="dev-secret-key-nao-use-em-producao" if DEBUG else '')
ALLOWED_HOSTS = config("ALLOWED_HOSTS", default="localhost,127.0.0.1" if DEBUG else '', cast=Csv())
CSRF_TRUSTED_ORIGINS = config('CSRF_TRUSTED_ORIGINS', default='', cast=Csv())
# Optional one-time bootstrap gate for the first VERTYX platform administrator.
# Keep this value in the process environment/secret store, never in source control.
PLATFORM_BOOTSTRAP_TOKEN = config('PLATFORM_BOOTSTRAP_TOKEN', default='')

# O Render/Fly injeta automaticamente o nome público do serviço;
# adicionamos aos hosts/origens confiáveis sem precisar editar nada manualmente.
if RENDER_EXTERNAL_HOSTNAME:
    ALLOWED_HOSTS.append(RENDER_EXTERNAL_HOSTNAME)
    CSRF_TRUSTED_ORIGINS.append(f'https://{RENDER_EXTERNAL_HOSTNAME}')

if FLY_APP_NAME:
    fly_hostname = f'{FLY_APP_NAME}.fly.dev'
    if fly_hostname not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(fly_hostname)
    fly_origin = f'https://{fly_hostname}'
    if fly_origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(fly_origin)

_PROD_DOMAINS = [
    'vertyxerp.com.br',
    'www.vertyxerp.com.br',
    'app.vertyxerp.com.br',
    'vertyx-erp.fly.dev',
]
_HOMOLOG_DOMAINS = [
    'homologacao.vertyxerp.com.br',
    'homolog.vertyxerp.com.br',
    'vertyx-erp-homologacao.fly.dev',
]
_LEGACY_DOMAINS = [
    'tecnolmed-erp.onrender.com',
    'vertyx-erp.onrender.com',
]
if VERTYX_ENV == 'producao':
    OFFICIAL_VERTYX_DOMAINS = [*_PROD_DOMAINS, *_LEGACY_DOMAINS]
elif VERTYX_ENV == 'homologacao':
    OFFICIAL_VERTYX_DOMAINS = [*_HOMOLOG_DOMAINS]
else:
    OFFICIAL_VERTYX_DOMAINS = [*_PROD_DOMAINS, *_HOMOLOG_DOMAINS, *_LEGACY_DOMAINS]

for domain in OFFICIAL_VERTYX_DOMAINS:
    if domain not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(domain)
    origin = f'https://{domain}'
    if origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(origin)

validate_public_settings(SECRET_KEY, ALLOWED_HOSTS, CSRF_TRUSTED_ORIGINS, DEBUG)

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "widget_tweaks",
    "django_htmx",
    # apps do sistema
    "contas",
    "clientes",
    "equipamentos",
    "core",
    "ordens",
    "platform_core",
    "gestao",
    "operacao",
    "rh_municipal",
    "commercial",
    "fiscal",
]

MIDDLEWARE = [
    "platform_core.security_middleware.HackerProbeBlockerMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "platform_core.security_middleware.SecurityHeadersMiddleware",
    "platform_core.middleware.SmartGZipMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "platform_core.security_middleware.RateLimitAndBruteForceMiddleware",
    "platform_core.middleware.OrganizationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django_htmx.middleware.HtmxMiddleware",
]

ROOT_URLCONF = "tecnolmed.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "operacao.navigation.menu",
                "platform_core.contingency.context",
                "platform_core.feature_flags.context",
            ],
        },
    },
]

# Em produção, ativa cache em memória dos templates compilados para reduzir latência
if not DEBUG:
    TEMPLATES[0]['APP_DIRS'] = False
    TEMPLATES[0]['OPTIONS']['loaders'] = [
        (
            'django.template.loaders.cached.Loader',
            [
                'django.template.loaders.filesystem.Loader',
                'django.template.loaders.app_directories.Loader',
            ],
        ),
    ]

WSGI_APPLICATION = "tecnolmed.wsgi.application"

DATABASES = {'default': postgres_database(config, DEBUG)}

AUTH_USER_MODEL = "contas.Usuario"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "pt-br"
TIME_ZONE = config("TIME_ZONE", default="America/Maceio")
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage'},
}
WHITENOISE_MANIFEST_STRICT = False

MEDIA_URL = "/media/"
MEDIA_ROOT = Path(config('MEDIA_ROOT', default=str(BASE_DIR / 'media')))
PRIVATE_MEDIA_ROOT = Path(config("PRIVATE_MEDIA_ROOT", default=str(BASE_DIR / "media_private")))
# Definição BACKEND/OPTIONS opcional de Django Storage (ex.: bucket privado S3).
# Credenciais devem vir do ambiente/provedor, nunca de valores versionados.
PRIVATE_STORAGE = (homologation_storage(config)
    if config('DJANGO_SETTINGS_MODULE', default='') == 'tecnolmed.homologation_settings'
    else upload_storage(config, DEBUG))
if PRIVATE_STORAGE:
    from copy import deepcopy
    STORAGES['default'] = deepcopy(PRIVATE_STORAGE)
    STORAGES['default']['OPTIONS']['location'] = 'media'
    PRIVATE_STORAGE['OPTIONS']['location'] = 'private'
# Compatibilidade da variável legada; o PDF usa Organization.logo_key.
TECNOLMED_LOGO_PATH = config("TECNOLMED_LOGO_PATH", default="")

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGIN_URL = "contas:login"
LOGIN_REDIRECT_URL = "platform_core:home"
LOGOUT_REDIRECT_URL = "contas:login"

# Segurança para rodar atrás do proxy HTTPS do Render (ou qualquer PaaS
# equivalente). Em desenvolvimento local (DEBUG=True) isso fica desativado.
# Configuração de Sessão Segura e Ciberdefesa
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_SAMESITE = 'Lax'
SESSION_COOKIE_AGE = 43200  # 12 horas (limite estrito contra Session Hijacking)
SESSION_EXPIRE_AT_BROWSER_CLOSE = True

if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_REDIRECT_EXEMPT = [r'^health(/live|/ready)?/$']
    SECURE_HSTS_SECONDS = 31536000  # 1 ano de HSTS estrito
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_BROWSER_XSS_FILTER = True
    X_FRAME_OPTIONS = 'DENY'
    # Com múltiplas instâncias sem Redis, sessões em DB garantem zero divergência de estado entre máquinas.
    SESSION_ENGINE = (
        'django.contrib.sessions.backends.cached_db'
        if config('REDIS_URL', default='').strip()
        else 'django.contrib.sessions.backends.db'
    )

CACHES = {
    'default': configure_caches(config, VERTYX_ENV)
}

from platform_core.logging_utils import logging_config
LOGGING = logging_config(config('LOG_LEVEL', default='INFO'))

# Formatação de datas e números no padrão brasileiro
USE_THOUSAND_SEPARATOR = True
DATE_FORMAT = "d/m/Y"
DATETIME_FORMAT = "d/m/Y H:i"
SHORT_DATE_FORMAT = "d/m/Y"

# Desativado na versão candidata. O entrypoint de contingência é explícito.
CONTINGENCIA_JORNADA_CONTRATUAL = False

# Configuração de E-mail Transacional (Recuperação de Senha e Notificações)
EMAIL_BACKEND = config("EMAIL_BACKEND", default="django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = config("EMAIL_HOST", default="localhost")
EMAIL_PORT = config("EMAIL_PORT", default=587, cast=int)
EMAIL_USE_TLS = config("EMAIL_USE_TLS", default=True, cast=bool)
EMAIL_USE_SSL = config("EMAIL_USE_SSL", default=False, cast=bool)
EMAIL_HOST_USER = config("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = config("EMAIL_HOST_PASSWORD", default="")
DEFAULT_FROM_EMAIL = config("DEFAULT_FROM_EMAIL", default="VERTYX ERP <vertyxsuporte@gmail.com>")
EMAIL_TIMEOUT = config("EMAIL_TIMEOUT", default=10, cast=int)

# Motor Universal de NFS-e (Padrão Nacional SEFIN/ADN + Gateways Multi-Município)
import sys as _sys
_RUNNING_TESTS = "test" in _sys.argv or "pytest" in _sys.modules
ALLOW_PRODUCTION_EXTERNAL_CALLS = (VERTYX_ENV == "producao") and not _RUNNING_TESTS
OUTBOUND_NOTIFICATIONS_ENABLED = config("OUTBOUND_NOTIFICATIONS_ENABLED", default=(VERTYX_ENV != "homologacao"), cast=bool)
FISCAL_NFSE_ADN_LIVE = config("FISCAL_NFSE_ADN_LIVE", default=(VERTYX_ENV == "producao" and not _RUNNING_TESTS), cast=bool)
FISCAL_NFSE_GATEWAY_LIVE = config("FISCAL_NFSE_GATEWAY_LIVE", default=(VERTYX_ENV == "producao" and not _RUNNING_TESTS), cast=bool)
NUVEM_FISCAL_CLIENT_ID = config("NUVEM_FISCAL_CLIENT_ID", default="")
NUVEM_FISCAL_CLIENT_SECRET = config("NUVEM_FISCAL_CLIENT_SECRET", default="")
FOCUS_NFE_TOKEN = config("FOCUS_NFE_TOKEN", default="")

# Web Push (VAPID) e sincronização SSE em tempo real
VAPID_PUBLIC_KEY = config("VAPID_PUBLIC_KEY", default="")
VAPID_PRIVATE_KEY = config("VAPID_PRIVATE_KEY", default="")
VAPID_SUBJECT = config("VAPID_SUBJECT", default="mailto:suporte@vertyxerp.com.br")
