"""Text rows: a reply queued on crm_message with no template and its words in
variables["text"], sent by the dispatcher as free text.

Pinned here: queue_message checks a text row's words and its number before
writing it; the dispatcher sends one through the adapter's reply face, and a
template row through its template face as before; the gate stops a text row
to someone who said STOP; a business-scoped id is never read as a phone;
and, on a real Postgres, a text row round-trips and one customer's text rows
are claimed one at a time, held by a sending row only while its claim is
fresh.

  CRM_WEBHOOK_TEST_DSN=postgresql:///crm_webhook_test uv run pytest \\
      tests/crm/test_text_rows.py

Unset, the DB-backed tests skip (tests/crm/conftest.py).
"""

import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import asyncpg
import httpx
import pytest

import app.crm.connectivity.messaging.outbound.queue as queue
from app.core.config.static import CRM_DISPATCH_TEXT_ROW_HOLD_SECONDS
from app.crm.connectivity.channels import registry
from app.crm.connectivity.db.decoders.message import decode_queued_message
from app.crm.connectivity.db.queries.message import (
    apply_outcome_query,
    claim_queued_messages_query,
    insert_message_query,
)
from app.crm.connectivity.messaging.outbound import dispatch
from app.crm.connectivity.messaging.shared import gate
from app.crm.connectivity.providers.whatsapp import adapter as whatsapp_module
from app.crm.connectivity.providers.whatsapp.payload.shared import to_meta_recipient
from app.crm.connectivity.schemas.message.shared import QueuedMessage
from app.crm.connectivity.vocabulary.reasons import (
    REASON_BAD_ADDRESS,
    REASON_SUPPRESSED,
)
from app.crm.connectivity.vocabulary.status import MESSAGE_ACCEPTED, MESSAGE_BLOCKED
from tests.crm.conftest import CRM_WEBHOOK_TEST_DSN as DSN
from tests.crm.doubles import stub_http
from tests.crm.test_connectivity_adapters import (
    _binding,
    _credential,
    _FakeAccessor,
    _installation,
    _patch_accessors,
    _patch_credential,
)

WORDS = "Your order ships tomorrow"
# The chat's number: every text row names the number it is sent from.
NUMBER = "5f0c2a8e-3b1d-4c7e-9a6f-2d8e4b1c0a93"
needs_db = pytest.mark.skipif(
    not DSN, reason="set CRM_WEBHOOK_TEST_DSN to run the DB-backed text-row tests"
)


def _text_proposal(**overrides: Any) -> Dict[str, Any]:
    fields: Dict[str, Any] = dict(
        merchant_id="shop",
        customer_id="c-1",
        channel="whatsapp",
        address="98765 43210",
        source_kind="agent",
        source_id=None,
        purpose_key="service.chat.reply",
        template_id=None,
        variables={"text": WORDS},
        dedupe_key="turn-1:0",
        binding_id=NUMBER,
    )
    fields.update(overrides)
    return fields


# --- queue_message ------------------------------------------------------------


def test_a_text_row_is_checked_and_queued_with_its_words(monkeypatch) -> None:
    """No template, the words in variables.text, and the producer's other
    keys stored as given."""
    written: List[tuple] = []

    async def fake_insert(*args: Any) -> Optional[str]:
        written.append(args)
        return "msg-1"

    monkeypatch.setattr(queue.message_accessor, "insert_message", fake_insert)
    variables = {"text": WORDS, "part": 0}
    message_id = asyncio.run(queue.queue_message(**_text_proposal(variables=variables)))
    assert message_id == "msg-1"
    (args,) = written
    assert args[3] == "+919876543210"
    assert (args[7], args[8]) == (None, variables)
    # The channel's limit itself fits.
    queue.validate_text_row(
        "whatsapp", "agent", "service.chat.reply", {"text": "x" * 4096}
    )


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"variables": {}}, "text row"),
        ({"variables": {"text": "   "}}, "text row"),
        ({"variables": {"text": "x" * 4097}}, "4096"),
        ({"channel": "sms"}, "channel_cannot_send_replies"),
        ({"source_kind": "workflow"}, "'agent', 'human'"),
    ],
)
def test_a_text_row_that_could_never_go_out_is_refused(
    monkeypatch, overrides, match
) -> None:
    """Refused before anything is written: no words, more than the channel's
    4,096 characters, a channel that carries no free text, or a producer
    other than Buddy or a teammate (a workflow's Send step sends templates
    only)."""
    monkeypatch.setitem(
        registry.CHANNELS,
        "sms",
        registry.Channel(gate_handle_kind="phone", registers_templates=True),
    )

    async def never(*args: Any) -> Optional[str]:
        raise AssertionError("must not write")

    monkeypatch.setattr(queue.message_accessor, "insert_message", never)
    with pytest.raises(ValueError, match=match):
        asyncio.run(queue.queue_message(**_text_proposal(**overrides)))


def test_a_text_row_that_names_no_number_is_refused(monkeypatch) -> None:
    """Her text rows go one at a time per number, matched exactly: a row
    with no number would neither hold back nor be held by one that names
    the primary, so two replies could go out together. Refused before
    anything is written."""

    async def never(*args: Any) -> Optional[str]:
        raise AssertionError("must not write")

    monkeypatch.setattr(queue.message_accessor, "insert_message", never)
    with pytest.raises(ValueError, match="binding_id is required"):
        asyncio.run(queue.queue_message(**_text_proposal(binding_id=None)))


# --- the dispatcher -----------------------------------------------------------


def _row(**overrides: Any) -> QueuedMessage:
    fields: Dict[str, Any] = dict(
        id="m-1",
        merchant_id="shop",
        customer_id="c-1",
        channel="whatsapp",
        sent_to_address="+919876543210",
        source_kind="agent",
        purpose_key="service.chat.reply",
        template_id=None,
        variables={"text": WORDS},
        dedupe_key="turn-1:0",
        binding_id="b-1",
        attempt=1,
        next_attempt_at=datetime.now(timezone.utc),
    )
    fields.update(overrides)
    return QueuedMessage(**fields)


class _RouteReads(_FakeAccessor):
    """The route's reads, counting the template registry's."""

    registry_reads = 0

    async def approved_templates_for_send(self, *args: Any, **kwargs: Any):
        self.registry_reads += 1
        return await super().approved_templates_for_send(*args, **kwargs)


async def _dispatch(
    monkeypatch, row: QueuedMessage, suppressed: bool = False
) -> Dict[str, Any]:
    """One row through the real dispatcher, send door and WhatsApp adapter;
    only the database and Meta's wire are stood in for."""
    seen: Dict[str, Any] = {}

    async def is_suppressed(handles: Dict[str, str]) -> bool:
        return suppressed

    async def record_outcome(*args: Any, **kwargs: Any) -> bool:
        seen.update(status=args[1], reason=args[2], provider_message_id=args[3])
        return True

    route_reads = _RouteReads(binding=_binding(), installation=_installation())
    _patch_accessors(monkeypatch, route_reads)
    _patch_credential(monkeypatch, _credential())
    posted = stub_http(
        monkeypatch,
        whatsapp_module,
        lambda r: httpx.Response(200, json={"messages": [{"id": "wamid.T"}]}),
    )
    monkeypatch.setattr(gate, "is_suppressed", is_suppressed)
    monkeypatch.setattr(dispatch.message_accessor, "apply_outcome", record_outcome)
    await dispatch._dispatch_one(row, 3)
    seen["posted"] = [json.loads(request.content) for request in posted]
    seen["registry_reads"] = route_reads.registry_reads
    return seen


async def test_the_dispatcher_sends_a_text_row_as_text(monkeypatch) -> None:
    """The words go to Meta as a text message, the registry is never read,
    and the row is written like any accepted send."""
    seen = await _dispatch(monkeypatch, _row())
    (body,) = seen["posted"]
    assert body["type"] == "text" and body["text"]["body"] == WORDS
    assert seen["registry_reads"] == 0
    assert (seen["status"], seen["provider_message_id"]) == (
        MESSAGE_ACCEPTED,
        "wamid.T",
    )


async def test_a_template_row_still_goes_out_as_a_template(monkeypatch) -> None:
    """A row with a template takes the template face, registry and all."""
    seen = await _dispatch(
        monkeypatch,
        _row(
            template_id="order_update_v1",
            variables={"1": "Priya"},
            source_kind="workflow",
            purpose_key="utility.order",
        ),
    )
    (body,) = seen["posted"]
    assert body["type"] == "template"
    assert body["template"]["name"] == "order_update_v1"
    assert seen["registry_reads"] == 1
    assert seen["status"] == MESSAGE_ACCEPTED


async def test_the_gate_stops_a_text_row_to_someone_who_said_stop(
    monkeypatch,
) -> None:
    """The same STOP check as a template: blocked, nothing posted."""
    seen = await _dispatch(monkeypatch, _row(), suppressed=True)
    assert seen["posted"] == []
    assert (seen["status"], seen["reason"]) == (MESSAGE_BLOCKED, REASON_SUPPRESSED)


async def test_a_business_scoped_id_is_never_read_as_a_phone(monkeypatch) -> None:
    """Meta's business-scoped user id, all digits or lettered: parsed as a
    phone, each is +911234567890, a stranger. So queue_message refuses it
    (no row), the gate refuses it before the STOP lookup, and Meta's
    recipient is never built from its digits. A phone still normalizes."""

    async def never_probed(handles: Dict[str, str]) -> bool:
        raise AssertionError(f"the STOP lookup was asked about {handles}")

    monkeypatch.setattr(gate, "is_suppressed", never_probed)
    for address in ("IN.1234567890", "IN.A1B2C3D4E5F6G7H8I9J0"):
        assert queue.normalize_address("whatsapp", address) is None
        assert await gate.gate(_row(sent_to_address=address)) == REASON_BAD_ADDRESS
        assert to_meta_recipient(address) is None
    assert queue.normalize_address("whatsapp", "+919876543210") == "+919876543210"


# --- a real Postgres ------------------------------------------------------------


async def _queue(
    conn: asyncpg.Connection,
    merchant: str,
    customer: uuid.UUID,
    dedupe_key: str,
    template_id: Optional[str] = None,
    variables: Optional[Dict[str, Any]] = None,
) -> str:
    """One row through the insert queue_message runs. Outside a transaction
    it commits on its own, so each row gets its own created_at."""
    query, values = insert_message_query(
        merchant,
        str(customer),
        "whatsapp",
        "+919800000001",
        "agent" if template_id is None else "workflow",
        None,
        "service.chat.reply" if template_id is None else "marketing.offer",
        template_id,
        variables if variables is not None else {"text": dedupe_key},
        dedupe_key,
        NUMBER if template_id is None else None,
    )
    return str(await conn.fetchval(query, *values))


async def _claim_in_turns(
    conn: asyncpg.Connection, merchant: str, turns: int
) -> List[List[QueuedMessage]]:
    """The shipped claim, ``turns`` times, each turn's rows settled as
    accepted before the next; only this merchant's rows are kept. All in one
    transaction that is rolled back, so a shared database's other queued
    rows are untouched."""
    claimed_by_turn: List[List[QueuedMessage]] = []
    transaction = conn.transaction()
    await transaction.start()
    try:
        for _ in range(turns):
            query, values = claim_queued_messages_query(
                100, CRM_DISPATCH_TEXT_ROW_HOLD_SECONDS
            )
            claimed = [
                decode_queued_message(row)
                for row in await conn.fetch(query, *values)
                if row["merchant_id"] == merchant
            ]
            claimed_by_turn.append(claimed)
            for message in claimed:
                query, values = apply_outcome_query(
                    message.id,
                    MESSAGE_ACCEPTED,
                    None,
                    f"wamid.{message.id}",
                    True,
                    message.attempt,
                    None,
                )
                assert await conn.fetchval(query, *values) is not None
    finally:
        await transaction.rollback()
    return claimed_by_turn


def _keys(claimed_by_turn: List[List[QueuedMessage]]) -> List[List[str]]:
    return [sorted(m.dedupe_key for m in turn) for turn in claimed_by_turn]


async def _with_customer(steps) -> None:
    """A fresh merchant and customer, and this test's rows deleted after."""
    merchant, customer = f"text-rows-{uuid.uuid4().hex[:8]}", uuid.uuid4()
    conn = await asyncpg.connect(DSN)
    try:
        await conn.execute(
            "INSERT INTO crm_customer (id, merchant_id) VALUES ($1, $2)",
            customer,
            merchant,
        )
        await steps(conn, merchant, customer)
    finally:
        await conn.execute("DELETE FROM crm_message WHERE merchant_id = $1", merchant)
        await conn.execute("DELETE FROM crm_customer WHERE merchant_id = $1", merchant)
        await conn.close()


@needs_db
async def test_a_text_row_round_trips_through_the_queue() -> None:
    """Written with no template and claimed with its words and extra keys."""

    async def steps(conn, merchant, customer) -> None:
        variables = {"text": WORDS, "part": 0}
        row_id = await _queue(conn, merchant, customer, "turn-1:p00", None, variables)
        ((claimed,),) = await _claim_in_turns(conn, merchant, 1)
        assert claimed.id == row_id
        assert (claimed.template_id, claimed.variables) == (None, variables)

    await _with_customer(steps)


@needs_db
async def test_one_customers_text_rows_are_claimed_one_at_a_time() -> None:
    """Two text rows to her in one claim give only the older, and a template
    row after them is claimed as always; once the older is settled, the next
    text row is claimable."""

    async def steps(conn, merchant, customer) -> None:
        await _queue(conn, merchant, customer, "turn-1:p00")
        await _queue(conn, merchant, customer, "turn-1:p01")
        await _queue(conn, merchant, customer, "run-1:ask", "offer_v1", {"1": "Priya"})
        assert _keys(await _claim_in_turns(conn, merchant, 2)) == [
            ["run-1:ask", "turn-1:p00"],
            ["turn-1:p01"],
        ]

    await _with_customer(steps)


@needs_db
async def test_text_rows_written_together_go_in_key_order() -> None:
    """Rows written in one transaction share a created_at, so the dedupe key
    orders them: p00 first, then p01, whichever was inserted first."""

    async def steps(conn, merchant, customer) -> None:
        async with conn.transaction():
            await _queue(conn, merchant, customer, "t:p01")
            await _queue(conn, merchant, customer, "t:p00")
        assert _keys(await _claim_in_turns(conn, merchant, 2)) == [
            ["t:p00"],
            ["t:p01"],
        ]

    await _with_customer(steps)


@needs_db
async def test_a_deferred_marketing_template_never_holds_back_a_text_row() -> None:
    """An older marketing template put back in the queue for later (as the
    chat hold does) is still queued, but only text rows hold a text row
    back: the teammate's reply goes now."""

    async def steps(conn, merchant, customer) -> None:
        offer = await _queue(conn, merchant, customer, "run-1:offer", "offer_v1", {})
        await conn.execute(
            "UPDATE crm_message SET next_attempt_at = now() + interval '5 minutes'"
            " WHERE id = $1",
            uuid.UUID(offer),
        )
        await _queue(conn, merchant, customer, "inbox:r1")
        assert _keys(await _claim_in_turns(conn, merchant, 1)) == [["inbox:r1"]]

    await _with_customer(steps)


@needs_db
async def test_a_sending_text_row_holds_the_next_only_under_a_fresh_claim() -> None:
    """A pod that dies mid-send leaves its row 'sending' until the stale
    sweep. Under a fresh claim it holds her next text row; under a claim
    older than the hold, the next goes without it."""

    async def steps(conn, merchant, customer) -> None:
        older = await _queue(conn, merchant, customer, "turn-1:p00")
        await _queue(conn, merchant, customer, "turn-1:p01")
        query, values = claim_queued_messages_query(
            100, CRM_DISPATCH_TEXT_ROW_HOLD_SECONDS
        )

        async def claim() -> List[str]:
            rows = await conn.fetch(query, *values)
            return [row["dedupe_key"] for row in rows if row["merchant_id"] == merchant]

        transaction = conn.transaction()
        await transaction.start()
        try:
            assert await claim() == ["turn-1:p00"]
            # p00 is 'sending' under a fresh claim, and its pod never answers.
            assert await claim() == []
            await conn.execute(
                "UPDATE crm_message"
                "   SET claimed_at = now() - make_interval(secs => $1::int + 1)"
                " WHERE id = $2",
                CRM_DISPATCH_TEXT_ROW_HOLD_SECONDS,
                uuid.UUID(older),
            )
            assert await claim() == ["turn-1:p01"]
        finally:
            await transaction.rollback()

    await _with_customer(steps)
