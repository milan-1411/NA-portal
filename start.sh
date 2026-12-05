#!/bin/sh
# Container start: apply database changes, make sure the admin login exists, then serve on $PORT.
set -e
python manage.py migrate --noinput
python manage.py prepare_site
exec daphne -b 0.0.0.0 -p "${PORT:-8000}" --proxy-headers config.asgi:application
