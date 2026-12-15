# Apiguru Search Trends

Discover rising product searches, compare weekly interest and look at keyword history using Apiguru's sample of Amazon shopping searches. Use the report to spot emerging demand or compare products you're researching. Apiguru is an independent service. The report does not measure Amazon-wide search volume or sales.

Connect to `https://mcp.apiguru.app/trends` and ask for this week's rising searches. Include the report date when sharing results. Setup for Claude, Claude Code and ChatGPT: [dash.apiguru.app/amazon-search-trends](https://dash.apiguru.app/amazon-search-trends#use-in-claude).

In Claude Code, add the server with the following command.

```text
claude mcp add --transport http apiguru-search-trends https://mcp.apiguru.app/trends
```

Or install the plugin from this repository's marketplace.

```text
/plugin install apiguru-search-trends@apiguru
```

## Try it

- Show the top five rising Amazon product searches and the week they cover.
- Which terms are new in the latest report?
- Compare the first two terms from that list. Which has a growth figure?
- Show the 12-week history of the first term. (Asks you to sign in the first time.)

## What the connector does

- `rising_searches` reads the latest report. You can request only emerging terms.
- `compare_trends` compares two to ten terms against the same list. It matches exact phrases regardless of capitalization.
- `keyword_history` shows up to 12 weeks of relative interest for one to five terms. 100 marks the highest week across the terms you ask for. It needs a free Apiguru account: the first time you use it, your client asks you to sign in. Terms outside the report's published set are counted as unavailable.

Growth is a multiple. A value of 2 means interest doubled. A new term has too little earlier activity for a useful comparison. A missing term has no published result, so its demand is unknown. Answers never include search counts.

All three tools are read-only. Apiguru receives the requested filters or search terms, and for `keyword_history` the account you signed in with. The connector cannot retrieve live listings, send messages, publish feedback, create or delete alerts, change account access or make payments. Each answer links to the public report page.

If the report is unavailable, try again later. For help, email [Apiguru support](mailto:support@apiguru.app). See the [privacy policy](https://dash.apiguru.app/privacy) and [terms](https://dash.apiguru.app/terms).
