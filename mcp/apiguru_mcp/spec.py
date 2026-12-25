"""Access to the bundled API specification.

The JSON here is written by agent-kit/spec/generate.py from the canonical
endpoints.json, so it is never edited by hand and cannot drift from the
OpenAPI document or llms.txt.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

DATA_FILE = Path(__file__).parent / "data" / "endpoints.json"


@lru_cache(maxsize=1)
def load_spec() -> dict[str, Any]:
    with DATA_FILE.open(encoding="utf-8") as fh:
        return json.load(fh)


def api_info() -> dict[str, Any]:
    return load_spec()["api"]


def conventions() -> dict[str, Any]:
    return load_spec()["conventions"]


def endpoints() -> list[dict[str, Any]]:
    """Every callable endpoint. Deprecated path aliases are not included."""
    return load_spec()["endpoints"]


def price_label(ep: dict[str, Any]) -> str:
    if ep["price_model"] == "per_item":
        return f"${ep['unit_price_usd']} per item (max {ep['max_items']})"
    return f"${ep['price_usd']} per {ep.get('price_unit', 'call')}"


def keyed_cost(ep: dict[str, Any], detail: bool = True) -> str:
    """What one call costs on an account (API key or sign-in), in requests.

    The only copy of these rules: spec/generate.py loads this file for the
    generated docs. `detail=False` leaves out the fine print, for places that
    already carry the endpoint's notes.
    """
    if ep.get("count_param"):
        cost = f"1 request per item in `{ep['count_param']}` (max {ep['max_items']})"
    elif ep.get("keyed_requests"):
        cost = f"{ep['keyed_requests']} requests per answer"
        if detail and ep["input_schema"].get("required"):
            cost += ", 1 for a 404 (the data holds nothing for the input)"
    else:
        cost = "1 request per call"
    if ep["name"] == "offers_stock":
        # A page of ten offers is a request (2026-11-16: the pages of a long
        # list now all arrive, so a 35-offer listing is 4, where this line
        # said 1 per item).
        if detail:
            cost += (" with up to ten offers, plus 1 for each further page of ten in an item's offer list "
                     "(`page=1` or `offers_count=winner` keeps an item to one); `check_inventory=true` adds 1 "
                     "per cart check that reads a quantity (one for `offers_count=winner` or an offer id, one "
                     "per offer for `all`)")
        else:
            cost += ", more for long offer lists and `check_inventory`"
    return cost


def tool_description(ep: dict[str, Any]) -> str:
    """The text the model reads when deciding whether to call this tool.

    Deliberately includes price and the billing-relevant error semantics:
    an agent choosing between tools should know that a 404 costs money and
    a 503 does not.
    """
    parts = [ep["description"],
             f"Price without an account (x402): {price_label(ep)}. "
             f"On an API key or sign-in: {keyed_cost(ep, detail=False)}."]
    if ep.get("notes"):
        parts.append(ep["notes"])
    return " ".join(parts)
