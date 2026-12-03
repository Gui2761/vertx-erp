import os
import sys
from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tecnolmed.settings")

application = get_asgi_application()

if "test" not in sys.argv:
    from platform_core.lifecycle import ensure_signal_handlers
    ensure_signal_handlers()
