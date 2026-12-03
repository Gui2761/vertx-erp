from django.apps import AppConfig


class PlatformCoreConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'platform_core'
    verbose_name = 'VERTYX · Plataforma'

    def ready(self):
        from .feature_flags import register_feature_flag_signals
        register_feature_flag_signals()
