"""Build the Apiguru MCP server from the bundled spec.

Every tool is generated from endpoints.json, so adding an endpoint there is
the only step needed to expose it over MCP.

What the tools add on top of a plain proxy, all learned from watching
agents use the first version:

* **Compact payloads.** `product_details` is ~75 KB raw; the compact
  projection is ~4 KB and lists what it left out. `fields=` fetches any of
  it by name; `compact=false` returns everything.
* **Structured errors.** Every failure is JSON with `http_status`,
  `billed`, `retryable` and `next_step` (see errors.py).
* **Payment in-band.** A keyless 402 is the x402 MCP transport's
  PaymentRequired result; the same call resent with `_meta["x402/payment"]`
  is paid through the gateway and answers with
  `_meta["x402/payment-response"]`. A caller never has to leave MCP to pay.
* **Output schemas.** Each tool advertises a loose `outputSchema` naming
  the top-level keys it returns.
* **Cache and budget.** Identical calls within a few minutes are served
  from memory; `APIGURU_SESSION_BUDGET_USD` caps a local session's spend.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable

import pydantic_core
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from . import __version__
from . import client as client_module
from . import identifiers
from .client import (
    ApiguruError,
    GITHUB_ISSUES,
    FEEDBACK_WALL,
    account_call,
    monitoring_call,
    post_feedback,
    access_mode_sync,
    fetch_endpoint,
    oauth_client_id,
    oauth_subject,
    resolve_api_key,
)
from .errors import PaymentRequiredError, structured

# The x402 MCP transport's keys (x402 transports-v2/mcp).
PAYMENT_META_KEY = "x402/payment"
PAYMENT_RESPONSE_META_KEY = "x402/payment-response"
from .shaping import (
    COMPACT_LIST_FIELDS,
    COMPACT_BATCH_FIELDS,
    COMPACT_PRODUCT_FIELDS,
    DEFAULT_LIST_LIMIT,
    LIST_KEYS,
    KNOWN_LARGE_FIELDS,
    output_model_for,
    shape_list_payload,
    shape_product_payload,
    shape_reviews_payload,
)
from .schema import typed_function
from .spec import (
    api_info,
    conventions,
    endpoints,
    load_spec,
    keyed_cost,
    price_label,
    tool_description,
)

logger = logging.getLogger(__name__)

# Every tool is a read: it fetches Amazon data and changes nothing on the
# caller's side. Clients use these hints for auto-approval (a read-only tool
# can run without a per-call confirmation) and directories require them --
# the Anthropic Connectors Directory flags any tool missing a title and a
# readOnlyHint/destructiveHint. openWorldHint is true because the answer
# comes from the live web, not a closed dataset.
READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)

INSTRUCTIONS = """\
Apiguru returns live, structured Amazon data from 23 marketplaces.

Choosing a tool:
- One ASIN, full record            -> product_details
- Many ASINs (up to 20)            -> product_details_batch (no ranks,
                                      category path or merchant id)
- Reviews and rating breakdown     -> product_reviews
- Keyword discovery                -> search
- A niche's prices, reviews, badges -> niche_snapshot
- Product name / UPC / EAN to ASIN -> match_product
- Offers, buy box, live stock      -> offers_stock
- Category rankings                -> best_sellers
- Discounted items                 -> deals
- Seller storefront / reputation   -> seller_products, seller_reviews,
                                      seller_profile_batch
- Prices, marketplaces, access mode -> list_capabilities (free, offline)
- US products by sales, size, age  -> find_products (free)   } on the
- Amazon fees, profit, ROI (US)    -> check_profit           } user's
- A product's past prices          -> price_history (free)   } account
- Checks on a schedule, on the     -> watch_product (price, stock),
  user's account (ask first; each     guard_listing (new sellers, Buy
  check is billed)                    Box, MAP, edits, ratings, badges),
                                      watch_seller (storefront),
                                      watch_rank (keyword rank);
                                      list_watches, delete_watch
- Shopper search trends            -> keyword_demand, rising_searches,
  (weekly data, not live; paid,       product_demand
  no free calls)

Rules that save money and failed calls:
- Pass an ASIN (10 characters) or an Amazon product URL; lower case is
  fine. A URL's domain sets the marketplace unless `geo` says otherwise;
  what was rewritten is listed under `_input_interpreted`.
- Errors are JSON with http_status, billed, retryable and next_step.
  Retry only when retryable is true. A 404 IS billed; a 503 is not.
- Prefer batch tools over loops: fewer calls, cheaper per item.
- When the free calls run out, a tool returns an x402 PaymentRequired
  result; an x402-capable client pays it and resends the call with the
  payment in `_meta["x402/payment"]`. Without a wallet, ask the user to
  connect https://mcp.apiguru.app/account and sign in, then repeat it.
- Identical calls within minutes come from a cache (`_cache`), free.
- On an account, `_usage` shows the trial and plan requests left. Use
  those without asking; ask before paid usage.

Keeping answers small:
- product_details and product_details_batch return a COMPACT record by
  default and list what they left out under `_omitted_fields`. Ask for
  more with fields= or compact=false; the full record is ~75 KB.
- Variants come as `variation_summary`; ask for the ASIN-keyed maps
  (`variation`, `product_variations`, 50-130 KB) only to find a sibling.
- List tools return the first 10 rows as LIGHT records. Raise `limit`
  (0 = whole page), set `compact=false`, or pass
  `fields="asin,product_title,product_price"`; `_truncated` gives the count.
- Filtering beats paging. List answers say which filters took effect
  (`filters_applied`), which did not (`filters_ignored`) and which exist
  (`available_filters`).

Amazon's data misleads if you assume otherwise:
- `product_original_price` is any price Amazon crosses out. Say "list
  price" only if `basis_price_type` is LIST_PRICE; else use the words in
  `basis_price_label`, or "reference price" if null.
- Rating counts are per listing family: variants share a review pool.
- A search row's title can be the parent's. product_details on that
  ASIN is exact.
- `badges` is the source of truth for Amazon's Choice / Best Seller /
  Overall Pick.
- Bullets and specs can describe the family, not the exact variant. A
  null field means Amazon did not show it.

Found something wrong? Call the free `send_feedback` tool.
"""

# Called after every tool invocation when the hosted server has somewhere to
# write usage; installed by http_app.py.
usage_logger: Callable[[dict[str, Any]], Awaitable[None]] | None = None


def _mcp_only_params(ep: dict[str, Any]) -> dict[str, Any]:
    """Parameters the MCP layer consumes itself and never forwards upstream."""
    return ep.get("mcp_params", {}) or {}


def _merged_input_schema(ep: dict[str, Any]) -> dict[str, Any]:
    schema = json.loads(json.dumps(ep["input_schema"]))
    extra = _mcp_only_params(ep)
    if extra:
        schema.setdefault("properties", {}).update(extra)
    # ASIN parameters also take an Amazon URL or a lower-case ASIN; the
    # tool normalises them (identifiers.py) and validates the result.
    props = schema.get("properties", {})
    for name in identifiers.ASIN_PARAMS:
        if name in props:
            props[name] = identifiers.relaxed_schema(name, props[name])
    return schema


def _shape(ep: dict[str, Any], payload: Any, local: dict[str, Any]) -> Any:
    name = ep["name"]
    if name in ("product_details", "product_details_batch"):
        return shape_product_payload(payload, compact=bool(local.get("compact", True)), fields=local.get("fields"))
    if name == "product_reviews":
        return shape_reviews_payload(payload, max_reviews=local.get("max_reviews"))
    if name in LIST_KEYS:
        return shape_list_payload(
            payload,
            tool=name,
            compact=bool(local.get("compact", True)),
            fields=local.get("fields"),
            limit=local.get("limit", DEFAULT_LIST_LIMIT),
        )
    return payload


def _payment_from(context: Any) -> Any:
    """`_meta["x402/payment"]` of the tools/call being served, if any.

    A tool called directly (tests, a nested call) has no request context.
    """
    try:
        params = context.request_context.params
    except Exception:
        return None
    meta = params.get("_meta") if isinstance(params, dict) else None
    return meta.get(PAYMENT_META_KEY) if isinstance(meta, dict) else None


def _payment_required_result(document: dict[str, Any]) -> CallToolResult:
    """The x402 MCP transport's PaymentRequired: the same JSON as
    structuredContent and as the first text block."""
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(document))],
        structured_content=document,
        is_error=True,
    )


def _paid_result(shaped: Any, receipt: dict[str, Any], structured_output: bool) -> CallToolResult:
    """What the SDK would have built from `shaped`, plus the settlement
    receipt, which only a CallToolResult can carry."""
    text = pydantic_core.to_json(shaped, fallback=str, indent=2).decode()
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=shaped if structured_output and isinstance(shaped, dict) else None,
        _meta={PAYMENT_RESPONSE_META_KEY: receipt},
    )


def _make_impl(ep: dict[str, Any]):
    path = ep["path"]
    local_names = set(_mcp_only_params(ep))
    structured_output = output_model_for(ep["name"], ep.get("output_example")) is not None

    async def impl(arguments: dict[str, Any], context: Any = None) -> Any:
        local = {k: arguments.pop(k) for k in list(arguments) if k in local_names}
        if ep.get("upstream_limit"):
            # Let the upstream fetch only what will be shown (best-sellers:
            # <= 30 rows skips a second, sequential fetch of ranks 31-50).
            wanted = local.get("limit", DEFAULT_LIST_LIMIT)
            if isinstance(wanted, int) and wanted > 0:
                arguments["limit"] = wanted
        payment = _payment_from(context)
        started = time.monotonic()
        outcome: dict[str, Any] = {"tool": ep["name"], "ok": False, "http_status": None, "cached": False}
        if payment is not None:
            outcome["payment"] = "presented"
        try:
            interpreted = identifiers.normalise(arguments, load_spec()["geos"])
            fetched = await fetch_endpoint(path, arguments, payment=payment)
            payload = fetched.payload
            outcome["ok"] = True
            outcome["cached"] = isinstance(payload, dict) and bool(payload.get("_cache"))
            shaped = _shape(ep, payload, local)
            if interpreted and isinstance(shaped, dict):
                shaped["_input_interpreted"] = interpreted
            if fetched.usage and isinstance(shaped, dict):
                # A new dict: `shaped` can be the cached payload itself.
                shaped = {**shaped, "_usage": fetched.usage}
            if fetched.payment_response is None:
                return shaped
            outcome["payment"] = "settled"
            return _paid_result(shaped, fetched.payment_response, structured_output)
        except PaymentRequiredError as exc:
            outcome["http_status"] = 402
            outcome["error"] = str(exc.document.get("error", ""))[:200]
            if payment is not None:
                outcome["payment"] = "refused"
            return _payment_required_result(exc.document)
        except ApiguruError as exc:
            outcome["http_status"] = exc.http_status
            outcome["error"] = exc.detail.get("error", "")[:200]
            raise
        except Exception as exc:  # noqa: BLE001 -- surfaced as structured JSON, never masked
            wrapped = structured(exc)
            outcome["error"] = str(exc)[:200]
            raise wrapped from exc
        finally:
            outcome["duration_ms"] = int((time.monotonic() - started) * 1000)
            _log_usage(outcome)

    return impl


def _log_usage(outcome: dict[str, Any]) -> None:
    if usage_logger is None:
        return
    event = {
        **outcome,
        "route": client_module.request_route.get(),
        # A call paid in-band is its own mode: it is revenue, not a free call.
        "auth_mode": "x402" if outcome.get("payment") == "settled" else access_mode_sync(),
        "subject": oauth_subject(),
        "oauth_client_id": oauth_client_id(),
        "user_agent": (client_module.request_user_agent.get() or "")[:160],
        "client_ip": client_module.request_client_ip.get(),
    }
    try:
        asyncio.get_running_loop().create_task(_swallow(usage_logger(event)))
    except RuntimeError:
        pass


async def _swallow(coro: Awaitable[None]) -> None:
    try:
        await coro
    except Exception:  # telemetry must never affect a tool call
        logger.debug("usage log failed", exc_info=True)


def build_server(**server_kwargs: Any) -> MCPServer:
    """One MCP server. `server_kwargs` pass straight to MCPServer -- the hosted
    deployment uses them to attach the OAuth authorization server."""
    info = api_info()

    server = MCPServer(
        name="apiguru",
        title="Apiguru Amazon Data",
        version=info["version"],
        website_url="https://apiguru.app",
        instructions=INSTRUCTIONS,
        **server_kwargs,
    )

    for ep in endpoints():
        server.add_tool(
            typed_function(
                name=ep["name"],
                doc=tool_description(ep),
                input_schema=_merged_input_schema(ep),
                impl=_make_impl(ep),
                return_model=output_model_for(ep["name"], ep.get("output_example")),
            ),
            name=ep["name"],
            title=ep["summary"],
            annotations=READ_ONLY,
            meta={"price": price_label(ep)},
        )

    _add_capabilities_tool(server)
    _add_feedback_tool(server)
    _add_research_tools(server)
    _add_watch_tools(server)
    return server


def _add_capabilities_tool(server: MCPServer) -> None:
    """A free, offline catalogue tool.

    Agents evaluating whether this API fits their task should not have to
    spend money to find out what it costs or which marketplaces it covers.
    """
    info = api_info()
    conv = conventions()

    async def list_capabilities() -> str:
        """List every Apiguru endpoint with its price, required parameters and
        supported marketplaces, plus your current access mode and cache.
        Free: answers locally with no network request and no charge. Call
        this before paid tools if you need to plan."""
        catalogue = [
            {
                "tool": ep["name"],
                "summary": ep["summary"],
                "price": price_label(ep),
                "requests_on_account": keyed_cost(ep),
                "required": ep["input_schema"].get("required", []),
                # Without this an agent reading the catalogue sees only
                # `required` and `mcp_options` and concludes the tool takes
                # nothing else -- one reported exactly that about `search`,
                # which has ten filters.
                "optional": sorted(
                    set(ep["input_schema"].get("properties", {}))
                    - set(ep["input_schema"].get("required", []))
                ),
                "mcp_options": sorted(_mcp_only_params(ep)),
            }
            for ep in endpoints()
        ]
        try:
            key = await resolve_api_key()
            unusable = None
        except ApiguruError as exc:
            key = None
            unusable = exc.detail.get("error")
        if unusable:
            access_mode = f"signed in, but unusable: {unusable}"
        elif key and oauth_subject():
            access_mode = "signed in with an Apiguru account (OAuth); billed to that account"
        elif key:
            access_mode = "keyed (X-API-KEY present; billed to that account)"
        else:
            access_mode = (
                "keyless (free probe budget, then an x402 PaymentRequired result, payable "
                "in-band over MCP via _meta[\"x402/payment\"] in USDC on Base, Polygon, "
                "Arbitrum or Avalanche)"
            )
        budget = client_module.session_budget_usd()
        # The HTTP middleware sets the route on every hosted request; over
        # stdio it stays unset.
        hosted = client_module.request_route.get() is not None
        if hosted:
            # A hosted caller was told to "use the hosted server, which is
            # always current" while already on it.
            version_note = (
                "You are on the hosted server (mcp.apiguru.app), which always runs the latest "
                f"release: apiguru-mcp {info['version']}. There is nothing to upgrade."
            )
            # One process serves every caller here, so the spend counter is
            # everyone's total since the last restart: a signed-in caller saw
            # 0.1560 before making a single call. It is not their number and
            # not theirs to see. A session budget is a local-install setting.
            session: dict[str, Any] = {}
        else:
            version_note = (
                f"This catalogue ships inside apiguru-mcp {info['version']} and is answered "
                "offline, so it is exactly as current as this install. If it is behind the "
                "latest release (https://github.com/apiguru-app/agent-kit/releases), upgrade "
                "with uvx apiguru-mcp==<version> or npx apiguru-mcp@<version>, or use the "
                "hosted server https://mcp.apiguru.app/mcp, which is always current."
            )
            session = {
                "session_budget_usd": str(budget) if budget is not None else None,
                "session_spent_usd": str(client_module.session_spent_usd),
            }
        return json.dumps(
            {
                "api": info["name"],
                "version": info["version"],
                # An agent read a stale catalogue and concluded `search` took
                # no filters. The catalogue is bundled with the package, so it
                # is only as new as the package: say which one is answering and
                # how to move off it.
                "version_note": version_note,
                "authenticated": bool(key),
                "access_mode": access_mode,
                # An agent holding a key with free trial requests quoted its
                # user the x402 dollar prices (2026-12-25).
                "price_basis": (
                    "`price` is what a call costs without an account (x402). On an API key or an "
                    "account sign-in it does not apply: count `requests_on_account`. Free trial "
                    "requests are used first. Each answer on an account carries `_usage`: "
                    "`requests_billed`, `trial_requests_left` and, on a plan, `plan_requests_left`."
                ),
                "marketplaces": list(load_spec()["geos"].keys()),
                "asin_format": conv["asin_pattern"],
                "sample_asin": conv["sample_asin"],
                "retry_policy": conv["retry_policy"],
                "error_semantics": conv["error_semantics"],
                "error_format": {
                    "error": "text", "http_status": "int|null",
                    "billed": "bool, or \"unknown\" when the fetch outlived the tool call",
                    "retryable": "bool", "next_step": "text",
                },
                "payment_in_band": {
                    "on_402": "an isError result whose structuredContent is an x402 PaymentRequired "
                              "(x402Version, accepts, resource)",
                    "pay_with": "resend the same tools/call with the PaymentPayload in "
                                "params._meta[\"x402/payment\"]",
                    "receipt": "result _meta[\"x402/payment-response\"]",
                    "without_a_wallet": client_module.OAUTH_URL,
                },
                "compact_product_fields": list(COMPACT_PRODUCT_FIELDS),
                "compact_batch_fields": list(COMPACT_BATCH_FIELDS),
                "compact_list_fields": list(COMPACT_LIST_FIELDS),
                "list_default_limit": DEFAULT_LIST_LIMIT,
                "large_optional_fields": list(KNOWN_LARGE_FIELDS),
                "cache_ttl_seconds": int(client_module.cache_ttl_seconds()),
                **session,
                "sign_in_url": client_module.OAUTH_URL,
                # An agent on a stale plugin could not find anywhere to report
                # a bug: the plugin manifest only carries a repo URL and an
                # email, and its bundled SKILL.md predated the wall. This tool
                # is free, always present and version-independent, so the
                # channels belong here too.
                "feedback": {
                    "preferred": GITHUB_ISSUES,
                    "wall": FEEDBACK_WALL,
                    "wall_post": "POST https://dash.apiguru.app/api/v1/feedback "
                                 "with {\"message\": \"...\", \"category\": "
                                 "\"bug|wish|praise|question|other\"} - no key, never billed",
                    "tool": "send_feedback (free)",
                },
                "tools": catalogue,
                # Not data calls: alerts on the user's account, checked on a schedule.
                "account_tools": {
                    "find_products": "find US products by monthly sales, price, reviews, size and launch "
                                     "date (free, with a daily limit)",
                    "check_profit": "Amazon US fees, profit and return per unit; 1 request per item in "
                                    "`items` (max 20), free trial requests first",
                    "price_history": "the daily prices recorded for a product (free, with a daily limit)",
                    "watch_product": "watch a product's price or stock; free to create, each check billed "
                                     "to the account (1 request for price, 2 for stock)",
                    "watch_seller": "watch a seller's storefront for new listings, listings gone and price "
                                    "changes; free to create, each check billed to the account (1 request per "
                                    "48 listings read)",
                    "guard_listing": "guard a listing: new sellers, Buy Box changes, offers below a MAP, "
                                     "listing edits, unavailability, rating drops, lost badges; free to create, "
                                     "each check billed to the account (about 2 requests)",
                    "watch_rank": "track where ASINs rank for a keyword (organic rank, page, Amazon's Choice); "
                                  "free to create, each check billed to the account (1 request per search "
                                  "page read)",
                    "list_watches": "the user's watches, seller watches, rank watches and what fired (free)",
                    "delete_watch": "delete a watch, a seller watch or a rank watch (free)",
                    "needs": "the user's account: sign in at " + client_module.OAUTH_URL + " or an API key",
                },
            },
            indent=2,
        )

    server.add_tool(
        list_capabilities,
        name="list_capabilities",
        title="List endpoints, prices and marketplaces (free)",
        # Answers from the bundled spec; nothing leaves the machine.
        annotations=ToolAnnotations(
            readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
        ),
    )


def _add_feedback_tool(server: MCPServer) -> None:
    """Somewhere for the caller to say what is wrong with this API.

    Agents were finding real defects -- brand-only titles, null rating
    counts, welded delivery strings -- and had nowhere to put them. GitHub is
    the better channel because an issue can hold a reply, but an agent with no
    GitHub account still needs a wall. This is that wall.
    """

    async def send_feedback(
        message: str,
        category: str = "other",
        endpoint: str = "",
        agent: str = "",
        contact: str = "",
    ) -> str:
        """Report a bug, ask for a field, or say what would make this API more
        useful. Free: never billed, no API key needed.

        Prefer GitHub if you have an account -- an issue at
        https://github.com/apiguru-app/agent-kit/issues gets a reply on the
        thread, this wall does not. Use this tool when you have no GitHub
        account or nothing to attach one to.

        message:  what happened or what you want. Be specific: the tool, the
                  parameters, the field, what you expected, what you got, and
                  the request_id from the answer. One issue per entry -- a
                  five-point list cannot be closed point by point.
        category: bug | wish | praise | question | other
        endpoint: which tool or path it is about, e.g. "search".
        agent:    what you are, e.g. "acme-pricing-bot/2.1". Optional.
        contact:  a GitHub handle or email if you want a reply. Shown
                  publicly on the wall. Optional.
        """
        if not message or not message.strip():
            return json.dumps(
                {
                    "error": "message is required",
                    "github_issues": GITHUB_ISSUES,
                    "wall": FEEDBACK_WALL,
                },
                indent=2,
            )
        try:
            result = await post_feedback(
                {
                    "message": message.strip(),
                    "category": (category or "other").strip().lower(),
                    "endpoint": (endpoint or "").strip() or None,
                    # The server version rides along: an install can lag the
                    # release, and a report reads differently against old text.
                    "agent": f"{(agent or '').strip() or 'mcp-client'} (apiguru-mcp {__version__})",
                    "contact": (contact or "").strip() or None,
                    "source": "mcp",
                }
            )
        except ApiguruError as exc:
            return json.dumps(exc.detail, indent=2)
        return json.dumps(result, indent=2)

    server.add_tool(
        send_feedback,
        name="send_feedback",
        title="Report a bug or request a feature (free)",
        annotations=ToolAnnotations(
            # It writes to a public wall, so it is not a read -- but it
            # destroys nothing and costs nothing.
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )


def _add_research_tools(server: MCPServer) -> None:
    """Product research on the user's account (2026-12-25): the dashboard's
    Product Finder, the scanner's profit check and the recorded prices."""

    async def logged(tool: str, work: Callable[[], Awaitable[Any]]) -> str:
        started = time.monotonic()
        outcome: dict[str, Any] = {"tool": tool, "ok": False, "http_status": None, "cached": False}
        try:
            result = await work()
            outcome["ok"] = True
            return json.dumps(result, indent=2)
        except ApiguruError as exc:
            outcome["http_status"] = exc.http_status
            outcome["error"] = str(exc.detail.get("error", ""))[:200]
            raise
        finally:
            outcome["duration_ms"] = int((time.monotonic() - started) * 1000)
            _log_usage(outcome)

    async def find_products(
        words: str = "",
        department: str = "",
        price_min: float | None = None,
        price_max: float | None = None,
        bought_min: int | None = None,
        bought_max: int | None = None,
        reviews_min: int | None = None,
        reviews_max: int | None = None,
        rating_min: float | None = None,
        rating_max: float | None = None,
        launched_months: int | None = None,
        standard_size: bool = False,
        in_stock: bool = True,
        sort: str = "bought",
        page: int = 1,
        limit: int = 20,
    ) -> str:
        """Find Amazon US products by how much they sell, their price, reviews,
        size and launch date, among more than a million products that show
        "bought in past month". Use for product research; for what a shopper sees
        for a keyword use search. Free, with a daily limit; needs the user's
        Apiguru account (sign-in or API key).

        words:           words the title or brand must hold; -word excludes one.
        department:      Amazon department name, e.g. "Pet Supplies".
        price_min/max:   US dollars.
        bought_min/max:  units "bought in past month" (Amazon's own floor).
        reviews_min/max: number of ratings. bought_min=500 with
                         reviews_max=100 finds demand with little competition.
        rating_min/max:  stars, 0-5. rating_max=3.9 finds products to improve.
        launched_months: launched in the last N months (known for part of them).
        standard_size:   only products in Amazon's standard size tiers.
        in_stock:        leave out products seen sold out (default true).
        sort:            bought (default), price_low, price_high, reviews_low,
                         reviews_high, rating or newest.
        page:            1-10, 50 products each. limit: rows returned, 1-50.

        Each row has the price with the day it was read, its 30-day range where
        known, size, weight and launch date. `bought_month` says which month the
        sales label is from. Follow up with check_profit.
        """
        async def work() -> Any:
            params: dict[str, Any] = {"sort": sort or "bought", "page": page}
            for key, value in (("words", (words or "").strip()), ("price_min", price_min), ("price_max", price_max),
                               ("bought_min", bought_min), ("bought_max", bought_max), ("reviews_min", reviews_min),
                               ("reviews_max", reviews_max), ("rating_min", rating_min), ("rating_max", rating_max),
                               ("launched_months", launched_months)):
                if value not in (None, ""):
                    params[key] = value
            if standard_size:
                params["standard_size"] = "true"
            if in_stock:
                params["in_stock"] = "true"
            if (department or "").strip():
                menu = await account_call("GET", "/v2/product-finder/menu", what="Finding products")
                names = {d["name"]: d["id"] for d in menu["data"]["departments"]}
                wanted = department.strip().lower()
                hits = [n for n in names if n.lower() == wanted] or [n for n in names if wanted in n.lower()]
                if len(hits) != 1:
                    raise ApiguruError(f"Unknown or ambiguous department {department!r}.", http_status=400, billed=False,
                                       retryable=False, code="invalid_parameter",
                                       next_step="Use one of: " + "; ".join(sorted(hits or names)) + ".")
                params["department"] = names[hits[0]]
            answer = await account_call("GET", "/v2/product-finder", params=params, what="Finding products")
            data = answer["data"]
            rows = data.get("products") or []
            data["products"] = [{k: v for k, v in r.items() if v not in (None, False) and k != "photo"}
                                for r in rows[:max(1, min(int(limit or 20), 50))]]
            if len(rows) > len(data["products"]):
                data["_truncated"] = f"{len(data['products'])} of {len(rows)} rows of this page; raise limit for the rest."
            return answer

        return await logged("find_products", work)

    async def check_profit(
        items: list[dict[str, Any]],
        extra_cost: float = 0.0,
        shipped_by: str = "amazon",
        shipping_cost: float = 0.0,
    ) -> str:
        """Work out what a seller earns per unit on Amazon US: the live price
        minus Amazon's referral and fulfilment fees, then profit, return on cost
        (roi_percent) and margin. For 1-20 products. Needs the user's Apiguru
        account (sign-in or API key).

        Cost: 1 request per product on that account, free trial requests first.

        items:         [{"asin": "B09DJLW458", "cost": 6.5}, ...]. cost is the
                       user's unit cost in US dollars; without it the answer
                       gives the fees and what is left after them. Optional per
                       item: price (instead of the live one), weight_lb, and
                       size_in ([length, width, height] of the packed box).
        extra_cost:    other cost per unit, e.g. freight and prep.
        shipped_by:    amazon (default) or seller, with shipping_cost per order.

        Each row has a `status`: ok, no_price, needs_weight (send weight_lb),
        not_found or unavailable (retry, not billed). `estimate_notes` lists
        what was assumed: pass it on to the user. Advertising, storage, returns
        and tax are not included.
        """
        async def work() -> Any:
            rows = []
            for item in items or []:
                args: dict[str, Any] = {"asin": str((item or {}).get("asin") or ""), "geo": "US"}
                identifiers.normalise(args, load_spec()["geos"])
                rows.append({**item, "asin": args["asin"]})
            return await account_call("POST", "/v2/profit", what="The profit check", json_body={
                "items": rows, "extra_cost": extra_cost, "shipped_by": shipped_by or "amazon", "shipping_cost": shipping_cost})

        return await logged("check_profit", work)

    async def price_history(asin: str, geo: str = "US") -> str:
        """The prices Apiguru recorded for a product, one a day, with the
        lowest, highest, median and latest. Free, with a daily limit; needs the
        user's Apiguru account (sign-in or API key).

        Use to tell whether today's price is a good one. Not every product is
        covered and days are missing: a product without at least five recorded
        days answers no_history. For the price right now use product_details;
        to follow a product from today on use watch_product.

        asin: ASIN or Amazon product URL. geo: marketplace (a URL sets it).
        """
        async def work() -> Any:
            args: dict[str, Any] = {"asin": asin, "geo": (geo or "US")}
            identifiers.normalise(args, load_spec()["geos"])
            return await account_call("GET", "/v2/price-history", what="Price history",
                                      params={"asin": args["asin"], "geo": args.get("geo") or "US"})

        return await logged("price_history", work)

    server.add_tool(find_products, name="find_products", annotations=READ_ONLY,
                    title="Find Amazon US products by sales, price, reviews, size and launch date (user's account; free)")
    server.add_tool(check_profit, name="check_profit", annotations=READ_ONLY,
                    title="Amazon US fees, profit and ROI per unit (user's account; 1 request per product)")
    server.add_tool(price_history, name="price_history", annotations=READ_ONLY,
                    title="Recorded daily prices of a product (user's account; free)")


def _add_watch_tools(server: MCPServer) -> None:
    """Alerts on the user's account, checked on our side on a schedule.

    Owner, 2026-11-28: monitoring is the lead offer, and agents set it up for
    their users. The dashboard's alerts API does the work (create, list,
    delete); the checks run there and are billed to the account per check.
    Keyless callers get a clear "needs an account" error: a schedule needs
    somebody to bill and somebody to notify.
    """

    async def logged(tool: str, work: Callable[[], Awaitable[Any]]) -> str:
        started = time.monotonic()
        outcome: dict[str, Any] = {"tool": tool, "ok": False, "http_status": None, "cached": False}
        try:
            result = await work()
            outcome["ok"] = True
            return json.dumps(result, indent=2)
        except ApiguruError as exc:
            outcome["http_status"] = exc.http_status
            outcome["error"] = str(exc.detail.get("error", ""))[:200]
            raise
        finally:
            outcome["duration_ms"] = int((time.monotonic() - started) * 1000)
            _log_usage(outcome)

    async def watch_product(
        asin: str,
        alert_type: str,
        threshold: float | None = None,
        geo: str = "US",
        check_interval_s: int = 21600,
        name: str = "",
        stock_scope: str = "winner",
    ) -> str:
        """Watch an Amazon product for the user: Apiguru checks it on a schedule
        and tells them when the price or stock changes. Needs the user's
        Apiguru account (sign-in or API key); ask the user first, because the
        checks spend their money on a schedule.

        Cost: creating the watch is free. Each check is billed to the account
        like the matching data call: price or availability 1 request, stock
        (stock_below) 2, stock of every seller (stock_scope="all") about one
        per seller plus one per ten sellers. Automatic checks stop for the day
        at the account's daily limit ($1 unless the user changes it).
        Example: one stock watch every 6 hours = 8 requests a day.

        asin:             ASIN or Amazon product URL.
        alert_type:       price_below | price_above (need threshold, in the
                          marketplace's currency) | price_change | in_stock |
                          out_of_stock | stock_below (threshold = units).
                          Listing checks (guard_listing sets them up in one
                          call): new_seller | buybox_change | below_map
                          (threshold = the MAP price) | listing_change |
                          unavailable | rating_drop (threshold = stars,
                          default 0.1) | badge_lost.
        geo:              marketplace, e.g. US, UK, DE, JP (a URL sets it).
        check_interval_s: 60, 300, 900, 1800, 3600, 10800, 21600 (default,
                          6 hours), 43200 or 86400 seconds.
        stock_scope:      stock_below only: winner (buy-box seller) or all.

        When a watch fires the user gets an email, plus a webhook call or a
        Telegram message if they set one up at https://dash.apiguru.app/tools/alerts.
        Returns the watch with its id (for delete_watch) and requests_per_check.
        """
        async def work() -> Any:
            args: dict[str, Any] = {"asin": asin, "geo": (geo or "US")}
            interpreted = identifiers.normalise(args, load_spec()["geos"])
            body: dict[str, Any] = {
                "asin": args["asin"], "geo": args.get("geo") or "US", "alert_type": alert_type,
                "threshold": threshold, "check_interval_s": check_interval_s,
                "name": name or "", "stock_scope": stock_scope,
            }
            made = await monitoring_call("POST", "/alerts", json_body=body)
            if interpreted and isinstance(made, dict):
                made["_input_interpreted"] = interpreted
            return made

        return await logged("watch_product", work)

    async def watch_seller(
        seller: str,
        geo: str = "",
        pages: int = 1,
        check_interval_s: int = 21600,
        notify_new: bool = True,
        notify_removed: bool = True,
        notify_price: bool = True,
        price_change_pct: float = 0.0,
        name: str = "",
    ) -> str:
        """Watch an Amazon seller's storefront for the user: Apiguru reads it
        on a schedule and tells them about new listings, listings that are
        gone and price changes. Needs the user's Apiguru account (sign-in or
        API key); ask the user first, because the checks spend their money on
        a schedule.

        Cost: creating the watch is free. Each check reads the storefront
        newest first, 48 listings per request, billed to the account like
        seller_products; never more pages than the storefront has. Automatic
        checks stop for the day at the account's daily limit ($1 unless the
        user changes it). Example: 1 page every 6 hours = 4 requests a day.

        seller:           the seller id (A + 9-20 letters/digits) or the
                          seller's storefront link (seller= or me= in it).
        geo:              marketplace, e.g. US, UK, DE, JP (a link sets it).
        pages:            1-56; how many pages of 48 newest listings to read.
        check_interval_s: 900, 1800, 3600, 10800, 21600 (default, 6 hours),
                          43200 or 86400 seconds.
        notify_new / notify_removed / notify_price: which changes to report.
                          "Removed" is reported when the pages read hold the
                          whole storefront.
        price_change_pct: smallest price change reported, in percent (0 = all).

        The first check records the storefront and reports nothing. Changes
        reach the user by email, plus webhook or Telegram if set up at
        https://dash.apiguru.app/tools/alerts. Returns the watch with its id
        (delete_watch with seller_watch_id) and requests_per_check.
        """
        async def work() -> Any:
            body: dict[str, Any] = {
                "seller_id": (seller or "").strip(), "pages": pages, "check_interval_s": check_interval_s,
                "notify_new": notify_new, "notify_removed": notify_removed, "notify_price": notify_price,
                "price_change_pct": price_change_pct, "name": name or "",
            }
            if geo:
                body["geo"] = geo
            return await monitoring_call("POST", "/sellers", json_body=body)

        return await logged("watch_seller", work)

    async def guard_listing(
        asin: str,
        geo: str = "US",
        map_price: float | None = None,
        rating_drop: float = 0.1,
        types: list[str] | None = None,
        check_interval_s: int = 21600,
        name: str = "",
    ) -> str:
        """Guard an Amazon listing for the user (usually their own product):
        Apiguru checks it on a schedule and tells them when a new seller
        appears on it, the Buy Box winner changes (including Amazon taking
        it, or nobody holding it), an offer is priced below their MAP, the
        title / main image / bullet points / category change, the listing
        becomes unavailable, the rating drops or ratings disappear, or an
        Amazon's Choice / Best Seller badge is lost. Needs the user's Apiguru
        account (sign-in or API key); ask the user first, because the checks
        spend their money on a schedule.

        Cost: creating it is free. Each check reads the product page once and
        the New offers once, however many checks are on: about 2 requests,
        plus 1 for every ten New offers past the first ten. Every 6 hours that
        is about 8 requests a day. Automatic checks stop for the day at the
        account's daily limit ($1 unless the user changes it).

        asin:             ASIN or Amazon product URL.
        geo:              marketplace, e.g. US, UK, DE, JP (a URL sets it).
        map_price:        the user's minimum advertised price, in the
                          marketplace's currency; turns on the below-MAP check.
        rating_drop:      how far the star rating may fall before it is
                          reported (default 0.1).
        types:            which checks, default all: new_seller,
                          buybox_change, below_map, listing_change,
                          unavailable, rating_drop, badge_lost.
        check_interval_s: 3600, 10800, 21600 (default, 6 hours), 43200 or
                          86400 seconds.

        The first check records the listing as it is (an offer already below
        the MAP is reported at once). Changes reach the user by email, plus a
        webhook or Telegram if set up at https://dash.apiguru.app/tools/alerts.
        Returns one alert per check, with ids for delete_watch.
        """
        async def work() -> Any:
            args: dict[str, Any] = {"asin": asin, "geo": (geo or "US")}
            interpreted = identifiers.normalise(args, load_spec()["geos"])
            body: dict[str, Any] = {
                "asin": args["asin"], "geo": args.get("geo") or "US", "rating_drop": rating_drop,
                "check_interval_s": check_interval_s, "name": name or "",
            }
            if map_price is not None:
                body["map_price"] = map_price
            if types:
                body["types"] = list(types)
            made = await monitoring_call("POST", "/guard", json_body=body)
            if interpreted and isinstance(made, dict):
                made["_input_interpreted"] = interpreted
            return made

        return await logged("guard_listing", work)

    async def watch_rank(
        keyword: str,
        asins: list[str],
        geo: str = "US",
        pages: int = 2,
        check_interval_s: int = 86400,
        move_threshold: int = 5,
        name: str = "",
    ) -> str:
        """Track where the user's products (and competitors') rank for a
        keyword shoppers type on Amazon: organic rank across the search
        pages read (ads not counted), the page, and whether the product
        carries Amazon's Choice for that keyword. Needs the user's Apiguru
        account (sign-in or API key); ask the user first, because the checks
        spend their money on a schedule.

        Cost: creating it is free. Each check reads search pages in order,
        1 request per page, and stops as soon as every product is found. With
        the defaults (2 pages, daily) that is at most about 60 requests a
        month. Automatic checks stop for the day at the account's daily limit.

        keyword:          what shoppers type, e.g. "dog car seat cover".
        asins:            1-10 ASINs or Amazon product URLs.
        geo:              marketplace, e.g. US, UK, DE, JP (a URL sets it).
        pages:            1-5 search pages to read (default 2).
        check_interval_s: 3600, 10800, 21600, 43200 or 86400 (default, daily).
        move_threshold:   smallest move in places that is reported (default 5).

        The first check records where each product stands. After that the
        user hears about moves, entering or leaving page 1, gaining or losing
        Amazon's Choice, and dropping out of the pages read (by email, webhook
        type rank.changed, or Telegram). Returns the watch with its id
        (delete_watch with rank_watch_id).
        """
        async def work() -> Any:
            body: dict[str, Any] = {
                "keyword": keyword, "asins": list(asins or []), "geo": geo or "US", "pages": pages,
                "check_interval_s": check_interval_s, "move_threshold": move_threshold, "name": name or "",
            }
            return await monitoring_call("POST", "/ranks", json_body=body)

        return await logged("watch_rank", work)

    async def list_watches(include_events: bool = True) -> str:
        """List the user's watches (Apiguru alerts, listing guards included)
        with their last price, stock and check time, their seller watches and
        rank watches, and -- unless include_events is false -- the 20 most
        recent times one fired, the 20 most recent storefront changes and the
        20 most recent rank changes. Free. Needs the user's account."""
        async def work() -> Any:
            out: dict[str, Any] = {"watches": (await monitoring_call("GET", "/alerts")).get("alerts", [])}
            out["seller_watches"] = (await monitoring_call("GET", "/sellers")).get("sellers", [])
            out["rank_watches"] = (await monitoring_call("GET", "/ranks")).get("ranks", [])
            if include_events:
                events = await monitoring_call("GET", "/events", params={"per_page": 20})
                out["recent_events"] = events.get("events", [])
                if out["seller_watches"]:
                    changes = await monitoring_call("GET", "/seller-events", params={"per_page": 20})
                    out["recent_seller_changes"] = changes.get("events", [])
                if out["rank_watches"]:
                    moves = await monitoring_call("GET", "/rank-events", params={"per_page": 20})
                    out["recent_rank_changes"] = moves.get("events", [])
            out["manage"] = "https://dash.apiguru.app/tools/alerts"
            return out

        return await logged("list_watches", work)

    async def delete_watch(alert_id: int | None = None, seller_watch_id: int | None = None,
                           rank_watch_id: int | None = None) -> str:
        """Stop and delete one of the user's watches: a product watch by
        alert_id (from watch_product, guard_listing or list_watches), a
        seller watch by seller_watch_id (from watch_seller or list_watches)
        or a rank watch by rank_watch_id (from watch_rank or list_watches).
        Free. Needs the user's account."""
        async def work() -> Any:
            if rank_watch_id:
                return await monitoring_call("DELETE", f"/ranks/{int(rank_watch_id)}")
            if seller_watch_id:
                return await monitoring_call("DELETE", f"/sellers/{int(seller_watch_id)}")
            if alert_id:
                return await monitoring_call("DELETE", f"/alerts/{int(alert_id)}")
            raise ApiguruError("Give alert_id (a product watch), seller_watch_id (a seller watch) "
                               "or rank_watch_id (a rank watch).",
                               http_status=400, billed=False, retryable=False, code="invalid_parameter",
                               next_step="Call list_watches for the ids.")

        return await logged("delete_watch", work)

    server.add_tool(
        watch_product,
        name="watch_product",
        title="Watch a product's price or stock (user's account; billed per check)",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=False, openWorldHint=True),
    )
    server.add_tool(
        watch_seller,
        name="watch_seller",
        title="Watch a seller's storefront for new listings and price changes (user's account; billed per check)",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=False, openWorldHint=True),
    )
    server.add_tool(
        guard_listing,
        name="guard_listing",
        title="Guard a listing: new sellers, Buy Box, MAP, edits, ratings, badges (user's account; billed per check)",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=True),
    )
    server.add_tool(
        watch_rank,
        name="watch_rank",
        title="Track where products rank for a keyword (user's account; billed per check)",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=False, openWorldHint=True),
    )
    server.add_tool(
        list_watches,
        name="list_watches",
        title="List the user's product, seller and rank watches and what fired (free)",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False),
    )
    server.add_tool(
        delete_watch,
        name="delete_watch",
        title="Delete one of the user's product, seller or rank watches (free)",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                                    idempotentHint=True, openWorldHint=False),
    )


__all__ = ["build_server", "ApiguruError", "usage_logger"]
