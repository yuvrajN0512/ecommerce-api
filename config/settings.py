"""3D Evolution Django settings. PostgreSQL is the default database."""

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def flag(name: str, default: bool = False) -> bool:
    return os.getenv(name, "1" if default else "0").lower() in {"1", "true", "yes"}


def csv(name: str, default: str = "") -> list[str]:
    return [part.strip() for part in os.getenv(name, default).split(",") if part.strip()]


def origins(name: str, default: str = "") -> list[str]:
    """Trusted origins, with a scheme supplied when one is missing.

    Django 4 onwards refuses to start if an entry here has no scheme, and a
    host is exactly what a platform hands you: Render's `host` property is
    `example.onrender.com`. Rather than fail the deploy over a missing
    `https://`, add it — and use `http://` for a local address, where that is
    what a development server actually serves.
    """
    out = []
    for value in csv(name, default):
        if "://" in value:
            out.append(value)
            continue
        local = value.split(":")[0] in {"localhost", "127.0.0.1", "0.0.0.0", "[::1]"}
        out.append(f"{'http' if local else 'https'}://{value}")
    return out


DEBUG = flag("DJANGO_DEBUG")
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "")
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = "dev-only-change-before-deployment"
    else:
        raise RuntimeError("DJANGO_SECRET_KEY is required when DJANGO_DEBUG is false")

ALLOWED_HOSTS = csv("DJANGO_ALLOWED_HOSTS", "127.0.0.1,localhost")
# The platform's health check calls the container directly as localhost. The
# proxy in front only forwards requests addressed to the configured domains,
# so outside traffic never arrives under these names.
for _local in ("localhost", "127.0.0.1"):
    if _local not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(_local)
CSRF_TRUSTED_ORIGINS = origins("DJANGO_CSRF_TRUSTED_ORIGINS", "http://localhost:4173,http://127.0.0.1:4173,http://localhost:4180,http://127.0.0.1:4180,http://localhost:4182,http://127.0.0.1:4182,http://localhost:5173,http://127.0.0.1:5173")
# Render's service-reference host is internal; requests and health checks use
# its public hostname. Keep explicit custom domains and add the platform host.
RENDER_EXTERNAL_HOSTNAME = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
if RENDER_EXTERNAL_HOSTNAME:
    if RENDER_EXTERNAL_HOSTNAME not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(RENDER_EXTERNAL_HOSTNAME)
    render_origin = f"https://{RENDER_EXTERNAL_HOSTNAME}"
    if render_origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(render_origin)
CORS_ALLOWED_ORIGINS = origins("DJANGO_CORS_ALLOWED_ORIGINS", "http://localhost:4173,http://127.0.0.1:4173,http://localhost:4180,http://127.0.0.1:4180,http://localhost:4182,http://127.0.0.1:4182,http://localhost:5173,http://127.0.0.1:5173")
CORS_ALLOW_CREDENTIALS = True

# Render names a service twice: the public hostname a browser uses, and an
# internal one its own health checks come in on. A check arriving on the
# internal name would otherwise be refused as a bad Host header, the service
# would never be marked healthy, and the deploy would fail with nothing in the
# log but a 400. These are set by the platform; on any other host they are
# simply absent and nothing changes.
for _render_host in (os.getenv("RENDER_EXTERNAL_HOSTNAME", ""), os.getenv("RENDER_SERVICE_NAME", "")):
    _render_host = _render_host.strip()
    if _render_host and _render_host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(_render_host)

_render_url = os.getenv("RENDER_EXTERNAL_URL", "").strip()
if _render_url and _render_url not in CSRF_TRUSTED_ORIGINS:
    CSRF_TRUSTED_ORIGINS.append(_render_url)

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "corsheaders",
    "store",
]

MIDDLEWARE = [
    # First, so a request to www. is moved before anything else answers it.
    "store.middleware.CanonicalHostMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # WhiteNoise serves the admin's CSS and JS straight from the application, so
    # a deployment needs no separate web server for static files. It has to sit
    # immediately after SecurityMiddleware and before everything else.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    # Django's, except a cookie for a session that no longer exists is not
    # deleted: that is what signed shoppers out straight after Google sign-in.
    "store.middleware.StoreSessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
    ]},
}]
WSGI_APPLICATION = "config.wsgi.application"

if flag("YUVII_USE_SQLITE"):
    # Only for local development and tests when PostgreSQL is unavailable.
    DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": BASE_DIR / "db.sqlite3"}}
else:
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("POSTGRES_DB", "yuvii"),
        "USER": os.getenv("POSTGRES_USER", "yuvii"),
        "PASSWORD": os.getenv("POSTGRES_PASSWORD", ""),
        "HOST": os.getenv("POSTGRES_HOST", "127.0.0.1"),
        "PORT": os.getenv("POSTGRES_PORT", "5432"),
        "CONN_MAX_AGE": 60,
    }}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

REST_FRAMEWORK = {
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 120,
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework.authentication.SessionAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_THROTTLE_CLASSES": ["rest_framework.throttling.AnonRateThrottle"],
    # 120/hour stays the default, so production is unchanged. Development can raise
    # it via DJANGO_ANON_THROTTLE in .env, because a single page load costs several
    # requests and testing otherwise exhausts the budget in minutes.
    # `contact` is the storefront enquiry form, which a stranger can write to.
    "DEFAULT_THROTTLE_RATES": {
        "anon": os.getenv("DJANGO_ANON_THROTTLE", "120/hour"),
        "contact": os.getenv("DJANGO_CONTACT_THROTTLE", "10/hour"),
    },
}

LANGUAGE_CODE = "en-in"
TIME_ZONE = "Asia/Kolkata"
USE_I18N = True
USE_TZ = True
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "media/"
# Uploads must outlive a deployment. Most hosts give the application an empty
# filesystem on every release, so in production this points at a mounted disk
# or a shared volume; locally it stays beside the code.
MEDIA_ROOT = Path(os.getenv("DJANGO_MEDIA_ROOT", BASE_DIR / "media"))
# Whether this process serves uploaded files itself. Off by default, because a
# real deployment puts a CDN or object store in front of them; on for a small
# host where nothing else would serve them at all.
SERVE_MEDIA = flag("DJANGO_SERVE_MEDIA")

# The built storefront, served by this process when it is present.
#
# The staff dashboard is a route inside that same bundle and signs in with a
# Django session cookie set to SameSite=Lax. A browser will not attach a Lax
# cookie to a cross-site request, so hosting the frontend on a second domain
# would let the login appear to succeed and then refuse every request after
# it. Serving both from here keeps the cookie first-party and removes the
# need for any CORS configuration at all.
FRONTEND_DIST = Path(os.getenv("DJANGO_FRONTEND_DIST", BASE_DIR.parent / "frontend" / "dist" / "client"))
SERVE_FRONTEND = (FRONTEND_DIST / "index.html").exists()
if SERVE_FRONTEND:
    # WhiteNoise serves the hashed asset files at the root of the domain; the
    # catch-all in urls.py handles the routes the browser resolves itself.
    WHITENOISE_ROOT = FRONTEND_DIST
    # Off so "/" reaches store.seo.frontend_shell like every other page and
    # gets the homepage's own title, description and structured data.
    WHITENOISE_INDEX_FILE = False
# The public address, e.g. https://3devolution.in. Canonical links, the sitemap
# and link previews are written against it; without it they use the host the
# request arrived on, which behind a proxy may not be the one to index.
SITE_URL = os.getenv("SITE_URL", "").strip().rstrip("/")
# Set on the test environment: every page says noindex and robots.txt
# disallows everything, so the staging copy never appears in search results.
SEO_NOINDEX = flag("SEO_NOINDEX")
# The token from Google Search Console's "HTML tag" verification method, i.e.
# the content="..." part only. Unset writes no tag; DNS verification needs none.
GOOGLE_SITE_VERIFICATION = os.getenv("GOOGLE_SITE_VERIFICATION", "").strip()
# Other names this deployment answers on, e.g. www.3devolution.in. A request to
# one is sent to SITE_URL with a 301, which search engines treat as "this moved
# for good" and merge into the one address; a 302 tells them to keep both.
SEO_REDIRECT_HOSTS = {host.lower() for host in csv("SEO_REDIRECT_HOSTS", "")}
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    # Hashes each file's name and serves it compressed, so browsers can cache
    # for a year and still pick up a new release immediately.
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
if not DEBUG:
    # The host terminates TLS and forwards the original scheme in this header;
    # without it Django believes every request arrived over plain HTTP and
    # redirects forever.
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = flag("DJANGO_SECURE_SSL_REDIRECT", True)
    # The health check is plain HTTP inside the container; a redirect to
    # https://localhost would fail it and roll every release back.
    SECURE_REDIRECT_EXEMPT = [r"^health/$"]
    # Six months, and only once the domain is known to serve HTTPS correctly:
    # a browser that sees this will refuse plain HTTP for that long.
    SECURE_HSTS_SECONDS = int(os.getenv("DJANGO_HSTS_SECONDS", "15552000"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = flag("DJANGO_HSTS_SUBDOMAINS", True)
    SECURE_HSTS_PRELOAD = flag("DJANGO_HSTS_PRELOAD", False)
