# apiguru-mcp (npm)

Live Amazon marketplace data for AI agents as MCP tools: product details,
reviews, keyword search, best-sellers, deals, live offers and stock, and seller
profiles across 23 country marketplaces, plus niche snapshots, product matching
by name or barcode, and weekly shopper-demand data. 26 tools: fifteen data tools with prices and
retry rules in their descriptions, a free catalogue tool, a free feedback tool, three research
tools on the user's account (find products by sales, check profit after Amazon's fees, past prices) and
six tools that watch a product's price or stock, guard a listing, track keyword ranks or a
seller's storefront on the user's account.

```bash
npx -y apiguru-mcp
```

That is the whole install. Node 18+ is the only requirement: no Python, no
`uv`, no account, no API key.

<!-- mcp-name: app.apiguru/amazon-data -->

## What it runs

`npx apiguru-mcp` is a stdio bridge to the hosted server at
`https://mcp.apiguru.app/mcp`: your MCP client talks stdio to the bridge, the
bridge talks streamable HTTP to the server, and every JSON-RPC message passes
through untouched. You get exactly the tools `uvx apiguru-mcp` (the Python
package) serves locally, because that package is itself a thin HTTP client over
the same gateway.

Prefer to run the server itself? `npx apiguru-mcp --local` runs the Python
package through `uvx` (needs [uv](https://docs.astral.sh/uv/)).

## Client setup

**Claude Code**

```bash
claude mcp add apiguru -- npx -y apiguru-mcp
# or remote, nothing to run locally:
claude mcp add --transport http apiguru https://mcp.apiguru.app/mcp
```

**Codex CLI**

```bash
codex mcp add apiguru -- npx -y apiguru-mcp
```

**Cursor, Windsurf, Claude Desktop, Hermes, OpenClaw, any stdio client**

```json
{
  "mcpServers": {
    "apiguru": {
      "command": "npx",
      "args": ["-y", "apiguru-mcp"],
      "env": { "APIGURU_API_KEY": "optional-key-here" }
    }
  }
}
```

Drop the `env` block to run keyless.

**VS Code** (`.vscode/mcp.json`)

```json
{
  "servers": {
    "apiguru": { "type": "stdio", "command": "npx", "args": ["-y", "apiguru-mcp"] }
  }
}
```

**claude.ai, Claude Desktop connectors, ChatGPT**: no bridge needed. Add
`https://mcp.apiguru.app/account` as a connector and sign in; calls bill your
Apiguru account.

## After the free calls

Without a key you get 3 free calls per 24 hours per machine. After that:

- set `APIGURU_API_KEY` from https://dash.apiguru.app so calls use your
  account: a new account comes with free trial requests, used first, then your
  plan's rates apply, or
- without an account, a tool call returns an x402 PaymentRequired result (USDC
  on Base, Polygon, Arbitrum or Avalanche). An x402-capable MCP client with
  your own wallet pays it in-band: it resends the same tool call
  with the payment in `_meta["x402/payment"]`. An x402 HTTP client can also pay
  the REST gateway at `https://agent.apiguru.app/agent/v1/...` directly. The
  full guide is in `https://agent.apiguru.app/llms-full.txt`.

## Options

| Flag / variable | Meaning |
|---|---|
| `--url <url>` / `APIGURU_MCP_URL` | Bridge to another streamable-HTTP MCP server (default `https://mcp.apiguru.app/mcp`) |
| `--local [args...]` | Run the Python server via `uvx apiguru-mcp` instead; remaining arguments are passed through |
| `APIGURU_API_KEY` | Sent as `X-API-KEY`; bills that Apiguru account instead of using the keyless path |
| `APIGURU_MCP_DEBUG` | Log transport noise to stderr |
| `--version`, `--help` | |

## Tools

Prices are for calls without an account (x402). With an API key or a sign-in,
calls are counted in requests instead, free trial requests first: 1 per call,
1 per item for the batch tools and `offers_stock` (which can add more for long
offer lists and stock checks), 10 per answer for the three demand tools. Each
such answer carries `_usage` with the requests billed and the trial and plan
requests left.

| Tool | Does | Price without an account |
|---|---|---|
| `list_capabilities` | Endpoints, prices, marketplaces, your access mode | **free**, offline |
| `product_details` | Full record for one ASIN | $0.003 |
| `product_details_batch` | Up to 20 ASINs at once | $0.0024/item |
| `product_reviews` | Reviews, rating, "customers say" | $0.003 |
| `search` | Keyword search with filters and sorting | $0.003 |
| `offers_stock` | Offers, buy box, live stock (≤10 ASINs) | $0.0045/item |
| `best_sellers` | Category rankings | $0.003 |
| `deals` | Current discounts with filters | $0.003 |
| `seller_profile_batch` | Seller profiles (≤10 IDs) | $0.0036/item |
| `seller_products` | A seller's catalogue | $0.003 |
| `seller_reviews` | Seller feedback | $0.003 |
| `keyword_demand` | Weekly shopper searches for a keyword, trend, related keywords (weekly data, no free calls) | $0.05 per answer |
| `rising_searches` | The keywords rising fastest among shoppers (weekly data, no free calls) | $0.05 per answer |
| `product_demand` | Monthly shopper views of one ASIN per store (weekly data, no free calls) | $0.05 per answer |
| `watch_product` | Watch a product's price or stock on the user's account; we check it on a schedule and notify them | free to create; each check billed to the account (1 request for price, 2 for stock) |
| `watch_seller` | Watch a seller's storefront on the user's account: new listings, listings gone, price changes | free to create; each check billed to the account (1 request per 48 listings read) |
| `list_watches` | The user's watches, seller watches and what fired | **free** |
| `delete_watch` | Delete a watch or a seller watch | **free** |

The data tools are annotated `readOnlyHint: true`; only the watch tools and `send_feedback` write
(to the user's own alerts and to the public feedback wall).

## Links

- Source, skill and plugin: https://github.com/apiguru-app/agent-kit
- Python package: https://pypi.org/project/apiguru-mcp/
- API docs: https://dash.apiguru.app/docs
- Support: support@apiguru.app
