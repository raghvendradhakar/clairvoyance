"""Shopify connector — the only place in this flavor that knows Shopify.

Registration is a side effect of import; the flavor's package __init__
imports this module after the UCP layer is loaded.
"""

from __future__ import annotations

from typing import Any, Dict

from app.ai.voice.agents.breeze_buddy.assist.commerce.ucp.hooks import (
    connector_in_scope,
    register_description_repair,
    register_media_resolver,
    register_variant_normalizer,
)
from app.ai.voice.agents.breeze_buddy.assist.commerce.ucp.roles import (
    ROLE_GET_PRODUCT,
)
from app.ai.voice.agents.breeze_buddy.assist.commerce.ucp.step_labels import (
    COMMERCE_GROUP,
)
from app.ai.voice.agents.breeze_buddy.assist.platforms.shopify.media import (
    resolve_gallery,
)
from app.ai.voice.agents.breeze_buddy.assist.platforms.shopify.quirks import (
    complete_product_variants,
    repair_flattened_description,
    suppress_default_title_variant,
)
from app.ai.voice.agents.breeze_buddy.chat.flavors import role_key
from app.ai.voice.agents.breeze_buddy.chat.tools.result_annotators import (
    CallToolFn,
    register_result_enricher,
)

# The name a template uses in ``flavor.<protocol>.connectors``.
CONNECTOR_NAME = "shopify"

register_media_resolver(CONNECTOR_NAME, resolve_gallery)
register_variant_normalizer(CONNECTOR_NAME, suppress_default_title_variant)
register_description_repair(CONNECTOR_NAME, repair_flattened_description)


async def _complete_variants_in_scope(
    args: Dict[str, Any], result: Any, call_tool: CallToolFn
) -> Any:
    # Scoped like the hooks above: off when the template's connectors
    # leave Shopify out.
    if not connector_in_scope(CONNECTOR_NAME):
        return result
    return await complete_product_variants(args, result, call_tool)


register_result_enricher(
    COMMERCE_GROUP, role_key(ROLE_GET_PRODUCT), _complete_variants_in_scope
)

__all__ = [
    "CONNECTOR_NAME",
    "complete_product_variants",
    "resolve_gallery",
    "repair_flattened_description",
    "suppress_default_title_variant",
]
