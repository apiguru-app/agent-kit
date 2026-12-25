"""Shape upstream payloads for an agent's context window.

A full `product_details` record is ~75 KB: `from_manufacturer` alone is
~39 KB of marketing HTML-turned-text and `product_reviews` another ~12 KB,
while the facts an agent usually wants -- price, rating, availability, the
bullets -- fit in ~4 KB. So the MCP tools default to a compact projection
and let the model ask for more, either whole (`compact=false`) or by name
(`fields="tech_specs,product_information"`). What was left out is always
listed under `_omitted_fields`, so nothing is silently hidden.

Also here: the loose output models that give every tool a formal
`outputSchema`. They list the top-level keys seen in the spec's
`output_example`, typed as `Any`, and allow extras -- honest about what is
known without promising a shape the upstream does not guarantee.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, create_model

# Fields kept by the compact projection of a product record, in this order.
COMPACT_PRODUCT_FIELDS: tuple[str, ...] = (
    "asin", "parent_asin", "product_title", "brand_name",
    "product_price", "product_original_price",
    # what the crossed-out price is, in Amazon's words (2026-12-25)
    "basis_price", "basis_price_label", "basis_price_type",
    "product_price_max", "prime_price", "currency",
    # what the page shows beside the price (2026-11-16): small, and what a price question asks for
    "discount_percentage", "product_price_per_unit", "deal_badge", "coupon", "promotion", "subscribe_and_save",
    "price_snapshot", "product_star_rating", "product_num_ratings", "review_histogram", "product_num_offers",
    "product_availability", "in_stock", "condition", "pre_order", "sales_volume",
    "delivery_info", "return_policy", "buybox_winner", "offer", "badges",
    "category", "category_path", "ranks",
    "about_product", "product_description", "product_overview",
    # what the listing states under its own name (2026-11-16); null when it states none
    "whats_in_the_box", "warranty", "ingredients",
    # small sections the page shows (2026-12-01); the long ones (important_information,
    # related_products, sponsored_products) stay out and are listed in _omitted_fields
    "protection_plans", "newer_model", "documents",
    "product_photo", "product_url", "dimension", "weight",
    "customers_say", "variation_summary",
)

# The same, for product_details_batch rows, which speak their own vocabulary
# (`title`, `price`, `availability`, `product_info` for the bullets, and a
# 200-byte rating summary in `product_reviews`). Projected through the list
# above, a compact batch row kept `asin`, `currency`, `condition` and
# `variation_summary` and nothing else: an agent called the default record
# "almost empty" and paid for a second call naming the fields (2026-10-02).
# `brand`, `weight` and `dimension` are not upstream keys: batch_specs() lifts
# them out of the row's specification attributes (see below).
COMPACT_BATCH_FIELDS: tuple[str, ...] = (
    "asin", "title", "brand", "price", "prime_price", "basis_price", "basis_price_label",
    # the type decides whether it may be called a list price: outside amazon.com
    # the app labels a WAS_PRICE "List Price:" too (amazon.de, 2026-12-25)
    "basis_price_type",
    # `is_best_seller` is not here: the batch source carries no badge, so the
    # field is false for every product, a #1 best seller included (0 true in
    # 401 rows, 2026-11-18). product_details reads the badge off the page.
    "savings_percentage", "currency", "condition", "availability",
    "product_reviews", "deal_type", "delivery", "product_info", "description",
    "weight", "dimension",
    "url", "details_url", "variation_summary", "error", "status",
)

# Always present in a projected record, whatever `fields` says.
_ALWAYS = ("asin",)

# Fields that are large and rarely needed; named so the model knows what
# `fields=` can request.
#
# `variation` (details) and `product_variations` (batch) used to be in the
# compact set. They are the sibling maps, keyed by ASIN, and they scale with
# the listing family: 52 KB and 130 KB on a 733-variant product, which made
# the "compact" record 57 KB with the summary fields under 6 KB of it. An
# agent reported it as half the payload with nothing useful in it for a
# single-product question. `variation_summary` -- the attributes, their
# values, the count and this ASIN's own values -- replaces them; name either
# map in `fields=` to get the whole thing.
KNOWN_LARGE_FIELDS: tuple[str, ...] = (
    "from_manufacturer", "product_reviews", "brand_section", "tech_specs",
    "manufacture_section", "product_information", "product_videos_users",
    "product_videos_main", "description_enhanced", "all_product_variations",
    "variation", "product_variations",
    "product_photos", "qna", "related_to", "size_chart",
)


def parse_fields(fields: str | None) -> list[str]:
    if not fields:
        return []
    return [f.strip() for f in fields.split(",") if f.strip()]


def project_record(record: dict[str, Any], *, compact: bool, fields: list[str],
                   compact_fields: tuple[str, ...] = COMPACT_PRODUCT_FIELDS) -> dict[str, Any]:
    """One product record -> the keys the caller asked for."""
    if not isinstance(record, dict):
        return record
    if fields:
        keep = list(dict.fromkeys([*_ALWAYS, *fields]))
    elif compact:
        keep = list(compact_fields)
    else:
        return record

    out = {k: record[k] for k in keep if k in record}
    omitted = sorted(k for k in record if k not in out)
    unknown = [k for k in fields if k not in record]
    if omitted:
        out["_omitted_fields"] = omitted
    if unknown:
        out["_unknown_fields"] = unknown
    return out


# --- batch rows: brand, weight and dimension ---------------------------------
#
# product_details carries `brand_name`, `weight` and `dimension`, parsed from
# the product page. A batch row holds the same facts only inside
# `product_attributes` (5-7 KB of id/label/value rows, labels in the
# marketplace's language) and the `product_details` strings, neither of them
# in the compact set. An agent building a catalogue with landed costs found
# "no weight or brand in the compact record" and paid for the same ASINs a
# second time with fields= (2026-10-31). So they are lifted to the top level,
# in product_details' shape, keyed by attribute id: ids do not change with the
# marketplace's language (`item_weight` is "Artikelgewicht" on amazon.de).
#
# What the ids hold, measured on 32 rows over 18 marketplaces (2026-10-31):
# - `item_weight` and the weight after ";" in `item_size_weight` always agree.
#   `itemWeight` does not: 4 of 15 non-US rows print the gram figure under an
#   ounces label (amazon.ae "20 ounces" for a 20 g cable), so it is read on
#   amazon.com only, and last.
# - `item_size_weight` ("Product Dimensions" or "Package Dimensions",
#   "L x W x H inches; weight") labels its numbers inches on every marketplace,
#   but outside amazon.com they are centimetres: HERO8 B08C7FBW4N is "4 x 6 x 8
#   inches" on amazon.com and "10.16 x 15.24 x 20.32 inches" on amazon.de, and
#   the explicit `item_dimensions` rows say centimetres for the same numbers
#   (amazon.in 150 x 2 x 2, amazon.ca 180 x 1.15 x 0.62). amazon.co.jp prints
#   "cm" itself. `raw` keeps Amazon's text; `unit` says what it means.
# The order follows product_details: item weight before package weight,
# package dimensions before product, then item dimensions.

_WEIGHT_IDS = ("item_weight", "item_package_weight")
_US_ONLY_WEIGHT_IDS = ("itemWeight",)
_PACKAGE_DIMENSION_IDS = ("getDimensionValues_package_length_and_package_width_and_package_height",)
_COMBINED_ID = "item_size_weight"
_ITEM_DIMENSION_IDS = ("getDimensionValues_item_length_and_item_width_and_item_height", "item_dimensions")
_BRAND_IDS = ("brand", "brand_name")

# product_details' unit codes (lb, oz, kg, g / in, cm, mm, ft), plus metres.
_WEIGHT_UNITS = {"pound": "lb", "lb": "lb", "ounce": "oz", "oz": "oz",
                 "kilogram": "kg", "kg": "kg", "gram": "g", "g": "g"}
_LENGTH_UNITS = {"inch": "in", "in": "in", "centimeter": "cm", "centimetre": "cm", "cm": "cm",
                 "millimeter": "mm", "millimetre": "mm", "mm": "mm",
                 "foot": "ft", "feet": "ft", "ft": "ft", "meter": "m", "metre": "m", "m": "m"}
_NUMBER = r"(\d+(?:[.,]\d+)*)"
_WEIGHT_RE = re.compile(_NUMBER + r"\s*(pounds?|lbs?|ounces?|oz|kilograms?|kg|grams?|g)\b", re.I)
_DIMENSIONS_RE = re.compile(
    _NUMBER + r"\s*[x×]\s*" + _NUMBER + r"\s*[x×]\s*" + _NUMBER
    + r"\s*(inch(?:es)?|in|cent[ie]met(?:er|re)s?|cm|mill[ie]met(?:er|re)s?|mm|feet|foot|ft|met(?:er|re)s?|m)\b",
    re.I)
# Bidi marks and stray whitespace Amazon leaves in attribute text.
_INVISIBLE = dict.fromkeys(map(ord, "‎‏‪‬﻿"), None)


def _clean(value: Any) -> str:
    return value.translate(_INVISIBLE).strip() if isinstance(value, str) else ""


def _number(text: str) -> int | float | None:
    if "," in text and "." in text:
        text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", "") if re.fullmatch(r"\d{1,3}(?:,\d{3})+", text) else text.replace(",", ".")
    try:
        value = float(text)
    except ValueError:
        return None
    return int(value) if value.is_integer() else value


def _unit(word: str, table: dict[str, str]) -> str | None:
    word = word.lower()
    if word in table:
        return table[word]
    for suffix in ("es", "s"):
        if word.endswith(suffix) and word[: -len(suffix)] in table:
            return table[word[: -len(suffix)]]
    return None


def _weight(raw: str) -> dict[str, Any] | None:
    match = _WEIGHT_RE.search(raw)
    if not match:
        return None
    return {"raw": raw, "unit": _unit(match.group(2), _WEIGHT_UNITS), "value": _number(match.group(1))}


def _dimension(raw: str, *, metric_inches: bool = False) -> dict[str, Any] | None:
    match = _DIMENSIONS_RE.search(raw)
    if not match:
        return None
    length, width, height = (_number(match.group(i)) for i in (1, 2, 3))
    unit = _unit(match.group(4), _LENGTH_UNITS)
    if metric_inches and unit == "in":
        unit = "cm"
    return {"height": height, "length": length, "raw": raw, "unit": unit, "width": width}


EMPTY_WEIGHT: dict[str, Any] = {"raw": "", "unit": None, "value": None}
EMPTY_DIMENSION: dict[str, Any] = {"height": None, "length": None, "raw": "", "unit": None, "width": None}


def batch_specs(row: dict[str, Any], country: str | None = None) -> dict[str, Any]:
    """`brand`, `weight` and `dimension` of one batch row, from its attributes.

    Shapes as product_details: `weight` {raw, unit, value}, `dimension`
    {length, width, height, unit, raw}, empty (raw "", the rest null) when
    the row shows none. Returns {} for a row without attributes (an error row).
    """
    attributes = row.get("product_attributes")
    if not isinstance(attributes, list):
        return {}
    by_id: dict[str, str] = {}
    for attribute in attributes:
        if isinstance(attribute, dict) and isinstance(attribute.get("id"), str):
            value = _clean(attribute.get("value"))
            if value:
                by_id.setdefault(attribute["id"], value)
    us = (country or row.get("country") or "").upper() == "US"
    combined_size, _, combined_weight = by_id.get(_COMBINED_ID, "").partition(";")

    weight = None
    for raw in [by_id.get(i, "") for i in _WEIGHT_IDS] + [combined_weight.strip()] + [
            by_id.get(i, "") for i in _US_ONLY_WEIGHT_IDS if us]:
        weight = _weight(raw) if raw else None
        if weight:
            break

    dimension = None
    candidates = [(by_id.get(i, ""), False) for i in _PACKAGE_DIMENSION_IDS]
    candidates.append((combined_size.strip(), not us))
    candidates += [(by_id.get(i, ""), False) for i in _ITEM_DIMENSION_IDS]
    for raw, metric_inches in candidates:
        dimension = _dimension(raw, metric_inches=metric_inches) if raw else None
        if dimension:
            break

    brand = next((by_id[i] for i in _BRAND_IDS if by_id.get(i)), None)
    return {"brand": brand, "weight": weight or dict(EMPTY_WEIGHT),
            "dimension": dimension or dict(EMPTY_DIMENSION)}


def _with_specs(row: Any, country: str | None) -> Any:
    """A batch row plus batch_specs(); a key the upstream already sends wins."""
    if not isinstance(row, dict):
        return row
    specs = batch_specs(row, country)
    return {**row, **{k: v for k, v in specs.items() if k not in row}} if specs else row


def shape_product_payload(payload: Any, *, compact: bool, fields: str | None) -> Any:
    """Apply the projection to whichever envelope the backend used.

    product_details answers `{"data": {...}}`; product_details_batch answers
    `{"results": [...]}`. Anything else is returned untouched.
    """
    wanted = parse_fields(fields)
    if not compact and not wanted:
        return payload
    if not isinstance(payload, dict):
        return payload
    if isinstance(payload.get("data"), dict):
        return {**payload, "data": project_record(payload["data"], compact=compact, fields=wanted)}
    if isinstance(payload.get("results"), list):
        country = payload.get("country_code") if isinstance(payload.get("country_code"), str) else None
        rows = [_with_specs(item, country) for item in payload["results"]]
        out = {
            **payload,
            "results": [project_record(row, compact=compact, fields=wanted, compact_fields=COMPACT_BATCH_FIELDS)
                        for row in rows],
        }
        if any(_metric_inches(row) for row in out["results"]):
            out["_notes"] = [METRIC_INCHES_NOTE]
        return out
    return payload


METRIC_INCHES_NOTE = (
    "`dimension.unit` is cm where `dimension.raw` says inches: outside amazon.com Amazon's app "
    "prints centimetre values under an inches label. `raw` is Amazon's text, `unit` what it means.")


def _metric_inches(row: Any) -> bool:
    dimension = row.get("dimension") if isinstance(row, dict) else None
    return (isinstance(dimension, dict) and dimension.get("unit") == "cm"
            and "inch" in str(dimension.get("raw", "")).lower())


def shape_reviews_payload(payload: Any, *, max_reviews: int | None) -> Any:
    """Cap the review list; report how many there were."""
    if max_reviews is None or max_reviews < 0 or not isinstance(payload, dict):
        return payload
    data = payload.get("data")
    if not isinstance(data, dict):
        return payload
    reviews = data.get("product_reviews")
    if not isinstance(reviews, list) or len(reviews) <= max_reviews:
        return payload
    trimmed = {**data, "product_reviews": reviews[:max_reviews], "_reviews_total": len(reviews),
               "_reviews_returned": max_reviews}
    return {**payload, "data": trimmed}


def output_model_for(tool_name: str, example: Any) -> type[BaseModel] | None:
    """A permissive pydantic model naming the top-level keys of `example`."""
    if not isinstance(example, dict) or not example:
        return None
    fields: dict[str, Any] = {key: (Any, None) for key in example}
    fields.setdefault("_omitted_fields", (Any, None))
    fields.setdefault("_cache", (Any, None))
    fields.setdefault("_usage", (Any, None))
    return create_model(
        f"{tool_name}_output",
        __config__=ConfigDict(extra="allow"),
        **fields,
    )


# --- list endpoints (search, best-sellers, deals, seller products) ----------
#
# A page of search results is ~54 KB for 48 items, which no longer fits inline
# in a tool result and spills to a file. Two thirds of that is prose an agent
# does not read: `delivery` repeats its own `raw` line, and
# `product_delivery_info` repeats it again -- 15 KB of the 54 between them.
# So these tools default to a light record and the first `limit` rows, and say
# in the response how to get the rest.

# Kept by the light projection of one list row, in this order.
#
# This is an allowlist: a field absent from it is dropped. So it has to speak
# every vocabulary the list endpoints use, not just search's. It did not, and
# the cost was silent: best-sellers rows call their fields `title`, `price`,
# `star_rating`, `num_ratings`, `url` and `photo_url`, none of which appeared
# here, so a light best-sellers row projected down to `{"asin", "rank"}` --
# ten ASINs and no titles or prices. An agent asked for the best-selling
# electronics could not answer without ten more paid `product_details` calls.
# `_omitted_fields` reported the loss honestly, but nothing read it.
#
# Deals rows were guessed at too: `savings_percentage` never existed upstream,
# where the field is `discount_percentage`.
COMPACT_LIST_FIELDS: tuple[str, ...] = (
    # `position`: a search or storefront row's place on its page (2026-11-16)
    "asin", "position", "product_title", "product_brand",
    "product_price", "product_original_price",
    # what the crossed-out price is; null, so dropped, on rows without one.
    # `basis_price` repeats product_original_price and stays out of light rows.
    "basis_price_label", "basis_price_type",
    "product_price_per_unit",
    # search rows say which currency their prices are in (2026-10-02)
    "currency",
    "product_star_rating", "product_num_ratings",
    # the Best Seller badge's category (2026-12-23): null, so dropped, on rows without it
    "sales_volume", "is_prime", "is_sponsored", "badges", "best_seller_category", "promotion",
    "product_stock_message", "delivery_date",
    # `details_url` is added per row by the gateway's link augmentation and is
    # how an agent walks from a search hit to the full record. The light
    # projection was dropping it again one layer later, so the traversal the
    # gateway had just built was only ever visible on `compact=false`.
    "product_url", "product_photo", "details_url",
    # best-sellers / deals rows carry these instead of some of the above
    "rank", "product_minimum_offer_price", "deal_id", "deal_title",
    "deal_price", "list_price", "savings_percentage", "deal_url", "deal_photo",
    "seller_id", "seller_name",
    # best-sellers' own vocabulary: bare names, not `product_`-prefixed.
    "title", "price", "star_rating", "num_ratings", "url", "photo_url",
    # deals, as the upstream actually names them. brand_id and department_ids
    # are the values the `brands` and `categories` filters take, so a light
    # row is enough to narrow the next call.
    "discount_percentage", "discount_absolute", "deal_badge", "deal_ends_at",
    "deal_availability", "currency", "brand_id", "department_ids",
    # seller reviews, as the upstream names them. The names here were guessed
    # (review_comment, review_star_rating, review_author ...), so a light row
    # came out as a date and nothing else (2026-11-18).
    "rater", "rating", "review_text", "review_date",
    "was_suppressed", "suppress_reason", "has_response", "response_text", "response_date",
)

# The keys a list row is expected to have; used to name what was dropped.
_LIST_ALWAYS = ("asin",)

DEFAULT_LIST_LIMIT = 10

# Which key holds the rows, per tool. Only `search` keeps them at the top
# level; the rest nest them one dict deeper -- see _find_rows.
LIST_KEYS: dict[str, tuple[str, ...]] = {
    "search": ("products",),
    "best_sellers": ("products", "data", "best_sellers"),
    "deals": ("deals", "products", "data"),
    "seller_products": ("products", "data"),
    "seller_reviews": ("reviews", "data"),
}


# Things that will mislead an agent READING these rows, as opposed to things
# it needs in order to CALL the tool. They used to live in the tool
# description, where every client paid for them at connect time whether or not
# it ever called the tool -- `search` alone was 5.2 KB of a 27 KB tools/list.
# Attached to the answer instead, they arrive with the rows they are about.
_REFERENCE_PRICE_NOTE = (
    "`product_original_price` is whatever price Amazon crosses out on the card. "
    "Call it a list price only when `basis_price_type` is LIST_PRICE; otherwise "
    "use Amazon's own wording in `basis_price_label` (\"Typical:\", \"Was:\"). "
    "Without a label, say \"reference price\"."
)

LIST_NOTES: dict[str, tuple[str, ...]] = {
    "search": (
        _REFERENCE_PRICE_NOTE,
        "`product_num_ratings` is the rating count for the whole listing "
        "family, not for this ASIN: Amazon pools reviews across variants, so "
        "every colour of one shoe reports the same number. Do not present it "
        "as this variant's review count.",
        "A variant's `product_title` can be the parent listing's title while "
        "the ASIN is the variant's. The URL slug usually shows which variant "
        "it really is; product_details on that ASIN is authoritative.",
        "`badges` is the source of truth for Amazon's Choice / Best Seller / "
        "Overall Pick; `is_amazon_choice` and `is_best_seller` derive from it. "
        "`best_seller_category` names the Best Seller badge's category (\"USB Cables\"); "
        "null on rows without that badge.",
        "`filters_applied` / `filters_ignored` say which filters took effect on "
        "this marketplace and why one could not; `available_filters` lists the "
        "condition and deal refinements it offers. Page with `page` up to "
        "`metadata.total_pages`.",
        "`filters_applied.sort_by` is the ordering that was used. BEST_SELLERS "
        "is Amazon's popularity for this query, not a category rank: a row's "
        "badges are what the result card showed, so an ASIN that is #1 in its "
        "subcategory can carry none here while product_details reports "
        "best_seller=true with the rank. For a rank claim use product_details "
        "or best_sellers.",
    ),
    "seller_products": (
        _REFERENCE_PRICE_NOTE,
        "`filters_applied` / `filters_ignored` say which filters took effect on "
        "this marketplace; `available_filters` lists what it offers. The same "
        "filters as search apply: query, sort_by, min_price, max_price, "
        "product_condition, brand, category_id, deal_type.",
    ),
    "deals": (
        "Deal prices are what Amazon showed at fetch time and expire: check "
        "`deal_ends_at` before presenting one as current.",
        "`available_filters` lists the category ids (with names) and brand ids "
        "this marketplace accepts; `filters_applied` / `filters_ignored` say "
        "what actually took effect. Page with offset=`next_offset` (null when "
        "the feed is exhausted); a page is 30 rows and `total_count` caps at 500.",
    ),
    "best_sellers": (
        "`rank` is the position within the requested category on this page, "
        "not an absolute best-seller rank across Amazon.",
        "`category` says which department the answer is for; "
        "`available_subcategories` lists the children of the one shown, whose "
        "ids `subcategory_code` takes. The marketplace's departments "
        "(`available_categories`, slugs differ per marketplace) come with "
        "compact=false. 50 rows a page, pages 1-2 (a list holds 100).",
        "`category_resolution.via` says how `category` was read; `fragment` "
        "means a word matched a department name ('shoes' -> the whole "
        "'Clothing, Shoes & Jewelry' department) and `hint` then lists the "
        "subcategories carrying that word with their ids. On amazon.com "
        "`subcategory_code` takes any browse node id or a name at any depth "
        "(\"women's shoes\", \"mules & clogs\"); `category.subcategory_path` "
        "shows where the node sits and `available_subcategories` its children.",
    ),
}


def _find_rows(payload: dict[str, Any], keys: tuple[str, ...]) -> tuple[str, ...] | None:
    """Path to the list of rows, or None.

    The lookup used to test `payload[key]` and nothing else, which is true
    only of `search`. Every other list endpoint nests its rows one level
    down -- `deals.data`, `data.products`, `data.reviews` -- so no key ever
    held a list, the shaping returned the payload untouched, and `limit`,
    `compact` and `_truncated` silently did nothing. `deals` answered with 30
    full rows, 75 KB of text, against a description promising 10 light ones.

    Top level is still tried first, so a tool whose rows are where they have
    always been behaves exactly as before.
    """
    for key in keys:
        if isinstance(payload.get(key), list):
            return (key,)
    for outer, container in payload.items():
        if isinstance(container, dict):
            for key in keys:
                if isinstance(container.get(key), list):
                    return (outer, key)
    return None


def _replace_at(payload: dict[str, Any], path: tuple[str, ...], value: Any) -> dict[str, Any]:
    """A copy of `payload` with `path` set to `value`, copying as it descends."""
    head, *rest = path
    if not rest:
        return {**payload, head: value}
    return {**payload, head: _replace_at(payload[head], tuple(rest), value)}


def _flatten_delivery(row: dict[str, Any]) -> dict[str, Any]:
    """`delivery{}` + `product_delivery_info` -> one `delivery_date` string.

    The full text stays available with compact=false; it is the single
    biggest thing in a search response and the least often read.
    """
    delivery = row.get("delivery")
    if not isinstance(delivery, dict):
        return row
    date = delivery.get("free_delivery_date") or delivery.get("fastest_delivery_date")
    return {**row, "delivery_date": date}


# How best_sellers read `category` when it is sure: the department list is then
# no help to the caller. A word matched by a fragment is a guess, and keeps it.
_CATEGORY_SETTLED = ("slug", "name", "legacy", "subcategory", "department_hint")


def _without_department_list(payload: dict[str, Any]) -> dict[str, Any]:
    """best_sellers: drop `available_categories` once the category is settled.

    Every answer carried the marketplace's 30-40 departments, so the 2026-10-02
    agent paid for the same list four times in one task, `limit: 1` included.
    The children of the category shown (`available_subcategories`) stay: they
    are how an agent narrows the next call.
    """
    cats = payload.get("available_categories")
    via = (payload.get("category_resolution") or {}).get("via")
    if not isinstance(cats, list) or via not in _CATEGORY_SETTLED:
        return payload
    out = {k: v for k, v in payload.items() if k != "available_categories"}
    out["_available_categories_omitted"] = (
        f"{len(cats)} departments; listed with compact=false, and in the error when a category "
        "is not recognised")
    return out


def project_list_row(row: Any, *, compact: bool, fields: list[str]) -> Any:
    if not isinstance(row, dict):
        return row
    row = _flatten_delivery(row)
    if fields:
        keep = list(dict.fromkeys([*_LIST_ALWAYS, *fields]))
    elif compact:
        keep = list(COMPACT_LIST_FIELDS)
    else:
        return {k: v for k, v in row.items() if k != "delivery_date"}

    return {k: row[k] for k in keep if k in row and row[k] not in (None, "", [], {})}


def shape_list_payload(
    payload: Any,
    *,
    tool: str,
    compact: bool,
    fields: str | None,
    limit: int | None,
) -> Any:
    """Trim a list response to `limit` light rows, and say so in the answer."""
    if not isinstance(payload, dict):
        return payload
    wanted = parse_fields(fields)
    keys = LIST_KEYS.get(tool, ("products",))
    path = _find_rows(payload, keys)
    if path is None:
        return payload

    rows = payload[path[0]] if len(path) == 1 else payload[path[0]][path[1]]
    total = len(rows)
    # An upstream that honoured a limit itself (best-sellers skips the
    # second fetch for <= 30 rows) says how many the page really holds, so
    # the hint below still tells the caller there is more to ask for.
    on_page = payload.get("rows_on_page")
    if isinstance(on_page, int) and on_page > total:
        total = on_page
    if limit:  # 0 or None means "every row on this page"
        rows = rows[:limit]

    shaped = [project_list_row(row, compact=compact, fields=wanted) for row in rows]
    # The markers below stay at the top level whatever depth the rows sit at:
    # an agent should not have to know an endpoint's nesting to find out that
    # its answer was trimmed.
    out = _replace_at(payload, path, shaped)
    if tool == "best_sellers" and (compact or wanted):
        out = _without_department_list(out)

    # The dropped keys are the same for every row, so name them once for the
    # whole answer rather than repeating a list on each of 48 rows. Compare
    # against the projection's field list, not against what survived: a field
    # that is simply empty on this page was not "omitted" by the projection.
    if (compact or wanted) and rows:
        seen: list[str] = []
        for row in rows:
            if isinstance(row, dict):
                seen.extend(k for k in row if k not in seen)
        keep = set(wanted or COMPACT_LIST_FIELDS) | set(_LIST_ALWAYS)
        omitted = sorted(k for k in seen if k not in keep and k != "delivery_date")
        if omitted:
            out["_omitted_fields"] = omitted

    # Rows the upstream could not fetch this time (best-sellers ranks 31-50
    # come from a second lookup, and the answer lists what it missed under
    # `incomplete`). Those were not trimmed: a caller who asked for the whole
    # page and got 30 of 50 was told "pass limit=50", which changes nothing.
    incomplete = payload.get("incomplete")
    missing = incomplete.get("missing_ranks") if isinstance(incomplete, dict) else None
    absent = len(missing) if isinstance(missing, list) else 0
    if len(shaped) < total:
        if absent and (not limit or len(shaped) < limit):
            out["_truncated"] = {
                "returned": len(shaped),
                "of": total,
                "hint": f"{absent} rows of this page could not be fetched this time; see "
                        "`incomplete`. Repeat the same call for the full page -- a larger "
                        "limit will not bring them back",
            }
        else:
            out["_truncated"] = {
                "returned": len(shaped),
                "of": total,
                "hint": f"this page held {total} rows; pass limit={total} for all of them, "
                        "or narrow the query with the filters this tool takes",
            }
    if compact and not wanted and shaped:
        out["_projection"] = (
            "light rows: the long delivery text is collapsed to `delivery_date`. "
            "Pass compact=false for the full record, or fields=\"a,b\" for named keys."
        )
    # Never on a true passthrough: `compact=false, limit=0` means "give me
    # exactly what upstream sent", and a caller diffing that against the REST
    # API should find nothing added.
    notes = LIST_NOTES.get(tool)
    if notes and shaped and (compact or wanted or len(shaped) < total):
        out["_notes"] = list(notes)
    return out
