"""Serve Firebase's sign-in handler from this origin.

Firebase hosts the handler at `<project>.firebaseapp.com/__/auth/...`. Left
there it is a third-party origin to the storefront, and browser storage
partitioning stops it handing its result back: the popup never posts its
message and `getRedirectResult` never settles, so signing in hangs with no error
at all. Serving the same handler from this domain removes the problem, and is
Firebase's own recommendation.

In development Vite proxies these paths. This is the same thing for production,
where Django serves the built frontend and there is no dev server.

Deliberately narrow: only the two `/__/` prefixes Firebase uses, only GET and
HEAD, and only ever to the project named in the environment. It is not a
general-purpose proxy and must not become one.
"""

import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.http import Http404, HttpResponse
from django.views.decorators.clickjacking import xframe_options_sameorigin

# Passed straight through from Firebase's response; the rest is hop-by-hop or
# rewritten by Django itself.
_FORWARD_HEADERS = ("content-type", "cache-control", "etag", "last-modified", "expires")


# Firebase loads /__/auth/iframe inside the storefront to collect the sign-in
# result. Django's default X-Frame-Options: DENY made the browser refuse that
# frame, so Google sign-in returned and then never completed. SAMEORIGIN allows
# only this site to frame it, which is still a refusal to every other site.
@xframe_options_sameorigin
def firebase_auth_handler(request, path):
    """Proxy one file of Firebase's hosted auth handler."""
    project = os.getenv("FIREBASE_PROJECT_ID", "").strip()
    if not project:
        # Without a project there is nothing to proxy to, and guessing would
        # mean proxying to somebody else's Firebase project.
        raise Http404("Firebase sign-in is not configured for this store.")

    query = request.META.get("QUERY_STRING", "")
    target = f"https://{project}.firebaseapp.com/__/{path}"
    if query:
        target = f"{target}?{query}"

    upstream = Request(target, method=request.method)
    # The handler varies its response on these; everything else about the
    # browser's request is irrelevant to it and is not forwarded.
    for header in ("HTTP_ACCEPT", "HTTP_ACCEPT_LANGUAGE", "HTTP_USER_AGENT"):
        if value := request.META.get(header):
            upstream.add_header(header[5:].replace("_", "-").title(), value)

    try:
        with urlopen(upstream, timeout=15) as reply:
            body, status = reply.read(), reply.status
            headers = {k.lower(): v for k, v in reply.headers.items()}
    except HTTPError as error:
        # Firebase's own 404 for an unknown handler file is a real answer and is
        # passed on, rather than being dressed up as a store error.
        body, status = error.read(), error.code
        headers = {k.lower(): v for k, v in (error.headers or {}).items()}
    except (URLError, TimeoutError):
        return HttpResponse("Sign-in is temporarily unavailable.", status=502,
                            content_type="text/plain; charset=utf-8")

    response = HttpResponse(body, status=status,
                            content_type=headers.get("content-type", "application/octet-stream"))
    for name in _FORWARD_HEADERS:
        if name != "content-type" and name in headers:
            response[name] = headers[name]
    return response
