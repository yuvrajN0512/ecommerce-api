"""Customer sign-in, backed by Firebase Google sign-in.

The browser signs in with Google through Firebase and receives an ID token. That
token is sent here once and verified against Google's signing certificates: a
client can claim any identity it likes, so nothing about the customer is trusted
until the signature, audience, issuer and expiry all check out.

What comes back is a session cookie, not the token. The token is short-lived and
would have to be refreshed and re-sent on every call; a Django session is the
same mechanism the staff side already uses, so one CSRF and session setup covers
both.
"""

import json
import os
import threading

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from .models import Customer

SESSION_KEY = "customer_id"

_init_lock = threading.Lock()
_app = None


class NotConfigured(RuntimeError):
    """Firebase credentials are absent, so no sign-in can be verified."""


def _firebase_app():
    """The Firebase app, created once.

    Credentials come from GOOGLE_APPLICATION_CREDENTIALS (a service-account JSON
    path) or FIREBASE_CREDENTIALS (the JSON itself, for hosts that only offer
    environment variables). Without either, sign-in fails loudly rather than
    quietly accepting whatever the browser sent.
    """
    global _app
    if _app is not None:
        return _app
    with _init_lock:
        if _app is not None:
            return _app
        import firebase_admin
        from firebase_admin import credentials

        raw = os.getenv("FIREBASE_CREDENTIALS", "").strip()
        path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
        if raw:
            cred = credentials.Certificate(json.loads(raw))
        elif path and os.path.exists(path):
            cred = credentials.Certificate(path)
        else:
            raise NotConfigured(
                "Set FIREBASE_CREDENTIALS or GOOGLE_APPLICATION_CREDENTIALS to the "
                "service account for this Firebase project."
            )
        _app = firebase_admin.initialize_app(cred, name="storefront")
        return _app


def verify_id_token(token):
    """The token's claims, or a ValueError naming what was wrong with it.

    `check_revoked` catches a session the owner has disabled in the Firebase
    console, which a signature check alone would still accept until it expired.
    """
    from firebase_admin import auth

    try:
        return auth.verify_id_token(token, app=_firebase_app(), check_revoked=True)
    except NotConfigured:
        raise
    except Exception as error:  # firebase-admin raises several unrelated types
        raise ValueError(str(error)) from error


def current_customer(request):
    """The signed-in customer, or None. Never raises on a stale session."""
    customer_id = request.session.get(SESSION_KEY)
    if not customer_id:
        return None
    return Customer.objects.filter(pk=customer_id).first()


def enforce_csrf(request):
    """Reject a cross-site POST made with somebody's session cookie.

    DRF only enforces CSRF when it has authenticated a Django user, and a
    customer is a Customer row rather than one, so nothing would check this
    otherwise. SESSION_COOKIE_SAMESITE="Lax" already stops the cookie riding
    along on a cross-site POST in a current browser; this is the second lock,
    for older ones and for anything that relaxes SameSite later.

    Returns a reason string when the request should be refused, else None.
    """
    from django.middleware.csrf import CsrfViewMiddleware

    reason = {"value": None}

    class _Check(CsrfViewMiddleware):
        def _reject(self, request, reason_text):
            reason["value"] = reason_text
            return None

    _Check(lambda request: None).process_view(request, None, (), {})
    return reason["value"]


def _shape(customer):
    return {
        "authenticated": True,
        "email": customer.email,
        "name": customer.name,
        "photo_url": customer.photo_url,
        "mobile": customer.mobile,
    }


@ensure_csrf_cookie
@require_http_methods(["GET"])
def session(request):
    """Who is signed in. Also plants the CSRF cookie the sign-in POST needs."""
    customer = current_customer(request)
    if customer is None:
        return JsonResponse({"authenticated": False}, status=200)
    return JsonResponse(_shape(customer))


@csrf_protect
@require_http_methods(["POST"])
def sign_in(request):
    try:
        token = json.loads(request.body).get("id_token", "")
    except (ValueError, TypeError):
        return JsonResponse({"detail": "Invalid request."}, status=400)
    if not token:
        return JsonResponse({"detail": "Sign in with Google to continue."}, status=400)

    try:
        claims = verify_id_token(token)
    except NotConfigured as error:
        # A deployment problem, not the shopper's: say so rather than blaming them.
        return JsonResponse({"detail": str(error)}, status=503)
    except ValueError:
        return JsonResponse({"detail": "That sign-in could not be verified. Please try again."}, status=401)

    email = (claims.get("email") or "").strip()
    if not email or not claims.get("email_verified", False):
        return JsonResponse({"detail": "This Google account has no verified email address."}, status=403)

    # Keyed on the Firebase UID, so changing the Google address keeps the history.
    customer, _ = Customer.objects.update_or_create(
        firebase_uid=claims["uid"],
        defaults={"email": email, "name": (claims.get("name") or "").strip()[:120],
                  "photo_url": (claims.get("picture") or "")[:200]},
    )
    # A new session id on sign-in, so a fixed session cookie cannot be reused.
    request.session.cycle_key()
    request.session[SESSION_KEY] = customer.pk
    return JsonResponse(_shape(customer))


@csrf_protect
@require_http_methods(["POST"])
def sign_out(request):
    request.session.flush()
    return JsonResponse({"authenticated": False})
