# The store's API and admin. Built to run anywhere that takes a container:
# Render, Railway, Fly, a plain VPS. Nothing here is specific to one host.
FROM python:3.13-slim AS base

# Python writes no .pyc files and never buffers stdout, so container logs appear
# in the host's log viewer as they happen rather than in batches.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Pillow needs libjpeg and zlib at runtime to read the product photography, and
# psycopg needs libpq to reach PostgreSQL.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libjpeg62-turbo zlib1g libpq5 \
 && rm -rf /var/lib/apt/lists/*

# Requirements are copied on their own so the dependency layer is rebuilt only
# when they actually change, not on every edit to the application.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# Static files are baked into the image: the release is then self-contained and
# a restart never races a half-finished collectstatic. A throwaway key is used
# because settings refuse to load without one, and nothing is signed at build.
RUN DJANGO_DEBUG=1 DJANGO_SECRET_KEY=build-only YUVII_USE_SQLITE=1 \
    python manage.py collectstatic --noinput

# Uploads must survive a release, so this is a mount point, not image content.
VOLUME ["/app/media"]
ENV DJANGO_MEDIA_ROOT=/app/media

# Run as a non-root user: a container that is compromised should not be able to
# rewrite its own application code.
RUN useradd --create-home --uid 10001 appuser \
 && mkdir -p /app/media \
 && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

# seed_demo fills an empty database with the catalogue and does nothing once
# products exist, so a redeploy never overwrites what staff changed.
# Two workers suit a small instance; raise WEB_CONCURRENCY as the box grows.
# The timeout allows for slow upstreams such as Razorpay and the WhatsApp API.
CMD ["sh", "-c", "python manage.py migrate --noinput && python manage.py seed_demo && exec gunicorn config.wsgi:application --bind 0.0.0.0:${PORT:-8000} --workers ${WEB_CONCURRENCY:-2} --timeout 60 --access-logfile - --error-logfile -"]
