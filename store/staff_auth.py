import json
import os
from datetime import timedelta

from django.contrib.auth import authenticate, login, logout
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from .permissions import permissions_for_user

# A staff shift, not a coffee break: the admin is used all day and a half-hour
# timeout signed the owner out mid-edit. Set DJANGO_STAFF_SESSION_MINUTES to
# shorten it on a shared machine.
STAFF_SESSION_MINUTES = int(os.getenv("DJANGO_STAFF_SESSION_MINUTES", "1440"))


@ensure_csrf_cookie
@require_http_methods(["GET"])
def session(request):
    if not request.user.is_authenticated or not request.user.is_staff:
        return JsonResponse({"authenticated": False}, status=401)
    if not request.session.get("staff_expires_at"):
        expires_at = timezone.now() + timedelta(minutes=STAFF_SESSION_MINUTES)
        request.session["staff_expires_at"] = expires_at.isoformat()
        request.session.set_expiry(expires_at)
    return JsonResponse({"authenticated": True, "username": request.user.get_username(),
                         "is_owner": request.user.is_superuser,
                         "expires_at": request.session.get("staff_expires_at"),
                         "permissions": sorted(permissions_for_user(request.user))})


@csrf_protect
@require_http_methods(["POST"])
def sign_in(request):
    try:
        data = json.loads(request.body)
    except (ValueError, TypeError):
        return JsonResponse({"detail": "Invalid request."}, status=400)
    user = authenticate(request, username=data.get("username", ""), password=data.get("password", ""))
    if user is None or not user.is_staff or not user.is_active:
        return JsonResponse({"detail": "Invalid staff credentials."}, status=401)
    login(request, user)
    expires_at = timezone.now() + timedelta(minutes=STAFF_SESSION_MINUTES)
    request.session["staff_expires_at"] = expires_at.isoformat()
    request.session.set_expiry(expires_at)
    return JsonResponse({"authenticated": True, "username": user.get_username(),
                         "is_owner": user.is_superuser,
                         "expires_at": expires_at.isoformat(),
                         "permissions": sorted(permissions_for_user(user))})


@csrf_protect
@require_http_methods(["POST"])
def sign_out(request):
    logout(request)
    return JsonResponse({"authenticated": False})
