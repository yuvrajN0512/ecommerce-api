from django.conf import settings
from django.contrib.sessions.middleware import SessionMiddleware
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
