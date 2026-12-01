"""Shopify data-shape quirks — two UCP projection hooks and one result
enricher.

All three repair damage that exists on the Shopify UCP gateway
specifically, not in UCP itself, so none belongs in the protocol layer: a
gateway that ships clean data must not pay for any of them.

All are conservative and self-selecting — the hooks return None ("no
opinion") and the enricher returns the result unchanged, unless they
positively recognise the shape they exist to fix.
"""

from __future__ import annotations

import asyncio
import math
import re
from typing import Any, Dict, List, Optional

from app.ai.voice.agents.breeze_buddy.assist.commerce.ucp.roles import ROLE_SEARCH
from app.ai.voice.agents.breeze_buddy.chat.flavors import role_key
from app.ai.voice.agents.breeze_buddy.chat.tools.result_annotators import CallToolFn

# 1. An emoji glued directly onto a word/punctuation was a list-item
#    boundary (the merchant's per-feature bullet emoji) → line break BEFORE
#    the emoji. Emoji-after-emoji ("🔥❄️") and emoji after a space stay put,
#    so genuinely inline emoji survive.
_GLUED_EMOJI_RE = re.compile(
    r"(?<=[0-9A-Za-z.,:;!?%)\"'’”–—-])" r"(?=[☀-➿⬀-⯿\U0001F000-\U0001FAFF])"
)
# 2. A lowercase run (≥3 letters) immediately followed by a Capitalized
#    word was a lost paragraph boundary ("youFrom") → blank line. The ≥3
#    floor keeps camel-case brands ("iPhone", "YouTube") intact — real prose
#    always has whitespace after sentence punctuation.
_LOST_PARAGRAPH_RE = re.compile(r"(?<=[a-z]{3})(?=[A-Z][a-z])")


def repair_flattened_description(text: str) -> Optional[str]:
    """Recover block boundaries the gateway destroyed upstream.

    Live-observed: Shopify's UCP gateway ships some descriptions ALREADY
    tag-stripped, with the block boundaries lost — "…wherever you go🔥❄️
    Keeps…", "…move with youFrom early…" — so there are no tags left for
    the protocol layer's HTML→text conversion to turn into newlines.
    """
    repaired = _LOST_PARAGRAPH_RE.sub("\n\n", _GLUED_EMOJI_RE.sub("\n", text))
    return repaired if repaired != text else None


def suppress_default_title_variant(
    well_formed: List[Dict[str, Any]],
) -> Optional[List[Dict[str, Any]]]:
    """Drop Shopify's variantless-product pseudo-variant.

    Shopify manufactures a single variant titled the literal "Default
    Title" for products with no options (one-size socks, bottles). It is
    NOT a real choice: projecting it made the picker render a nonsense
    "Choose an option → Default Title" step (live 2026-08-03). Such
    products project ``variants=[]`` + ``default_variant_id`` instead —
    the widget's existing direct-add path (card AND detail overlay both
    already handle that shape).
    """
    if (
        len(well_formed) == 1
        and str(well_formed[0].get("title", "")).strip().lower() == "default title"
    ):
        return []
    return None


_PRODUCT_GID = "gid://shopify/Product/"
_SEARCH_TIMEOUT_S = 4.0


async def complete_product_variants(
    args: Dict[str, Any], result: Any, call_tool: CallToolFn
) -> Any:
    """Fill in the sizes a ``get_product`` read left out.

    Shopify's ``get_product`` returns only the variant matching the option
    selection, the default one when none is sent: a 7-size shirt came back
    with only "XS" (live 2026-11-28), so its card offered one size. Its
    ``search_catalog`` returns a product's variants, and the query
    ``id:<n>`` matches exactly that product. One such search, only when
    variants are missing, gives the card and the model the whole size list.
    """
    product = result.get("product") if isinstance(result, dict) else None
    if not isinstance(product, dict):
        return result
    product_id = product.get("id")
    if not isinstance(product_id, str) or not product_id.startswith(_PRODUCT_GID):
        return result
    variants = [v for v in product.get("variants") or [] if isinstance(v, dict)]
    options = [o for o in product.get("options") or [] if isinstance(o, dict)]
    expected = math.prod(len(o.get("values") or []) for o in options)
    if not options or len(variants) >= expected:
        return result

    found = await asyncio.wait_for(
        call_tool(
            role_key(ROLE_SEARCH),
            {"catalog": {"query": f"id:{product_id[len(_PRODUCT_GID):]}"}},
        ),
        _SEARCH_TIMEOUT_S,
    )
    products = found.get("products") if isinstance(found, dict) else None
    match = next(
        (
            p
            for p in products or []
            if isinstance(p, dict) and p.get("id") == product_id
        ),
        None,
    )
    listed = [v for v in (match or {}).get("variants") or [] if isinstance(v, dict)]
    if len(listed) <= len(variants):
        return result
    listed_ids = {v.get("id") for v in listed}
    extra = [v for v in variants if v.get("id") not in listed_ids]
    return {**result, "product": {**product, "variants": listed + extra}}


__all__ = [
    "complete_product_variants",
    "repair_flattened_description",
    "suppress_default_title_variant",
]
