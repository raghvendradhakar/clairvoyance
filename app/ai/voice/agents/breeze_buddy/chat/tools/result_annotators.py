"""Deterministic tool-result ANNOTATORS (RFC-003 baseline mode).

The transforming sibling of ``chat/verification.py``: after a tool executes
(and BEFORE verification / binding store / reducers / LLM context), its
registered annotators may enrich the result with derived, code-computed
annotations — e.g. the commerce search annotator stamps ``matched_via`` /
``matched_variant`` on products that match the shopper's ask, using ONLY
this turn's live result (titles, tags, variant option values). No stores,
no sync, no embeddings — pure code over the payload in hand.

Contract: annotators are pure and fast (no I/O, no model calls), must only
ADD keys (never mutate existing values — rendered VALUES stay tool-sourced,
RFC-001), and fail open: a raising annotator logs and returns the result
untouched.

ENRICHERS (below) are the one async exception: they run before the
annotators and may call ONE more of the session's read-only tools to make a
partial result whole. Same fail-open contract.

Registration is per catalog GROUP and keyed by tool ROLE (see
``chat/flavors.py``): an annotator runs only for sessions whose template
enabled its flavor, and follows the tool the template bound the role to.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Dict, List, Optional

from app.ai.voice.agents.breeze_buddy.chat.flavors import (
    EMPTY_SCOPE,
    FlavorScope,
    scoped_keys,
)
from app.core.logger import logger

# (args, post-pipeline result) → annotated result (same object or enriched copy).
AnnotatorFn = Callable[[Dict[str, Any], Any], Any]

# group → (role or tool_name) → annotators
_ANNOTATORS: Dict[str, Dict[str, List[AnnotatorFn]]] = {}


def register_result_annotator(group: str, role: str, fn: AnnotatorFn) -> None:
    """Attach one annotator to ``role`` within ``group`` (additive;
    idempotent for the same function object)."""
    fns = _ANNOTATORS.setdefault(group, {}).setdefault(role, [])
    if fn not in fns:
        fns.append(fn)


def run_result_annotators(
    tool_name: str,
    args: Dict[str, Any],
    result: Any,
    scope: FlavorScope = EMPTY_SCOPE,
) -> Any:
    """Run the annotators ``scope`` puts in play for ``tool_name``, in
    registration order."""
    fns: Optional[List[AnnotatorFn]] = None
    for group, key in scoped_keys(tool_name, scope):
        fns = _ANNOTATORS.get(group, {}).get(key)
        if fns:
            break
    if not fns:
        return result
    for fn in fns:
        try:
            result = fn(args, result)
        except Exception as exc:  # noqa: BLE001 — fail-open by contract
            logger.warning(
                f"result annotator for {tool_name!r} raised ({exc}); skipping"
            )
    return result


# ENRICHERS: the async sibling of annotators, for a result that needs one
# more read to be whole (e.g. a product read that carries one variant).
# ``call_tool(role_or_name, args)`` runs another of the session's tools and
# returns its normalized result. It calls the raw handler (no arg injection,
# approvals, or step events), so call read-only tools only. Fail-open like
# annotators.
CallToolFn = Callable[[str, Dict[str, Any]], Awaitable[Any]]
EnricherFn = Callable[[Dict[str, Any], Any, CallToolFn], Awaitable[Any]]
_ENRICHERS: Dict[str, Dict[str, List[EnricherFn]]] = {}


def register_result_enricher(group: str, role: str, fn: EnricherFn) -> None:
    """Attach one async enricher to ``role`` within ``group``."""
    fns = _ENRICHERS.setdefault(group, {}).setdefault(role, [])
    if fn not in fns:
        fns.append(fn)


async def run_result_enrichers(
    tool_name: str,
    args: Dict[str, Any],
    result: Any,
    call_tool: CallToolFn,
    scope: FlavorScope = EMPTY_SCOPE,
) -> Any:
    """Run the enrichers ``scope`` puts in play for ``tool_name``."""
    fns: Optional[List[EnricherFn]] = None
    for group, key in scoped_keys(tool_name, scope):
        fns = _ENRICHERS.get(group, {}).get(key)
        if fns:
            break
    for fn in fns or ():
        try:
            result = await fn(args, result, call_tool)
        except Exception as exc:  # noqa: BLE001 — fail-open by contract
            logger.warning(
                f"result enricher for {tool_name!r} raised ({exc}); skipping"
            )
    return result


__all__ = [
    "AnnotatorFn",
    "CallToolFn",
    "EnricherFn",
    "register_result_annotator",
    "register_result_enricher",
    "run_result_annotators",
    "run_result_enrichers",
]
