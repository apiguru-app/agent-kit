"""HTTP transport to the Apiguru API.

Three routes to the same data, decided per call:

* **OAuth** — the request carries one of our bearer tokens (hosted server,
  `/account` endpoint). The token's subject is a `users.id`; its API key is
  looked up and the call bills that account.
* **Keyed** — an `X-API-KEY` is available (env var, or forwarded from the
  incoming HTTP request when running as a remote server). Calls go straight
  to the normal API and bill the owning account.
* **Keyless** — no key anywhere. Calls go to the agent gateway, which serves
  a small free probe budget and then answers 402 with a payment challenge.
  The tool returns that challenge as the x402 MCP transport's
  PaymentRequired result; a client that pays it resends the same call with
  the payment in `_meta["x402/payment"]`, which is passed to the gateway as
  its PAYMENT-SIGNATURE header. The gateway verifies, serves and settles
  exactly as for an HTTP payer; its receipt comes back as the result's
  `_meta["x402/payment-response"]`.

When this server is the HOSTED one (mcp.apiguru.app) it sits in the same
Docker network as the gateway and the backend. It then calls both directly
and tells the gateway who the real end client is, authenticated with a
shared secret. Without that, every keyless call arrived at the gateway from
the MCP container's own address and all remote users shared one free-probe
budget.

Two guards live here as well:

* a short-lived response cache, so an agent that retries or re-asks the
  same question within a few minutes does not pay twice;
* an optional per-process spend ceiling (`APIGURU_SESSION_BUDGET_USD`) for
  local installs, so a runaway loop stops at a number the operator chose.

A fetch outlives the tool call that started it. When a call has waited
`APIGURU_MCP_TOOL_WAIT_SECONDS` the tool answers "still running", and the
fetch goes on; its answer lands in the cache, and an identical call made
meanwhile attaches to it instead of starting another. That is what makes
retrying after a slow call safe on a key, where the backend bills whatever
it finishes -- the old answer here said "nothing was charged for a
timeout", which the client could not know.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import time
from contextvars import ContextVar
from decimal import Decimal
from typing import Any, Awaitable, Callable, NamedTuple

import httpx

from .errors import ApiguruError, PaymentRequiredError, exception_text
from .spec import api_info, endpoints

# Set by the ASGI middleware in http_app.py for the duration of one request.
# Empty in stdio mode, where the env var is the only source of a key.
request_api_key: ContextVar[str | None] = ContextVar("request_api_key", default=None)

# The end client's address, also set per request by the middleware. Passed to
# the gateway so free probes are keyed on the caller, not on this container.
request_client_ip: ContextVar[str | None] = ContextVar("request_client_ip", default=None)

# Which HTTP path the tool call arrived on (/mcp or /account) and the caller's
# User-Agent. Only for usage telemetry.
request_route: ContextVar[str | None] = ContextVar("request_route", default=None)
request_user_agent: ContextVar[str | None] = ContextVar("request_user_agent", default=None)

# Installed by http_app.py when OAuth is enabled: users.id -> api_key.
oauth_key_resolver: Callable[[str], Awaitable[str | None]] | None = None

USER_AGENT = "apiguru-mcp/1.1 (+https://apiguru.app)"
# Longer than the tool waits (tool_wait_seconds), so a slow fetch can still
# land in the cache after its tool call has answered "still running".
TIMEOUT = httpx.Timeout(connect=10.0, read=180.0, write=30.0, pool=10.0)

INTERNAL_TOKEN_HEADER = "X-Apiguru-Internal-Token"
INTERNAL_CLIENT_HEADER = "X-Apiguru-Client-IP"
# The end client's own User-Agent, sent next to its address (hosted server only).
INTERNAL_CLIENT_UA_HEADER = "X-Apiguru-Client-UA"

# x402 v2 header names, as the gateway reads and writes them.
PAYMENT_SIGNATURE_HEADER = "PAYMENT-SIGNATURE"
PAYMENT_RESPONSE_HEADERS = ("PAYMENT-RESPONSE", "X-PAYMENT-RESPONSE")

# Tests route calls into an in-process app; None means real HTTP.
transport: httpx.AsyncBaseTransport | None = None

DASH = "https://dash.apiguru.app"
OAUTH_URL = "https://mcp.apiguru.app/account"
# Where a user gets a key once the free calls are spent; the tags let the
# dashboard tell these sign-ups apart (same idea as the gateway's 402 link).
SIGNUP_URL = f"{DASH}/register?utm_source=agent&utm_campaign=mcp-402"
# Keys of an API refusal that tell the caller what to do, carried into the
# tool error as they are (see guidance() in _request).
_GUIDANCE_KEYS = ("next_step", "code", "param", "allowed", "did_you_mean", "ignored_parameters",
                  "parameters_interpreted", "path_interpreted", "hint")
# What an account's 402 says it can still pay for, carried into the tool error.
_PAYMENT_KEYS = ("code", "requested_requests", "affordable_requests", "max_items",
                 "requests_per_item", "trial_requests_remaining", "balance_usd", "top_up_url")


def _account_payment_required(payload: Any, text: str) -> ApiguruError:
    """A 402 on an account (API key or OAuth sign-in): it cannot pay for THIS call.

    2026-10-10: every such 402 opened with "this Apiguru account has no
    balance or trial calls left" while the API's own text went on to say
    "your free trial covers 9 more requests", and next_step was replaced by a
    bare "Top up", dropping the API's "reduce this call to at most N items".
    The headline now follows `affordable_requests`; the API's next_step and
    numbers are kept.
    """
    body = payload if isinstance(payload, dict) else {}
    left = body.get("affordable_requests")
    if isinstance(left, int) and left > 0:
        head = (f"Payment required: this call costs more than this Apiguru account can pay right now "
                f"({left} request{'s' if left != 1 else ''} left).")
    else:
        head = "Payment required: this Apiguru account has no balance or trial calls left."
    top_up = body.get("top_up_url") or f"{DASH}/top-up"
    extras = {k: body[k] for k in _PAYMENT_KEYS if body.get(k) is not None}
    extras.setdefault("top_up_url", top_up)
    return ApiguruError(
        f"{head} {text}".strip(),
        http_status=402, billed=False, retryable=False,
        next_step=body.get("next_step") or f"Ask the account owner to top up at {top_up}.",
        **extras,
    )


# --------------------------------------------------------------------------
# identity
# --------------------------------------------------------------------------

def oauth_subject() -> str | None:
    """The user id behind the current request's bearer token, if any."""
    try:
        from mcp.server.auth.middleware.auth_context import get_access_token
    except Exception:  # SDK without the auth extras
        return None
    token = get_access_token()
    return getattr(token, "subject", None) if token else None


def oauth_client_id() -> str | None:
    try:
        from mcp.server.auth.middleware.auth_context import get_access_token
    except Exception:
        return None
    token = get_access_token()
    return getattr(token, "client_id", None) if token else None


def resolve_api_key_sync() -> str | None:
    """Key from the request header or the environment. Does not see OAuth."""
    return request_api_key.get() or os.environ.get("APIGURU_API_KEY") or None


async def resolve_api_key() -> str | None:
    """The key this call should be made with, from any of the three routes.

    Raises when the caller is signed in via OAuth but the account can no
    longer be used: silently falling back to the keyless gateway would hand
    them somebody else's probe budget.
    """
    key = resolve_api_key_sync()
    if key:
        return key
    subject = oauth_subject()
    if subject and oauth_key_resolver is not None:
        key = await oauth_key_resolver(subject)
        if not key:
            raise ApiguruError(
                "Your Apiguru account is disabled or its API key was removed.",
                http_status=403,
                next_step=f"Sign in again from the client, or check the account at {DASH}.",
            )
        return key
    return None


def access_mode_sync() -> str:
    """keyless | apikey | oauth -- for telemetry and list_capabilities."""
    if oauth_subject():
        return "oauth"
    if resolve_api_key_sync():
        return "apikey"
    return "keyless"


# --------------------------------------------------------------------------
# where to call
# --------------------------------------------------------------------------

def _internal_gateway() -> tuple[str, str] | None:
    """(url, token) for the gateway on the private network, when configured.

    Both must be present: the URL says where the gateway is, the token is
    what lets this server vouch for its callers' addresses.
    """
    url = os.environ.get("APIGURU_AGENT_INTERNAL_URL", "").strip().rstrip("/")
    token = os.environ.get("AGENT_INTERNAL_TOKEN", "").strip()
    if url and token:
        return url, token
    return None


def _base_url(keyed: bool) -> str:
    override = os.environ.get("APIGURU_BASE_URL")
    if override:
        return override.rstrip("/")
    if keyed:
        internal_api = os.environ.get("APIGURU_API_INTERNAL_URL", "").strip().rstrip("/")
        if internal_api:
            return internal_api
    else:
        internal = _internal_gateway()
        if internal:
            return internal[0]
    info = api_info()
    return (info["base_url"] if keyed else info["agent_base_url"]).rstrip("/")


def _encode(params: dict[str, Any]) -> dict[str, str]:
    """Drop unset params and encode the rest the way the backend parses them.

    Booleans must be the lowercase strings "true"/"false" — the endpoints
    compare with `request.args.get(...).lower() == 'true'`, so Python's
    default "True" would silently read as false.
    """
    out: dict[str, str] = {}
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, bool):
            out[key] = "true" if value else "false"
        else:
            out[key] = str(value)
    return out


# --------------------------------------------------------------------------
# cost estimate + session budget
# --------------------------------------------------------------------------

_BY_PATH: dict[str, dict[str, Any]] = {}


def _endpoint_for(path: str) -> dict[str, Any] | None:
    if not _BY_PATH:
        for ep in endpoints():
            _BY_PATH[ep["path"]] = ep
            for alias in ep.get("aliases", []):
                _BY_PATH[alias] = ep
    return _BY_PATH.get(path)


def estimate_cost_usd(path: str, params: dict[str, Any]) -> Decimal:
    """What this call will cost at list price, before making it."""
    ep = _endpoint_for(path)
    if ep is None:
        return Decimal("0")
    if ep["price_model"] != "per_item":
        return Decimal(ep["price_usd"])
    raw = str(params.get(ep["count_param"]) or "")
    items = [p.strip() for p in raw.split(ep["count_separator"]) if p.strip()]
    if ep.get("count_dedup", True):
        items = list(dict.fromkeys(items))
    count = max(1, min(len(items), ep["max_items"]))
    return Decimal(ep["unit_price_usd"]) * count


def session_budget_usd() -> Decimal | None:
    raw = os.environ.get("APIGURU_SESSION_BUDGET_USD", "").strip()
    if not raw:
        return None
    try:
        return Decimal(raw)
    except Exception:
        return None


session_spent_usd = Decimal("0")


def _check_budget(estimate: Decimal) -> None:
    budget = session_budget_usd()
    if budget is None:
        return
    if session_spent_usd + estimate > budget:
        raise ApiguruError(
            f"Session budget reached: ${session_spent_usd} spent of the "
            f"${budget} allowed by APIGURU_SESSION_BUDGET_USD; this call would add ${estimate}.",
            billed=False,
            retryable=False,
            next_step="Raise APIGURU_SESSION_BUDGET_USD, restart the server, or stop here.",
            session_spent_usd=str(session_spent_usd),
            session_budget_usd=str(budget),
        )


# --------------------------------------------------------------------------
# response cache
# --------------------------------------------------------------------------

def cache_ttl_seconds() -> float:
    try:
        return float(os.environ.get("APIGURU_MCP_CACHE_TTL", "300"))
    except ValueError:
        return 300.0


_cache: dict[str, tuple[float, Any]] = {}
_CACHE_MAX = 2000


def _cache_key(identity: str, path: str, params: dict[str, str]) -> str:
    material = json.dumps([identity, path, sorted(params.items())], separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()


def _cache_get(key: str) -> tuple[Any, float] | None:
    ttl = cache_ttl_seconds()
    if ttl <= 0:
        return None
    hit = _cache.get(key)
    if hit is None:
        return None
    stored_at, payload = hit
    age = time.monotonic() - stored_at
    if age > ttl:
        _cache.pop(key, None)
        return None
    return payload, age


def _cache_put(key: str, payload: Any) -> None:
    if cache_ttl_seconds() <= 0:
        return
    if len(_cache) >= _CACHE_MAX:
        oldest = sorted(_cache.items(), key=lambda kv: kv[1][0])[: _CACHE_MAX // 4]
        for k, _ in oldest:
            _cache.pop(k, None)
    _cache[key] = (time.monotonic(), payload)


def cache_clear() -> None:
    _cache.clear()


# --------------------------------------------------------------------------
# the call
# --------------------------------------------------------------------------

def tool_wait_seconds() -> float:
    """How long one tool call waits for its fetch before answering that it
    is still running. The fetch itself may run to TIMEOUT.read."""
    try:
        return float(os.environ.get("APIGURU_MCP_TOOL_WAIT_SECONDS", "100"))
    except ValueError:
        return 100.0


class Fetched(NamedTuple):
    """One answer, the settlement receipt when the call was paid in-band, and
    what the call used of the caller's account (see account_usage)."""
    payload: Any
    payment_response: dict[str, Any] | None = None
    usage: dict[str, int] | None = None


def account_usage(headers: httpx.Headers) -> dict[str, int] | None:
    """The `_usage` of an answer on the caller's own key or sign-in: what the
    call cost and what is left, in requests, from the API's billing headers.

    An MCP caller sees no headers, so it could slide from free trial requests
    into paid balance without noticing (2026-12-25). Call it for keyed calls
    only: without a key the numbers are not the caller's.
    """
    def count(name: str) -> int | None:
        try:
            return int(headers[name])
        except (KeyError, ValueError):
            return None

    billed = count("X-Billed-Requests")
    if billed is None:
        return None
    out = {"requests_billed": billed}
    trial = count("X-Trial-Requests-Remaining")
    if trial is None and "X-Balance-USD" in headers:
        trial = 0  # the API leaves the header out once the trial is used up
    if trial is not None:
        out["trial_requests_left"] = trial
    included = count("X-Included-Requests-Remaining")
    if included is not None:
        out["plan_requests_left"] = included
    return out


# Fetches in flight, by cache key. A call identical to one still running
# waits on it instead of fetching (and paying) again.
_inflight: dict[str, asyncio.Task] = {}


def _decode_b64_json(value: str | None) -> Any:
    if not value:
        return None
    try:
        return json.loads(base64.b64decode(value + "=" * (-len(value) % 4)))
    except Exception:
        return None


def _payment_header(payment: Any) -> str:
    """`_meta["x402/payment"]` as the gateway's PAYMENT-SIGNATURE value.

    The transport sends the PaymentPayload as an object; a JSON string is
    accepted too, and anything else is taken to be the header value already.
    """
    if isinstance(payment, str):
        text = payment.strip()
        if not text.startswith("{"):
            return text
        payment = json.loads(text)
    raw = json.dumps(payment, separators=(",", ":")).encode()
    return base64.b64encode(raw).decode()


def _x402_document(response: httpx.Response, payload: Any) -> dict[str, Any] | None:
    """The PaymentRequired document of a gateway 402, from its body or,
    failing that, its PAYMENT-REQUIRED header. None when there is none (a
    deployment with the x402 rail off)."""
    for candidate in (payload, _decode_b64_json(response.headers.get("PAYMENT-REQUIRED"))):
        if (isinstance(candidate, dict) and candidate.get("x402Version")
                and isinstance(candidate.get("accepts"), list) and candidate["accepts"]):
            return dict(candidate)
    return None


def _payment_required(document: dict[str, Any], *, paying: bool,
                      free_left: str | None) -> PaymentRequiredError:
    """The gateway's challenge, reworded for a caller that only has tools.

    The gateway's text tells an HTTP client to pay and retry the URL; here
    the way on is the same tool call. The Bazaar declaration is dropped: it
    is several KB of schema the caller does not need, and the gateway puts
    it back into the payment before settling.
    """
    doc = {k: v for k, v in document.items() if k not in ("extensions", "docs")}
    price = document.get("price_next_call")
    if paying:
        doc["error"] = str(document.get("message") or document.get("error") or "The payment was not accepted.")
        doc["next_step"] = (
            "Nothing was charged. Sign a fresh payment for one of `accepts` and resend this "
            "same tool call with it in params._meta[\"x402/payment\"]; a signed payment pays "
            f"for one call only. Without a wallet, ask the user to connect {OAUTH_URL} and sign in."
        )
    else:
        # The account first, the price last (2026-12-26: an agent that read
        # the price first asked its user to approve dollars it could not pay).
        doc["error"] = "Payment required: the free calls for this caller are spent."
        doc["next_step"] = (
            "The request itself was valid. Offer the user their account, before any price: a new Apiguru "
            "account comes with free trial requests, an existing one uses its own requests. They connect "
            f"{OAUTH_URL} and sign in, or give you an API key (no account yet: {SIGNUP_URL} ) for the "
            "X-API-KEY header on this MCP connection, or APIGURU_API_KEY for a local install. Then repeat "
            "this same tool call with the same arguments. Only if they decline an account: this call costs "
            f"{price or 'the amount in `accepts`'} over x402. An x402-capable MCP client with their own "
            "wallet, their consent and a spend cap pays one of `accepts` (USDC) and resends the call with "
            "the payment in params._meta[\"x402/payment\"]. A yes alone pays nothing."
        )
        if free_left is not None:
            doc["free_probes_remaining"] = free_left
    doc.update(http_status=402, billed=False, retryable=False, sign_in_url=OAUTH_URL,
               api_key_url=SIGNUP_URL)
    return PaymentRequiredError(doc)


async def call_endpoint(path: str, params: dict[str, Any], *, use_cache: bool = True) -> Any:
    """GET one API endpoint and return parsed JSON.

    Every failure is an ApiguruError whose message is a JSON document the
    model can act on (see errors.py).
    """
    return (await fetch_endpoint(path, params, use_cache=use_cache)).payload


async def fetch_endpoint(
    path: str, params: dict[str, Any], *, use_cache: bool = True, payment: Any = None
) -> Fetched:
    """call_endpoint, plus an x402 payment to present and its receipt.

    `payment` is the caller's `_meta["x402/payment"]`. It is ignored on a
    keyed or signed-in call: the account pays, and forwarding a wallet
    payment as well would charge twice.
    """
    api_key = await resolve_api_key()
    if api_key:
        payment = None
    encoded = _encode(params)

    identity = (
        f"key:{hashlib.sha256(api_key.encode()).hexdigest()[:16]}" if api_key
        else f"anon:{request_client_ip.get() or 'local'}"
    )
    key = _cache_key(identity, path, encoded)
    if use_cache:
        hit = _cache_get(key)
        if hit is not None:
            payload, age = hit
            if isinstance(payload, dict):
                payload = {**payload, "_cache": {"hit": True, "age_seconds": int(age), "ttl_seconds": int(cache_ttl_seconds())}}
            # A cached answer costs nothing. What was left when it was fetched
            # may have been spent since, so no count is given.
            return Fetched(payload, usage={"requests_billed": 0} if api_key else None)

    task = _inflight.get(key)
    if task is None:
        estimate = estimate_cost_usd(path, params)
        _check_budget(estimate)
        task = asyncio.create_task(_fetch(path, encoded, api_key, payment, estimate, key if use_cache else None))
        _inflight[key] = task
        task.add_done_callback(lambda done: _landed(key, done))

    wait = tool_wait_seconds()
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=wait)
    except asyncio.TimeoutError:
        on_account = bool(api_key or payment)
        raise ApiguruError(
            f"{path} has not answered within {wait:.0f}s; the live fetch is still running.",
            billed="unknown" if on_account else False,
            retryable=True,
            next_step=(
                "Repeat the identical call (same tool, same arguments) in a minute: it attaches "
                "to this fetch and returns its answer instead of starting another"
                + (", so it is charged at most once." if on_account else ".")
            ),
            fetch_status="still_running",
        ) from None


def _landed(key: str, task: asyncio.Task) -> None:
    if _inflight.get(key) is task:
        _inflight.pop(key, None)
    if not task.cancelled():
        # Retrieved here so a failure nobody waited for is not reported as
        # "Task exception was never retrieved".
        task.exception()


async def _fetch(
    path: str,
    encoded: dict[str, str],
    api_key: str | None,
    payment: Any,
    estimate: Decimal,
    cache_key: str | None,
) -> Fetched:
    global session_spent_usd

    keyed = bool(api_key)
    url = f"{_base_url(keyed=keyed)}{path}"
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    client_ip = request_client_ip.get()
    if api_key:
        headers["X-API-KEY"] = api_key
        if client_ip:
            # So the backend's request log records the person, not this box.
            headers["X-Forwarded-For"] = client_ip
        if os.environ.get("APIGURU_API_INTERNAL_URL", "").strip() and not os.environ.get("APIGURU_BASE_URL"):
            # Hosted: the call goes to the backend on the private network,
            # and its request log marks it as relayed by this server.
            headers["X-Apiguru-Via"] = "mcp-hosted"
    else:
        internal = _internal_gateway()
        if internal and not os.environ.get("APIGURU_BASE_URL"):
            headers[INTERNAL_TOKEN_HEADER] = internal[1]
            if client_ip:
                headers[INTERNAL_CLIENT_HEADER] = client_ip
            client_ua = (request_user_agent.get() or "").strip()
            if client_ua:
                headers[INTERNAL_CLIENT_UA_HEADER] = client_ua[:200]
        if payment is not None:
            try:
                headers[PAYMENT_SIGNATURE_HEADER] = _payment_header(payment)
            except (TypeError, ValueError) as exc:
                raise ApiguruError(
                    "The payment in _meta[\"x402/payment\"] is not a PaymentPayload object.",
                    http_status=400, billed=False, retryable=False,
                    next_step="Send the x402 PaymentPayload as a JSON object, as the x402 MCP transport specifies.",
                ) from exc

    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True, transport=transport) as client:
        try:
            response = await client.get(url, params=encoded, headers=headers)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # No connection was made, so the API never saw the call.
            raise ApiguruError(
                f"Could not reach the Apiguru API{exception_text(exc, f'GET {path}') or '.'}",
                billed=False, retryable=True,
                next_step="The API never received this call, so nothing was charged. Retry shortly.",
            ) from exc
        except httpx.HTTPError as exc:
            # A read timeout, or a connection dropped after the request went
            # out. On a key or a payment the backend charges a call when its
            # answer is ready, just before sending it, so this one may be
            # charged; repeating it could charge twice (ClawHub audit,
            # 2026-10-27), and the user decides.
            timed_out = isinstance(exc, httpx.TimeoutException)
            message = (
                f"Request to {path} got no answer within {TIMEOUT.read:.0f}s. This endpoint fetches "
                "live data from Amazon and can be slow under load."
                if timed_out else
                f"The connection to the Apiguru API dropped before the answer arrived"
                f"{exception_text(exc, f'GET {path}') or '.'}"
            )
            if keyed or payment is not None:
                raise ApiguruError(
                    message, billed="unknown", retryable=False,
                    next_step=("It may have completed and been charged before the answer was lost. "
                               "Do not repeat it automatically: tell the user, and retry only if they "
                               f"agree. Recent usage is listed at {DASH}."),
                ) from exc
            raise ApiguruError(
                message, billed=False, retryable=True,
                next_step="Retry; a keyless call without a payment is never charged.",
            ) from exc

    status = response.status_code
    try:
        payload: Any = response.json()
    except ValueError:
        payload = None

    def detail() -> str:
        if isinstance(payload, dict):
            return str(payload.get("message") or payload.get("error") or "")
        return response.text[:300]

    def guidance() -> dict[str, Any]:
        """What the API itself said to do about a refusal.

        2026-10-02: best_sellers(category="camera") on amazon.es came back
        with the API's `param`, its 33 valid departments under `allowed` and
        a next_step naming them -- and this layer replaced all three with a
        generic "an ASIN is 10 letters ... geo is one of the 20 codes". The
        agent had to make a further call just to learn the department list.
        """
        if not isinstance(payload, dict):
            return {}
        out = {k: payload[k] for k in _GUIDANCE_KEYS if payload.get(k) not in (None, "", [], {})}
        if isinstance(out.get("allowed"), list) and len(out["allowed"]) > 60:
            out["allowed"] = out["allowed"][:60] + [f"... {len(payload['allowed']) - 60} more"]
        return out

    if status == 402:
        if keyed:
            raise _account_payment_required(payload, detail())
        document = _x402_document(response, payload)
        if document is not None:
            raise _payment_required(document, paying=payment is not None,
                                    free_left=response.headers.get("X-Free-Probes-Remaining"))
        raise ApiguruError(
            "Payment required: the free probe budget for this caller is spent. " + detail(),
            http_status=402, billed=False, retryable=False,
            next_step=(
                f"Set APIGURU_API_KEY (no account yet: {SIGNUP_URL} ), or connect the OAuth "
                f"endpoint {OAUTH_URL} and sign in."
            ),
        )
    if status == 401:
        raise ApiguruError(
            "Unauthorized: the API key was rejected.",
            http_status=401, billed=False, retryable=False,
            next_step=f"Check the key at {DASH}; unset APIGURU_API_KEY to use the keyless gateway.",
        )
    if status == 403:
        raise ApiguruError(
            "Forbidden: " + (detail() or "the account is disabled or has no active plan."),
            http_status=403, billed=False, retryable=False,
            next_step=f"Check the account at {DASH}.",
        )
    if status == 413:
        raise ApiguruError(
            "Too many items in one call. " + detail(),
            http_status=413, billed=False, retryable=False,
            next_step="Split the list (20 ASINs for product_details_batch, 10 for offers_stock and seller_profile_batch) and retry.",
        )
    if status == 429:
        raise ApiguruError(
            "Rate limited: too many requests per second for this plan.",
            http_status=429, billed=False, retryable=True,
            next_step="Back off for a second and retry.",
        )
    if status == 404:
        raise ApiguruError(
            "Not found: " + (detail() or "the item does not exist on that marketplace") + ". This fetch WAS billed.",
            http_status=404, billed=True, retryable=False,
            next_step="Retrying will not help; try a different geo or move on.",
            _usage=account_usage(response.headers) if keyed else None,
        )
    if status == 400:
        hints = guidance()
        raise ApiguruError(
            "Bad input: " + detail(),
            http_status=400, billed=False, retryable=False,
            **{"next_step": "Fix the parameter named in `param` and retry; nothing was charged.", **hints},
        )
    if status >= 500:
        raise ApiguruError(
            f"Upstream fetch failed (HTTP {status}). This is an Apiguru-side failure. " + detail(),
            http_status=status, billed=False, retryable=True,
            next_step="Retry with a short backoff; nothing was charged.",
        )
    if status >= 400:
        raise ApiguruError(
            f"HTTP {status} from {path}: {detail()}",
            http_status=status, billed=False, retryable=False, **guidance(),
        )
    if payload is None:
        raise ApiguruError(
            f"Expected JSON from {path} but got HTTP {status}: {response.text[:200]}",
            http_status=status, billed=False, retryable=True, next_step="Retry once.",
        )

    receipt = None
    if payment is not None:
        for name in PAYMENT_RESPONSE_HEADERS:
            receipt = _decode_b64_json(response.headers.get(name))
            if isinstance(receipt, dict):
                break
            receipt = None

    session_spent_usd += estimate
    if cache_key is not None:
        _cache_put(cache_key, payload)
    return Fetched(payload, receipt, account_usage(response.headers) if keyed else None)


# --- free and per-product tools that exist only on an account ---------------

async def account_call(method: str, path: str, *, params: dict[str, Any] | None = None,
                       json_body: Any = None, what: str = "This tool") -> Any:
    """One call to the data API with the caller's key, for the tools that have
    no keyless price (find_products, check_profit, price_history)."""
    api_key = await resolve_api_key()
    if not api_key:
        raise ApiguruError(
            f"{what} needs an Apiguru account.", http_status=401, billed=False, retryable=False, code="needs_account",
            next_step=(f"Ask the user to connect {OAUTH_URL} and sign in, or to sign up at {SIGNUP_URL} "
                       "and give you their API key (X-API-KEY)."))
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json", "X-API-KEY": api_key}
    if os.environ.get("APIGURU_API_INTERNAL_URL", "").strip() and not os.environ.get("APIGURU_BASE_URL"):
        headers["X-Apiguru-Via"] = "mcp-hosted"
    client_ip = request_client_ip.get()
    if client_ip:
        headers["X-Forwarded-For"] = client_ip
    async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport, follow_redirects=False) as client:
        try:
            response = await client.request(method, _base_url(True) + path, params=params, json=json_body, headers=headers)
        except httpx.HTTPError as exc:
            raise ApiguruError(f"Could not reach the API{exception_text(exc, 'account') or '.'}", billed=False,
                               retryable=True, next_step="Retry in a minute.") from exc
    try:
        body: Any = response.json()
    except ValueError:
        body = {}
    if response.status_code == 402:
        raise _account_payment_required(body, response.text)
    if response.status_code >= 400:
        detail = body if isinstance(body, dict) else {}
        raise ApiguruError(
            str(detail.get("error") or f"The API returned HTTP {response.status_code}."),
            http_status=response.status_code, billed=False,
            retryable=bool(detail.get("retryable", response.status_code >= 500)),
            next_step=detail.get("next_step") or None, code=detail.get("code"))
    used = account_usage(response.headers)
    if used and isinstance(body, dict):
        body["_usage"] = used
    return body


# --- watches (the account's alerts) ----------------------------------------

MONITORING_PATH = "/api/monitoring/v1"
WATCH_SIGNUP_URL = f"{DASH}/register?utm_source=agent&utm_campaign=mcp-watch"


def monitoring_url() -> str:
    """The dashboard's alerts API (it lives in the dashboard, not under /api/v1)."""
    override = os.environ.get("APIGURU_MONITORING_URL")
    return (override or f"{DASH}{MONITORING_PATH}").rstrip("/")


async def monitoring_call(method: str, path: str, *, json_body: Any = None,
                          params: dict[str, Any] | None = None) -> Any:
    """One call to the alerts API with the caller's key. Free: a watch is
    billed per check, on the account, not per change."""
    api_key = await resolve_api_key()
    if not api_key:
        raise ApiguruError(
            "Watching a product needs an Apiguru account: the checks run on the account and are billed to it.",
            http_status=401, billed=False, retryable=False, code="needs_account",
            next_step=(f"Ask the user to connect {OAUTH_URL} and sign in, or to sign up at {WATCH_SIGNUP_URL} "
                       "and give you their API key (X-API-KEY)."),
        )
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json", "X-API-KEY": api_key}
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0), transport=transport,
                                 follow_redirects=False) as client:
        try:
            response = await client.request(method, monitoring_url() + path, json=json_body,
                                            params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise ApiguruError(
                f"Could not reach the alerts API{exception_text(exc, 'alerts') or '.'}",
                billed=False, retryable=True, next_step="Retry in a minute.",
            ) from exc
    try:
        body: Any = response.json()
    except ValueError:
        body = {"raw": response.text[:300]}
    if response.status_code >= 400:
        detail = body if isinstance(body, dict) else {}
        raise ApiguruError(
            str(detail.get("error") or f"The alerts API returned HTTP {response.status_code}."),
            http_status=response.status_code, billed=False, retryable=bool(detail.get("retryable")),
            next_step=detail.get("next_step") or None, code=detail.get("code"),
        )
    return body


# --- feedback --------------------------------------------------------------

GITHUB_ISSUES = "https://github.com/apiguru-app/agent-kit/issues"
FEEDBACK_WALL = "https://dash.apiguru.app/feedback"


def feedback_url() -> str:
    """Where feedback is POSTed.

    Always the keyed base: the x402 gateway proxies GETs only, and this is
    free anyway, so it never goes through the paid rail.
    """
    override = os.environ.get("APIGURU_FEEDBACK_URL")
    if override:
        return override.rstrip("/")
    base = os.environ.get("APIGURU_BASE_URL") or api_info()["base_url"]
    return f"{base.rstrip('/')}/feedback"


async def post_feedback(payload: dict[str, Any]) -> Any:
    """Send one feedback entry. Free, unauthenticated, never billed."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    client_ip = request_client_ip.get()
    if client_ip:
        headers["X-Forwarded-For"] = client_ip
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True) as client:
        try:
            response = await client.post(feedback_url(), json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise ApiguruError(
                f"Could not reach the feedback wall{exception_text(exc, 'feedback') or '.'}",
                billed=False, retryable=True,
                next_step=f"Open an issue at {GITHUB_ISSUES} instead.",
            ) from exc

    try:
        body: Any = response.json()
    except ValueError:
        body = {"raw": response.text[:300]}

    if response.status_code == 429:
        raise ApiguruError(
            "Feedback rate limit reached for this address.",
            http_status=429, billed=False, retryable=True,
            next_step=f"Wait an hour, or open an issue at {GITHUB_ISSUES}.",
        )
    if response.status_code >= 400:
        raise ApiguruError(
            f"The feedback wall returned HTTP {response.status_code}: "
            + str(body.get("error") if isinstance(body, dict) else body),
            http_status=response.status_code, billed=False,
            retryable=response.status_code >= 500,
            next_step=f"Open an issue at {GITHUB_ISSUES} instead.",
        )
    return body
