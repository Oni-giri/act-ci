"""Who may use the admin pages and the admin JSON API, and the checks on forms that change data.

The admin pages (``ui_routes``) and ``/admin/api`` share these rules. They differ only in how
they answer: a signed-out page ``GET`` redirects to the login page, while ``/admin/api`` always
answers with JSON and a ``code`` the app can act on.
"""

from __future__ import annotations

from urllib.parse import quote, urlparse

from fastapi import Request
from starlette._utils import get_route_path
from starlette.responses import Response

from act_ci.admin_access import (
    REFUSED_MESSAGE,
    AdminAccess,
    is_this_computer,
    parse_ip,
    peer_address,
)
from act_ci.models import ApiError, ForbiddenError, UnauthorizedError
from act_ci.security import (
    ADMIN_SESSION_COOKIE_NAME,
    AdminSessionSigner,
    CSRF_COOKIE_NAME,
    CsrfSigner,
)

BEARER_REJECTED_MESSAGE = "Bearer tokens cannot access admin UI routes"
LOGIN_REQUIRED_MESSAGE = "Admin login required"
# /admin/api requests that change data send their CSRF token in this header.
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class AdminLoginRedirect(Exception):
    """Raised when an unauthenticated browser hits a standalone Admin UI page."""

    def __init__(self, location: str) -> None:
        super().__init__(location)
        self.location = location


class AdminApiError(ApiError):
    """An ``/admin/api`` error with a ``code`` the app can act on."""

    def __init__(self, status_code: int, detail: str, code: str) -> None:
        super().__init__(status_code, detail)
        self.code = code


def safe_next_path(raw_next: str | None) -> str:
    if not raw_next:
        return "/runs"
    cleaned = raw_next.strip()
    if (
        not cleaned.startswith("/")
        or cleaned.startswith("//")
        or cleaned.startswith("/\\")
        or "://" in cleaned
        or any(ch in cleaned for ch in ("\r", "\n", "\x00"))
    ):
        return "/runs"
    if cleaned.startswith("/login") or cleaned.startswith("/logout"):
        return "/runs"
    return cleaned


def is_https_request(request: Request) -> bool:
    return (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "")
        .split(",", 1)[0]
        .strip()
        .lower()
        == "https"
    )


def client_ip_for_login(request: Request) -> str:
    """The address to limit failed logins by.

    Only a proxy on this computer, or a login proxy, can say who the client is. Use the last
    address, because that's the one the proxy added: the client can make up any before it.
    """
    peer = peer_address(request)
    if peer is None:
        return "unknown"
    access: AdminAccess = request.app.state.admin_access
    if is_this_computer(peer) or access.is_login_proxy(peer):
        forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
        client = parse_ip(forwarded.rpartition(",")[2].strip())
        if client is not None:
            return str(client)
    return str(peer)


def _reject_bearer(request: Request, auth: str) -> ForbiddenError:
    """Record a bearer token sent to an admin route, and return the error to raise."""
    # Also record attempted bearer access against admin UI in audit log if token is parseable
    svc = request.app.state.service
    try:
        p = svc.authenticate_bearer(
            auth,
            source="api",
            attempted_action=f"admin.rejected:{request.method}:{request.url.path}",
        )
        svc.db.append_audit(
            source="api",
            token_id=p.token_id,
            token_name=p.token_name,
            role=p.role,
            action=f"admin.rejected:{request.method}:{request.url.path}",
            result="denied:admin_route_forbids_bearer",
        )
    except ApiError:
        pass
    return ForbiddenError(BEARER_REJECTED_MESSAGE)


def require_admin_ui(request: Request) -> None:
    """Reject bearer tokens on all UI routes, and enforce optional standalone admin login."""
    auth = request.headers.get("authorization")
    if auth:
        raise _reject_bearer(request, auth)

    admin_session: AdminSessionSigner | None = getattr(
        request.app.state, "admin_session", None
    )
    path = get_route_path(request.scope)
    if path == "/healthz" or path.startswith("/ui-assets/"):
        return
    if admin_session is None:
        access: AdminAccess = request.app.state.admin_access
        if not access.allowed_without_password(request):
            raise ForbiddenError(REFUSED_MESSAGE)
        return
    if path in ("/login", "/logout"):
        return

    cookie_val = request.cookies.get(ADMIN_SESSION_COOKIE_NAME)
    if admin_session.verify(cookie_val):
        return

    if request.method in ("GET", "HEAD") and not path.endswith("/live"):
        target = path + (f"?{request.url.query}" if request.url.query else "")
        safe_target = safe_next_path(target)
        raise AdminLoginRedirect(f"/login?next={quote(safe_target, safe='')}")
    raise UnauthorizedError(LOGIN_REQUIRED_MESSAGE)


def require_admin_api(request: Request) -> None:
    """The admin pages' access rules, answered as JSON for every method (``/admin/api``).

    Bearer tokens get ``403 bearer_rejected`` (and are recorded, as on the pages). Without a
    password, a client the pages would refuse gets ``403 access_refused`` with the same message.
    With a password, a client without a valid session gets ``401 login_required``, even for
    ``GET``: ``fetch`` can't use a redirect to the login page.
    """
    auth = request.headers.get("authorization")
    if auth:
        refused = _reject_bearer(request, auth)
        raise AdminApiError(refused.status_code, refused.detail, "bearer_rejected")

    admin_session: AdminSessionSigner | None = getattr(
        request.app.state, "admin_session", None
    )
    if admin_session is None:
        access: AdminAccess = request.app.state.admin_access
        if not access.allowed_without_password(request):
            raise AdminApiError(403, REFUSED_MESSAGE, "access_refused")
        return
    if admin_session.verify(request.cookies.get(ADMIN_SESSION_COOKIE_NAME)):
        return
    raise AdminApiError(401, LOGIN_REQUIRED_MESSAGE, "login_required")


def _effective_request_host(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-host")
    if forwarded:
        return forwarded.split(",", 1)[0].strip().lower()
    host = request.headers.get("host")
    if host:
        return host.strip().lower()
    return request.url.netloc.lower()


def verify_same_origin_headers(request: Request) -> None:
    """Enforce same-origin headers on state-changing UI requests.

    Safari (even with no extensions) can send ``Origin: null`` on legitimate
    same-origin form POSTs (e.g. Private Browsing, tracking protection, or
    post-redirect) while still sending ``Sec-Fetch-Site: same-origin`` and/or a
    same-host ``Referer``. Allow ``Origin: null`` only when one of those
    same-origin signals matches; always reject cross-site Fetch Metadata and
    always enforce the HttpOnly CSRF cookie + HMAC token in ``require_csrf``.
    """
    expected_host = _effective_request_host(request)
    if not expected_host:
        return

    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
        raise ForbiddenError(
            f"Cross-origin request rejected (Sec-Fetch-Site: {sec_fetch_site})"
        )

    referer = request.headers.get("referer")
    referer_host_matches = False
    if referer:
        parsed_ref = urlparse(referer.strip())
        if not parsed_ref.netloc or parsed_ref.netloc.lower() != expected_host:
            raise ForbiddenError("Cross-origin request rejected (Referer mismatch)")
        referer_host_matches = True

    origin = request.headers.get("origin")
    if origin:
        if origin.strip().lower() == "null":
            if sec_fetch_site == "same-origin" or referer_host_matches:
                return
            raise ForbiddenError("Cross-origin request rejected (null Origin)")
        parsed = urlparse(origin.strip())
        if not parsed.netloc or parsed.netloc.lower() != expected_host:
            raise ForbiddenError("Cross-origin request rejected (Origin mismatch)")


def require_csrf(request: Request, csrf_token: str | None) -> None:
    verify_same_origin_headers(request)
    signer: CsrfSigner = request.app.state.csrf
    session_id = request.cookies.get(CSRF_COOKIE_NAME) or ""
    if not CsrfSigner.is_valid_session_id(session_id):
        raise ForbiddenError("Invalid or missing CSRF session cookie")
    if not signer.verify(csrf_token, session_id=session_id):
        raise ForbiddenError("Invalid or missing CSRF token")


def csrf_session_id(request: Request) -> tuple[str, bool]:
    """The browser's CSRF session ID, or a new one. Returns ``(session_id, is_new)``.

    A valid existing cookie is always kept, so pages and tabs that fetch a token at the same time
    never invalidate each other's tokens."""
    existing = request.cookies.get(CSRF_COOKIE_NAME)
    if CsrfSigner.is_valid_session_id(existing):
        return existing, False  # type: ignore[return-value]
    signer: CsrfSigner = request.app.state.csrf
    return signer.generate_session_id(), True


def set_csrf_cookie(response: Response, request: Request, session_id: str) -> None:
    signer: CsrfSigner = request.app.state.csrf
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=session_id,
        max_age=signer.ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
        path="/",
    )


def require_admin_api_csrf(request: Request) -> None:
    """The CSRF and origin checks for every ``/admin/api`` request that may change data.

    ``admin_api.SecurityHeadersMiddleware`` runs it before any of the body is read, and the router
    again as a dependency. The origin check comes first:

    - ``403 origin_rejected``: another site sent it (``Sec-Fetch-Site``, ``Origin`` or
      ``Referer``), with the Safari ``Origin: null`` allowance of ``verify_same_origin_headers``.
    - ``403 csrf_invalid``: the CSRF cookie or the ``X-CSRF-Token`` header is missing, expired or
      doesn't match. The app gets a new token from ``/admin/api/session`` and tries once more:
      nothing was done.
    """
    if request.method in SAFE_METHODS:
        return
    try:
        verify_same_origin_headers(request)
    except ForbiddenError as refused:
        raise AdminApiError(403, refused.detail, "origin_rejected") from None
    signer: CsrfSigner = request.app.state.csrf
    session_id = request.cookies.get(CSRF_COOKIE_NAME) or ""
    if not CsrfSigner.is_valid_session_id(session_id):
        raise AdminApiError(403, "Invalid or missing CSRF session cookie", "csrf_invalid")
    if not signer.verify(request.headers.get(CSRF_HEADER), session_id=session_id):
        raise AdminApiError(403, "Invalid or missing CSRF token", "csrf_invalid")
