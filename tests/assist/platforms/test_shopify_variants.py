"""Shopify connector: a one-variant product read is completed by one search."""

from app.ai.voice.agents.breeze_buddy.assist.platforms.shopify.quirks import (
    complete_product_variants,
)

PID = "gid://shopify/Product/101"
SIZES = ["XS", "S", "M", "L", "XL", "XXL", "XXXL"]
OPTIONS = [{"name": "Size", "values": [{"label": s} for s in SIZES]}]


def _variant(size, available=True):
    return {
        "id": f"gid://shopify/ProductVariant/{size}",
        "title": size,
        "availability": {"available": available},
    }


def _read(variants, pid=PID):
    # get_product's envelope: the card instructions must survive completion.
    return {
        "product": {"id": pid, "options": OPTIONS, "variants": variants},
        "_ui_instructions": "Call render_ui ONCE: component='ProductGrid'",
        "ucp": {"version": "x"},
    }


class FakeSearch:
    def __init__(self, products):
        self.products, self.calls = products, []

    async def __call__(self, tool, args):
        self.calls.append((tool, args))
        return {"products": self.products}


def _all_sizes():
    return [_variant(s, s != "XXXL") for s in SIZES]


async def test_one_variant_read_gets_every_size_from_one_exact_search():
    search = FakeSearch([{"id": PID, "variants": _all_sizes()}])
    out = await complete_product_variants({}, _read([_variant("XS")]), search)
    variants = out["product"]["variants"]
    assert [v["title"] for v in variants] == SIZES
    assert variants[-1]["availability"] == {"available": False}  # sold out kept
    assert search.calls == [("role:search", {"catalog": {"query": "id:101"}})]
    # Only the size list changes: the card instructions and envelope stay.
    assert out["_ui_instructions"].startswith("Call render_ui")
    assert out["ucp"] == {"version": "x"}


async def test_complete_read_makes_no_call():
    search = FakeSearch([])
    read = _read(_all_sizes())
    assert await complete_product_variants({}, read, search) is read
    assert search.calls == []


async def test_other_product_in_the_search_result_is_ignored():
    search = FakeSearch([{"id": "gid://shopify/Product/999", "variants": _all_sizes()}])
    read = _read([_variant("XS")])
    assert await complete_product_variants({}, read, search) is read


async def test_non_shopify_or_error_result_is_untouched():
    search = FakeSearch([])
    woo = _read([_variant("XS")], pid="42")
    error = {"status": "error", "error": "boom"}
    assert await complete_product_variants({}, woo, search) is woo
    assert await complete_product_variants({}, error, search) is error
    assert search.calls == []


async def test_template_without_the_shopify_connector_makes_no_call():
    from app.ai.voice.agents.breeze_buddy.assist.platforms.shopify import (
        _complete_variants_in_scope,
    )
    from app.ai.voice.agents.breeze_buddy.chat import flavors

    search = FakeSearch([{"id": PID, "variants": _all_sizes()}])
    read = _read([_variant("XS")])
    token = flavors._ACTIVE_CONNECTORS.set(("woocommerce",))
    try:
        assert await _complete_variants_in_scope({}, read, search) is read
    finally:
        flavors._ACTIVE_CONNECTORS.reset(token)
    assert search.calls == []
    assert (
        len(
            (await _complete_variants_in_scope({}, read, search))["product"]["variants"]
        )
        == 7
    )
