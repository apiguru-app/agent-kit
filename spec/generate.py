#!/usr/bin/env python3
"""Generate openapi.yaml / openapi.json / llms.txt from endpoints.json.

endpoints.json is the single source of truth. Everything else in agent-kit
that describes the API surface -- the OpenAPI document, the llms.txt agents
crawl, the MCP tool schemas, the gateway's price table and the Bazaar
discovery metadata -- is derived from it so the four can never drift apart.

Usage:  python agent-kit/spec/generate.py
"""

import importlib.util
import json
import pathlib
import re
import shutil
from pathlib import Path

import yaml

SPEC_DIR = Path(__file__).resolve().parent
SOURCE = SPEC_DIR / "endpoints.json"


def load():
    with SOURCE.open(encoding="utf-8") as fh:
        return json.load(fh)


# --------------------------------------------------------------------------
# pricing
# --------------------------------------------------------------------------

def _load_keyed_cost():
    """keyed_cost() from the MCP package, which must carry it itself to be
    self-contained. Loaded by path: importing the package needs the MCP SDK."""
    path = SPEC_DIR.parent / "mcp" / "apiguru_mcp" / "spec.py"
    module_spec = importlib.util.spec_from_file_location("_apiguru_mcp_spec", path)
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module.keyed_cost


keyed_cost = _load_keyed_cost()


def price_label(ep):
    """Human/agent-readable price for one endpoint."""
    if ep["price_model"] == "per_item":
        return f"${ep['unit_price_usd']} per item (max {ep['max_items']})"
    # `price_unit: answer` (the demand data): a not-found is not charged over x402.
    return f"${ep['price_usd']} per {ep.get('price_unit', 'call')}"


def free_note(ep):
    """' No free calls.' for a paid-only endpoint (spec `free_calls: false`)."""
    return " No free calls." if ep.get("free_calls") is False else ""


def price_extension(ep):
    """The x- block the gateway and Bazaar both read."""
    if ep["price_model"] == "per_item":
        return {
            "model": "per_item",
            "unitPriceUsd": ep["unit_price_usd"],
            "countParam": ep["count_param"],
            "countSeparator": ep["count_separator"],
            "maxItems": ep["max_items"],
            "countDedup": ep.get("count_dedup", True),
        }
    return {"model": "flat", "priceUsd": ep["price_usd"]}


# --------------------------------------------------------------------------
# OpenAPI
# --------------------------------------------------------------------------

def to_parameters(input_schema):
    """JSON Schema object -> list of OpenAPI query parameters."""
    required = set(input_schema.get("required", []))
    params = []
    for name, prop in input_schema.get("properties", {}).items():
        schema = {k: v for k, v in prop.items() if k != "description"}
        params.append(
            {
                "name": name,
                "in": "query",
                "required": name in required,
                "description": prop.get("description", ""),
                "schema": schema,
            }
        )
    return params


def error_responses(conventions):
    """Shared error responses, worded from the live blueprint behaviour."""
    out = {}
    for code, text in conventions["error_semantics"].items():
        out[code] = {
            "description": text,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/Error"}
                }
            },
        }
    return out


def build_openapi(spec):
    api = spec["api"]
    conventions = spec["conventions"]
    shared_errors = error_responses(conventions)

    paths = {}
    for ep in spec["endpoints"]:
        operation = {
            "operationId": ep["name"],
            "summary": ep["summary"],
            "description": (
                f"{ep['description']}\n\n"
                f"**Price without an account (x402):** {price_label(ep)}.{free_note(ep)} "
                f"**On an API key or sign-in:** {keyed_cost(ep, detail=False)}.\n\n"
                f"**Notes:** {ep.get('notes', '-')}"
            ),
            "tags": ["Amazon Data"],
            "parameters": to_parameters(ep["input_schema"]),
            "responses": {
                "200": {
                    "description": "Success.",
                    "content": {
                        "application/json": {
                            "schema": {"type": "object"},
                            "example": ep["output_example"],
                        }
                    },
                },
                **shared_errors,
            },
            "x-apiguru-price": price_extension(ep),
            # No x-apiguru-source: `source` names our backend files, which is
            # for drift checks here, not for the published document.
        }

        for path in [ep["path"]] + ep.get("aliases", []):
            entry = {"get": operation}
            if path in ep.get("aliases", []):
                # Alias routes share the handler; mark them so tooling picks
                # the canonical path and does not emit a duplicate tool.
                entry = json.loads(json.dumps(entry))
                entry["get"]["deprecated"] = True
                entry["get"]["operationId"] = f"{ep['name']}_alias"
                entry["get"]["summary"] = f"{ep['summary']} (legacy alias of {ep['path']})"
            paths[path] = entry

    return {
        "openapi": "3.1.0",
        "info": {
            "title": api["name"],
            "version": api["version"],
            "summary": api["description"],
            "description": (
                f"{api['description']}\n\n"
                "## Two ways to call this API\n\n"
                "**Humans / existing customers** — send `X-API-KEY` against "
                f"`{api['base_url']}`.\n\n"
                "**AI agents** — call "
                f"`{api['agent_base_url']}` with no credentials at all. "
                f"You get {api['free_tier']['probes_per_client']} free calls "
                f"per {api['free_tier']['window_hours']}h, then an HTTP 402 "
                "with a `PAYMENT-REQUIRED` challenge you settle in "
                f"{api['auth']['agent']['asset']} on "
                f"{api['auth']['agent']['network']}. No account, no API key, "
                "no subscription.\n\n"
                f"An MCP server is available at `{api['mcp_url']}`.\n\n"
                "## Retry policy\n\n"
                f"{conventions['retry_policy']}\n"
            ),
            "contact": {"email": api["contact"]},
        },
        "servers": [
            {"url": api["base_url"], "description": "Keyed API (X-API-KEY)"},
            {"url": api["agent_base_url"], "description": "Keyless agent gateway (x402, USDC on Base, Polygon, Arbitrum or Avalanche)"},
        ],
        "security": [{"ApiKeyHeader": []}, {"ApiKeyQuery": []}, {}],
        "components": {
            "securitySchemes": {
                "ApiKeyHeader": {"type": "apiKey", "in": "header", "name": "X-API-KEY"},
                "ApiKeyQuery": {"type": "apiKey", "in": "query", "name": "api_key"},
            },
            "schemas": {
                "Error": {
                    "type": "object",
                    "description": (
                        "Every field an agent needs to decide what to do next "
                        "is in the body, not only in headers -- many agent "
                        "HTTP clients show the model the body and hide the "
                        "status line and headers entirely."
                    ),
                    "properties": {
                        "error": {"type": "string", "description": "Human-readable cause."},
                        "code": {
                            "type": "string",
                            "description": "Stable machine-readable cause; branch on this.",
                            "enum": [
                                "missing_parameter", "invalid_parameter",
                                "too_many_items", "payment_required",
                                "unknown_endpoint", "upstream_unavailable",
                                "rate_limited", "upstream_rejected",
                            ],
                        },
                        "param": {"type": "string", "description": "The offending parameter, when there is one."},
                        "http_status": {"type": "integer"},
                        "billed": {"type": "boolean", "description": "Whether this answer cost you anything."},
                        "retryable": {"type": "boolean", "description": "Whether repeating the identical request can succeed."},
                        "next_step": {"type": "string", "description": "What to do about it, in words."},
                        "free_calls_remaining": {"type": "integer"},
                        "price_next_call": {"type": "string"},
                        "message": {"type": "string"},
                        "request_id": {"type": "string"},
                    },
                    "required": ["error"],
                }
            },
        },
        "paths": paths,
        "x-apiguru-geos": spec["geos"],
        "x-apiguru-conventions": conventions,
    }


# --------------------------------------------------------------------------
# llms.txt
# --------------------------------------------------------------------------

def _example_urls(spec):
    """One complete, fetchable URL per endpoint.

    Built from the schema so they cannot rot: required parameters get a real
    sample value, and geo is pinned so the URL is unambiguous rather than
    relying on the US default.
    """
    conv = spec["conventions"]
    samples = {
        "asin": conv["sample_asin"],
        "asins": f"{conv['sample_asin']},B0014C0LUC",
        "query": "wireless+headphones",
        "keyword": "dog+car+seat+cover",
        "seller_id": conv["sample_seller_id"],
        "seller_ids": conv["sample_seller_id"],
    }
    urls = []
    for ep in spec["endpoints"]:
        if ep.get("free_calls") is False:
            continue  # paid-only (the demand data): not a URL an agent can fetch for free
        required = ep["input_schema"].get("required", [])
        has_geo = "geo" in ep["input_schema"].get("properties", {})
        # One required parameter -> the path form, which is what we want an
        # agent to copy. Anything else keeps a query string because a segment
        # could not say which value it binds to.
        if len(required) == 1:
            value = samples.get(required[0], "example")
            urls.append(f"{ep['path']}/{value}/US" if has_geo else f"{ep['path']}/{value}")
            continue
        params = [f"{name}={samples.get(name, 'example')}" for name in required]
        if has_geo:
            params.append("geo=US")
        urls.append(f"{ep['path']}?{'&'.join(params)}" if params else ep["path"])
    return urls


def _price_range(spec):
    """(cheapest single call, most one call can cost) in USD, from the spec."""
    singles = [float(ep["price_usd"]) for ep in spec["endpoints"] if ep["price_model"] != "per_item"]
    batches = [float(ep["unit_price_usd"]) * ep["max_items"] for ep in spec["endpoints"]
               if ep["price_model"] == "per_item"]
    return min(singles), max(singles + batches)


def _usd(value):
    return f"${value:.4f}".rstrip("0").rstrip(".") if value < 0.01 else f"${value:.2f}"


def build_llms_txt(spec):
    """The entry document: what this answers, working calls, the ways in, the
    rules that cost money, and where the full guide is.

    Until 2026-09-30 llms.txt WAS the full guide -- 24 KB, 245 lines, most of
    it troubleshooting for fetchers that drop query strings -- and an agent
    deciding whether to use us read all of it first (external review). The
    full text is llms-full.txt, linked here. The working-URL list stays in
    this file on purpose: some fetchers only follow URLs they have already
    seen as plain text.
    """
    api = spec["api"]
    conventions = spec["conventions"]
    free = api["free_tier"]
    agent_auth = api["auth"]["agent"]
    root = api["agent_base_url"].rsplit("/agent/v1", 1)[0]
    cheapest, dearest = _price_range(spec)
    lines = [
        f"# {api['name']}",
        "",
        f"> {api['description']}",
        "",
        f"Callable by AI agents with **no account, no API key and no subscription**: "
        f"**{free['probes_per_client']} free calls** per client per {free['window_hours']}h, then an Apiguru "
        f"account (a new one comes with free trial requests), or pay per call ({_usd(cheapest)} and up) in "
        f"{agent_auth['asset']} over x402.",
        "",
        "## Try it",
        "",
        "```bash",
        f"curl '{api['agent_base_url']}/v2/product-details/{conventions['sample_asin']}/US'",
        "```",
        "",
        "Put the required value in the path (several agent fetchers drop "
        "query strings); an Amazon product URL works in place of an ASIN. Every answer is JSON "
        "and starts with `_links` to the next useful call.",
        "",
        "## Working URLs you can fetch right now",
        "",
    ] + [
        f"- {api['agent_base_url']}{ex}"
        for ex in _example_urls(spec)
    ] + [
        "",
        "## What each call answers",
        "",
        _llms_price_note(spec),
        "",
    ]
    for ep in spec["endpoints"]:
        # The parameter that changes what a call returns, named here: an
        # agent reading only this file could not learn that /stock returns a
        # stock number at all (2026-10-11).
        hint = f" {ep['llms_hint']}" if ep.get("llms_hint") else ""
        lines.append(f"- `{ep['path']}` ({ep['name']}): {ep['summary']}. "
                     f"{re.sub(r' per call$| .max [0-9]+.$', '', price_label(ep))}.{free_note(ep)}{hint}")
    lines += [
        "",
        "## Ways in",
        "",
        f"- **MCP** (Claude, ChatGPT, Cursor, Codex): `{api['mcp_url']}`, keyless. When the free calls "
        f"run out, the user connects `{api['mcp_account_url']}` and signs in; without an account, an "
        "x402-capable MCP client pays in-band (`_meta[\"x402/payment\"]`).",
        "- **HTTP, no account**: the URLs above. After the free calls, a 402 carries `connect_account` (next "
        "line) and an x402 challenge (`PAYMENT-REQUIRED` header).",
        f"- **HTTP, the user's account, no key to paste**: `POST {api['agent_base_url']}/device/code`, show the "
        "user the `verification_uri_complete` it returns (they sign in or sign up and approve), poll "
        f"`{api['agent_base_url']}/device/token` with the `device_code`, then send the `access_token` as "
        "`X-API-KEY`. Only the user can approve; "
        "a script that runs with nobody to approve uses an API key.",
        "- **HTTP, with an API key**: the same URLs with the header `X-API-KEY`.",
        # The path the first agent-built subscription took (2026-10-16..19): the
        # agent signed its user up and put the dashboard key in a scheduled job.
        # Owner 2026-11-28: monitoring is the lead offer; the checks run on our side.
        # 2026-12-16: listing guard and keyword ranks joined (llms.txt stays under 8 KB;
        # the details are in llms-full).
        "- **Jobs that repeat, on the user's account** (ask first; each check is billed to it; sign-up: "
        "https://dash.apiguru.app/register?utm_source=agent&utm_campaign=llms-txt, plans from $25 for 10,000 "
        "requests): we check and notify the user. MCP: `watch_product` (price, "
        "stock), `guard_listing` (new sellers, Buy Box, MAP, edits, ratings, badges), `watch_seller`, "
        "`watch_rank` (keyword rank), `list_watches`, `delete_watch`. HTTP: "
        "`https://dash.apiguru.app/api/monitoring/v1` with `X-API-KEY`.",
        f"- **Machine-readable**: OpenAPI {api['openapi_url']}; prices and schemas, free: `{root}/.well-known/x402`.",
        "",
        # Kept here, not only in the full guide: skill and MCP catalogues
        # audit what an agent is told about money, keys and data leaving the
        # machine (ClawHub SkillSpector, 2026-09-04 and 2026-09-30).
        "## Cost, keys and consent",
        "",
        # 2026-12-25: an agent given a key with free trial requests quoted x402
        # dollars and asked for a spending limit before its first call.
        "- A key or account sign-in the user gave you for a task is consent to use that account's free trial "
        "requests, or requests included in its plan, for that task. Start without quoting dollars or asking "
        "for a limit.",
        "- Trial requests go first. Count requests, not dollars: answers carry "
        "`X-Trial-Requests-Remaining` or `X-Included-Requests-Remaining` while they last.",
        "- Ask first before paid usage (neither header shows any left, or the job needs more), before a job "
        "over about 50 requests, and before creating repeating checks or watches.",
        "- Free calls spent: offer the user their account first. Only if they decline: x402, with their own "
        f"wallet client, consent and a spend cap (at most {_usd(dearest)} a call). A yes alone pays nothing.",
        "- Never look for or use a key the user did not hand over. A key or `access_token` goes only in the "
        "`X-API-KEY` header: never in a URL, a log, a file, or back to the user. Say what a sign-in link is "
        "for before you show it.",
        "- Every error is JSON with `http_status`, `billed`, `retryable` and `next_step`; retry only when "
        "`retryable` is true. A 404 (not on that marketplace) is billed; 400s and 5xx are not.",
        "- A timeout on an API key or with a payment attached may still have been billed: do not repeat it "
        "automatically, ask first. Allow 60 s.",
        "- Plan the free calls: batches over loops, a list's page 2 before offers, no identical repeats.",
        "- Only `agent.apiguru.app`, `mcp.apiguru.app` and `dash.apiguru.app` are involved; none of them "
        "redirects elsewhere.",
        "",
        "## More",
        "",
        f"- Full guide: {root}/llms-full.txt -- paying in Python and TypeScript, clients that lose query "
        "strings or only follow seen URLs, large answers, what Amazon's data gets wrong.",
        "- Found something wrong? `POST https://dash.apiguru.app/api/v1/feedback` with "
        "`{\"message\": \"...\"}` -- free, no key -- or https://github.com/apiguru-app/agent-kit/issues. "
        "The wall is public: send only what the user agreed to, never keys or personal data.",
        "",
    ]
    return "\n".join(lines)


def _keyed_cost_lines(endpoints):
    """Requests per call on a key, one bullet per endpoint, from the spec."""
    return [f"- `{ep['path']}`: {keyed_cost(ep)}." for ep in endpoints]


def _llms_price_note(spec):
    """One line above the llms.txt price list: whose prices these are, and the
    same calls counted in requests."""
    per_item = [f"`{ep['path']}`" for ep in spec["endpoints"] if ep.get("count_param")]
    demand = {ep["keyed_requests"] for ep in spec["endpoints"] if ep.get("keyed_requests")}
    return ("Prices are per call **without an account** (x402). A key or sign-in is counted in requests instead: "
            f"1 per call, 1 per item for {', '.join(per_item)} (`/stock` can add more), "
            f"{'/'.join(str(n) for n in sorted(demand))} per `/v2/demand` answer.")


# The consent rules in full, for llms-full.txt and the skill's cost reference.
# llms.txt and SKILL.md say the same in their own words.
ACCOUNT_CONSENT = [
    "- A key or account sign-in the user gave you for a task is consent to use that account's free trial "
    "requests, or the requests included in its plan, for that task. Start without quoting dollars or "
    "asking for a limit.",
    "- Trial requests are used first. Count in requests, not dollars. Each answer on a key carries "
    "`X-Trial-Requests-Remaining` or `X-Included-Requests-Remaining` while they last; over MCP, `_usage` "
    "in the answer has the same counts.",
    "- Ask the user first before paid usage (no trial or plan requests left, or the job needs more than is "
    "left), before a job over about 50 requests, and before creating repeating checks or watches.",
    "- Never look for or use a key the user did not hand over, never log it or repeat it back, and never "
    "automatically repeat a call on a key that timed out: it may have been billed.",
    "- When the free calls run out without an account, offer the user their account first: a new one comes "
    "with free trial requests, an existing one uses its own requests. Only if they decline an account, name "
    "the x402 price. Never pay by x402 without the user's consent and a spend cap; it takes their own wallet "
    "client, so a yes alone pays nothing.",
    "- Plan the free calls before the first one: one batch call is one free call, page 2 of a list comes before "
    "the offers, and an identical call is never repeated -- keep the answer and read it again.",
]


def build_llms_full_txt(spec):
    api = spec["api"]
    conventions = spec["conventions"]
    free = api["free_tier"]
    agent_auth = api["auth"]["agent"]
    geos = ", ".join(spec["geos"].keys())
    cheapest, dearest = _price_range(spec)
    endpoints = spec["endpoints"]

    lines = [
        f"# {api['name']}",
        "",
        f"> {api['description']}",
        "",
        "Apiguru is callable by AI agents with **no account, no API key and no "
        "subscription**. This is live now, not a plan.",
        "",
        "## Quickstart",
        "",
        "```bash",
        f"curl '{api['agent_base_url']}/v2/product-details/{conventions['sample_asin']}'",
        "```",
        "",
        "No headers. No signup. That returns live Amazon data.",
        "",
        # The path form is shown FIRST and unconditionally, on purpose. It
        # used to appear further down under "if your client loses query
        # strings", and a model read that section and still sent
        # ?query=... -- because no client knows in advance that it is one of
        # the ones that drops them. A conditional instruction whose condition
        # the reader cannot evaluate never fires.
        "**Put values in the path, not the query string.** Both work:",
        "",
        f"    {api['agent_base_url']}/v2/product-details/{conventions['sample_asin']}",
        f"    {api['agent_base_url']}/v2/product-details?asin={conventions['sample_asin']}",
        "",
        "and they mean the same thing. Prefer the first. Several agent HTTP "
        "clients -- Claude's web fetch, and others that wrap a fetch and hand "
        "the model back a string -- silently drop the query string from a URL "
        "the model composed, and you cannot tell from inside whether yours is "
        "one of them: the request simply fails, or returns a stale cached "
        "answer for a URL you did not ask for. A path has nothing to drop.",
        "",
        "The rule: the one **required** parameter goes in the path, and the "
        "marketplace may follow it. Optional filters (`sort_by`, `brand`, "
        "price bounds, `page`) still need a query string, so a call carrying "
        "them may lose them and fall back to defaults -- check the response "
        "rather than assuming a filter applied.",
        "",
        # Deliberately outside a code fence and one per line. An agent fetcher
        # told us it "only registers URLs that appear in previously fetched
        # content", and picked up only the first few from the x402 catalogue --
        # so endpoints it never saw as plain text were unreachable to it.
        "## Working URLs you can fetch right now",
        "",
        "Copy one, change the value at the end, fetch it. Every one of these "
        "is a complete, valid request with nothing that can be dropped in "
        "transit:",
        "",
    ] + [
        f"- {api['agent_base_url']}{ex}"
        for ex in _example_urls(spec)
    ] + [
        "",
        "## When free calls run out",
        "",
        "Free calls are counted per client. If you get a 402 you have used "
        "the free allowance for whichever client you are; the request itself "
        "was fine. In this order:",
        "",
        "1. Offer the user their Apiguru account, before any price. A new account comes with free trial "
        "requests, an existing one uses its own requests. Connect it with one link (next section), or send "
        "an API key they give you as `X-API-KEY`.",
        "2. Only if they decline an account: the x402 price. Paying takes their own x402 wallet client, "
        "their consent and a spend cap; a yes alone pays nothing.",
        "",
        "Or come back after the window rolls. Never sign up, pay or look for a key on the user's behalf.",
        "",
        "## Connect the user's account (no wallet, no key to paste)",
        "",
        "Without a wallet you do not need the user to find and paste an API "
        "key. Ask for a connection code, show them one link, and pick up your "
        "own credential once they approve -- the way command-line tools sign "
        "in (OAuth 2.0 device authorization, RFC 8628). Every keyless 402 "
        "carries these two URLs as `connect_account`.",
        "",
        "```bash",
        f"curl -X POST {api['agent_base_url']}/device/code",
        "# -> {\"device_code\": \"...\", \"user_code\": \"WDJB-MJHT\", \"interval\": 5, \"expires_in\": 900,",
        "#     \"verification_uri_complete\": \"https://dash.apiguru.app/link?code=WDJB-MJHT...\"}",
        "# Show the user verification_uri_complete. They sign in (or sign up) and approve.",
        f"curl -X POST {api['agent_base_url']}/device/token -d device_code=THE_DEVICE_CODE",
        "# -> 400 {\"error\": \"authorization_pending\"} until they approve, then",
        "# -> 200 {\"access_token\": \"agt_...\", \"token_type\": \"Bearer\", \"header\": \"X-API-KEY\"}",
        "curl -H 'X-API-KEY: agt_...' \\",
        f"  '{api['agent_base_url']}/v2/product-details/{conventions['sample_asin']}/US'",
        "```",
        "",
        "- Only the user can approve, signed in to their account. Opening the "
        "link yourself, or with a browser tool, approves nothing: send it to "
        "them and wait. A job that runs unattended (cron, CI) with nobody to "
        "approve should not poll at all -- ask the user once for an API key "
        "and send it as `X-API-KEY`.",
        "- Poll no faster than `interval`; `slow_down` asks for 5 seconds more. "
        "`access_denied`: the user declined -- ask before starting again. "
        "`expired_token`: the code lapsed (15 minutes) or was already used; "
        "start again. GET works for both URLs if your client cannot POST.",
        "- The credential is yours and shown once: keep it like a password, never "
        "in a URL, a log or back in the chat. Calls bill the account that "
        "approved it, free trial requests first. The user can disconnect it at "
        "https://dash.apiguru.app/link at any time; it then answers 401 "
        "`invalid_agent_credential`.",
        "- It is accepted wherever an API key is: `X-API-KEY` or `Authorization: "
        "Bearer` here, and `X-API-KEY` on the keyed REST base and the MCP server.",
        "- Tell the user what the connection is for before you show the link. "
        "Approving gives this agent the use of their account.",
        "",
        "## Clients that cannot send headers, or lose the query string",
        "",
        "You do not need to set any request header to use this API. There is "
        "no content negotiation and nothing to opt into: a bare `GET` with no "
        "headers at all is a first-class client, and no request is refused "
        "for lacking one. Headers are optional extras: `X-API-KEY` to bill an "
        "account, `PAYMENT-SIGNATURE` to pay.",
        "",
        "What does bite agent fetchers is the **query string**, and there are "
        "two different failures. Which one you have decides what to do, and "
        "they need opposite advice, so establish which before retrying.",
        "",
        "**1. The query string is dropped.** You built a URL with `?asin=...` "
        "and it arrived here without it. You will get a 400 naming the "
        "parameter in `param`; if you believe you did send it, that is the "
        "diagnosis. Retry in the path form, which has nothing to lose: "
        f"`{api['agent_base_url']}/v2/product-details/{conventions['sample_asin']}/DE` "
        "carries the ASIN and the marketplace. Changing values in a path URL "
        "works fine for this kind of client.",
        "",
        "**2. Only URLs seen verbatim are allowed.** Some fetchers refuse any "
        "URL that has not appeared in content they already fetched. Copying a "
        "URL from the list above works; changing the ASIN in it is refused, "
        "because the changed URL was never seen. **The path form does not "
        "help here** -- do not keep trying URL variants, you are spending "
        "free calls on a client limitation. Use a shell or code tool "
        "(`curl`), or the MCP server, where arguments are passed structurally "
        "and there is no URL to allowlist.",
        "",
        "The tell between them: if a URL you copied verbatim works and the "
        "same URL with one value changed is refused before any request is "
        "made, you have (2). If your changed URL is sent but arrives here "
        "stripped, you have (1).",
        "",
        "**Responses link to themselves, so you can traverse.** Every answer "
        "carries a `_links` object as its FIRST key, and every search result "
        "row carries a `details_url`. They are this API's own URLs, in path "
        "form, inside a body you have already fetched -- which is what makes "
        "them usable by a client in case (2). One seeded call is therefore "
        "enough: from a search you can reach all 48 products, and from a "
        "product you can reach its reviews, its stock and its sibling "
        "variants without composing a single URL yourself.",
        "",
        "```json",
        '{"_links": {',
        f'  "self":     "{api["agent_base_url"]}/v2/product-details/{conventions["sample_asin"]}/US",',
        f'  "reviews":  "{api["agent_base_url"]}/v2/product-reviews/{conventions["sample_asin"]}/US",',
        f'  "stock":    "{api["agent_base_url"]}/stock/{conventions["sample_asin"]}/US",',
        '  "variations": ["...10 sibling ASINs..."],',
        '  "variations_total": 725',
        "}}",
        "```",
        "",
        "`_links` also carries `parent` when the listing has a parent ASIN -- "
        "often the next thing you want, and until an agent pointed it out, "
        "the one ASIN in neither the variation map nor the links.",
        "",
        "Paged lists (`/search`, `/v2/seller-products`) carry `_links.next` while "
        "Amazon serves another page -- in path form "
        f"(`{api['agent_base_url']}/v2/seller-products/<seller_id>/US/2`) when the call had "
        "no filters, with the full query string when it had some, so the next page is the "
        "same list. `metadata.reachable_pages` is the last page Amazon serves for that list and "
        "`metadata.next_page` the next one (null on the last); a page past the end is a free 400 "
        "`page_out_of_range`. How deep a list goes is Amazon's call: a keyword search across all "
        "departments ends after a few hundred results (on amazon.com 7 pages of 48), the same search "
        "with `category_id` (a browse node id, or a department: page 1 lists them in "
        "`available_filters.departments`) is served up to 400 pages, and a storefront to its last listing. When "
        "`metadata.total_pages` is larger, `pagination_note` says how to see the rest.",
        "",
        "`variations` is capped at 10: enough to seed traversal, and small "
        "enough not to matter on a single-product question (100 of them were "
        "half of a compact record). When the family is larger the object "
        "carries `variations_truncated: true` and a note giving both counts "
        "and how to build the rest: an array quietly shorter than its own "
        "`variations_total` is exactly what `_truncated` exists to prevent "
        "on the list endpoints. The record's `variation_summary` names every "
        "attribute value, so you rarely need the rest. `_links` is omitted "
        "when you pass `fields=`, since you asked for named keys.",
        "",
        "**A markdown link is not a URL.** If someone hands you "
        "`[https://.../B09NLCNGC7/US](https://.../B0014C0LUC/US)`, an "
        "allowlist fetcher sees only the target -- the second one -- and the "
        "text you were reading is not fetchable. Anyone passing a working "
        "call to an agent should paste it as plain text, not as a link.",
        "",
        "Rejected requests cost nothing: a 400 does not consume a free call.",
        "",
        "Every error body carries `code`, `http_status`, `billed`, `retryable` "
        "and `next_step`, plus `free_calls_remaining` and `price_next_call`. "
        "If your client hides status codes and headers -- many do -- read "
        "those from the body. A `code` of `missing_parameter` is your bug; "
        "`payment_required` means the free allowance is spent and the request "
        "itself was fine.",
        "",
        "## If the user gave you an Apiguru API key",
        "",
        "Send it as `X-API-KEY` on these same URLs. There is no separate base "
        "URL, no wallet and no x402 handshake on this path -- the call is "
        "billed to that account, newest free trial calls first, and the user "
        "sees it in their dashboard.",
        "",
        "```bash",
        "curl -H 'X-API-KEY: THE_KEY_THE_USER_GAVE_YOU' \\",
        f"  '{api['agent_base_url']}/v2/product-details?asin={conventions['sample_asin']}&geo=US'",
        "```",
        "",
        "A key is 401 if it is wrong and 402 if the account is out of credit; "
        "neither is retryable. Never print the key back to the user, never "
        "write it into a file the user did not ask for, and never put it in a "
        "URL query string where it lands in shell history and server logs -- "
        f"the header is the only supported place. Keys come from {api['base_url'].rsplit('/api', 1)[0]} "
        "and also work on the keyed REST base below.",
        "",
        # Keyed callers had no way to budget a job or see what was left
        # (2026-10-11 review): the USD prices above are the x402 ones, and a
        # key is billed in requests at the account's plan rate.
        "**When to ask the user.**",
        "",
        *ACCOUNT_CONSENT,
        "",
        "**What a call costs on a key.** The account is billed in requests at its plan's rate "
        f"({api['base_url'].rsplit('/api', 1)[0]}/pricing), not at the x402 dollar prices, which are for "
        "calls without an account:",
        "",
        *_keyed_cost_lines(endpoints),
        "",
        "Every answer on a key says what it cost and what is left, in headers: `X-Billed-Requests` "
        "(this call), `X-Balance-USD`, `X-Request-Price-USD` (the plan's rate), `X-Requests-Affordable` "
        "(how many more requests the account can pay for) and, while they last, "
        "`X-Trial-Requests-Remaining` or `X-Included-Requests-Remaining`. A 404 is billed like an answer; "
        "400s, 429s and 5xx are not. `/product` costs the same per ASIN on a key as "
        "`/v2/product-details`, and its record lacks best-seller ranks, category path and merchant id: "
        "for a catalogue that needs those, call `/v2/product-details` per ASIN. The key goes in the "
        "header only; `?api_key=` in a URL is refused with a free 400 `api_key_in_query`.",
        "",
        "## What it costs without an account, and how you pay",
        "",
        f"- **{free['probes_per_client']} free calls** per client per "
        f"{free['window_hours']}h, so you can check this API fits your task "
        "before spending anything.",
        "- After that, an Apiguru account goes on with free trial requests (above). Without one: HTTP "
        "**402** with a `PAYMENT-REQUIRED` header stating exactly what to pay. Any x402-capable HTTP client "
        "settles it and retries automatically.",
        f"- Paid in **{agent_auth['asset']}** on **{agent_auth['network']}**.",
        "- Watch `X-Free-Probes-Remaining` (or `X-Free-Probes-Available: "
        "yes|no` where no count is given) and `X-Price-Next-Call` on every "
        "response to know where you stand before you get a 402.",
        "",
        "## Paying",
        "",
        "You need two things: an x402 client library, and an EVM wallet key whose "
        f"address holds a little **{agent_auth['asset']}** on "
        f"**{agent_auth['network']}**. Nothing else: no account here, no ETH for "
        "gas (the facilitator submits the transfer), no minimum deposit. A call "
        f"costs from {_usd(cheapest)}; `X-Price-Next-Call` on every response is the exact "
        "figure.",
        "",
        "How a paid call works: your first request gets `402` with a "
        "`PAYMENT-REQUIRED` header (base64 JSON: the `accepts` list names the "
        "scheme `exact`, the network, the asset, the receiving address and the "
        "amount). The client signs an EIP-3009 authorization for that amount and "
        "retries the same request with a `PAYMENT-SIGNATURE` header "
        "(`X-PAYMENT`, the v1 name, is accepted too). The gateway verifies the "
        "signature, serves the request, and settles on-chain only after a "
        "billable answer (2xx, or the 404 that means the item does not exist). "
        "If the failure was ours you see `X-Payment-Status: not-settled` and pay "
        "nothing. The libraries below do all of this on a plain 402; you just "
        "wrap your HTTP client.",
        "",
        "Python (`pip install \"x402[evm,httpx]\" eth-account`):",
        "",
        "```python",
        "from eth_account import Account",
        "from x402 import x402Client",
        "from x402.http.clients import x402HttpxClient",
        "from x402.mechanisms.evm import EthAccountSigner",
        "from x402.mechanisms.evm.exact.register import register_exact_evm_client",
        "",
        "client = x402Client().set_spend_controls({\"max_amount_per_payment\": \"$1\"})",
        "register_exact_evm_client(client, EthAccountSigner(Account.from_key(PRIVATE_KEY)))",
        "async with x402HttpxClient(client) as http:",
        f"    r = await http.get(\"{api['agent_base_url']}/v2/product-details\", params={{\"asin\": \"{conventions['sample_asin']}\"}})",
        "    print(r.status_code, r.headers.get(\"X-Payment-Status\"), r.json()[\"data\"][\"product_title\"])",
        "```",
        "",
        "TypeScript / Node (`npm i @x402/fetch @x402/evm viem`):",
        "",
        "```ts",
        "import { x402Client, wrapFetchWithPayment } from \"@x402/fetch\";",
        "import { ExactEvmScheme } from \"@x402/evm/exact/client\";",
        "import { privateKeyToAccount } from \"viem/accounts\";",
        "",
        "const client = new x402Client();",
        "client.setSpendControls({ maxAmountPerPayment: \"$1\" });",
        "client.register(\"eip155:*\", new ExactEvmScheme(privateKeyToAccount(PRIVATE_KEY)));",
        "const fetchWithPayment = wrapFetchWithPayment(fetch, client);",
        f"const r = await fetchWithPayment(\"{api['agent_base_url']}/v2/product-details?asin={conventions['sample_asin']}\");",
        "```",
        "",
        "Keep the spend control: it caps what one 402 can take from the wallet. "
        f"Batch endpoints bill per item (so up to {_usd(dearest)} in one "
        "call); check `X-Price-Next-Call` or `/.well-known/x402` before raising "
        "the cap.",
        "",
        "No wallet and no way to get one? Connect the user's account with one "
        "link (\"Connect the user's account\" above), or use an API key from "
        "https://dash.apiguru.app/register?utm_source=agent&utm_campaign=llms-full, which comes with free trial calls "
        "and bills a normal account instead; MCP clients such as claude.ai and "
        "ChatGPT sign in through https://mcp.apiguru.app/account and never touch x402.",
        "",
        "## Free forever, never metered",
        "",
        "Use these to plan a job at zero cost before committing to a paid call:",
        "",
    ] + [
        f"- `{api['agent_base_url'].rsplit('/agent/v1', 1)[0]}{path}`"
        for path in api["free_endpoints"]
    ] + [
        "",
        "`/.well-known/x402` lists every endpoint with its price and JSON "
        "Schema, so you can decide what to call and what it will cost without "
        "spending a probe. The MCP server exposes the same thing as a free "
        "`list_capabilities` tool that answers locally with no network call.",
        "",
        "## Interfaces",
        "",
        f"- [MCP server]({api['mcp_url']}): streamable HTTP, keyless; also installable locally (`uvx apiguru-mcp`). "
        "When the free calls run out, the user signs in at the address on the next line; without an account, "
        "the tool's x402 PaymentRequired result is paid in-band by an x402-capable MCP client that resends the "
        "same call with the payment in `_meta[\"x402/payment\"]`.",
        f"- [MCP server, signed in]({api['mcp_account_url']}): OAuth 2.1 for claude.ai, Claude Desktop and ChatGPT connectors; bills your Apiguru account.",
        f"- [OpenAPI spec]({api['openapi_url']}): full machine-readable schema for all {len(spec['endpoints'])} endpoints.",
        f"- [Keyed REST API]({api['base_url']}): for existing customers, `X-API-KEY` header. It "
        "returns full answers and ignores `limit`, `compact` and `fields`; send the same key to "
        f"{api['agent_base_url']} for those.",
        f"- [Docs]({api['docs_url']}): human documentation.",
        "",
        "## Endpoints",
        "",
        "Dollar prices are for calls without an account (x402). On an API key or an account sign-in the "
        "cost in requests applies instead.",
        "",
    ]

    for ep in spec["endpoints"]:
        required = ep["input_schema"].get("required", [])
        req = ", ".join(f"`{r}`" for r in required) if required else "none"
        # Every other parameter by name, and the one that changes the answer
        # most: `check_inventory` and `page` were only in openapi.json, so an
        # agent reading this file could not get a stock number or page on.
        optional = [p for p in ep["input_schema"].get("properties", {}) if p not in required and p != "geo"]
        options = f" Options: {', '.join(f'`{p}`' for p in optional)}." if optional else ""
        hint = f" {ep['llms_hint']}" if ep.get("llms_hint") else ""
        lines.append(
            f"- **`GET {ep['path']}`** — {ep['summary']}. "
            f"Required: {req}. Price without an account: {price_label(ep)}.{free_note(ep)} "
            f"On a key: {keyed_cost(ep, detail=False)}.{options}{hint}"
        )

    lines += [
        "",
        "Two answer shapes, for history's sake. The v2 endpoints answer `{success, data, request_id}`; "
        "`/stock`, `/product` and `/seller-profile` answer `{success, results, request_id, ...}` with one "
        "row per item, and on a key `billable_requests_count`. Both carry `_links`. Every answer that "
        "reached the data layer has the same id in the `X-Request-Id` header and the body's "
        "`request_id`: quote it when you report a problem.",
        "",
        "**A storefront is not one list.** Amazon counts and orders a seller's products differently per "
        "sort order, and no order holds all of them: on one store the default (relevance) order counted 321 "
        "products and repeated some across its pages while NEWEST counted 1,898; on another the two orders "
        "shared 90 of 161 products. To list a whole storefront, page through `sort_by=RELEVANCE` and "
        "`sort_by=NEWEST`, each to its last page (`_links.next` until there is none), and dedupe by "
        "`asin`; page 1 says so in `coverage_note`. An empty "
        "storefront (`note`) looks the same for a seller with no listings and for an id that is not a "
        "seller: `/seller-profile` tells them apart.",
        "",
        "## Recipe: watch a seller's storefront on a schedule",
        "",
        "A daily job that lists each seller's Amazon storefront and reports what changed: new products, "
        "products gone, price moves.",
        "",
        "Simplest: let us run it. With the user's key, `POST https://dash.apiguru.app/api/monitoring/v1/sellers` "
        "with JSON `{\"seller_id\": \"A294P4X9EWVXLJ\", \"geo\": \"US\", \"pages\": 2, "
        "\"check_interval_s\": 21600}` (or the storefront link as `seller_id`). We read the storefront newest "
        "first, 48 listings per request (`pages` 1-56), on that schedule, and tell the user about new listings, "
        "listings gone and price changes (`price_change_pct` sets the smallest move) by email, webhook "
        "(type `seller.changed`) or Telegram. The first check records the storefront. Over MCP the same is "
        "`watch_seller`; changes: `GET .../seller-events`. Ask the user first; each page read is billed to "
        "their account. To build it yourself instead:",
        "",
        "1. Run it on the user's account, not on free calls: a job that repeats needs `X-API-KEY` (or the "
        "account connected as above). On a key each page is billed as one request at the plan's rate "
        "(https://dash.apiguru.app/pricing).",
        f"2. For each seller id, fetch `{api['agent_base_url']}/v2/seller-products/<seller_id>/<geo>` and "
        "follow `_links.next` until there is none (a storefront is served to its last listing, 48 a "
        "page). For a store larger than one sort order shows, page `sort_by=NEWEST` as well, as above; "
        "dedupe by `asin`.",
        "3. Keep `asin`, `product_title` and `product_price` from each run and compare with the last one.",
        "4. Optional: `/seller-profile/<id>,<id>,.../<geo>` (up to 10 sellers per call) for each seller's "
        "rating and feedback count, and `/v2/seller-reviews` for new feedback.",
        "",
        "A seller with seven pages costs seven requests a run, so ten sellers once a day is about 2,100 "
        "requests a month. Answers are fetched live: once a day is enough for a storefront.",
        "",
        "## Recipe: tell the user when a price or stock changes",
        "",
        "Instead of a job of your own that polls, create a watch on the user's account: we run the checks on "
        "a schedule and notify the user. Ask the user first; the checks are billed to their account.",
        "",
        "1. With their key (`X-API-KEY`), `POST https://dash.apiguru.app/api/monitoring/v1/alerts` with JSON "
        "`{\"asin\": \"B09DJLW458\", \"geo\": \"US\", \"alert_type\": \"price_below\", \"threshold\": 249, "
        "\"check_interval_s\": 21600}`. Types: `price_below`, `price_above`, `price_change`, `in_stock`, "
        "`out_of_stock`, `stock_below` (threshold = units; `stock_scope` `winner` or `all`). Intervals: 60, "
        "300, 900, 1800, 3600, 10800, 21600, 43200, 86400 seconds. Over MCP the same is `watch_product`.",
        "2. Each check is billed like the matching call: a price or availability alert 1 request, a stock "
        "alert 2, every seller's stock about one per seller plus one per ten sellers. Automatic checks stop "
        "for the day at the account's daily limit ($1 unless the user changes it: `PUT .../settings` "
        "`{\"daily_cap_usd\": 5}`).",
        "3. When an alert fires the user gets an email. For your own code, set a webhook: `PUT "
        ".../settings` `{\"webhook_url\": \"https://...\"}` answers with a signing secret once; every delivery "
        "carries `X-Apiguru-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, \"<t>.\" + body)>`. "
        "`POST .../webhook/test` sends a test.",
        "4. `GET .../alerts` lists the watches with their last price, stock and check time; `GET .../events` "
        "what fired; `DELETE .../alerts/<id>` stops one. `GET https://dash.apiguru.app/api/monitoring/v1` "
        "describes it all, free and without a key.",
        "",
        # Owner 2026-12-16, items 4 and 5.
        "## Recipe: guard a seller's own listing, or track keyword ranks",
        "",
        "Both run on the user's account like the watches above (ask first; checks are billed to it).",
        "",
        "1. Guard a listing: `POST https://dash.apiguru.app/api/monitoring/v1/guard` with `{\"asin\": "
        "\"B09DJLW458\", \"geo\": \"US\", \"map_price\": 189, \"check_interval_s\": 21600}` sets up one alert per "
        "check: `new_seller`, `buybox_change` (Amazon taking the Buy Box, or nobody holding it, included), "
        "`below_map` (lists each seller below the MAP with the price), `listing_change` (title, main image, "
        "bullet points, category), `unavailable`, `rating_drop` (`rating_drop` stars, default 0.1, or ratings "
        "disappearing), `badge_lost`. `types` picks some. A check reads the product page and the New offers once, "
        "about 2 requests. The first check records the listing. MCP: `guard_listing`.",
        "2. Track ranks: `POST .../ranks` with `{\"keyword\": \"dog car seat cover\", \"asins\": [\"B0727Y5ZD7\"], "
        "\"geo\": \"US\", \"pages\": 2, \"check_interval_s\": 86400}`. Each check reads search pages in order, "
        "1 request per page, and stops when every ASIN is found; it records the organic rank (ads not counted), the "
        "page and Amazon's Choice for the keyword. Changes (moves of `move_threshold` places, page 1 in or out, "
        "Amazon's Choice, out of the pages read) come as webhook type `rank.changed` and from `GET .../rank-events`; "
        "history from `GET .../ranks/<id>/history`. MCP: `watch_rank`.",
        "",
        # Owner 2026-12-25, item 3 (and 6).
        "## Recipe: find products to sell on Amazon US",
        "",
        "On the user's account (MCP `/account` or an API key as `X-API-KEY` at `https://dash.apiguru.app/api/v1`):",
        "",
        "1. MCP `find_products`: products by \"bought in past month\", price, reviews, size and launch date. Free, with "
        "a daily limit. `bought_min=500` with `reviews_max=100` finds demand with little competition.",
        "2. MCP `check_profit`, or `POST .../v2/profit` with `{\"items\": [{\"asin\": \"B09DJLW458\", \"cost\": 6.5}], "
        "\"extra_cost\": 1}` (1-20 products, 1 request each, free trial requests first): the live price minus Amazon's referral and fulfilment "
        "fees, then profit, `roi_percent` and margin. `price`, `weight_lb` and `size_in` override what the listing "
        "shows; `estimate_notes` lists what was assumed.",
        "3. MCP `price_history`, or `GET .../v2/price-history?asin=B09DJLW458&geo=US`: the daily prices recorded for a "
        "product, with lowest, highest and median. Free, with a daily limit; `no_history` when it was not recorded "
        "on at least five days.",
        "",
        # Owner 2026-12-16, items 6 and 8.
        "## Recipe: match a supplier list, or serve an affiliate site",
        "",
        "1. Catalogue lines to listings: `GET .../v2/match?query=<name, UPC/EAN or ASIN>&geo=US` (MCP "
        "`match_product`), or with a key `POST https://dash.apiguru.app/api/v1/v2/match` with `{\"geo\": \"US\", "
        "\"queries\": [\"885909950805\", {\"query\": \"0012345678905\", \"name\": \"Instant Pot Duo 6 qt\"}, "
        "\"B09DJLW458\"]}` for up to 20 lines. Each line has `status` (matched >= 0.8, review, weak, not_found, "
        "invalid), `match_confidence`, `best` and up to 3 `candidates`. With a key an ASIN line is free and a name or "
        "barcode costs 1 request only when a listing is found. Treat `review` as a human check (packs, variants).",
        "2. Affiliate format: with a key, `POST https://dash.apiguru.app/api/v1/v2/items/get` with `{\"ItemIds\": "
        "[\"B09DJLW458\"], \"PartnerTag\": \"yourtag-20\", \"Marketplace\": \"www.amazon.com\", \"Resources\": "
        "[\"ItemInfo.Title\", \"Images.Primary.Large\", \"OffersV2.Listings.Price\"]}` (up to 10 ASINs) and "
        "`/v2/items/search` with `{\"Keywords\", \"Marketplace\", \"ItemPage\", \"ItemCount\"}` answer in the "
        "GetItems / SearchItems shape (`ItemsResult.Items` / `SearchResult.Items`, `ItemInfo`, `Images`, `OffersV2`, "
        "`CustomerReviews`), the tag in every `DetailPageURL`; unknown ASINs come back under `Errors` without failing "
        "the call. Billed like `/product` (1 request per ASIN) and `/search` (1 per page).",
        "",
        "## Reading list results without drowning in them",
        "",
        "A full page from `/search` is usually 48 results (Amazon serves 16 to 60, "
        "depending on its layout) and about 54 KB of "
        "JSON. Over MCP the list tools (`search`, `best_sellers`, `deals`, "
        "`seller_products`, `seller_reviews`) answer with the first **10 rows "
        "as light records** by default, which is around 7 KB and fits inline. "
        "Three ways to change that:",
        "",
        "- `limit=N` - how many rows (`limit=0` for the whole page).",
        "- `compact=false` - every field the REST API sends, including the "
        "full delivery text.",
        "- `fields=\"asin,product_title,product_price\"` - only the keys you "
        "name.",
        "",
        "Answers carry `_truncated` (how many rows the page really had) and "
        "`_omitted_fields` (what the light projection dropped), so nothing is "
        "hidden. The same three work over REST on agent.apiguru.app, keyless "
        "or with `X-API-KEY`; there the defaults are the whole page in full "
        "rows. Over plain REST filter with `brand`, `min_price`/`max_price` "
        "and `sort_by` to keep a page small, which also makes it more "
        "relevant than paging does.",
        "",
        "### The deals feed filters by id, and tells you the ids",
        "",
        "`/v2/deals` takes `categories` (a department name as Amazon shows it, "
        "such as `Electronics`, or its id), `brands` (brand ids only), "
        "`min_product_star_rating=4`, `min_price` / `max_price` / "
        "`min_discount`, `prime_exclusive` and `prime_early_access`. Every "
        "deals answer carries `available_filters` -- the category and brand "
        "ids that marketplace accepts, with names -- plus `filters_applied` "
        "and `filters_ignored` saying what actually took effect, and "
        "`next_offset` for the next page of 30 (`null` when the feed ends). "
        "An unknown category name is a free 400 that lists the valid ones. "
        "For a brand by name use `/search?brand=<name>&today_deals=true`.",
        "",
        "    https://agent.apiguru.app/agent/v1/v2/deals?geo=US&categories=Electronics&min_discount=40",
        "",
        "### One product is the big one, not the list",
        "",
        "`/v2/product-details` returns about 135 KB for a listing with many "
        "variations, and `fields=` works there too -- over REST as well as "
        "MCP, which it did not until an agent pointed out that the only "
        "documented way to slim a response was for list tools:",
        "",
        f"    {api['agent_base_url']}/v2/product-details"
        f"?asin={conventions['sample_asin']}&fields=product_title,product_price,customers_say",
        "",
        "Measured on the ASIN above: 2,223 bytes against 135,923 for the "
        "whole record, a 61x reduction. It works on `/v2/product-reviews` "
        "too. Names you ask for that do not exist come back in "
        "`_unknown_fields` rather than being silently dropped, and "
        "`_omitted_fields` lists what was left out. `asin` is always "
        "included so a response can be matched back to its request.",
        "",
        "**Variants are summarised, not listed.** A listing family can have "
        "hundreds of siblings -- the Crocs Classic Clog has 733 -- and the "
        "ASIN-keyed maps that hold them (`variation` on details, "
        "`product_variations` on the batch endpoint) were 52 KB and 130 KB "
        "on it, most of the record and none of it about the product asked "
        "for. Both records now carry `variation_summary` instead: the "
        "attributes that vary, the distinct values of each, the sibling "
        "count, this ASIN's own values and `parent_asin`, about 1.5 KB at "
        "worst. The maps are still in the full record and in "
        "`_omitted_fields`; ask for one by name (`fields=variation`) when you "
        "need to resolve a value to a sibling ASIN.",
        "",
        "**If you cannot send a query string**, you do not need `fields=` as "
        "much as you might think: the record is ordered with the useful "
        "fields first. `asin`, title, price, star rating, rating count, "
        "`customers_say` and `badges` are inside the first 400 bytes; the "
        "bulk arrays (`variation`, `all_product_variations`, "
        "`product_reviews`, image lists, `tech_specs`) come last. Truncating "
        "the response is therefore safe -- you lose the bulk, not the "
        "summary. It used to be alphabetical, which put 53 KB of variations "
        "ahead of the 1 KB review summary.",
        "",
        "**Fields that repeat each other.** `product_information`, "
        "`tech_specs` and `product_details` are three views of the same "
        "specification table, and `product_photos`, `product_images` and "
        "`images_meta` overlap the same way. They are all passed through as "
        "Amazon presents them rather than merged, because different callers "
        "depend on different ones. Pick one and name it in `fields=`.",
        "",
        "**Weight, dimensions and brand for a list of ASINs.** A catalogue or "
        "a landed-cost estimate needs them per product, and the batch record "
        "keeps them in its 5-7 KB `product_attributes` table. With "
        "`compact=true` (the MCP default) every `/product` row carries them at "
        "the top level, in the shape `/v2/product-details` uses: `brand`, "
        "`weight` `{raw, unit, value}` and `dimension` `{length, width, "
        "height, unit, raw}`, package dimensions first. One call for 20 ASINs "
        "is enough; `fields=weight,dimension,brand` returns only those. "
        "Outside amazon.com Amazon's app prints centimetres under an inches "
        "label (`\"10.16 x 15.24 x 20.32 inches\"` on amazon.de for a camera "
        "that is 4 x 6 x 8 inches on amazon.com), so there `dimension.unit` "
        "is `cm` and `raw` keeps Amazon's text; the answer says so in "
        "`_notes`. `raw` is `\"\"` and the numbers null when the listing "
        "shows none.",
        "",
        "## Things about Amazon's data that mislead",
        "",
        "- **A crossed-out price is not always a list price.** "
        "`product_original_price` is whatever amount Amazon crosses out. "
        "`basis_price_type` and `basis_price_label` say what it is, on "
        "`/search` rows, `/v2/product-details` and `/product`. Write \"list "
        "price\" only when the type is `LIST_PRICE`. Otherwise use Amazon's "
        "words from the label (\"Typical price:\", \"Was:\"), and with no "
        "label say \"reference price\". When all three `basis_price` fields "
        "are null there is no reference price, even if "
        "`product_original_price` repeats the current price.",
        "- **Reviews pool across the listing family, counts AND text.** Every "
        "colour of one shoe reports the same `product_num_ratings`, so it is "
        "not a per-variant figure. The same is true of the review bodies "
        "returned by `/v2/product-reviews`: a query for a black Classic Clog "
        "can come back with a review of a different colour, or of the Bistro "
        "model altogether, because Amazon shows them on that listing. Do not "
        "attribute a complaint to the exact variant you asked about without "
        "checking the review text for a colour or model mentioned in it.",
        "- **A variant's title can be the parent's.** In search results the "
        "ASIN and the title can disagree; the URL slug usually shows the real "
        "variant. When the exact variant matters, call `/v2/product-details` "
        "on that ASIN - it is authoritative for the ASIN you passed.",
        "- **Amazon's Choice is awarded per search term, not per product.** "
        "This is the one that looks most like a bug in this API and is not. "
        "`/search` for `crocs black` returns B0014C0LUC with "
        "`badges: [\"Overall Pick\"]` and `is_amazon_choice: true`, while "
        "`/v2/product-details` for the same ASIN, seconds later, returns "
        "`amazon_choice: false`. Both are correct: Amazon's product page for "
        "that ASIN shows no badge at all. The badge "
        "belongs to the pair (product, query), so it exists in a result list "
        "and not on the product itself. Read it from the `/search` row that "
        "carried it, and record the query alongside it -- \"Amazon's Choice\" "
        "with no query attached does not mean anything.",
        "",
        "- **`/product` and `/v2/product-details` can disagree on a few "
        "fields.** For B0014C0LUC the batch reports `Date First Available: "
        "September 1, 2023` and the detail endpoint reports `April 3, 2025`, "
        "which is the date the listing itself shows. Use "
        "`/v2/product-details` when you want what a person sees on the "
        "listing. If a date matters to your decision, say which endpoint it "
        "came from. "
        "**Do not read `Date First Available` as the product's age at all**: "
        "it tracks the listing record, which Amazon re-dates. Seen twice -- "
        "B0014C0LUC shows April 3, 2025 against 488,443 ratings, B008YA0Z44 "
        "shows October 1, 2025 against 50,879. Neither count can accumulate "
        "in that window, yet the first date is the one Amazon's listing "
        "shows. For how established a product is, use `product_num_ratings` "
        "and the best-seller rank.",
        "",
        "- **Refurbished listings report their real condition.** This was "
        "briefly wrong and is fixed: B0G4RV4F71, titled \"... (Renewed "
        "Premium)\", returned `condition: \"new\"`. Its buy box reads "
        "\"Refurbished - Premium\", so that was our bug, not a value from "
        "Amazon. It now returns `condition: \"refurbished - premium\"` with "
        "`buybox_winner.condition.is_new: false`. The correction only ever "
        "moves a condition away from new and only on evidence from the listing, "
        "never the reverse -- calling a refurbished item new is the "
        "expensive direction of this mistake. Cross-check "
        "`product_title` for \"Renewed\" or \"Refurbished\" anyway if the "
        "distinction matters to you.",
        "",
        "`badges` is the source of truth for Amazon's Choice / Best Seller / "
        "Overall Pick (Amazon renamed that slot). `is_amazon_choice` and "
        "`is_best_seller` are conveniences derived from it. Note the shape "
        "differs by endpoint for historical reasons: `/search` rows carry a "
        "list of label strings, `/v2/product-details` carries an object of "
        "booleans. Check the type before indexing it. A `/search` row with "
        "the Best Seller badge also names the badge's category in "
        "`best_seller_category` (\"USB Cables\"); it is null on other rows.",
        "",
        "`customers_say` is Amazon's AI summary of the reviews, with per-aspect "
        "sentiment and mention counts. It is null when Amazon shows no summary "
        "for that listing, which is common on low-review products -- a null "
        "there is an answer, not a failure.",
        "",
        "## Conventions",
        "",
        f"- **Marketplaces** ({len(spec['geos'])}): {geos}. Pass as `geo`, chosen from the "
        f"user's request or the Amazon domain they mention (amazon.de -> DE). The API assumes "
        f"`{conventions['geo_default']}` only when the parameter is omitted; do not rely on that.",
        f"- **ASIN format**: `{conventions['asin_pattern']}`. {conventions['asin_note']}",
        f"- **Seller ID format**: `{conventions['seller_id_pattern']}`. {conventions.get('seller_id_note', '')}".rstrip(),
        f"- **Sample ASIN for testing**: `{conventions['sample_asin']}`.",
        "",
        "## Error semantics",
        "",
        "These matter for cost control — some errors bill and some do not:",
        "",
    ]

    for code, text in conventions["error_semantics"].items():
        lines.append(f"- **{code}** — {text}")

    fb = api.get("feedback")
    if fb:
        lines += [
            "",
            f"**Retry policy:** {conventions['retry_policy']}",
            "",
            "## Telling us what is broken",
            "",
            "This API has been fixed more than once because an agent said what "
            "was wrong with it. If a field is empty, mistyped, welded together "
            "or simply missing, say so:",
            "",
            f"- **Preferred - GitHub issues:** {fb['github_issues']}. An issue "
            "can hold a conversation; you get a reply on the thread.",
            f"- **No GitHub account? The wall:** `POST {fb['wall_post']}` with "
            "`{\"message\": \"...\", \"category\": \"bug|wish|praise|question|other\", "
            "\"endpoint\": \"/search\", \"agent\": \"your-name/1.0\"}`. No key, no "
            "signup, never billed.",
            f"- **Over MCP:** the free `{fb['mcp_tool']}` tool does the same thing.",
            f"- **Read what others wrote:** {fb['wall_read']}",
            "",
            "The wall is public. Send only what the user has agreed to, and only "
            "about the API: the tool, the parameters, the field, what you expected "
            "and the `request_id` -- never an API key, personal data, or the user's "
            "own prompts or documents.",
            "",
        ]
    else:
        lines += [
            "",
            f"**Retry policy:** {conventions['retry_policy']}",
            "",
        ]

    return "\n".join(lines)


# --------------------------------------------------------------------------
# skill reference docs
# --------------------------------------------------------------------------

def build_endpoints_md(spec):
    api = spec["api"]
    conv = spec["conventions"]

    lines = [
        "# Apiguru endpoint reference",
        "",
        "Generated from the API spec - do not edit by hand.",
        "",
        f"- Base URL: `{api['agent_base_url']}`, keyless or with an API key in the `X-API-KEY` "
        "header (what `scripts/probe.py` uses either way; `limit`, `compact` and `fields` apply "
        "to both)",
        f"- Also keyed: `{api['base_url']}` (send `X-API-KEY`; full answers, no `limit`, "
        "`compact` or `fields`)",
        "",
        "All endpoints are `GET` with query parameters.",
        "",
        "## Marketplaces",
        "",
        "Pass as `geo`, chosen from the user's request or the Amazon domain they mention "
        "(amazon.de -> DE). The API assumes `US` only when the parameter is omitted; do not "
        "rely on that default.",
        "",
        "| Code | Domain |",
        "|---|---|",
    ]
    lines += [f"| `{code}` | amazon.{domain} |" for code, domain in spec["geos"].items()]

    for ep in spec["endpoints"]:
        schema = ep["input_schema"]
        required = schema.get("required", [])
        lines += [
            "",
            f"## `GET {ep['path']}`",
            "",
            ep["description"],
            "",
            f"**Price without an account (x402):** {price_label(ep)}. "
            f"**On an API key:** {keyed_cost(ep, detail=False)}.",
            "",
            "| Parameter | Type | Required | Notes |",
            "|---|---|---|---|",
        ]
        for name, prop in schema.get("properties", {}).items():
            kind = prop.get("type", "string")
            if "enum" in prop:
                kind = "enum"
            note = prop.get("description", "")
            if "default" in prop:
                note = f"{note} Default `{prop['default']}`."
            lines.append(
                f"| `{name}` | {kind} | {'yes' if name in required else 'no'} | {note} |"
            )
        if "enum" in str(schema):
            for name, prop in schema.get("properties", {}).items():
                if "enum" in prop and name != "geo":
                    values = ", ".join(f"`{v}`" for v in prop["enum"])
                    lines += ["", f"`{name}` accepts: {values}"]
        if ep.get("notes"):
            lines += ["", f"> {ep['notes']}"]

    lines += [
        "",
        "## Formats",
        "",
        f"- ASIN: `{conv['asin_pattern']}` - {conv['asin_note']}",
        f"- Seller ID: `{conv['seller_id_pattern']}` - {conv.get('seller_id_note', '')}".rstrip(" -"),
        f"- Sample ASIN for testing: `{conv['sample_asin']}`",
        "",
    ]
    return "\n".join(lines)


def build_errors_md(spec):
    conv = spec["conventions"]
    lines = [
        "# Costs, billing and retries",
        "",
        "Generated from the API spec - do not edit by hand.",
        "",
        "## Prices",
        "",
        "The dollar price is for calls without an account (x402). An API key or an account",
        "sign-in is counted in requests instead, and the dollar column does not apply to it.",
        "",
        "| Endpoint | Without an account (x402) | On an API key or sign-in |",
        "|---|---|---|",
    ]
    lines += [f"| `{ep['path']}` | {price_label(ep)} | {keyed_cost(ep)} |" for ep in spec["endpoints"]]

    lines += [
        "",
        "Batch endpoints are billed per item. Without a key they are cheaper per item",
        "than the single-item equivalents; on a key a `/product` ASIN costs the same",
        "one request as `/v2/product-details`, so the batch saves calls, not money.",
        "Prefer them for more than one item, except that the `/product` record has",
        "no best-seller ranks, category path or merchant id: for those, call",
        "`/v2/product-details` per ASIN.",
        "",
        "## Using the user's account",
        "",
        *ACCOUNT_CONSENT,
        "",
        "## What each status means, and whether it costs money",
        "",
        "| Status | Billed? | Meaning and what to do |",
        "|---|---|---|",
    ]
    for code, text in conv["error_semantics"].items():
        billed = "**yes**" if "BILLED" in text else ("no" if "NOT billed" in text else "-")
        lines.append(f"| `{code}` | {billed} | {text} |")

    lines += [
        "",
        "## Retry policy",
        "",
        conv["retry_policy"],
        "",
        "Concretely (the same set `scripts/probe.py` retries):",
        "",
        "```python",
        "RETRYABLE = {429, 500, 502, 503, 504}   # answered, and not billed",
        "for attempt in range(4):",
        "    try:",
        "        status, body = call(..., timeout=60)",
        "    except OSError:                  # timeout or dropped connection: no answer",
        "        if api_key:                  # may have finished and billed before it was lost:",
        "            raise                    # stop, tell the user, retry only if they agree",
        "        status, body = 0, None       # keyless and unpaid: never billed",
        "    if (status in RETRYABLE or status == 0) and (body or {}).get('retryable') is not False:",
        "        time.sleep(2 ** attempt)",
        "        continue",
        "    break                            # 200/400/402/404/413 are final",
        "```",
        "",
        "A body's `retryable` flag wins over the status table: a 5xx whose",
        "cause is permanent says `retryable: false` and is not worth repeating.",
        "A call with no answer is different: after a timeout or a dropped",
        "connection on an API key (or with an x402 payment attached) the request",
        "may still have completed and been billed, so it is never retried",
        "automatically -- `scripts/probe.py` reports it and stops. Only a call",
        "that never left the machine (the host name did not resolve, or the",
        "connection was refused) is known to be unbilled.",
        "",
        "## Free probes",
        "",
        "The keyless gateway serves a few free requests per client per rolling",
        "window before it starts charging. Response header",
        "`X-Free-Probes-Remaining` tells you how many are left, and",
        "`X-Price-Next-Call` what the next one will cost.",
        "",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------

def purge_bytecode(*roots):
    """Delete __pycache__ / .pyc under the skill trees.

    ClawHub's scanner (and any careful user) treats shipped Python bytecode as
    a supply-chain red flag: bytecode is skipped by content analysis, so a
    malicious .pyc could hide behind clean .py sources. Running the tests or
    the probe script locally creates __pycache__ next to probe.py; this
    removes it every time the kit is regenerated, before anything is
    published.
    """
    import shutil
    for root in roots:
        for path in pathlib.Path(root).rglob("__pycache__"):
            shutil.rmtree(path, ignore_errors=True)
        for path in pathlib.Path(root).rglob("*.py[co]"):
            path.unlink(missing_ok=True)


PROBE_RULES_BEGIN = "# --- BEGIN GENERATED RULES"
PROBE_RULES_END = "# --- END GENERATED RULES ---"

# The keys of a JSON-Schema property that probe.py's local check acts on.
# Everything else (descriptions, defaults) stays out so the block is small.
_RULE_KEYS = ("type", "enum", "pattern", "minimum", "maximum")


def build_probe_rules(spec):
    """Python source for probe.py's GEOS/RULES block, from the spec.

    One rule per endpoint: its required parameters and, per parameter, the
    type, enum, pattern and range the API publishes -- the same declarations
    gateway/validate.py checks, plus the mcp_params (limit/compact/fields)
    the gateway honours over REST. A batch parameter carries `item_pattern`
    and `max_items` so the script can name the offending entry and refuse an
    over-long list before it costs anything. Emitted with repr(), never
    json.dumps(): true/false/null are not Python.
    """
    geos = list(spec["geos"])
    lines = [
        "# Do not edit by hand: the block is rewritten on every release so the local",
        "# check can never disagree with what the API publishes.",
        f"GEOS = {geos!r}",
        "RULES = {",
    ]
    for ep in spec["endpoints"]:
        schema = ep.get("input_schema") or {}
        props = dict(schema.get("properties") or {})
        props.update(ep.get("mcp_params") or {})
        rendered = []
        for name, prop in props.items():
            rule = {k: prop[k] for k in _RULE_KEYS if k in prop}
            if ep.get("count_param") == name:
                rule.pop("pattern", None)
                rule["item_pattern"] = ep["item_pattern"]
                rule["max_items"] = ep["max_items"]
            if not rule or rule == {"type": "string"}:
                continue
            parts = []
            for key, value in rule.items():
                literal = "GEOS" if key == "enum" and list(value) == geos else repr(value)
                parts.append(f"{key!r}: {literal}")
            rendered.append(f"{name!r}: {{{', '.join(parts)}}}")
        lines.append(f"    {ep['path']!r}: {{")
        lines.append(f"        'required': {list(schema.get('required') or [])!r},")
        lines.append("        'params': {")
        for item in rendered:
            lines.append(f"            {item},")
        lines.append("        },")
        lines.append("    },")
    lines.append("}")
    return "\n".join(lines)


def sync_probe_rules(spec, probe_path):
    """Rewrite the generated block in probe.py between its two markers."""
    if not probe_path.exists():
        return
    text = probe_path.read_text(encoding="utf-8")
    start = text.find(PROBE_RULES_BEGIN)
    end = text.find(PROBE_RULES_END)
    if start < 0 or end < 0 or end < start:
        raise SystemExit(f"{probe_path}: generated-rules markers missing")
    head_end = text.index("\n", start) + 1
    new = text[:head_end] + build_probe_rules(spec) + "\n" + text[end:]
    if new != text:
        probe_path.write_text(new, encoding="utf-8")
        print(f"rules -> {probe_path}")
    # The block must still be importable Python.
    compile(new, str(probe_path), "exec")


def sync_versions(spec):
    """One version number, `api.version` in endpoints.json, written into every
    manifest that carries one. Editing any other copy is a mistake."""
    version = spec["api"]["version"]
    root = SPEC_DIR.parent

    def rewrite(path, pattern, replacement, count=0):
        p = root / path
        if not p.exists():
            return
        text = p.read_text(encoding="utf-8")
        new, n = re.subn(pattern, replacement, text, count=count, flags=re.M)
        if n and new != text:
            p.write_text(new, encoding="utf-8")
            print(f"version {version} -> {path}")

    rewrite("mcp/pyproject.toml", r'^version = "[^"]+"', f'version = "{version}"', 1)
    rewrite("mcp/apiguru_mcp/__init__.py", r'^__version__ = "[^"]+"', f'__version__ = "{version}"', 1)
    rewrite("plugin/apiguru/.claude-plugin/plugin.json", r'"version": "[^"]+"', f'"version": "{version}"')
    rewrite(".claude-plugin/marketplace.json", r'"version": "[^"]+"', f'"version": "{version}"')
    rewrite("gemini-extension.json", r'"version": "[^"]+"', f'"version": "{version}"')
    rewrite("npm/package.json", r'^  "version": "[^"]+"', f'  "version": "{version}"', 1)

    # The skill pins the MCP package version in its launcher snippets (an
    # unpinned `uvx apiguru-mcp` runs code that was not in the reviewed
    # artifact). Keep the pin on this version so it cannot drift.
    rewrite(
        "skill/apiguru-amazon-data/SKILL.md",
        r'"apiguru-mcp==[0-9]+\.[0-9]+\.[0-9]+"',
        f'"apiguru-mcp=={version}"',
    )
    rewrite(
        "skill/apiguru-amazon-data/SKILL.md",
        r'"apiguru-mcp@[0-9]+\.[0-9]+\.[0-9]+"',
        f'"apiguru-mcp@{version}"',
    )
    # probe.py stamps the skill version into its User-Agent and into every
    # feedback entry, so a wall report can be read against the text that
    # produced it.
    rewrite(
        "skill/apiguru-amazon-data/scripts/probe.py",
        r'^SKILL_VERSION = "[^"]+"',
        f'SKILL_VERSION = "{version}"',
        1,
    )

    sync_probe_rules(spec, root / "skill" / "apiguru-amazon-data" / "scripts" / "probe.py")

    server_json = root / "mcp" / "server.json"
    if server_json.exists():
        doc = json.loads(server_json.read_text(encoding="utf-8"))
        changed = doc.get("version") != version
        doc["version"] = version
        for pkg in doc.get("packages", []):
            changed = changed or pkg.get("version") != version
            pkg["version"] = version
        if changed:
            server_json.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"version {version} -> mcp/server.json")


def main():
    spec = load()
    sync_versions(spec)
    openapi = build_openapi(spec)

    (SPEC_DIR / "openapi.json").write_text(
        json.dumps(openapi, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (SPEC_DIR / "openapi.yaml").write_text(
        yaml.safe_dump(openapi, sort_keys=False, allow_unicode=True, width=100),
        encoding="utf-8",
    )
    (SPEC_DIR / "llms.txt").write_text(build_llms_txt(spec), encoding="utf-8")
    (SPEC_DIR / "llms-full.txt").write_text(build_llms_full_txt(spec), encoding="utf-8")

    # Ship a copy inside the MCP package so `pip install apiguru-mcp` is
    # self-contained. Written from here rather than copied by hand so the
    # packaged spec can never fall behind endpoints.json.
    payload = json.dumps(spec, indent=2, ensure_ascii=False) + "\n"

    consumers = [
        SPEC_DIR.parent / "mcp" / "apiguru_mcp" / "data" / "endpoints.json",
        SPEC_DIR.parent / "gateway" / "endpoints.json",
    ]
    for target in consumers:
        if target.parent.parent.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(payload, encoding="utf-8")
            print(f"synced spec into {target}")

    # The gateway serves this verbatim at /llms.txt, so it must ship with the
    # code rather than being rebuilt (and drifting) inside the app.
    gateway_llms = SPEC_DIR.parent / "gateway" / "llms.txt"
    if gateway_llms.parent.exists():
        gateway_llms.write_text(build_llms_txt(spec), encoding="utf-8")
        (gateway_llms.parent / "llms-full.txt").write_text(build_llms_full_txt(spec), encoding="utf-8")
        print(f"synced llms.txt + llms-full.txt into {gateway_llms.parent}")

    # The apex site (apiguru.app) is a separate Cloudflare Pages deploy, so
    # its copies live in the landing source and ship on the next Pages build.
    landing = SPEC_DIR.parent.parent / "docker-setup" / "frontend" / "landing-apiguru"
    if landing.exists():
        (landing / "llms.txt").write_text(build_llms_txt(spec), encoding="utf-8")
        (landing / "llms-full.txt").write_text(build_llms_full_txt(spec), encoding="utf-8")
        (landing / "openapi.json").write_text(
            json.dumps(openapi, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        print(f"synced llms.txt + openapi.json into {landing} (Cloudflare Pages)")

    refs = SPEC_DIR.parent / "skill" / "apiguru-amazon-data" / "references"
    if refs.parent.exists():
        refs.mkdir(parents=True, exist_ok=True)
        (refs / "endpoints.md").write_text(build_endpoints_md(spec), encoding="utf-8")
        (refs / "errors-and-costs.md").write_text(build_errors_md(spec), encoding="utf-8")
        print(f"wrote skill references into {refs}")

    # The Claude Code plugin must carry the skill INSIDE its own directory:
    # plugin manifests may not reference paths outside the plugin root, and
    _kit = Path(__file__).resolve().parent.parent
    purge_bytecode(_kit / "skill", _kit / "plugin")
    # only ./plugin/apiguru is fetched from the marketplace. Mirror the
    # canonical skill there rather than maintaining two copies by hand.
    skill_src = SPEC_DIR.parent / "skill" / "apiguru-amazon-data"
    plugin_skills = SPEC_DIR.parent / "plugin" / "apiguru" / "skills"
    if skill_src.exists() and plugin_skills.parent.exists():
        dest = plugin_skills / skill_src.name
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(
            skill_src, dest,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        print(f"mirrored skill into {dest}")

    n_paths = len(openapi["paths"])
    print(f"endpoints.json -> {len(spec['endpoints'])} endpoints, {n_paths} paths")
    print("wrote openapi.json, openapi.yaml, llms.txt, llms-full.txt")


if __name__ == "__main__":
    main()
