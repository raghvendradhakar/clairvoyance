"""Query path refuses KB sets whose vectors come from different models."""

from unittest.mock import AsyncMock, patch

import pytest

from app.schemas.breeze_buddy.knowledge_base import EmbeddingConfig, KnowledgeBase
from app.services.knowledge_base import retrieval

AZURE = EmbeddingConfig(provider="azure_openai", model="text-embedding-3-large")
TITAN = EmbeddingConfig()  # the default


def _kb(kb_id: str, config: EmbeddingConfig) -> KnowledgeBase:
    return KnowledgeBase(
        id=kb_id,
        reseller_id="r1",
        merchant_id="m1",
        name=kb_id,
        embedding_config=config,
        status="ACTIVE",
    )


def _rows(**kbs):
    return AsyncMock(side_effect=lambda kb_id: kbs.get(kb_id))


async def test_single_kb_returns_its_config():
    with patch.object(retrieval, "get_knowledge_base_by_id", _rows(a=_kb("a", TITAN))):
        assert await retrieval._resolve_embedding_config(["a"]) == TITAN


async def test_kbs_sharing_a_model_resolve():
    rows = _rows(a=_kb("a", AZURE), b=_kb("b", AZURE))
    with patch.object(retrieval, "get_knowledge_base_by_id", rows):
        assert await retrieval._resolve_embedding_config(["a", "b"]) == AZURE


async def test_mixed_providers_raise():
    rows = _rows(a=_kb("a", AZURE), b=_kb("b", TITAN))
    with patch.object(retrieval, "get_knowledge_base_by_id", rows):
        with pytest.raises(ValueError, match="different embedding models"):
            await retrieval._resolve_embedding_config(["a", "b"])


async def test_same_provider_different_model_raises():
    small = EmbeddingConfig(provider="azure_openai", model="text-embedding-3-small")
    rows = _rows(a=_kb("a", AZURE), b=_kb("b", small))
    with patch.object(retrieval, "get_knowledge_base_by_id", rows):
        with pytest.raises(ValueError, match="different embedding models"):
            await retrieval._resolve_embedding_config(["a", "b"])


async def test_deleted_kb_is_skipped():
    with patch.object(retrieval, "get_knowledge_base_by_id", _rows(a=_kb("a", AZURE))):
        assert await retrieval._resolve_embedding_config(["a", "gone"]) == AZURE


async def test_all_kbs_missing_raises():
    with patch.object(retrieval, "get_knowledge_base_by_id", _rows()):
        with pytest.raises(ValueError, match="not found"):
            await retrieval._resolve_embedding_config(["gone"])


async def test_same_model_via_openai_and_azure_is_allowed():
    openai = EmbeddingConfig(provider="openai", model="text-embedding-3-large")
    rows = _rows(a=_kb("a", openai), b=_kb("b", AZURE))
    with patch.object(retrieval, "get_knowledge_base_by_id", rows):
        assert await retrieval._resolve_embedding_config(["a", "b"]) == openai


async def test_warm_up_embeds_one_query_and_never_raises():
    rows = _rows(a=_kb("a", TITAN))
    with (
        patch.object(retrieval, "get_knowledge_base_by_id", rows),
        patch.object(retrieval, "_embed_query", AsyncMock()) as embed,
    ):
        await retrieval.warm_query_embedding(["a"])
    embed.assert_awaited_once_with("warm", TITAN)
    with (
        patch.object(retrieval, "get_knowledge_base_by_id", rows),
        patch.object(
            retrieval, "_embed_query", AsyncMock(side_effect=RuntimeError("down"))
        ),
    ):
        await retrieval.warm_query_embedding(["a"])  # swallowed


async def test_mixed_set_fails_open_in_the_tool_handler():
    """The tool's ``logger.error(f"...{e}", exc_info=True)`` must not choke on
    the message (loguru formats it when kwargs are passed)."""
    from types import SimpleNamespace

    from app.ai.voice.agents.breeze_buddy.handlers.internal import (
        query_knowledge_base as tool,
    )
    from app.ai.voice.agents.breeze_buddy.template.types import KnowledgeBaseConfig

    cfg = KnowledgeBaseConfig(knowledge_base_ids=["a", "b"])
    ctx = SimpleNamespace(
        configurations=SimpleNamespace(knowledge_base=cfg), call_sid="t"
    )
    rows = _rows(a=_kb("a", AZURE), b=_kb("b", TITAN))
    with patch.object(retrieval, "get_knowledge_base_by_id", rows):
        out = await tool.query_knowledge_base(ctx, {"query": "refund"})  # type: ignore[arg-type]
    assert out["status"] == "error"


async def test_mixed_set_never_embeds_a_query():
    rows = _rows(a=_kb("a", AZURE), b=_kb("b", TITAN))
    with (
        patch.object(retrieval, "get_knowledge_base_by_id", rows),
        patch.object(retrieval, "_embed_query", AsyncMock()) as embed,
    ):
        with pytest.raises(ValueError):
            await retrieval.retrieve(["a", "b"], "refund kab milega")
    embed.assert_not_awaited()
