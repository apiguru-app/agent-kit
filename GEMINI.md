# Apiguru Amazon Data (MCP)

Live Amazon marketplace data across 20 countries, as MCP tools: product_details,
product_details_batch, product_reviews, search, offers_stock, best_sellers,
deals, seller_profile_batch, seller_products, seller_reviews, the paid weekly
shopper-demand tools keyword_demand, rising_searches and product_demand (no free
calls), and the free list_capabilities. With the user's account: watch_product, watch_seller,
list_watches and delete_watch (product alerts and seller storefront watches checked on a schedule,
billed per check).

Rules: ASINs are 10 uppercase alphanumerics; prefer the batch tools; product
records come back compact by default (ask for `fields` or `compact=false` for
more); every error is JSON with `billed`, `retryable` and `next_step`; a 404 is
billed, a 503 is not. Keyless calls get 3 free probes per day, then a 402.
Then offer the user their Apiguru account first: a new one comes with free trial
requests; set `APIGURU_API_KEY` from https://dash.apiguru.app. A key the
user gave you for a task is consent to use its free trial requests, or requests
included in its plan: count requests, not dollars (the listed dollar prices are
for calls without an account). Ask first before paid usage, before a job over
about 50 requests, and before creating watches. Only for a user who declines an
account: x402, with their own wallet client, their consent and a spend cap.
