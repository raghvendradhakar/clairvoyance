# pyrefly: ignore-errors
# Duck-typed monkeypatching over ChatAgent internals — same limitation as
# tests/test_agent_step_events.py (whose harness this mirrors).
"""Plan-as-emission (Phase 2): the <plan> marker parser + the agent's
plan_started/plan_updated SSE wiring.

The model's plan is UX-advisory: parsed tolerantly (malformed → dropped,
never rendered), stripped from prose/persistence, labels resolved through
the same step-label registry as live step lines.
"""

from __future__ import annotations

from typing import Any, Dict, List

from pipecat.frames.frames import FunctionCallFromLLM
from pipecat.processors.aggregators.llm_context import LLMContext

import app.ai.voice.agents.breeze_buddy.chat.agent as agent_module
from app.ai.voice.agents.breeze_buddy.chat.agent import (
    approval as agent_approval,
    context as agent_context,
    core as agent_core,
    cycle as agent_cycle,
    render_ui as agent_render_ui,
    tooling as agent_tooling,
)
from app.ai.voice.agents.breeze_buddy.chat.llm import driver as llm_driver

# agent.py is a package of subsystem modules now — a patched seam must
# land on every submodule that calls it (autoflake prunes unused
# imports per module, hence the hasattr guard).
_AGENT_MODULES = (
    agent_core,
    agent_cycle,
    agent_approval,
    agent_render_ui,
    agent_context,
    agent_tooling,
)


def _patch_agent_attr(monkeypatch, name, value):
    for _mod in _AGENT_MODULES:
        if hasattr(_mod, name):
            monkeypatch.setattr(_mod, name, value)


from app.ai.voice.agents.breeze_buddy.chat.agent import ChatAgent, _PreparedTools
from app.ai.voice.agents.breeze_buddy.chat.steps.plan import PlanExtractor
from app.ai.voice.agents.breeze_buddy.template.types import TemplateModel

_NODE: Dict[str, Any] = {"name": "start", "functions": []}
_PREP = _PreparedTools(
    flow_config={}, global_funcs=[], tool_retention=None, tool_projection=None
)


# ---------------------------------------------------------------------------
# PlanExtractor
# ---------------------------------------------------------------------------


def test_extractor_strips_complete_plan_and_parses_it():
    ex = PlanExtractor()
    visible, plans = ex.feed(
        'Sure!\n<plan>["search_catalog","update_cart"]</plan>\nOn it.'
    )
    assert visible == "Sure!\n\nOn it."
    assert plans == [["search_catalog", "update_cart"]]


def test_extractor_handles_marker_split_across_chunks():
    ex = PlanExtractor()
    v1, p1 = ex.feed("Working. <pl")
    v2, p2 = ex.feed('an>["get_cart"]</pl')
    v3, p3 = ex.feed("an> done")
    assert (v1 + v2 + v3) == "Working.  done"
    assert p1 == [] and p2 == []
    assert p3 == [["get_cart"]]
    assert ex.flush() == ""


def test_extractor_drops_malformed_plan_silently():
    ex = PlanExtractor()
    visible, plans = ex.feed("<plan>not json</plan>ok")
    assert visible == "ok"
    assert plans == []
    # Non-string entries invalidate the whole declaration.
    visible, plans = ex.feed('<plan>["a", 3]</plan>')
    assert plans == []


def test_extractor_flush_releases_partial_prefix_as_prose():
    ex = PlanExtractor()
    visible, _ = ex.feed("total <pla")
    assert visible == "total "
    assert ex.flush() == "<pla"


def test_extractor_unterminated_block_is_dropped_on_flush():
    ex = PlanExtractor()
    visible, _ = ex.feed('<plan>["search_catalog"')
    assert visible == ""
    assert ex.flush() == ""


def test_extractor_caps_step_count():
    ex = PlanExtractor()
    body = ",".join(f'"t{i}"' for i in range(12))
    _, plans = ex.feed(f"<plan>[{body}]</plan>")
    assert len(plans[0]) == 8


# ---------------------------------------------------------------------------
# Agent wiring
# ---------------------------------------------------------------------------


def _make_agent() -> ChatAgent:
    template = TemplateModel.model_construct(
        id="tpl-1", name="t", flow={}, configurations=None
    )
    agent = ChatAgent(
        session_id="sess-1", template=template, llm=object(), template_vars={}
    )
    agent._turn_id = "turn-1"
    return agent


def _patch_db(monkeypatch) -> None:
    async def _noop(**_kwargs):
        return None

    _patch_agent_attr(monkeypatch, "insert_chat_message", _noop)
    _patch_agent_attr(monkeypatch, "update_chat_session_after_turn", _noop)
    _patch_agent_attr(monkeypatch, "upsert_agent_session_state_merge", _noop)


def _patch_stream(monkeypatch, cycles: List[List[tuple]]) -> None:
    calls = {"n": 0}

    async def _stream(_llm, _context, **_kwargs):
        script = cycles[calls["n"]]
        calls["n"] += 1
        for event in script:
            yield event

    monkeypatch.setattr(llm_driver, "stream", _stream)


def _patch_dispatch(monkeypatch, result: Any) -> None:
    async def _dispatch(self, _call, _node, _funcs, injected_args=None):
        return result, None

    monkeypatch.setattr(ChatAgent, "_dispatch_tool_call", _dispatch)


def _tool_call(name: str, call_id: str) -> FunctionCallFromLLM:
    return FunctionCallFromLLM(
        function_name=name, tool_call_id=call_id, arguments={}, context=None
    )


async def test_plan_declaration_emits_plan_started_and_strips_prose(monkeypatch):
    _patch_stream(
        monkeypatch,
        [
            [
                ("text", '<plan>["search_catalog","update_cart"]</plan>'),
                ("tool_call", _tool_call("search_catalog", "fc-1")),
            ],
            [("text", "Found it.")],
        ],
    )
    _patch_db(monkeypatch)
    _patch_dispatch(monkeypatch, {"products": []})
    agent = _make_agent()
    context = LLMContext(messages=[{"role": "user", "content": "find and add"}])
    events = [ev async for ev in agent._cycle_loop(context, dict(_NODE), _PREP)]

    plan = next(ev for ev in events if ev.event == "plan_started")
    assert [s["tool"] for s in plan.data["steps"]] == ["search_catalog", "update_cart"]
    # Labels come from the step-label registry (running form).
    assert plan.data["steps"][0]["label"] == "Searching the catalog"
    assert plan.data["turn_id"] == "turn-1"
    # The marker never leaks into the prose stream.
    tokens = "".join(ev.data["delta"] for ev in events if ev.event == "assistant_token")
    assert "<plan>" not in tokens
    # Plan precedes the first step_started.
    names = [ev.event for ev in events]
    assert names.index("plan_started") < names.index("step_started")


async def test_second_declaration_is_plan_updated(monkeypatch):
    _patch_stream(
        monkeypatch,
        [
            [
                ("text", '<plan>["search_catalog"]</plan>'),
                ("tool_call", _tool_call("search_catalog", "fc-1")),
            ],
            [
                ("text", '<plan>["update_cart"]</plan>'),
                ("tool_call", _tool_call("update_cart", "fc-2")),
            ],
            [("text", "Done.")],
        ],
    )
    _patch_db(monkeypatch)
    _patch_dispatch(monkeypatch, {"ok": True})
    agent = _make_agent()
    context = LLMContext(messages=[{"role": "user", "content": "go"}])
    events = [ev async for ev in agent._cycle_loop(context, dict(_NODE), _PREP)]
    names = [ev.event for ev in events]
    assert names.count("plan_started") == 1
    assert names.count("plan_updated") == 1


# ---------------------------------------------------------------------------
# One-step plans under plan_enforcement (live 2026-11-30, esthreall)
# ---------------------------------------------------------------------------


def test_extractor_drop_after_plan_hides_prose_after_any_plan():
    ex = PlanExtractor(drop_after_plan=True)
    v1, p1 = ex.feed('Let me find those tees for you.\n<plan>["search_catalog"]</plan>')
    v2, _ = ex.feed("\n purchases.")
    assert v1 + v2 == "Let me find those tees for you.\n"
    assert p1 == [["search_catalog"]]
    assert ex.flush() == ""
    # flush() ends the cycle: the next cycle's prose streams again.
    v3, _ = ex.feed("Here are the tees.")
    assert v3 == "Here are the tees."


def _enforced_agent() -> ChatAgent:
    agent = _make_agent()
    agent._plan_enforcement = True
    agent._plan_extractor.drop_after_plan = True
    return agent


def _prep_with(*names: str) -> _PreparedTools:
    from pipecat_flows import FlowsFunctionSchema

    funcs = [
        FlowsFunctionSchema(name=n, description="", properties={}, required=[])
        for n in names
    ]
    return _PreparedTools(
        flow_config={}, global_funcs=funcs, tool_retention=None, tool_projection=None
    )


def _patch_stream_recording(monkeypatch, cycles: List[List[tuple]]) -> List[Any]:
    allowed_seen: List[Any] = []
    calls = {"n": 0}

    async def _stream(_llm, _context, **kwargs):
        allowed_seen.append(kwargs.get("allowed_function_names"))
        script = cycles[calls["n"]]
        calls["n"] += 1
        for event in script:
            yield event

    monkeypatch.setattr(llm_driver, "stream", _stream)
    return allowed_seen


async def test_one_step_plan_typed_instead_of_called_forces_the_planned_tool(
    monkeypatch,
):
    # The exact prod reply (session d196dacf): opener, a one-step plan, then
    # the call written as TEXT and no real call.
    typed = (
        'Let me find that for you.\n<plan>["search_catalog"]</plan>\n'
        "operator:default_api:search_catalog{catalog:{query:Her | Contrast "
        "Stitch Shirt}}"
    )
    allowed_seen = _patch_stream_recording(
        monkeypatch,
        [
            [("text", typed)],
            [("tool_call", _tool_call("search_catalog", "fc-1"))],
            [("text", "Here it is.")],
        ],
    )
    _patch_db(monkeypatch)
    _patch_dispatch(monkeypatch, {"products": []})
    agent = _enforced_agent()
    context = LLMContext(messages=[{"role": "user", "content": "Her shirt"}])
    events = [
        ev
        async for ev in agent._cycle_loop(
            context, dict(_NODE), _prep_with("search_catalog")
        )
    ]

    tokens = "".join(ev.data["delta"] for ev in events if ev.event == "assistant_token")
    assert "Let me find that for you." in tokens
    assert "default_api" not in tokens
    # Cycle 2 is forced to the planned tool; the real search then runs.
    assert allowed_seen == [None, ["search_catalog"], None]
    assert any(ev.event == "step_started" for ev in events)
    assert "Here it is." in tokens


async def test_one_step_plan_with_a_real_call_hides_stray_text_and_forces_nothing(
    monkeypatch,
):
    # The exact prod reply (session 939a53d1): the stray " purchases." sat
    # after a one-step plan, and the real search ran in the same cycle.
    allowed_seen = _patch_stream_recording(
        monkeypatch,
        [
            [
                (
                    "text",
                    'Let me find those tees for you.\n<plan>["search_catalog"]'
                    "</plan>\n purchases.",
                ),
                ("tool_call", _tool_call("search_catalog", "fc-1")),
            ],
            [("text", "Here are our tees.")],
        ],
    )
    _patch_db(monkeypatch)
    _patch_dispatch(monkeypatch, {"products": []})
    agent = _enforced_agent()
    context = LLMContext(messages=[{"role": "user", "content": "tees"}])
    events = [
        ev
        async for ev in agent._cycle_loop(
            context, dict(_NODE), _prep_with("search_catalog")
        )
    ]

    tokens = "".join(ev.data["delta"] for ev in events if ev.event == "assistant_token")
    assert "Let me find those tees for you." in tokens
    assert "purchases" not in tokens
    assert allowed_seen == [None, None]


async def test_typed_plan_step_is_forced_at_most_once_per_turn(monkeypatch):
    typed = 'On it.\n<plan>["search_catalog"]</plan>\nsearch_catalog{query:x}'
    allowed_seen = _patch_stream_recording(
        monkeypatch,
        [
            [("text", typed)],
            # The forced cycle makes the call; the model then types again.
            [("tool_call", _tool_call("search_catalog", "fc-1"))],
            [("text", typed)],
            [("text", "Sorry, here is what I found.")],
        ],
    )
    _patch_db(monkeypatch)
    _patch_dispatch(monkeypatch, {"products": []})
    agent = _enforced_agent()
    context = LLMContext(messages=[{"role": "user", "content": "x"}])
    _ = [
        ev
        async for ev in agent._cycle_loop(
            context, dict(_NODE), _prep_with("search_catalog")
        )
    ]
    assert allowed_seen.count(["search_catalog"]) == 1


async def test_forced_plan_step_that_still_makes_no_call_ends_bounded(monkeypatch):
    # The forced cycle returns no call (Gemini MALFORMED_FUNCTION_CALL): the
    # existing fallback retries once unforced, then the turn ends. No loop.
    typed = 'Let me check.\n<plan>["search_catalog"]</plan>\nsearch_catalog{q:x}'
    allowed_seen = _patch_stream_recording(
        monkeypatch,
        [
            [("text", typed)],
            [("finish_reason", "MALFORMED_FUNCTION_CALL")],
            [("text", "I could not reach the catalog just now.")],
        ],
    )
    _patch_db(monkeypatch)
    _patch_dispatch(monkeypatch, {"products": []})
    agent = _enforced_agent()
    context = LLMContext(messages=[{"role": "user", "content": "x"}])
    events = [
        ev
        async for ev in agent._cycle_loop(
            context, dict(_NODE), _prep_with("search_catalog")
        )
    ]
    tokens = "".join(ev.data["delta"] for ev in events if ev.event == "assistant_token")
    assert allowed_seen == [None, ["search_catalog"], None]
    assert "search_catalog{" not in tokens
    assert "could not reach the catalog" in tokens


async def test_plan_naming_an_unknown_tool_forces_nothing(monkeypatch):
    allowed_seen = _patch_stream_recording(
        monkeypatch,
        [[("text", 'On it.\n<plan>["no_such_tool"]</plan>\nno_such_tool{}')]],
    )
    _patch_db(monkeypatch)
    _patch_dispatch(monkeypatch, {"ok": True})
    agent = _enforced_agent()
    context = LLMContext(messages=[{"role": "user", "content": "x"}])
    events = [
        ev
        async for ev in agent._cycle_loop(
            context, dict(_NODE), _prep_with("search_catalog")
        )
    ]
    tokens = "".join(ev.data["delta"] for ev in events if ev.event == "assistant_token")
    assert allowed_seen == [None]
    assert "no_such_tool" not in tokens


async def test_opener_before_a_typed_plan_step_is_saved_as_narration(monkeypatch):
    typed = (
        'Let me find that for you.\n<plan>["search_catalog"]</plan>\n'
        "operator:default_api:search_catalog{catalog:{query:x}}"
    )
    _patch_stream_recording(
        monkeypatch,
        [
            [("text", typed)],
            [("tool_call", _tool_call("search_catalog", "fc-1"))],
            [("text", "Here it is.")],
        ],
    )
    rows: List[Dict[str, Any]] = []

    async def _capture(**kwargs):
        rows.append(kwargs)
        return None

    async def _noop(**_kwargs):
        return None

    _patch_agent_attr(monkeypatch, "insert_chat_message", _capture)
    _patch_agent_attr(monkeypatch, "update_chat_session_after_turn", _noop)
    _patch_agent_attr(monkeypatch, "upsert_agent_session_state_merge", _noop)
    _patch_dispatch(monkeypatch, {"products": []})
    agent = _enforced_agent()
    context = LLMContext(messages=[{"role": "user", "content": "x"}])
    _ = [
        ev
        async for ev in agent._cycle_loop(
            context, dict(_NODE), _prep_with("search_catalog")
        )
    ]
    saved = [b for r in rows for b in (r.get("content_blocks") or [])]
    gate = next(
        r
        for r in rows
        if any(b.get("type") == "tool_use" for b in r.get("content_blocks") or [])
    )
    gate_text = [b for b in gate["content_blocks"] if b.get("type") == "text"]
    # Saved once, in front of the real search, as a visible bubble.
    assert gate_text and gate_text[0]["text"] == "Let me find that for you."
    assert gate_text[0].get("visibility") != "internal"
    assert not any("default_api" in (b.get("text") or "") for b in saved)
