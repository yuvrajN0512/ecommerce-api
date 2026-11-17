from django.conf import settings
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import HttpResponsePermanentRedirect
from django.utils.cache import patch_vary_headers


class StoreSessionMiddleware(SessionMiddleware):
    """Django's session middleware, minus deleting a cookie it merely failed to find.

    Signing in replaces the session, which removes the old session row. Stock
    Django answers any request still carrying the old cookie with "delete this
    cookie". When that request had left before the sign-in answered and came
    back after it, the browser obeyed and threw away the brand-new session: the
    server had signed the shopper in and they were signed out a second later.

    An unknown session id is harmless -- it reads as signed out until a sign-in
    replaces it -- so it is left alone. A cookie is still deleted when a session
    is deliberately emptied, which is what signing out does.
    """

    def process_response(self, request, response):
        session = getattr(request, "session", None)
        if (session is not None and settings.SESSION_COOKIE_NAME in request.COOKIES
                and not session.modified and session.is_empty()):
            if session.accessed:
                patch_vary_headers(response, ("Cookie",))
            return response
        return super().process_response(request, response)


class CanonicalHostMiddleware:
    """Moves a request on another name of the store (www.) to SITE_URL with a 301,
    and marks API responses noindex.

    Only names listed in SEO_REDIRECT_HOSTS are moved, so the container's own
    health check and the staging hosts are never redirected by accident.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # The raw header, not get_host(): this runs before host validation and
        # must not raise on a name it is only going to compare.
        host = request.META.get("HTTP_HOST", "").split(":")[0].lower()
        if settings.SITE_URL and host in settings.SEO_REDIRECT_HOSTS:
            return HttpResponsePermanentRedirect(settings.SITE_URL + request.get_full_path())
        response = self.get_response(request)
        # robots.txt lets crawlers fetch the public API so they can render the
        # storefront; this keeps the raw JSON itself out of search results.
        if request.path.startswith("/api/"):
            response.headers.setdefault("X-Robots-Tag", "noindex")
        return response
