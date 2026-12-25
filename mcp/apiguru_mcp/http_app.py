"""Remote (streamable HTTP) deployment of the Apiguru MCP server.

MCP endpoints on one host:

* `/trends`   Standalone read-only weekly report on hosted deployments.
* `/mcp`      keyless. Anyone can call it; the gateway serves a small free
              probe budget, then answers 402. Send `X-API-KEY`
              to bill an existing account instead.
* `/account`  OAuth 2.1 protected. For clients that cannot send headers
              (claude.ai, Claude Desktop connectors, ChatGPT connectors). The client discovers the
              authorization server, registers itself, sends the user to our
              login page, and every tool call then carries a bearer token
              that maps to one Apiguru account. Only mounted when
              `APIGURU_OAUTH_ENABLED=true`.

A remote server serves many callers at once, so the API key cannot come from
an environment variable the way it does in stdio mode. The middleware here
lifts `X-API-KEY` off each incoming request into a ContextVar that client.py
reads for the duration of that request, and does the same for the caller's
address.

The transport runs STATELESS by default. In the SDK's stateful mode the tool
handlers run inside a per-session task that is spawned by the request which
created the session (`initialize`), and a task's ContextVars are a snapshot
taken at spawn time -- so a key, address or bearer token sent on a later
request would never be seen. Stateless mode spawns the handler from each
request, so per-request context propagates exactly. Nothing here needs
session state: there are no subscriptions, resources or sampling.
"""

from __future__ import annotations

import json
import logging
import os
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.datastructures import URL
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from . import client as client_module
from . import oauth
from . import server as server_module
from .client import request_api_key, request_client_ip, request_route, request_user_agent
from .server import build_server
from .spec import api_info, endpoints, load_spec, price_label
from .traffic import McpTrafficMiddleware, OpenOriginMiddleware
from .trends import PATH as TRENDS_PATH, SIGNED_IN_TOOLS, build_trends_server

logger = logging.getLogger(__name__)

ACCOUNT_PATH = os.environ.get("APIGURU_MCP_ACCOUNT_PATH", "/account").strip() or "/account"


def _client_address(request: Request) -> str | None:
    """The end client's address as our own nginx reports it.

    nginx sets X-Real-IP from $remote_addr (never from anything the client
    sent), and the container is only reachable through nginx or from the
    private Docker network, so the header can be taken at face value here.
    """
    real = (request.headers.get("X-Real-IP") or "").strip()
    if real:
        return real
    return request.client.host if request.client else None


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Scope the caller's API key and address to their own request."""

    async def dispatch(self, request: Request, call_next):
        key = request.headers.get("X-API-KEY") or request.query_params.get("api_key")

        authorization = request.headers.get("Authorization", "")
        # A bearer token that is one of OUR OAuth tokens is handled by the
        # SDK's auth middleware on /account, not treated as an API key.
        if not key and authorization.lower().startswith("bearer "):
            candidate = authorization[7:].strip()
            if candidate and not candidate.startswith("apg_"):
                key = candidate

        key_token = request_api_key.set(key)
        ip_token = request_client_ip.set(_client_address(request))
        route_token = request_route.set(request.url.path)
        ua_token = request_user_agent.set(request.headers.get("User-Agent"))
        try:
            return await call_next(request)
        finally:
            # Always reset: ContextVars leak across requests otherwise, which
            # would let one caller's key bill another caller's account.
            request_user_agent.reset(ua_token)
            request_route.reset(route_token)
            request_client_ip.reset(ip_token)
            request_api_key.reset(key_token)


# Kept under its old name for anything that imported it.
ApiKeyForwardMiddleware = RequestContextMiddleware


# Headers a browser-based MCP client sends, and the one it must be allowed to
# read back to keep a session.
CORS_ALLOW_HEADERS = (
    "Content-Type", "Authorization", "X-API-KEY",
    "Mcp-Session-Id", "MCP-Protocol-Version", "Last-Event-ID",
    # 2026-07-28 clients mirror the method and tool name into headers.
    "Mcp-Method", "Mcp-Name",
)
CORS_EXPOSE_HEADERS = ("Mcp-Session-Id", "MCP-Protocol-Version")


def accept_shortfall(method: str, accept: str | None) -> tuple[str, ...] | None:
    """The media types Streamable HTTP needs and this Accept header lacks.

    None means "not obviously broken" -- no header at all, a wildcard, or
    everything required already named. The SDK's own check still runs after
    this and still decides; being conservative here means this can only ever
    improve the message, never reject something that would have been served.
    """
    if method not in ("POST", "GET"):
        return None
    header = (accept or "").lower()
    if not header:
        return None
    if "*/*" in header or "application/*" in header or "text/*" in header:
        return None
    needed = ("application/json", "text/event-stream") if method == "POST" \
        else ("text/event-stream",)
    missing = tuple(t for t in needed if t not in header)
    return needed if missing else None


class AuthorizationIssuerMiddleware(BaseHTTPMiddleware):
    """RFC 9207 for both SDK errors at /authorize and our login callbacks."""

    METADATA = "/.well-known/oauth-authorization-server"

    def __init__(self, app, issuer: str, login_path: str):
        super().__init__(app)
        self.issuer = issuer
        self.paths = {self.METADATA, "/authorize", login_path}

    async def __call__(self, scope, receive, send):
        # Leave the streaming transports and token endpoints untouched.
        if scope["type"] != "http" or scope["path"] not in self.paths:
            return await self.app(scope, receive, send)
        return await super().__call__(scope, receive, send)

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        if request.url.path == self.METADATA and response.status_code == 200:
            body = b"".join([chunk async for chunk in response.body_iterator])
            metadata = json.loads(body)
            if metadata["issuer"] != self.issuer:
                raise RuntimeError("OAuth discovery issuer does not match the callback issuer")
            metadata["authorization_response_iss_parameter_supported"] = True
            headers = dict(response.headers)
            headers.pop("content-length", None)
            return JSONResponse(metadata, headers=headers)
        if 300 <= response.status_code < 400 and "location" in response.headers:
            target = URL(response.headers["location"])
            # The intermediate redirect to the sign-in form only carries txn.
            if {"code", "error"}.intersection(parse_qs(target.query)):
                response.headers["location"] = str(target.include_query_params(iss=self.issuer))
        return response


class SignInRequiredMiddleware:
    """Ask for a sign-in only when a tool needs one.

    /trends is open to anyone, but a call to one of SIGNED_IN_TOOLS without an
    account answers HTTP 401 with the resource metadata -- the MCP signal on
    which a client (claude.ai's "sign-in on server request") offers the Apiguru
    sign-in, then repeats the call with a token. Pure ASGI, placed inside the
    auth middleware so scope["user"] is already resolved.
    """

    def __init__(self, app, path: str, tools: frozenset[str], metadata_url: str):
        self.app = app
        self.path = path
        self.tools = tools
        self.challenge = (
            'Bearer error="invalid_token", '
            'error_description="Sign in with a free Apiguru account to use this tool", '
            f'resource_metadata="{metadata_url}"'
        ).encode()

    @staticmethod
    def signed_in(scope) -> bool:
        if getattr(scope.get("user"), "is_authenticated", False):
            return True
        headers = dict(scope.get("headers") or [])
        if headers.get(b"x-api-key"):
            return True
        authorization = headers.get(b"authorization", b"").decode("latin-1")
        if authorization.lower().startswith("bearer "):
            # An API key sent as a bearer token is a key (RequestContextMiddleware);
            # one of OUR tokens that did not resolve to a user is not a sign-in.
            candidate = authorization[7:].strip()
            return bool(candidate) and not candidate.startswith("apg_")
        return False

    def wants_sign_in(self, parsed) -> bool:
        messages = parsed if isinstance(parsed, list) else [parsed]
        return any(
            isinstance(m, dict) and m.get("method") == "tools/call"
            and isinstance(m.get("params"), dict) and m["params"].get("name") in self.tools
            for m in messages
        )

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope.get("path") != self.path
                or scope.get("method") != "POST" or self.signed_in(scope)):
            await self.app(scope, receive, send)
            return
        chunks: list[bytes] = []
        more = True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunks.append(message.get("body", b""))
            more = message.get("more_body", False)
        body = b"".join(chunks)
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = None
        if self.wants_sign_in(parsed):
            payload = json.dumps({"error": "invalid_token",
                                  "error_description": "Sign in with a free Apiguru account to use this tool."}).encode()
            await send({"type": "http.response.start", "status": 401, "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode()),
                (b"www-authenticate", self.challenge),
            ]})
            await send({"type": "http.response.body", "body": payload})
            return

        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


class AcceptGuardMiddleware(BaseHTTPMiddleware):
    """Answer the Accept-header 406 with something an agent can act on.

    Streamable HTTP requires `Accept: application/json, text/event-stream` on
    POST and `text/event-stream` on GET. A client that sends neither got a
    bare 406 with no body worth reading, and simply stopped -- one did, on
    2026-09-06, and never reached a tool. The SDK's own check still runs and
    still decides; this only fires when the header is unambiguously the
    problem, so it can add a `next_step` without ever rejecting a request the
    SDK would have served.
    """

    def __init__(self, app, paths: tuple[str, ...]):
        super().__init__(app)
        self._paths = tuple(paths)

    async def dispatch(self, request: Request, call_next):
        if request.url.path in self._paths:
            needed = accept_shortfall(request.method, request.headers.get("Accept"))
            if needed is not None:
                if request.url.path == TRENDS_PATH:
                    return JSONResponse({"error": f"Set Accept to {', '.join(needed)}."}, status_code=406)
                return JSONResponse(
                    {
                        "error": (
                            "This endpoint speaks MCP over Streamable HTTP, which "
                            f"requires an Accept header naming {' and '.join(needed)}."
                        ),
                        "code": "unacceptable_accept_header",
                        "http_status": 406,
                        "billed": False,
                        "retryable": True,
                        "received_accept": request.headers.get("Accept"),
                        "next_step": (
                            "Retry the same request with "
                            f"`Accept: {', '.join(needed)}`. If you are not writing an "
                            "MCP client, use the plain REST API at "
                            "https://agent.apiguru.app/agent/v1 instead, which needs "
                            "no special headers."
                        ),
                        "docs": api_info()["docs_url"],
                    },
                    status_code=406,
                )
        return await call_next(request)


def public_url() -> str:
    """Origin the world reaches this server at; the OAuth issuer."""
    configured = os.environ.get("APIGURU_MCP_PUBLIC_URL", "").strip().rstrip("/")
    if configured:
        return configured
    parsed = urlparse(api_info()["mcp_url"])
    return f"{parsed.scheme}://{parsed.netloc}"


def _transport_security() -> TransportSecuritySettings:
    """Hosts and origins the MCP transport will accept.

    The SDK's DNS-rebinding protection rejects any Host it was not told
    about with 421. Behind nginx the Host is the public domain, not the bind
    address, so the public hostname must be listed explicitly or every real
    request fails. APIGURU_MCP_ALLOWED_HOSTS overrides for other deployments.
    """
    public_host = urlparse(api_info()["mcp_url"]).hostname or "mcp.apiguru.app"
    own_host = urlparse(public_url()).hostname
    configured = os.environ.get("APIGURU_MCP_ALLOWED_HOSTS", "")
    hosts = [h.strip() for h in configured.split(",") if h.strip()] or [
        public_host,
        "localhost",
        "127.0.0.1",
    ]
    if own_host and own_host not in hosts:
        hosts.append(own_host)
    # Hosts may arrive with an explicit port; accept both forms.
    hosts = sorted({h for base in hosts for h in (base, f"{base}:*")})

    origins = [f"https://{public_host}", public_url(), "http://localhost", "http://127.0.0.1"]
    configured_origins = os.environ.get("APIGURU_MCP_ALLOWED_ORIGINS", "")
    if configured_origins:
        origins = [o.strip() for o in configured_origins.split(",") if o.strip()]

    return TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=sorted(set(origins)))


def _open_origins() -> bool:
    """Whether any website may call the MCP endpoints (see OpenOriginMiddleware).

    On unless APIGURU_MCP_OPEN_ORIGINS=false, or an explicit origin list is
    configured -- a deployment that names its origins means them.
    """
    if os.environ.get("APIGURU_MCP_ALLOWED_ORIGINS", "").strip():
        return False
    return os.environ.get("APIGURU_MCP_OPEN_ORIGINS", "true").strip().lower() != "false"


def _stateless() -> bool:
    return os.environ.get("APIGURU_MCP_STATELESS", "true").strip().lower() != "false"


def _discovery_routes(server) -> None:
    """Unauthenticated discovery routes. Everything an agent needs to decide
    whether to engage is free; only real data costs money."""

    @server.custom_route("/health", methods=["GET"])
    async def health(_request: Request):
        return JSONResponse({"status": "ok", "service": "apiguru-mcp"})

    @server.custom_route("/llms.txt", methods=["GET"])
    async def llms(_request: Request):
        info = api_info()
        lines = [
            f"# {info['name']} - MCP server",
            "",
            f"> {info['description']}",
            "",
            f"MCP endpoint (keyless): {info['mcp_url']}",
        ]
        if oauth.enabled():
            lines.append(
                f"MCP endpoint (sign in with your Apiguru account, OAuth 2.1): "
                f"{public_url()}{ACCOUNT_PATH}"
            )
        lines += [
            "Local: uvx apiguru-mcp (PyPI)",
            "",
            "## Tools",
            "",
            "Prices are for calls without an account (x402). On an API key or an account sign-in, calls "
            "are counted in requests instead, free trial requests first; `list_capabilities` gives both.",
            "",
        ]
        lines += [
            f"- `{ep['name']}` - {ep['summary']}. {price_label(ep)}."
            for ep in endpoints()
        ]
        lines += [
            "- `list_capabilities` - endpoints, prices and marketplaces. Free.",
            "",
            "No API key required on the keyless endpoint: unkeyed callers get a "
            "free probe budget, then an HTTP 402 payment challenge payable via "
            "x402 (USDC on Base, Polygon, Arbitrum or Avalanche). Send X-API-KEY to bill an existing Apiguru "
            "account instead, or connect the OAuth endpoint from claude.ai / "
            "ChatGPT and sign in.",
            "",
        ]
        return PlainTextResponse("\n".join(lines))

    @server.custom_route("/.well-known/glama.json", methods=["GET"])
    async def glama_claim(_request: Request):
        # Glama connector ownership (HTTP challenge). The claim token is bound
        # to the deployer's Glama account, so it comes from the environment
        # rather than this public code; unset means "not claimed here".
        claim = os.environ.get("APIGURU_GLAMA_CLAIM", "").strip()
        if not claim:
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse({"$schema": "https://glama.ai/mcp/schemas/connector.json", "claim": claim})

    @server.custom_route("/spec.json", methods=["GET"])
    async def spec(_request: Request):
        return JSONResponse(load_spec())


def _add_cors(app, origins: list[str]) -> None:
    """Make a cross-origin preflight answer consistently.

    `OPTIONS /mcp` used to answer 405 over HTTP/1.1 and 403 over HTTP/2 --
    two different refusals for the same request, neither of them a preflight
    response, so a browser-based MCP client could not connect at all and had
    no way to find out why. The origin list is the same one the transport's
    DNS-rebinding protection already enforces, so this makes the existing
    policy answerable rather than widening it; APIGURU_MCP_ALLOWED_ORIGINS
    still decides what that policy is.
    """
    from starlette.middleware.cors import CORSMiddleware

    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=list(CORS_ALLOW_HEADERS),
        expose_headers=list(CORS_EXPOSE_HEADERS),
        max_age=600,
    )


def create_app(streamable_http_path: str = "/mcp", host: str = "127.0.0.1"):
    security = _transport_security()

    open_server = build_server()
    _discovery_routes(open_server)
    open_app = open_server.streamable_http_app(
        streamable_http_path=streamable_http_path,
        host=host,
        stateless_http=_stateless(),
        transport_security=security,
    )

    mcp_paths = (streamable_http_path, ACCOUNT_PATH)
    backend = os.environ.get("APIGURU_API_INTERNAL_URL", "").strip().rstrip("/")
    if backend:
        if TRENDS_PATH in mcp_paths:
            raise ValueError("The hosted Search Trends path is reserved")
        trends = build_trends_server(backend).streamable_http_app(
            streamable_http_path=TRENDS_PATH, host=host, stateless_http=True,
            transport_security=security,
        )
        # Share HTTP transport middleware only. Each SDK app owns its registry
        # and session manager, both with and without the optional OAuth app.
        original_lifespan = open_app.router.lifespan_context

        @asynccontextmanager
        async def public_lifespan(app):
            async with original_lifespan(app), trends.router.lifespan_context(trends):
                yield

        open_app.router.lifespan_context = public_lifespan
        open_app.routes.extend(trends.routes)
        mcp_paths += (TRENDS_PATH,)
    open_origins = _open_origins()
    cors_origins = ["*"] if open_origins else sorted(security.allowed_origins or [])

    if not oauth.enabled():
        # Added last-first: Starlette runs add_middleware in reverse, so CORS
        # must go on after the guard to sit outermost and answer preflight.
        open_app.add_middleware(RequestContextMiddleware)
        open_app.add_middleware(AcceptGuardMiddleware, paths=mcp_paths)
        if open_origins:
            open_app.add_middleware(OpenOriginMiddleware, paths=mcp_paths)
        _add_cors(open_app, cors_origins)
        # Outermost: sees every exchange, preflights and 406s included.
        open_app.add_middleware(McpTrafficMiddleware, paths=mcp_paths)
        return open_app

    # ---- OAuth-protected endpoint -------------------------------------------
    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions

    from .oauth.login import LOGIN_PATH, create_login_routes
    from .oauth.provider import DEFAULT_SCOPE, ApiguruOAuthProvider
    from .oauth.store import Store

    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        raise RuntimeError("APIGURU_OAUTH_ENABLED=true needs DATABASE_URL for the token store.")

    issuer = public_url()
    store = Store(database_url)
    provider = ApiguruOAuthProvider(
        store,
        login_url=f"{issuer}{LOGIN_PATH}",
        access_ttl=int(os.environ.get("APIGURU_OAUTH_ACCESS_TTL", str(24 * 3600))),
        refresh_ttl=int(os.environ.get("APIGURU_OAUTH_REFRESH_TTL", str(30 * 24 * 3600))),
        server_url=issuer,
    )
    # The provider checks each token's audience itself (any path on this
    # origin: tokens work on /mcp and /account alike), so the SDK's
    # exact-URL check stays off; saying so explicitly also silences its
    # warning. Older SDKs lack the field.
    audience = {"validate_token_resource": False} if "validate_token_resource" in AuthSettings.model_fields else {}

    account_server = build_server(
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=issuer,
            resource_server_url=f"{issuer}{ACCOUNT_PATH}",
            service_documentation_url=api_info()["docs_url"],
            # Clients register with whatever scope string they like (claude.ai
            # sends its own); we grant our single scope by default and never
            # require one, so no client is turned away on vocabulary.
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=None, default_scopes=[DEFAULT_SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=None,
            **audience,
        ),
    )
    account_app = account_server.streamable_http_app(
        streamable_http_path=ACCOUNT_PATH,
        host=host,
        stateless_http=True,
        transport_security=security,
    )
    # Tool calls made with a bearer token run as that user.
    client_module.oauth_key_resolver = store.api_key_for_user
    # Every tool call is recorded for the admin dashboard's channel view.
    server_module.usage_logger = store.log_request

    @asynccontextmanager
    async def lifespan(_app):
        async with open_app.router.lifespan_context(open_app):
            async with account_app.router.lifespan_context(account_app):
                await store.start()
                try:
                    yield
                finally:
                    await store.stop()

    # The SDK puts bearer authentication on the APPLICATION, not on the
    # route: `AuthenticationMiddleware` resolves the token into scope["user"]
    # and `AuthContextMiddleware` exposes it to tool handlers; only the
    # "must be signed in" check (`RequireAuthMiddleware`) sits on /account.
    # Merging the two SDK apps' routes into one app therefore has to carry
    # that stack too, or every token is rejected as absent. Applying it
    # app-wide also lets a token work on the keyless /mcp endpoint, which
    # simply bills the signed-in account there as well.
    from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
    from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend
    from mcp.server.auth.provider import ProviderTokenVerifier
    from starlette.middleware import Middleware
    from starlette.middleware.authentication import AuthenticationMiddleware
    from starlette.middleware.cors import CORSMiddleware

    # Outermost first. CORS answers the preflight before anything can refuse
    # it, and the Accept guard replaces a bare 406 with a document that says
    # which header to send -- both before authentication, which a preflight
    # carries no credentials for anyway.
    from starlette.routing import Route

    trends_routes, trends_middleware = [], []
    if TRENDS_PATH in mcp_paths:
        # Protected resource metadata for /trends (RFC 9728, path-suffixed like
        # the SDK's own for /account), named by the 401 SignInRequiredMiddleware
        # sends. Tokens for it come from the same issuer and work on any path.
        trends_metadata_url = f"{issuer}/.well-known/oauth-protected-resource{TRENDS_PATH}"

        async def trends_resource_metadata(_request: Request):
            return JSONResponse({
                "resource": f"{issuer}{TRENDS_PATH}",
                "authorization_servers": [issuer],
                "bearer_methods_supported": ["header"],
            })

        trends_routes = [Route(f"/.well-known/oauth-protected-resource{TRENDS_PATH}",
                               trends_resource_metadata, methods=["GET"])]
        trends_middleware = [Middleware(SignInRequiredMiddleware, path=TRENDS_PATH,
                                        tools=SIGNED_IN_TOOLS, metadata_url=trends_metadata_url)]

    app = Starlette(
        routes=[
            *create_login_routes(provider, store),
            *account_app.routes,
            *trends_routes,
            *open_app.routes,
        ],
        middleware=[
            Middleware(McpTrafficMiddleware, paths=mcp_paths),
            Middleware(
                CORSMiddleware,
                allow_origins=cors_origins,
                allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
                allow_headers=list(CORS_ALLOW_HEADERS),
                expose_headers=list(CORS_EXPOSE_HEADERS),
                max_age=600,
            ),
            *([Middleware(OpenOriginMiddleware, paths=mcp_paths)] if open_origins else []),
            Middleware(AcceptGuardMiddleware, paths=mcp_paths),
            Middleware(RequestContextMiddleware),
            Middleware(AuthenticationMiddleware, backend=BearerAuthBackend(ProviderTokenVerifier(provider))),
            Middleware(AuthContextMiddleware),
            Middleware(AuthorizationIssuerMiddleware, issuer=issuer, login_path=LOGIN_PATH),
            *trends_middleware,
        ],
        lifespan=lifespan,
    )
    logger.info("OAuth endpoint mounted at %s%s (issuer %s)", issuer, ACCOUNT_PATH, issuer)
    return app


__all__ = ["create_app", "ACCOUNT_PATH", "public_url"]
