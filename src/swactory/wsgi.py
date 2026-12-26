"""The WSGI application, which gunicorn serves with `gunicorn swactory.wsgi`."""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "swactory.settings")

application = get_wsgi_application()
