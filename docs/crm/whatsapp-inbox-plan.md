# WhatsApp Inbox: build plan

Plan of record, 29 Nov 2026: the agent node. The design reference is the team's "Buddy WhatsApp Inbox" page (v6). Where the two differ, this plan wins; every difference is listed in [Decisions](#17-decisions).

## Contents

1. [Summary](#1-summary)
2. [Words used here](#2-words-used-here)
3. [Architecture](#3-architecture)
4. [The chat workflow](#4-the-chat-workflow)
5. [Who answers](#5-who-answers)
6. [How a message moves](#6-how-a-message-moves)
7. [Buddy's turn](#7-buddys-turn)
8. [Where the turn runs](#8-where-the-turn-runs)
9. [Handoff, take over and resolve](#9-handoff-take-over-and-resolve)
10. [The chat reconciler](#10-the-chat-reconciler)
11. [Data model](#11-data-model)
12. [Events](#12-events)
13. [The agent node and the Send step](#13-the-agent-node-and-the-send-step)
14. [Time limits](#14-time-limits)
15. [Contracts between modules](#15-contracts-between-modules)
16. [Edge cases](#16-edge-cases)
17. [Decisions](#17-decisions)
18. [PRs](#18-prs)
19. [Before it ships](#19-before-it-ships)
20. [Later](#20-later)
21. [Not building](#21-not-building)

## 1. Summary

- **A chat lives in Buddy's chat tables.** `chat_session` holds the chat (the session) and `chat_message` holds every line, from the customer, Buddy, a teammate or a workflow. Inbox-only tables are not used; 090 drops them.
- **One agent node runs the whole chat.** A workflow starts on her message to one of our numbers and goes to an agent node. The run parks there and does not move until the session ends:
  - **expired:** her last message is older than the node's `expire_after_minutes`, with or without a handoff. By default that is the channel's window: on WhatsApp, 24 hours, the customer-service window. The merchant can make it shorter;
  - **resolved:** after a handoff, a teammate resolved it, within the session.

  Then the run takes the node's `expired` or `resolved` arrow. With no arrow, the run ends.
- **Everything happens inside the node:**
  - Buddy answers each message she sends, at most `max_replies` times in one chat (40 by default);
  - the handoff: "connecting you", the holding reply, take-back when nobody comes;
  - the teammate's take over and resolve.

  Her messages never wake the run: the chat step POSTs her chat to the API pods, so the walker does nothing per message.
- **The node is channel-neutral:** any channel where she sends text and we reply in text (WhatsApp, Instagram, email). This build wires WhatsApp end to end.
- **Buddy's LLM call runs on the main API pods,** the same way web Assist's does. The agent node (her first message) and the chat step (each later one) POST `{chat_id}` to the API pods' internal route over the cluster Service. The request is only "chat X is owed a reply": what is owed is read from her lines. One API pod claims the chat (two claim columns on `chat_session`), answers 202 at once, and writes Buddy's reply in the background. There is no `chat_turn` table and no responder pod, and the walker and event worker never wait for a reply.
- **Replies are queued, never sent inline:**
  - each reply part goes onto `crm_message` as a text row (its words in `variables.text`), and the existing dispatcher sends it, as it sends templates;
  - Buddy's lines (and a teammate's) are saved in the same transaction as their `crm_message` rows; the row's ticks then show sent, delivered, read or failed on the line;
  - a send that fails keeps its line, shown "Not delivered" in the Inbox. Nothing is resent, and nothing else changes;
  - when Buddy itself fails for good, the chat goes to the team (handoff on), or she gets a short sorry line and the run exits as `reply_failed` (handoff off).
- **A teammate takes over from the Inbox**, replies and resolves. There is no hand back: once a teammate holds the chat, it stays with them until they resolve it or the session expires (her last message older than `expire_after_minutes`, with or without a handoff).
- **A once-a-minute reconciler, run with the walker,** catches what events and POSTs can lose: a chat owed a reply with no live claim, a take-back when no teammate came, a lost resolve.

## 2. Words used here

| Word | Meaning |
| --- | --- |
| chat | One `chat_session` row: one customer on one of our numbers, from her first message until the session expires or is resolved. |
| line | One `chat_message` row. |
| run | One trip of one customer through the workflow: a `crm_workflow_enrollment` row. |
| agent node | The workflow node that holds a chat session. Buddy answers every message there, the handoff happens there, and the run stays parked at it until the session expires or is resolved. |
| session | The chat the agent node holds: one `chat_session`, from her first message until it expires or is resolved. |
| turn | One reply Buddy writes for a chat: the background work behind one claim, from the quiet wait to the save. No row stores it. |
| owed line | A customer line after the chat's `answered_upto_idx` that no other workflow took and the event worker has finished. Buddy owes it a reply. |
| window | Meta's customer-service window: 24 hours after the customer's latest message. Free text is allowed only inside it. |
| marker | An `activity` line, such as "Priya took over". Never sent to the customer. |
| holder | The teammate in `assignee_user_id`. Only the holder replies. |
| claim | An API pod's hold on a chat while it writes Buddy's reply: `turn_claimed_until` is the hold, and `turn_claim` is its number, which fences the save. |
| doorbell | A wake-up that makes a loop act now instead of at its next poll: the POST for Buddy's reply, a Redis signal for the dispatcher. A lost one only delays. |
| text row | A `crm_message` row with no template and its words in `variables.text`. The dispatcher sends it as free text. |
| tick | Meta's status for a row we sent: sent, delivered, read or failed. It lives on `crm_message`. |
| her WhatsApp id | `customer_address`: her phone as +country digits, or Meta's business-scoped user id when Meta sends no phone. |

## 3. Architecture

Five places already exist; only the chat parts inside them are new.

```mermaid
flowchart LR
    C(["Customer on WhatsApp"]) -->|"message"| META["Meta Cloud API"]
    META -->|"webhook"| DOOR["API pod: webhook door<br/>saves crm_event_raw"]
    DOOR --> EW["Event worker pod"]
    subgraph EWS ["Event worker: for each message"]
        CS["Chat step<br/>find or start the chat,<br/>save the customer line"]
        WS["Workflow step<br/>wake or start the run,<br/>or mark the line taken"]
        CS --> WS
    end
    EW --> CS
    WS --> WK["Walker pod<br/>first message: walk to the agent node, park;<br/>later: only the node's timer and chat.resolved"]
    RC["Reconciler on the walker pods, once a minute<br/>owed chats, take-back, a lost chat.resolved"]
    WK -->|"agent node entered: stamp the chat,<br/>POST chat_id (cluster Service)"| TL
    CS -->|"her chat is at an agent node,<br/>message finished: POST chat_id"| TL
    RC -->|"re-POST chat_id"| TL
    WK -->|"Send step: a template, as today"| CM
    subgraph RP ["API pods (any one, picked by the Service)"]
        TL["Internal reply route<br/>claims the chat (turn_claim), answers 202"]
        TL -->|"background"| BT["Buddy's reply<br/>LLM + tools, as web Assist"]
    end
    BT -->|"one transaction: every part<br/>as a text row (text in variables)"| CM[("crm_message")]
    BT -->|"same transaction: Buddy's lines,<br/>answered_upto_idx, the release"| DB
    BT -.->|"Redis doorbell"| SL
    INBOX["API pod: Inbox API"] -->|"teammate reply and its line,<br/>one transaction"| CM
    subgraph DP ["Dispatcher pod (unchanged loop)"]
        SL["Send loop: templates and text rows,<br/>gate, retries"]
    end
    CM --> SL
    SL --> META
    META -->|"ticks: sent, delivered,<br/>read, failed"| DOOR
    subgraph EWT ["Event worker: for each tick"]
        TK["Tick step: move crm_message along"]
        LS["Line step: first tick of a workflow<br/>template row saves its line"]
        TK --> LS
    end
    EW --> TK
    LS --> DB[("chat_session<br/>chat_message")]
    CS --> DB
    RC --> DB
    INBOX <-->|"read and act"| DB
    INBOX -->|"chat events"| EW
```

| Part | Home | Writes | Calls |
| --- | --- | --- | --- |
| Chat step | A record consumer in `app/crm`, registered before the workflow consumer in `worker_main.py` | `chat_session`, `chat_message`, all through Buddy's data layer (`app/database`) | Identity handles; outreach contract for the agent node on a number; the internal POST, once her message is finished |
| Workflow step: start option, taken mark | `app/crm/outreach/entry.py` | `chat_message.taken_by_run`, through Buddy's data layer | `reply_attribution.py` |
| Agent node | `app/crm/outreach/nodes/agent.py`, a new listening node type | `chat_session.enrollment_id` and its settings (`metadata`); the chat id in the run's bookkeeping (`chat_session_open_<node>`); the chat's end at expiry | the internal POST; the walker's timer |
| Send step | `app/crm/outreach/nodes/send.py`, unchanged from release: a template, from the primary number | `crm_message` | `queue_message` |
| Internal reply route and reply runner | Buddy: the route in `app/api/routers/breeze_buddy/` (internal, not on the public ingress); the runner in `app/ai/voice/agents/breeze_buddy/chat/whatsapp/`; on every API pod | `chat_session` (the claim columns, `answered_upto_idx`, `waiting_since`), `chat_message` (Buddy's lines, markers), and `crm_message` through the contract, saved in one transaction | connectivity `queue_reply_parts` (inside that transaction) and the dispatcher's doorbell; record `record_event`; outreach run contracts |
| Chat reconciler | A once-a-minute task with the walker, on the CRM side (one walker pod per minute, under a Postgres advisory lock, so it needs no Redis) | `chat_session` and a marker (take-back), through Buddy's data layer; chat events | the internal route (re-POST); outreach run contract; `record_event` |
| Inbox API | Buddy: `app/api/routers/breeze_buddy/` | `chat_session`, `chat_message` (the teammate's lines, saved with their rows; markers) | `queue_reply_parts` (a teammate's text as one part, in the same transaction as its line); `queue_message` (an approved template from the chat's number); `record_event` |
| Line step: workflow template lines | A record consumer in `app/crm`, registered after the tick consumer, beside the chat step | `chat_message` (a workflow template's line), through Buddy's data layer | connectivity: the row behind a Meta id |
| Dispatcher: text rows | `app/crm/connectivity/messaging/outbound/dispatch.py` and the send door | `crm_message` as today | The reply body builder (#1551) |

Rules that keep the modules apart:

- `app/crm` never imports `app/ai` (`scripts/check_crm_boundaries.py` rule 4). It writes the chat tables only through `app/database`.
- Buddy calls CRM only through each module's `contracts.py`.
- Buddy's LLM call runs only on the API pods, in the background of the internal route. The walker and the event worker only POST `{chat_id}`, which takes milliseconds, so 200–300 events a second stay safe.
- Only the dispatcher calls Meta to send. The reply and the Inbox queue rows.

## 4. The chat workflow

Each WhatsApp number gets a starter copy when the merchant picks a Buddy agent. It is two nodes: a start and an agent node. The merchant can edit the agent node's settings, and can draw arrows from its `expired` and `resolved` exits to more steps, for example a feedback template after `resolved`.

```mermaid
flowchart TD
    S(["Start: message received on the Sales number<br/>(skips replies other workflows take)"]) --> A
    A[["Agent node: Buddy (Order help) on WhatsApp, from Sales<br/>answers every message, at most 40 replies; handoff on,<br/>take back after 10 min, holding reply at most every 5 min.<br/>The run stays here until the session ends."]]
    A -->|"expired: 24 h (1440 min) with no message from her"| E1(["Run ends<br/>(or the merchant's next step)"])
    A -->|"resolved: a teammate resolved it"| E2(["Run ends<br/>(or the merchant's next step)"])
    G(["Goal: order placed"]) -.->|"ends the run from any node"| E3(["Run ends: goal reached"])
```

The same workflow as the engine stores it:

```json
{
  "entry": [
    {"topic": "message.inbound", "start": "chat",
     "where": [{"field": "business_address", "op": "is", "value": "<Sales phone_number_id>"}],
     "ignore_workflow_replies": true}
  ],
  "reenter": true,
  "cooldown_hours": 0,
  "goals": [{"topics": ["orders/create"], "exit_reason": "goal_met"}],
  "nodes": [
    {"id": "chat", "type": "agent", "channel": "whatsapp", "binding_id": "<Sales>",
     "agent_id": "<Order help>",
     "handoff": {"enabled": true, "take_back_after_minutes": 10,
                 "holding_message": "Thanks! You're in the queue and someone will reply shortly.",
                 "holding_every_minutes": 5},
     "quiet_seconds": 2,
     "expire_after_minutes": 1440,
     "max_replies": 40}
  ],
  "edges": []
}
```

A merchant who wants a step after a resolve adds it with an arrow, for example `["chat", "feedback", "resolved"]` to a template Send step.

How the engine reads the agent node:

- **It parks the run.** `agent` is a new listening node, like a wait. Its answers are `expired` and `resolved`. An answer with no arrow ends the run as completed.
- **On entry:**
  - it stamps the chat with the run (`enrollment_id`);
  - it copies its settings into the chat's `metadata`, so the chat step, the reply and the reconciler read one copy;
  - it keeps the chat id in the run's bookkeeping (`chat_session_open_<node>`, which no event can overwrite);
  - it arms its timer;
  - it POSTs the chat, so Buddy answers the message that started the run. A repeated walk does the same again harmlessly: the stamp is the same, and a second POST finds a live claim or nothing owed.
- **Her later messages don't wake the run.** The chat step sees her chat is held by a parked agent node and POSTs the chat. The walker does nothing per message.
- **The timer is the session's deadline:**
  - it is set to her latest customer line plus the node's `expire_after_minutes`, with or without a handoff;
  - `expire_after_minutes` defaults to the channel's conversation limit (connectivity's `ConversationLimits.window_hours`: 24 h, 1440 minutes, on WhatsApp). The merchant can lower it, from 5 minutes up to the channel's window, never past it: free text isn't allowed after the window.

  When it fires, the walker re-reads the chat. A newer line from her re-arms the timer. Otherwise the session expires: the chat ends as `expired`, and the run takes `expired`, whoever had the chat.
- **`chat.resolved`** moves a run parked at its agent node, matched on the chat id the node keeps in the run's bookkeeping, out by `resolved`. The node always listens for it; the merchant can't remove it.
- **`chat.handoff_requested` and `chat.claimed`** never move the run. The handoff is the node's own business.
- **One open run per customer per workflow** (migration 058) keeps a second run out while the session is open.
- **The node is channel-neutral.** It names a channel and a number. Publishing refuses a channel that isn't wired (only WhatsApp in this build).

Every path through it:

| Path | What happens | Run ends as |
| --- | --- | --- |
| She keeps chatting | Buddy answers each message or burst; the run stays at the agent node | still running |
| She places an order | The goal ends the run from any node | goal reached |
| She asks for a person; a teammate takes it and resolves | Buddy replies "connecting you" and the chat waits. Her messages get the holding reply, then silence once a teammate holds it. Resolve ends the session, and the run leaves by `resolved`. | finished the flow, or the `resolved` arrow's next step |
| She asks for a person; nobody comes in 10 minutes | The reconciler takes the chat back. Buddy's reply opens with "Our team is busy right now. I'll keep helping you here.", or sends that line alone if she wrote nothing since | still running |
| A teammate takes over without Buddy asking | Buddy stays quiet until Resolve; then the same as above | as above |
| Buddy reaches `max_replies` in the chat | Handoff on: Buddy hands off once ("connecting you"), and the chat is never taken back. Handoff off: one marker, and Buddy stays quiet in that chat | still running |
| Buddy fails for good (retries spent, or out of credits) | Handoff on: the team, as above. Handoff off: the fixed line "Sorry, something went wrong. Please try again in a moment.", then the run ends | `reply_failed` (handoff off) |
| The workflow is paused or archived | Buddy stops answering in the chat | paused: still running; archived: ejected |
| She sends nothing for the session's length (24 h by default), whoever has the chat (Buddy, waiting for a person, or a teammate) | The session expires: the chat ends, and the run leaves by `expired` | finished the flow, or the `expired` arrow's next step |
| She writes after the session ended | A new chat and a new run; Buddy answers first | — |

After an early run end (`reply_failed`, a goal, an archive, the run's age limit), the chat stays open with no run and no timer. It reads as ended once her last line is older than its `expire_after_minutes`: a predicate the Inbox's views and who-answers read, not a sweep. If she writes before that, her message starts a new run on it; if she writes after, the chat step ends it (`expired`) and opens a new one.

## 5. Who answers

Who answers is never stored as a word. It is read from three facts on the chat row, which each action changes in one guarded update.

```mermaid
stateDiagram-v2
    state "Buddy answers" as Buddy
    state "Waiting for a person" as Waiting
    state "A teammate holds it" as Human
    state "Resolved or closed" as Ended
    [*] --> Buddy: her first message on the number
    Buddy --> Waiting: Buddy hands off, asked or failed (waiting_since set)
    Waiting --> Human: Take over (assignee set, waiting_since cleared)
    Buddy --> Human: Take over without Buddy asking
    Waiting --> Buddy: take back after the agent node's time (reconciler)
    Human --> Ended: Resolve (ended, reason resolved)
    Waiting --> Ended: Resolve
    Buddy --> Ended: her last message older than the session length (expired)
    Waiting --> Ended: her last message older than the session length (expired)
    Human --> Ended: her last message older than the session length (expired)
    Ended --> [*]: her next message starts a new chat
```

```sql
CASE WHEN s.status = 'ENDED'              THEN 'ended'
     WHEN s.assignee_user_id IS NOT NULL  THEN 'human'
     WHEN s.waiting_since IS NOT NULL     THEN 'waiting'
     ELSE 'buddy' END
```

A session ends on its agent node's timer, never by a sweep:

- The walker wakes the parked run at the deadline, re-reads the chat, and ends the session only if it really has been quiet that long (CRM law 10: the deadline is the run's own timer, and the end is read from the lines).
- If the timer is late, the chat step still ends a chat past its `expire_after_minutes` when her next message arrives, then starts a new chat.

## 6. How a message moves

```mermaid
sequenceDiagram
    autonumber
    participant C as Customer
    participant M as Meta
    participant D as Webhook door (API pod)
    participant E as Event worker
    participant T as API pod (internal reply route)
    participant B as Buddy task
    participant Q as crm_message
    participant X as Dispatcher
    C->>M: "size 9"
    M->>D: webhook
    D->>D: save crm_event_raw (Meta id is the dedupe key)
    D->>M: 200 OK
    E->>E: chat step: find or start her chat, save the customer line (WhatsApp time)
    E->>E: workflow step: mark the line taken if another run took it
    E->>E: stamp the message finished (processed_at)
    E->>E: the pass commits, then for each chat it saw parked at an agent node
    E->>T: POST /internal/chat/reply {chat_id} (internal token, not awaited)
    T->>T: she is owed a reply, so claim: turn_claim + 1, hold 60 s, only if no live claim
    T-->>E: 202 accepted (200 busy if another reply holds it, 204 if nothing is owed)
    T->>B: background reply
    B->>B: read the chat row: open, the run on its agent node, Buddy answers
    B->>B: wait for 2 s of quiet after her latest line (at most 10 s)
    B->>B: read her owed lines and the history, check the window and max_replies
    B->>B: run Buddy
    B->>Q: one transaction: every part (text in variables, dedupe chat:id:uptoN:pNN), Buddy's lines with their ids, answered_upto_idx, one credit, the release
    B->>X: Redis doorbell
    B->>B: re-check after the release: nothing new is owed
    X->>Q: claim the row, gate (STOP, consent)
    X->>M: send as text from the chat's number
    M-->>X: accepted, Meta id stored on the row
    M-->>C: Buddy's reply
    M->>D: tick webhook: sent
    E->>Q: tick step: the row moves to sent
    E->>E: Buddy's line already exists, and the Inbox shows its tick from crm_message
```

Her first message also starts the run: the walker walks it to the agent node, which stamps the chat, copies its settings (the agent included), keeps the chat id in the run's bookkeeping, arms the timer and POSTs the chat. Every later message is POSTed by the chat step, as above; the walker isn't involved.

A teammate's reply skips the claim: the Inbox queues it with `queue_reply_parts` (one part) and saves the teammate's line in the same transaction.

Lines and ticks:

- **Ticks live on `crm_message` only.** The event worker's tick consumer (`connectivity/messaging/shared/receipts.py`) moves a row along accepted, sent, delivered and read, never back. `failed` is taken only from accepted or sent. Each time is stamped once.
- **A line points at its row** (`chat_message.message_id`), so the Inbox shows ticks from `crm_message` and nothing is copied.
- **Buddy's and a teammate's lines are saved in the same transaction as their rows:** the reply (or the Inbox) queues the parts and saves one line per part with its `crm_message` id. A send that fails later keeps its line, and the Inbox shows it "Not delivered" from its tick. Nothing is resent, and nothing else changes: no team, no exit.
- **The line step runs right after the tick consumer and writes lines only for workflow template sends.** On the first sent, delivered or read tick of a template row with no line on a chat's number, it saves the line once (one line per `message_id`). The words are the template's name and values; we never store a guess at Meta's render. It is not a backstop: Buddy's and a teammate's lines are never missing, because they are saved with their rows.
- **Meta's accept isn't delivery.** 131047 (window closed) and 131026 (undeliverable) arrive later as a `failed` tick. Buddy's or a teammate's line then shows it failed, and Buddy's history leaves it out. A workflow template that fails before any sent tick gets no line.

## 7. Buddy's turn

```mermaid
flowchart TD
    CL0["Claimed: turn_claim + 1,<br/>turn_claimed_until = now + 60 s"] --> R{"1. Read the chat row"}
    R -->|"ended, or the run is off its agent node<br/>(workflow paused or archived)"| REL["Release the claim"]
    R -->|"a teammate holds it"| REL
    R -->|"waiting for a person"| HO{"Holding reply already sent for her latest line,<br/>or within holding_every_minutes?"}
    HO -->|"yes"| REL
    HO -->|"no"| HS["Save the holding text row (chat:id:holdN),<br/>its line, a marker and the release, in one transaction"]
    R -->|"open, Buddy answers"| Q["2. Wait for quiet: quiet_seconds after her latest line,<br/>never past 10 s from the start. Renew the claim every 20 s"]
    Q --> OW{"3. Read the owed lines and the history.<br/>Anything owed?"}
    OW -->|"none"| TB{"After a take-back,<br/>with no Buddy line since?"}
    TB -->|"no"| REL
    TB -->|"yes"| BUSY["The busy line alone (chat:id:busyN),<br/>free, no agent run"]
    OW -->|"yes"| WIN{"4. Window open?"}
    WIN -->|"no"| NS["One marker per owed batch,<br/>move answered_upto_idx (the team sees it), release"]
    WIN -->|"yes"| MX{"5. Under max_replies?<br/>(Buddy's p00 rows in the chat)"}
    MX -->|"no, handoff on"| MH["Hand off once: waiting_since, marker,<br/>'connecting you' (no agent run).<br/>The chat is never taken back"]
    MX -->|"no, handoff off"| MQ["Stay quiet: one marker per owed batch,<br/>move answered_upto_idx, release"]
    MX -->|"yes"| AD{"Her address sendable?<br/>(+phone, a business-scoped id isn't yet)"}
    AD -->|"no"| GA["No model call, no handoff (nobody can reach her yet):<br/>a marker for the team, and the run ends as reply_failed"]
    AD -->|"yes"| LLM["6. Run Buddy on the history<br/>(text only, approvals declined).<br/>After a take-back it opens with<br/>'Our team is busy right now. I'll keep helping you here.'"]
    LLM -->|"error or no credits"| RT{"Retries left?<br/>(10 s, then 30 s)"}
    RT -->|"yes"| LLM
    RT -->|"no"| GU{"Handoff on?"}
    GU -->|"yes"| TEAM["Sorry-for-the-delay line (chat:id:sorryN),<br/>marker, chat waits for the team"]
    GU -->|"no"| SORRY["The fixed line (chat:id:sorryN): 'Sorry, something<br/>went wrong. Please try again in a moment.'"]
    LLM -->|"agent asked for a person"| HOFF["Handoff: waiting_since (once),<br/>marker, 'connecting you'"]
    LLM -->|"reply"| SAVE["7. One transaction, only if turn_claim is still ours<br/>and no teammate holds the chat:<br/>the crm_message rows (a reply's parts are chat:id:uptoN:pNN),<br/>Buddy's lines with their message ids, answered_upto_idx,<br/>one credit (Buddy's own reply only), the release"]
    HOFF --> SAVE
    TEAM --> SAVE
    SORRY --> SAVE
    BUSY --> SAVE
    MH --> SAVE
    SAVE -->|"after the sorry line"| END["End the run as reply_failed<br/>(outreach contract)"]
    SAVE --> BELL["8. Ring the dispatcher (Redis doorbell).<br/>chat.handoff_requested after a handoff"]
    END --> BELL
    HS --> BELL
    BELL --> RC{"9. After the release: is a line<br/>newer than those it read owed?"}
    REL --> RC
    NS --> RC
    MQ --> RC
    GA --> RC
    RC -->|"yes"| CL{"Claim again<br/>(only if no live claim)"}
    CL -->|"won"| R
    CL -->|"another reply holds it"| DONE(["Done"])
    RC -->|"no"| DONE
```

How a turn behaves:

- **Bursts:** a reply waits `quiet_seconds` (2 s) after the customer's latest line, and never past 10 s from its start. Five quick messages get one reply.
- **The run must still be on its agent node.** A paused or archived workflow means Buddy stops: the reply releases and says nothing.
- **Waiting for a person:** the holding reply goes at most once per message of hers (keyed `chat:<chat_id>:hold<her latest idx>`) and at most every `holding_every_minutes`. It doesn't move `answered_upto_idx`, so after a take-back Buddy answers what she said while waiting.
- **After a take-back** (a take-back marker with no Buddy line after it), the reply opens with "Our team is busy right now. I'll keep helping you here." If nothing is owed, it sends that line alone (`chat:<chat_id>:busy<take-back marker idx>`), free, with no agent run.
- **Window closed:** one marker per owed batch, and `answered_upto_idx` moves past the batch, so the team sees it and the reconciler doesn't POST it again.
- **A message during a turn:**
  - It is saved at once and becomes an owed line. Its POST answers 200 busy.
  - The reply moves `answered_upto_idx` only to the lines it read.
  - After its release, the reply checks again: if a line newer than those it read is owed, it claims again and answers it. Checking after the release means a message that landed in between is never left unanswered: either its POST found no live claim and claimed, or the re-check sees it.
  - On replay, a customer line that landed between Buddy's tool call and its result is moved after the result. The model always sees a call followed by its result.
- **What Buddy remembers:** customer lines, its own lines (queued ones too, so the next reply sees its own last reply before any tick), the teammate's lines with their name, and template or workflow lines. Never markers, never lines another workflow took, and never undelivered lines (failed, blocked, dead). The history is filtered before its limit is applied.
- **Text only:**
  - Markdown becomes WhatsApp formatting.
  - Replies longer than 4,096 characters split at a paragraph, then a line, then a word.
  - A photo or voice note with no text gets a fixed "I can only read text" line. No merchant setting holds this text yet.
  - A reaction is saved without a reply. A reply with only reactions owed moves the mark and releases.
- **Tools needing approval** are declined with a result Buddy can read, and Buddy tells the customer it can't do that here.
- **`max_replies`** (40 by default) is the most replies Buddy writes in one chat, counted as Buddy's `:p00` rows in the chat. It guards against auto-reply loops (another bot answering Buddy) and runaway cost. At the limit:
  - handoff on: Buddy hands off once ("connecting you", no agent run), and the reconciler never takes back a chat at its limit;
  - handoff off: one marker per owed batch, `answered_upto_idx` moves past it, and Buddy stays quiet in that chat.
- **The save is one transaction,** fenced on `turn_claim`: the `crm_message` rows, Buddy's lines with their message ids, `answered_upto_idx`, one credit and the release. A pod that lost its claim writes nothing, and a crash before the commit leaves nothing half-saved. The rows' dedupe keys:
  - a reply's parts: `chat:<chat_id>:upto<idx>:p<NN>`, zero-padded;
  - the holding reply: `chat:<chat_id>:hold<her latest idx>`;
  - the sorry line: `chat:<chat_id>:sorry<upto idx>`;
  - the busy line alone: `chat:<chat_id>:busy<take-back marker idx>`.
- **Sending is the dispatcher's.** The reply rings the dispatcher's Redis doorbell, so the send starts at once; without Redis, the dispatcher's next poll sends it. A customer's text rows on one number go one at a time, in order: the claim skips a text row while an older text row to her on that number is queued or sending (templates never hold one back). A `sending` row older than about a minute (its dispatcher pod died) no longer holds her later rows. Meta's 131056 (too many too fast) is retried by the dispatcher's own ladder.
- **No wait for a tick.** Buddy's lines are written at once, so the next reply sees Buddy's queued reply in its history and doesn't repeat itself.
- **Buddy fails for good** (retries spent, out of credits): the team when handoff is on, as before; when off, the fixed line "Sorry, something went wrong. Please try again in a moment.", then the run ends as `reply_failed`.
- **Billing:** one credit per reply that queued Buddy's own answer, in the save's transaction. Holding lines, the sorry lines, the busy line alone, the "I can only read text" line, the "connecting you" at the limit (keyed `chat:<id>:handoff<upto idx>`), and replies that end in a marker are free.

## 8. Where the turn runs

Buddy's replies run on the main API pods, the same way web Assist's LLM calls do. The request is internal HTTP inside the cluster: no Redis is needed for the call.

```mermaid
flowchart TD
    W(["Walker (agent node entered), event worker (her later message, once finished)<br/>or reconciler (a lost POST, a lapsed hold, take-back)"]) --> P["POST http://&lt;api-service&gt;.clairvoyance.svc.cluster.local/internal/chat/reply<br/>body chat_id, internal token, 2 s timeout"]
    P -->|"the Service picks one API pod"| TK{"Token good?"}
    TK -->|"no"| U["401"]
    TK -->|"yes"| OW{"Is she owed a reply?<br/>(an owed line, or a take-back<br/>still waiting for its busy line)"}
    OW -->|"no"| N["204 nothing owed"]
    OW -->|"yes"| CL{"Claim: one conditional update,<br/>turn_claim + 1, hold 60 s,<br/>only if no live claim"}
    CL -->|"another reply holds it"| BUSY["200 busy: its re-check after<br/>the release picks up the new message"]
    CL -->|"claimed"| ACC["202 accepted, in milliseconds"]
    ACC --> RUN["Background reply (section 7):<br/>renew the hold every 20 s,<br/>save only if turn_claim is still ours"]
    RUN --> RC{"After the release: a newer line owed?"}
    RC -->|"yes"| CL2{"Claim again"}
    CL2 -->|"claimed"| RUN
    CL2 -->|"another reply holds it"| STOP(["Done"])
    RC -->|"no"| STOP
    P -.->|"timeout or error: only logged"| REC["The reconciler re-POSTs a chat owed a reply<br/>with no live claim, within a minute"]
```

How it works:

- **The address:** the API pods already sit behind a Kubernetes Service, one stable internal address that spreads requests across them. We call DragonTTS the same way (`http://dragontts.beta.svc.cluster.local`). The URL lives in config, like `DRAGONTTS_URL`. In prod the CRM pods (namespace `crm`) and the API pods (namespace `clairvoyance`) are in the same GKE cluster.
- **Safety:** the traffic never leaves the cluster, and the route isn't on the public ingress. An internal token guards it, checked in constant time; a bad token gets 401. DevOps can add a network rule so only the `crm` namespace may call it.
- **The body is only the chat id.** The request means only "chat X is owed a reply". The pod reads everything else from the database: the chat, her owed lines, the agent and the settings (both in the chat's `metadata`).
- **The answers:** 202 accepted (this pod claimed it); 200 busy (another reply holds it, and its re-check will pick up the new message); 204 nothing owed (no owed line, and no take-back waiting for its busy line); 401 a bad token.
- **The POST goes after the caller's commit, and nobody waits for its answer.** The event worker's pass commits up to 100 events at once, so her line counts as finished only then. The chat step collects the chat ids, and the pass POSTs them after its commit, as it already does for discovered topics. The walker POSTs the chat after it has persisted the run parked at its agent node. Sent earlier, the API pod would find nothing owed or the run not yet on the node, answer 204, and leave the reply to the reconciler. Each POST runs in the background with a 2 s timeout, so a slow API pod never holds the event worker's transaction or the walker's loop. A lost one is re-sent by the reconciler within a minute.
- **The claim lives on the chat row:** `turn_claimed_until` is the hold and `turn_claim` is the claim number, which fences the save. A pod that lost its claim can't save anything.

How it survives failures:

- **A lost POST** (API down, a timeout, a 5xx): her line stays owed, and the reconciler re-POSTs the chat within a minute.
- **A deploy:** on shutdown the pod releases its claims and re-POSTs each chat to the Service. Kubernetes has already taken the terminating pod out of the Service, so another pod takes them at once.
- **A crash or a stall:** the hold lapses, and the reconciler re-POSTs the chat. Nothing was saved (the save is one transaction), so the next claim answers in full. A stalled pod that wakes later can't save: `turn_claim` has moved on.
- **Several POSTs for one burst:** only one claim wins. The others answer 200 busy.
- **A message during the save:** the re-check after the release answers it.

```mermaid
sequenceDiagram
    participant E as Event worker
    participant A1 as API pod 1
    participant DB as chat_session
    participant R as Reconciler (walker)
    participant A2 as API pod 2
    participant Q as crm_message
    E->>A1: POST chat 77
    A1->>DB: claim: turn_claim 5, hold until now + 60 s
    A1-->>E: 202
    A1->>A1: wait for quiet, run Buddy
    Note over A1: pod 1 stalls and stops renewing, the hold lapses
    R->>A2: chat 77 is owed a reply with no live claim, so POST it
    A2->>DB: claim: turn_claim 6
    A2->>A2: run Buddy on the same owed lines
    A2->>Q: one transaction: chat:77:upto12:p00 and p01, the lines, the mark, one credit, the release
    A1->>DB: save, only if turn_claim is still 5
    DB-->>A1: refused, nothing written
```

Capacity:

- **No cap on replies per API pod.** Each pod logs its in-flight replies. A burst of broadcast replies shares the pod with the webhook door and web Assist, so watch that number.
- **More API pods add up,** because claims share nothing but the database.
- **The autoscaler scales on HTTP load,** not chat load.
- **Fire-and-forget calls on the walker were considered and rejected.** They would share the walker's event loop, DB pool and memory, have no backpressure, lose replies on a deploy, and cross the `app/crm` → `app.ai` boundary.

## 9. Handoff, take over and resolve

```mermaid
sequenceDiagram
    participant C as Customer
    participant B as Buddy reply
    participant S as chat_session
    participant R as Run (parked at the agent node)
    participant P as Teammate (Inbox)
    C->>B: "Can I change the delivery address?"
    B->>S: waiting_since = now, marker "Buddy asked for a person"
    B->>C: "Sure, connecting you to our team"
    B-->>R: chat.handoff_requested (the run doesn't move)
    C->>B: "are you there?": the chat step POSTs the chat (the run doesn't move)
    B->>S: reads: waiting for a person
    B->>C: "Thanks! You're in the queue..." (at most once per message of hers, and every 5 min)
    P->>S: Take over (first click wins), marker
    P-->>R: chat.claimed (the run doesn't move)
    C->>B: "hello?": the chat step POSTs, the reply reads that a teammate holds the chat and stays quiet
    P->>C: reply queued on crm_message with its line, in one transaction, sent by the dispatcher
    P->>S: Resolve: ended, reason resolved (refused if she wrote after what the teammate saw)
    P-->>R: chat.resolved: the run leaves the agent node by resolved
```

| Action | What changes | Guard | Event | The run |
| --- | --- | --- | --- | --- |
| Take over | holder = me, `waiting_since` cleared, marker | Open and nobody holds it; the first click wins | `chat.claimed` | doesn't move |
| Reply | Queued as a text row (`queue_reply_parts`, one part), with the teammate's line, in one transaction | Only the holder, on an open chat: free text inside the window. An ended chat takes no reply; the Inbox can still send an approved template from the chat's number. A request id makes a double click send once. | — | — |
| Resolve | Chat ended with reason resolved; marker | The holder or an admin; refused if she wrote after the last line the teammate saw | `chat.resolved` | leaves the agent node by `resolved`: the node always hears it |

### The Inbox API

Buddy's routes (`app/api/routers/breeze_buddy/inbox/`, PR 14), under Buddy's prefix (`${agent}` in loom's `endpoints.ts`). They use the console's login (`get_current_user_with_rbac`) and the merchant-access check from #1508. Every call names `merchant_id`. Times are ISO 8601 UTC. Loom #435 builds the Inbox on exactly this, and #436 the agent node in the builder.

Errors follow the repo's FastAPI convention, `{"detail": {...}}`:

- a 409 or 403 carries a `reason`: `held` (with `holder`), `ended`, `window_closed`, `unreachable` (her id is a business-scoped one, P12), `new_message` (with `line`), `not_holder`, or `exists` (with `workflow_id`);
- a 422 carries `{"detail": {"problems": [...]}}`.

The views:

| View | Chats in it |
| --- | --- |
| `buddy` | Open, nobody holds it, not waiting |
| `waiting` | `waiting_since` set and nobody holds it |
| `mine` | Held by the caller |
| `team` | Held by another teammate |
| `ended` | Ended (resolved or expired) |

`counts` has `buddy`, `waiting`, `mine` and `team`. There is no count for `ended`.

| Call | Request | Answer |
| --- | --- | --- |
| List chats | `GET /inbox/chats?merchant_id&view&binding_id&enrollment_id&before&limit` (view default `waiting`). With `enrollment_id`, `view` is ignored and the answer is that run's chat, whatever its state. | `{chats: [ChatSummary], counts: {buddy, waiting, mine, team}, next_before}`, newest activity first |
| One chat | `GET /inbox/chats/{chat_id}?merchant_id` | `ChatDetail` |
| Its lines | `GET /inbox/chats/{chat_id}/lines?merchant_id&before_idx&after_idx&limit` (`after_idx` for the stream's resync) | `{lines: [Line], next_before_idx}`, newest first; markers included |
| Take over | `POST /inbox/chats/{chat_id}/take-over` `{merchant_id}` | 200 `ChatDetail`; 409 `{"detail": {"reason": "held", "holder": {id, name}}}` when someone holds it; 409 `{"detail": {"reason": "ended"}}` |
| Reply | `POST /inbox/chats/{chat_id}/reply` `{merchant_id, request_id, text}`, or `{merchant_id, request_id, template_id, variables}`, where `template_id` is the template's name (what `crm_message.template_id` stores) | 202 `{line: Line}` (the line is saved with its row, its tick `queued`); 403 `{"detail": {"reason": "not_holder"}}`; 409 `{"detail": {"reason": "ended"}}` for text to an ended chat; 409 `{"detail": {"reason": "window_closed"}}` for text after the window; 409 `{"detail": {"reason": "unreachable"}}` when her id is a business-scoped one, which nothing can send to yet (P12); 422 `{"detail": {"problems": [...]}}` for a bad body or template. The same `request_id` twice sends once. |
| Resolve | `POST /inbox/chats/{chat_id}/resolve` `{merchant_id, seen_upto_idx}` | 200 `ChatDetail`; 409 `{"detail": {"reason": "new_message", "line": Line}}` when she wrote after `seen_upto_idx`; 403 `{"detail": {"reason": "not_holder"}}` when neither the holder nor an admin |
| Live updates | `GET /inbox/stream?merchant_id` (server-sent events) | `ready` on connect, then a comment heartbeat every 25 s. `chat.updated {chat: ChatSummary}`, `line.added {chat_id, line: Line}`, `line.tick {chat_id, message_id, tick: Tick}`. On reconnect, the client re-reads the list and the open chat's lines with `after_idx` set to its last idx. |
| Templates for a chat's number | the existing template list (loom #372), filtered to templates approved on the chat's `binding_id` | as today |
| Agents a merchant may use | `GET /inbox/agents?merchant_id` | `[{id, name}]`: the merchant's active agents that can chat, and the ones its reseller shares with it |

The shapes:

```text
ChatSummary  id, binding_id, business_address (our number's phone_number_id),
             number_label (the number's display label or phone), channel,
             customer {id, name | null, address, phone | null},
             who_answers (buddy | waiting | human | ended),
             assignee {id, name} | null, waiting_since | null,
             last_line {text, sender_type, at}, owed (lines Buddy owes),
             window_closes_at, last_activity_at, status, ended_reason
ChatDetail   ChatSummary + agent {id, name} | null (null when the agent was purged),
             run {id, workflow_id, workflow_name} | null
Line         idx, sender_type (customer | bot | human | workflow | activity),
             sender {id, name} | null, text, created_at,
             message_id | null, tick: Tick | null, taken_by_run | null
Tick         status (queued | sending | accepted | sent | delivered | read |
             failed | blocked | dead), reason | null,
             sent_at, delivered_at, read_at
```

`number_label` saves the Inbox from reading bindings.

The numbers page (PR 15 adds these):

| Call | Request | Answer |
| --- | --- | --- |
| Chat workflows by number | `GET /workflows/chat-numbers?merchant_id` | `[{binding_id, business_address, workflow_id \| null, agent_id \| null, status \| null}]`. `status` is the workflow's (`live`, `paused`, `draft`); `workflow_id` and `status` are null when the number has no chat workflow. |
| Pick an agent | `POST /workflows/starter-chat` `{merchant_id, binding_id, agent_id}` | 201 `{workflow_id}`; 404 no such number or agent; 409 `{"detail": {"reason": "exists", "workflow_id": id}}` when a live chat workflow already runs on the number; 422 `{"detail": {"problems": [...]}}` when publishing is refused |
| Its numbers | the existing bindings read (`GET /bindings`, connectivity) | each binding also carries its display phone number beside `phone_number_id` (its `address`) |

The run analytics report counts `reply_failed` per stage, beside its other exit reasons (PR 11).

## 10. The chat reconciler

Chat events are recorded "fail open", and a POST can be lost, so once a minute a check runs with the walker, on the CRM side (one walker pod per minute, under a Postgres advisory lock, so it needs no Redis), over open WhatsApp chats:

| What it finds | What it does |
| --- | --- |
| A Buddy chat (nobody holds it, not waiting) owed a reply (an owed line, or a take-back still waiting for its busy line), its run on an agent node of a live workflow, with no live claim: a lost POST, or a pod that died holding it | POSTs the chat again; the next claim takes it with a new claim number |
| A chat waiting for a person past the agent node's take-back time, with nobody holding it, under its `max_replies` (a chat at its limit is never taken back) | Clears `waiting_since` and saves a take-back marker in one guarded update (no row means a teammate took it first), then POSTs the chat. Buddy's reply opens with "Our team is busy right now. I'll keep helping you here.", or sends that line alone (free, no agent run) if nothing is owed |
| A resolved chat whose run is still parked at its agent node (the `chat.resolved` event was lost) | Records `chat.resolved` again, with a fresh id |
| An open chat with an owed line and no run, once her old run has left its agent node (she wrote in the gap after a resolve or a late timer, when the open-run rule refused a new run) | Starts the chat workflow's run on it, as her message would have, and POSTs the chat |

It no longer resends failed replies, saves missing lines or records `chat.unanswered`: nothing is resent, Buddy's and a teammate's lines are saved with their rows, and her message starts a run through the normal entry.

## 11. Data model

```mermaid
erDiagram
    chat_session ||--o{ chat_message : "lines"
    crm_channel_binding ||--o{ chat_session : "our number"
    crm_customer ||--o{ chat_session : "customer"
    crm_workflow_enrollment |o--o{ chat_session : "run driving it"
    crm_message |o--o| chat_message : "send record and ticks"
    crm_event_raw |o--o| chat_message : "her message as it arrived"
    chat_session {
        uuid id PK
        text channel "web or whatsapp"
        uuid template_id "empty on WhatsApp chats"
        text merchant_id "required outside web"
        uuid binding_id "our number"
        text customer_address "her WhatsApp id"
        uuid customer_id
        uuid enrollment_id "run driving the chat"
        text assignee_user_id "the holder"
        timestamptz waiting_since
        int answered_upto_idx
        int turn_claim "claim number, one more per claim"
        timestamptz turn_claimed_until "the 60 s hold"
        jsonb metadata "the agent node settings, copied on entry"
        text status "ACTIVE IDLE ENDED"
        text ended_reason
    }
    chat_message {
        uuid session_id PK
        int idx PK
        text role "user or assistant"
        text content
        text sender_type "customer bot human workflow activity"
        text sender_user_id
        text provider_message_id "Meta id of her message"
        uuid message_id "our crm_message send"
        uuid taken_by_run "another run took it"
        timestamptz created_at "WhatsApp time for hers"
    }
```

Migration 091 (PR 4) adds:

| Table | Column or rule | Why |
| --- | --- | --- |
| `chat_session` | `binding_id`, `customer_address`, `customer_id` | Find her open chat on our number; replies leave from this number; link the CRM customer |
| `chat_session` | `enrollment_id` | The reconciler checks the run; the Runs tab links run and chat |
| `chat_session` | `assignee_user_id`, `waiting_since` | Who holds it, and when Buddy asked for a person |
| `chat_session` | `answered_upto_idx` | The last of her lines already handled: what Buddy owes is after it |
| `chat_session` | `turn_claim integer NOT NULL DEFAULT 0`, `turn_claimed_until timestamptz` | The claim: one live reply per chat, its number fencing the save. There is no `chat_turn` table |
| `chat_session` | `template_id` may be empty; a CHECK that website chats still have one | WhatsApp chats keep the agent in `metadata`, so purging an agent can't delete them |
| `chat_session` | merchant required outside web; `resolved` and `expired` end reasons (the ended-reason CHECK); `customer_address` format (+phone or business-scoped id) | Tenancy; Resolve; expiry; one format for her id |
| `chat_session` | One open WhatsApp chat per (merchant, number, `customer_address`) | Her messages land in one chat |
| `chat_message` | `sender_type`, `sender_user_id` | Who wrote each line; what Buddy remembers |
| `chat_message` | `provider_message_id`, one per chat | A repeated webhook is saved once |
| `chat_message` | `message_id`, one per chat | Ticks; a send is recorded once |
| `chat_message` | `taken_by_run` | Buddy never answers a line another workflow took |
| `crm_workflow_enrollment` | `reply_failed` exit reason (outreach's CHECK, amended as 063 did) | A chat run whose Buddy reply failed for good with handoff off |

New CHECKs on existing tables are `NOT VALID`, so the migration doesn't scan old rows.

Every writer, website chat included, numbers its line like this. The second statement gets a fresh snapshot after the lock, so `MAX(idx)` sees the line the lock holder just saved:

```sql
BEGIN;
SELECT id FROM chat_session WHERE id = $1 FOR NO KEY UPDATE;
INSERT INTO chat_message (session_id, idx, role, content, sender_type, ...)
VALUES ($1, (SELECT COALESCE(MAX(idx) + 1, 0) FROM chat_message WHERE session_id = $1), ...);
COMMIT;
```

The claim, its renewal and its release. `$2` is the claim number the claim returned; the save checks it again under the chat lock before it writes:

```sql
-- claim: one conditional update, only if no live claim
UPDATE chat_session
SET turn_claim = turn_claim + 1, turn_claimed_until = now() + interval '60 seconds'
WHERE id = $1 AND (turn_claimed_until IS NULL OR turn_claimed_until < now())
RETURNING turn_claim;
-- renew, every 20 s
UPDATE chat_session SET turn_claimed_until = now() + interval '60 seconds'
WHERE id = $1 AND turn_claim = $2;
-- release, inside the save's transaction or alone
UPDATE chat_session SET turn_claimed_until = NULL
WHERE id = $1 AND turn_claim = $2;
```

Questions the rows answer:

| Question | Read from |
| --- | --- |
| Who answers her next message? | `status`, `assignee_user_id`, `waiting_since` |
| Is her window open? | Her latest customer line's `created_at` plus 24 hours; Meta's refusal 131047 is the final word |
| When does the session expire? | Her latest customer line's `created_at` plus `expire_after_minutes` from `metadata` |
| Does Buddy owe her a reply? | A customer line after `answered_upto_idx` with no `taken_by_run`, whose message the event worker finished; or a take-back marker with no Buddy line after it (the busy line is owed) |
| Is a reply running for the chat? | `turn_claimed_until` later than now |
| How many replies has Buddy written in the chat? | Buddy's `:p00` rows in the chat |
| Was our line delivered or read? | `chat_message.message_id` → `crm_message` |
| Which chat did a run hold? | The run's bookkeeping (`chat_session_open_<node>`), and `chat_session.enrollment_id` |

## 12. Events

All have source `chat` and are recorded through record's `record_event`. Each has its own external id, so a second take-over is never dropped as a repeat. `business_address` and the customer's address are declared, so they reach the run and waits can match on them.

| Topic | When | Payload | Moves a run? |
| --- | --- | --- | --- |
| `chat.handoff_requested` | Buddy asks for a person, or hands off on a failure or at `max_replies` | session_id, enrollment_id, business_address, customer_address, customer_phone, reason, summary | No |
| `chat.claimed` | A teammate takes over | session_id, enrollment_id, business_address, customer_address, customer_phone, user_id | No |
| `chat.resolved` | The holder or an admin resolves, or the reconciler re-records a lost one | ..., user_id, automatic | Yes: the run leaves its agent node by `resolved` |

There is no `chat.unanswered`: her message starts a run through the normal entry.

## 13. The agent node and the Send step

The agent node's fields:

| Field | Default | Meaning |
| --- | --- | --- |
| `channel` | — | The channel the session is on. This build wires `whatsapp`; publishing refuses a channel that isn't wired. |
| `binding_id` | the primary | Our number. In a chat workflow it must be the start's number. |
| `agent_id` | — | The Buddy agent that answers. It must exist, be active, belong to the merchant (or its reseller) and be able to chat. |
| `handoff.enabled` | off | Buddy may ask for a person |
| `handoff.take_back_after_minutes` | 10 | When the reconciler takes the chat back if nobody came; never for a chat at its `max_replies` |
| `handoff.holding_message`, `holding_every_minutes` | the text, 5 | What a waiting customer hears, and how often: at most once per message of hers, and at most every this many minutes |
| `quiet_seconds` | 2 | Wait this long after her latest line before answering (capped at 10 s) |
| `expire_after_minutes` | the channel's conversation limit (connectivity's `ConversationLimits.window_hours`; 1440 on WhatsApp) | The session's length: it expires this long after her latest line, with or without a handoff, and the chat ends as `expired`. From 5 minutes up to the channel's window. |
| `max_replies` | 40 | The most replies Buddy writes in one chat (its `:p00` rows), from 1 to 200. It guards against auto-reply loops and runaway cost. At the limit: one handoff and no take-back (handoff on), or one marker per owed batch and silence (handoff off). |

Its exits are `expired` and `resolved`. An exit with no arrow ends the run.

Rules for the agent node:

- **A chat workflow** starts on her message to one number (`message.inbound` where `business_address` is that number) and has exactly one agent node, on that number. Publishing refuses a second live chat workflow on the number, and so does resuming a paused one. It also refuses `on_publish: migrate` on a chat workflow: open runs and their chats keep the settings of the version they started on (P42).
- **On entry**, the node:
  - stamps the chat's `enrollment_id` with the run;
  - copies its settings into `chat_session.metadata`;
  - keeps the chat id in the run's bookkeeping (`chat_session_open_<node>`, which no event can overwrite);
  - arms its timer at her latest line plus `expire_after_minutes`;
  - POSTs the chat to the internal reply route.
- **While parked,** the node hears only its timer and `chat.resolved`. The chat step POSTs the chat for her later messages.
- **It never sends anything itself.** Buddy's reply queues text rows, and the dispatcher sends them.

The Send step is unchanged from release: a template, sent from the merchant's primary number. There is no free-text mode and no number chooser on it.

- A template step after the agent node (say a feedback message after `resolved`) goes from the primary number. If the chat's number isn't the primary, the customer gets it from a different number. Choosing a Send step's number is [Later](#20-later).
- The marketing hold stays in the dispatcher: a marketing message to a customer whose open chat on that number is held or awaited is deferred and retried later.

## 14. Time limits

| Limit | Default | Set in |
| --- | --- | --- |
| Quiet before Buddy answers a burst | 2 s, never past 10 s from the reply's start | Agent node (`quiet_seconds`) |
| Holding reply interval | 5 min, and at most once per message of hers | Agent node |
| Take-back when no teammate comes | 10 min; never for a chat at its `max_replies` | Agent node |
| Session length | her latest line plus `expire_after_minutes`, with or without a handoff: by default the channel's window, 24 h (1440 min) on WhatsApp; from 5 min up to the window | Agent node (`expire_after_minutes`); its default and ceiling are the channel's (connectivity's `ConversationLimits.window_hours`) |
| Buddy's replies in one chat | 40, from 1 to 200 | Agent node (`max_replies`) |
| A run's age limit | none in the starter; a merchant's own still applies | Workflow exits |
| Claim hold, retries | 60 s, renewed every 20 s while working; 10 s then 30 s, 3 tries | Server config |
| The internal POST | after the caller's commit, not awaited, 2 s timeout; a lost one is re-sent by the reconciler within a minute | Server config |
| Replies per API pod | no cap; each pod logs its in-flight replies | — |
| Reconciler | every minute, with the walker | Server config |
| A `sending` row stops holding her later text rows | after about a minute | Dispatcher config |

## 15. Contracts between modules

| Module | Contract | Used by |
| --- | --- | --- |
| connectivity | `queue_message` with an optional number: a template, or a text row (no template, words in `variables.text`) | The Inbox (approved templates from the chat's number); Send steps (templates, from the primary) |
| connectivity | `queue_reply_parts`: a reply's parts as text rows, inside the caller's transaction | Buddy's replies (the one-transaction save); the Inbox's teammate reply (one part, with its line) |
| connectivity | The dispatcher's Redis doorbell: the dispatcher listens (PR 8), a reply rings it (PR 12) | Buddy's replies |
| connectivity | The row behind a Meta id: number, address, source, words | The line step |
| connectivity | The status of the row behind a line | Buddy's history (undelivered lines left out), the Inbox's ticks |
| connectivity | The channel's conversation limits (`ConversationLimits.window_hours`) | The agent node (the default and ceiling of `expire_after_minutes`), replies (the window check) |
| outreach | The live chat workflow on a number and its agent node's settings; whether a chat's run is parked at an agent node | The chat step |
| outreach | Whether a run is open, where, and whether its workflow is live | The reconciler, replies |
| outreach | End a run with a reason | A reply that fails for good with handoff off |
| record | `record_event` for the chat events; whether a message is finished | Replies, the Inbox, the reconciler |
| Buddy (API pods) | `POST /internal/chat/reply {chat_id}`, internal token: 202 accepted, 200 busy, 204 nothing owed, 401 a bad token | The agent node, the chat step, the reconciler |
| Buddy's data layer (`app/database`) | Chat and line reads and writes; the claim, its renewal and release | Every writer of the chat tables |

## 16. Edge cases

The ids start with P (for plan), so they never clash with the design page's E01–E127 or the agent-node page's A01–A28.

| # | Case | What happens |
| --- | --- | --- |
| P01 | "hi", "black sneakers?", "size 9", "price?" within 4 s | One reply, after 2 s of quiet |
| P02 | She types non-stop | Buddy starts at most 10 s after the reply claimed the chat |
| P03 | She writes while Buddy is writing | One more reply right after, covering only what is new |
| P04 | Her line lands between Buddy's tool call and its result | Replay moves it after the result |
| P05 | Meta delivers the same message twice | Saved once (the Meta id is unique in the chat and in `crm_event_raw`) |
| P06 | Messages arrive out of order | A reply reads its owed lines sorted by WhatsApp time; the window uses the newest |
| P07 | Photo, voice note, sticker or location with no text | A fixed "I can only read text" line, once per reply (free) |
| P08 | A reaction | Saved, no reply |
| P09 | She taps or quotes another workflow's message | That run takes it if it is open and its step takes the message; the line is marked taken and Buddy skips it. Otherwise it is owed, and Buddy answers |
| P10 | She types an answer another workflow is waiting for | The same rule: Buddy skips a line another run took |
| P11 | A reply starts before the event worker finished her message | An unfinished line isn't owed: the route answers 204, or the reply releases. The chat step POSTs once the message is finished, and the reconciler catches the rest within a minute |
| P12 | A WhatsApp user with a username, and no phone from Meta | The chat is keyed on her business-scoped id. Sending to that id is [Later](#20-later), for Buddy and teammates alike. So the reply checks her address before running the agent, makes no model call and never hands off, since a teammate couldn't reach her either. It saves a marker for the team ("Can't reply yet: WhatsApp username with no phone"), and the run ends as `reply_failed`. The Inbox disables the composer on such a chat and shows that reason, and the reply route answers 409 `unreachable` |
| P13 | A foreign number such as Singapore's 10 digits | Read as "+" plus her WhatsApp id, never as +91 |
| P14 | A number with no chat workflow | Nothing is saved, as for workflows today |
| P15 | She writes to two of our numbers | Two chats and two runs |
| P16 | She writes after the session ended (resolved or expired) | A new chat (the open-chat lookup skips ended chats) and a new run; Buddy answers first. If she wrote in the gap before the walker moved the old run, the open-run rule (058) refuses the new run, and the once-a-minute check starts it once the old run has left |
| P17 | Her customer record is merged | Chats are keyed on her WhatsApp id, so she keeps one chat |
| P18 | Her message is processed hours late | The window counts from WhatsApp's time; if it has closed, Buddy sends nothing and the team sees one marker per owed batch |
| P19 | She has said STOP | The gate blocks every send; a marker says why |
| P20 | An API pod dies, stalls or is redeployed mid-reply | On a deploy it releases the claim and re-POSTs the chat; on a crash or stall the hold lapses and the reconciler re-POSTs. Nothing was saved, so the next claim answers in full. A stalled pod that wakes can't save: `turn_claim` has moved on |
| P21 | A pod crashes during the save | The save is one transaction: the rows, lines, mark, credit and release all land, or none do and the next claim answers again |
| P22 | Two pods claim at the same moment | The conditional update on the chat row lets one win; the other answers 200 busy |
| P23 | Buddy or the model fails | Retried 10 s, then 30 s. After 3 tries: handoff on, the chat goes to the team; handoff off, the sorry line and the run exits as `reply_failed` (P62) |
| P24 | Out of credits | The same as a failure |
| P25 | A tool needs approval | Declined; Buddy says it can't do that here |
| P26 | A reply over 4,096 characters | Split at a paragraph, then a line, then a word |
| P27 | A part refused with 131056 | The dispatcher's ladder retries it; her later text rows wait their turn |
| P28 | A teammate takes over while Buddy's reply is running or its parts are queued | A reply still being written isn't saved or charged: the save checks that nobody holds the chat, under the same lock. Parts already queued are dropped by the dispatcher's chat hold, their lines show it, and Buddy's history leaves them out |
| P29 | Her window closes mid-reply | Meta refuses with 131047; the part's line shows failed by its tick. Nothing is resent; the session ends on its timer |
| P30 | A send is blocked or fails | Its line stays, and the Inbox shows it "Not delivered" from its tick; Buddy's history leaves it out. Nothing is resent, and nothing else changes: no team, no exit |
| P31 | Buddy asks for a person twice | One handoff; `waiting_since` is set once |
| P32 | Nobody takes the chat in 10 minutes | The reconciler clears `waiting_since`, guarded, saves a take-back marker and POSTs the chat. Buddy's reply opens with "Our team is busy right now. I'll keep helping you here.", or sends that line alone (free, no agent run) if she wrote nothing since. A chat at its `max_replies` is never taken back |
| P33 | Take back and Take over at the same moment | The guarded update decides; if the teammate won, nothing is POSTed, and a reply already running reads the holder and stays quiet |
| P34 | A chat event is lost | Replies read the chat row first, so Buddy never talks over a teammate. A lost `chat.resolved` is re-recorded by the reconciler, so the run still leaves by `resolved` |
| P35 | Two teammates click Take over | The first wins; the second sees who has it |
| P36 | A double click on Send | Sent once: the request id is the send's key |
| P37 | Resolve as she writes | Refused; the teammate sees the new message first |
| P38 | A teammate wants Buddy back on a chat they hold | Not built: there is no hand back. A chat a teammate holds ends when they resolve it (the run leaves by `resolved`) or when the session expires (by `expired`) |
| P39 | A teammate wants to reply after the session expired | The chat ended as `expired` (at the latest when her window closed), so it takes no reply. The Inbox can still send an approved template from the chat's number; her reply opens a new chat |
| P40 | A marketing message comes due while a teammate is chatting | The dispatcher defers it |
| P41 | Two chat workflows on one number | Publishing refuses the second, and so does resuming a paused one |
| P42 | The workflow is edited mid-chat | Open runs keep their version, and their chats keep its settings: publishing refuses `on_publish: migrate` on a chat workflow |
| P43 | Website chat | Unchanged. Website and voice routes refuse WhatsApp chats; idle cleanup skips them. |
| P44 | An agent is purged | WhatsApp chats don't carry its id, so they stay; the Inbox shows the chat with no agent |
| P45 | Redis is down | Replies don't need it: the POST and the reconciler carry them, and the dispatcher's next poll sends what a missed doorbell didn't wake. The Inbox's live view resyncs when Redis is back |
| P46 | She writes again before Buddy's last reply has a tick | No wait: Buddy's lines are written with their rows, so the next reply sees its own queued reply in the history and doesn't repeat itself |
| P47 | She writes again within the session | Buddy answers; the run stays at the agent node, and the session now lasts `expire_after_minutes` from this message |
| P48 | The session's timer fires, but she wrote just before | The walker re-reads the chat and re-arms the timer; nothing ends |
| P49 | A teammate holds the chat and she goes quiet | The session still expires `expire_after_minutes` after her last message (24 h by default), and the run leaves by `expired`. A Resolve before then leaves by `resolved` |
| P50 | A step after `resolved` or `expired`, such as a feedback message | It runs after the session ended; past the window only a template can go |
| P51 | An agent node on a channel that isn't wired | Publishing refuses it |
| P52 | Two agent nodes in one chat workflow | Publishing refuses it |
| P53 | 200–300 events a second | Her messages don't wake the run; the walker only walks first messages, timers and resolves, and never runs the LLM |
| P54 | The internal POST fails (API down, timeout, 5xx) | Only logged; her line stays owed and the reconciler re-POSTs the chat within a minute |
| P55 | A burst sends several POSTs for one chat | One claims and answers 202; the others answer 200 busy. The holder waits out the quiet period |
| P56 | She writes while Buddy's reply is running | The POST answers 200 busy. Her line stays owed; the holder's re-check after its release sees it and claims again |
| P57 | A burst of broadcast replies, with no cap | Many replies run on the API pods beside the webhook door and web Assist; each pod logs its in-flight replies |
| P58 | A call to the internal route without the token, or from outside the cluster | Refused with 401; the route isn't on the public ingress |
| P59 | Buddy reaches `max_replies` in one chat (say another bot keeps answering it) | Counted as Buddy's `:p00` rows. Handoff on: Buddy hands off once ("connecting you", no agent run), and the reconciler never takes it back. Handoff off: one marker per owed batch, and Buddy stays quiet in that chat. 40 by default, from 1 to 200 |
| P60 | The workflow is paused or archived mid-chat | The reply reads that the run is no longer on an agent node of a live workflow and stops quietly; her lines stay owed. A resumed workflow's run is back on its node, and the reconciler POSTs the chat. Archiving ejects the run, so her next message starts a run through the normal entry, if a live chat workflow is on the number |
| P61 | One of Buddy's or a teammate's lines failed, was blocked or went dead | It stays in the Inbox, shown by its tick, and is left out of Buddy's history, so Buddy never builds on words she didn't get |
| P62 | Buddy fails for good with handoff off (retries spent, or out of credits) | She gets the fixed line "Sorry, something went wrong. Please try again in a moment.", then the run ends as `reply_failed`. Her next message starts a run through the normal entry, and Buddy tries again |
| P63 | A business-scoped id made only of digits (`IN.1234567890`) | A bug in #1552 read it as a phone number (`+911234567890`). An address shaped `XX.…` is refused before phone parsing, so nothing goes to a stranger's number |
| P64 | A text row stuck in `sending` on a dead dispatcher pod | A bug in #1552 held back her later text rows until the 15-minute stale sweep. The one-at-a-time hold ignores a `sending` row older than about a minute |
| P65 | Her message lands just as a reply releases its claim | The reply re-checks after its release: either her POST found no live claim and claimed, or the re-check sees her line and claims again. It is never left unanswered |
| P66 | The POST would reach the API pod before her line or the parked run is committed | It doesn't: the event worker POSTs after its pass commits, and the walker after it persists the run. Neither waits for the answer |
| P67 | A run ends early (a goal, an archive, its age limit) and she never writes again | The chat reads as ended once her last line is older than its `expire_after_minutes`, so it leaves the Inbox's open views; nothing sweeps it |

## 17. Decisions

| Decision | Choice | Why |
| --- | --- | --- |
| Where chats live | Buddy's chat tables; 090 drops the inbox-only tables | One list serves Buddy, the Inbox and the run drawer |
| Who runs the conversation | One workflow per number with one agent node, a new node type that holds the session | The run parks until the session expires or is resolved; everything about the chat, the handoff included, is the node's |
| Handoff | Inside the agent node: it doesn't move the run; Buddy's reply reads the chat; the reconciler does take-back when nobody comes, and the reply then opens with the busy line, or sends it alone (free) when nothing is owed | No team waits to get stuck; robust to lost events |
| Her messages | POSTed to the API pods by the chat step; they never wake the run | The walker does nothing per message |
| Session end | Expired: the agent node's timer at her latest line plus `expire_after_minutes`, with or without a handoff, re-checked when it fires. Its default is the channel's window (24 h on WhatsApp); the merchant can lower it to 5 minutes. The chat ends as `expired` (a new end reason in 091). Resolved: a teammate, after a handoff | Free text stops at the window anyway; a merchant may want shorter sessions; no sweep (law 10); a step can follow either exit |
| Hand back | Not built: once a teammate holds a chat, it ends when they resolve it (`resolved`) or when the session expires (`expired`) | One way out of a handoff; Buddy never re-enters a chat a person is handling |
| Where Buddy's LLM call runs | The main API pods, the same way web Assist does: an internal route (`POST {chat_id}` over the cluster Service, internal token) answers 202 and writes the reply in the background | No responder deployment; the walker and event worker only POST |
| The reply request | Only "chat X is owed a reply": her lines after `answered_upto_idx`, not taken by another run, finished by the event worker. No `chat_turn` table: the claim is two columns on `chat_session` (`turn_claim`, `turn_claimed_until`). The POST is the doorbell; the reconciler re-sends a lost one | What is owed is already on the lines, so there is nothing to keep in sync; correctness never depends on one HTTP call |
| The route's answers | 202 accepted, 200 busy, 204 nothing owed, 401 a bad token | The caller only logs; busy means the holder's re-check will answer |
| A message during a reply | The reply re-checks after its release and claims again if a newer line is owed | A message that landed in between is never left unanswered |
| The save | One transaction, only if `turn_claim` is still ours and no teammate holds the chat (`assignee_user_id IS NULL`, checked under the same lock): the `crm_message` rows (`chat:<chat_id>:upto<idx>:p<NN>`), Buddy's lines with their ids, `answered_upto_idx`, one credit, the release | No half-saved reply; a pod that lost its claim, or a reply overtaken by a take-over, writes and charges nothing |
| Dedupe keys | A reply's parts `chat:<chat_id>:upto<idx>:p<NN>`; the holding reply `chat:<chat_id>:hold<her latest idx>`; the sorry line `chat:<chat_id>:sorry<upto idx>`; the busy line alone `chat:<chat_id>:busy<take-back marker idx>` | Each send is keyed on what it answers, so a repeat is one row |
| How replies are sent | Queued on `crm_message` with the words in `variables`; the existing dispatcher sends them; the reply rings the dispatcher's Redis doorbell | One sender; the turn only queues replies; the send starts at once |
| Who saves our line | Buddy's and a teammate's lines are saved in the same transaction as their `crm_message` rows; the line step writes lines only for workflow template sends | The line shows at once; its tick shows delivery or failure; no backstop needed |
| A failed send | Not resent, and nothing else changes (no team, no exit): its line stays, and the Inbox shows it "Not delivered" | A late resend would land out of order, after her newer messages |
| Buddy's history | Leaves out markers, lines another workflow took, and undelivered lines (failed, blocked, dead) | Buddy never builds on words she didn't get |
| Replies in one chat | `max_replies`, 40 by default (1 to 200), counted as Buddy's `:p00` rows; at the limit, one handoff and no take-back (handoff on), or one marker per owed batch and silence (off) | Guards against auto-reply loops and runaway cost |
| The agent | In the chat's `metadata`, copied from the agent node on entry; `template_id` empty on WhatsApp chats | An agent purge can't delete chats |
| Her side of a chat | `customer_address`: +phone or Meta's business-scoped id | Usernames without phones; merges |
| The follow-up | Not in the starter: by default the session lasts the whole window, so a free-text follow-up has no window left. A merchant can add a template step after `expired` | Free text can't go past the window |
| Buddy fails | Team when handoff is on; when off, the fixed line "Sorry, something went wrong. Please try again in a moment.", then the run exits as `reply_failed` (a new reason in 091, not `ejected`). A username-only chat nobody can reach ends as `reply_failed` too, whatever the handoff setting (P12) | She isn't left silent; the merchant chose no team; analytics can tell it from an archived plan's ejections |
| Chat events | Three: `chat.handoff_requested`, `chat.claimed`, `chat.resolved`. No `chat.unanswered` | Her message starts a run through the normal entry |
| The reconciler | Once a minute with the walker, on the CRM side: re-POST chats owed a reply with no live claim, take-back, re-record a lost `chat.resolved` | Runs, timers and chat events are the CRM side's; the API pods only write replies |
| Notes | Not built | Removed for now |
| Assign | Later | Take over covers picking a chat up |
| `turn_id` on lines | Not built; replay reorders instead | Fewer columns |
| Scale extras | No cap on replies per API pod (each pod logs its in-flight replies); shop fairness and priority lanes are Later | Add API pods first |

Where this plan differs from the design page (v6):

- no notes;
- no assign;
- no hand back: once a teammate holds a chat, Resolve ends it and the run;
- no `chat_message.turn_id`;
- no `chat_turn` table: the claim is two columns on `chat_session`, and the request is only "chat X is owed a reply";
- one agent node holds the session, instead of a Send step and waits;
- the session's length is the agent node's `expire_after_minutes`, by default the channel's window;
- `max_replies` caps Buddy's replies in one chat;
- no follow-up in the starter;
- the run exits on failure when handoff is off, after a fixed sorry line;
- no resends of a failed reply;
- no wait for Buddy's last reply's tick;
- the reply's rows, lines, mark, credit and release are saved in one transaction, so the line step only writes workflow template lines;
- no `chat.unanswered`: three chat events;
- a session ends on its agent node's timer;
- Buddy's turns run on the API pods through an internal route, the way v6 put them on the API pods, but without a loop of their own;
- the reconciler runs with the walker, on the CRM side;
- restart-once, typing, the "one moment" note, `biz_opaque_callback_data`, priority lanes and 90-day deletion are Later.

## 18. PRs

Status as of 29 Nov 2026. The numbers follow the stack: every PR is one commit and targets the PR before it. Each stays at or under 15 files, except PR 3 (18), PR 7 (17), PR 8 (22) and PR 15 (19), as agreed.

Changes the agent node brings to the stack (29 Nov):

- **PR 3 (#1552):** two bugs to fix:
  - a business-scoped id made only of digits (`IN.1234567890`) is turned into a phone number (`+911234567890`). Addresses shaped `XX.…` must be refused before phone parsing (P63);
  - a text row stuck in `sending` on a dead dispatcher pod holds back her later text rows until the 15-minute stale sweep. The one-at-a-time hold must ignore a `sending` row older than about a minute (P64).
- **PR 4 (#1553):** 091 drops `chat_turn` and its data layer, and adds the claim columns on `chat_session` (`turn_claim`, `turn_claimed_until`) with claim, renew and release queries. Line numbering stays. 091's ended-reason CHECK gains `expired`.
- **PR 6 (#1555):** Buddy mode leaves the Send step and becomes the agent node (`nodes/agent.py`: its fields, entry, timer and exits), with no `chat_turn`. Entry stamps the chat, copies its settings (the agent included), keeps the chat id in the run's bookkeeping, arms the timer and POSTs. It carries `expire_after_minutes` and `max_replies`. The Send step is back to release: a template from the primary, with no free-text mode and no number chooser. The connectivity support for naming a row's number stays (Buddy's and the Inbox's rows need it), possibly moved down into PR 3. `close_quiet_after_hours` and `auto_resolve_after_days` go: `expire_after_minutes` ends every session. The PR also carries the small POST client the agent node and the chat step use (a 2 s timeout, fire-and-log). The node hands its chat id to the walker, which POSTs it after the walk is persisted (not awaited).
- **PR 7 (#1556):** drop `chat.unanswered`; the three events stand, and `chat.resolved` moves a run parked at its agent node. The publish checks stay: a chat workflow has exactly one agent node, on the start's number and a wired channel; the agent check moves to it. Publishing also refuses `on_publish: migrate` on a chat workflow.
- **PR 8 (#1557):** the chat step POSTs `{chat_id}` for a chat whose run is parked at an agent node, with no `chat_turn` (this moves from the Send step). Its quiet-end check uses the chat's `expire_after_minutes`, whoever has the chat, and stays as the late-timer safety. The dispatcher's doorbell listener goes here too, beside the other Redis wake-ups. The pass collects the chat ids and POSTs them after it commits, not awaited.
- **PR 9 (#1558):** the responder pod's loop becomes the internal reply route and its background runner on the API pods, using the claim columns: 202, 200 busy, 204 nothing owed, 401; renew, release and re-POST on shutdown; the URL and token in config. The responder role goes.
- **PR 11 (#1564):** It also adds the outreach run contract (whether a run is open, where, and whether its workflow is live), which PR 12's reply and PR 13's check both use.
  - drop `has_agent_reply_in_flight`;
  - `queue_reply_parts` joins the caller's transaction (the one-transaction save, and the Inbox's one-part teammate reply);
  - the run analytics report counts `reply_failed` per stage;
  - the line step is narrowed to workflow templates;
  - the take-over drop and `end_run` stay.
- **PR 12 (#1567):** the turn rewritten around the claim, the quiet wait, owed lines, `max_replies`, the "run still on an agent node" check, the one-transaction save, the re-check after release, and the sorry line then exit. It reads the agent node's settings from the chat's metadata, leaves undelivered lines out of the history, rings the dispatcher's doorbell, keys the holding, sorry and busy lines, and sends the busy line alone after a take-back with nothing owed. The save also checks that no teammate holds the chat.
- **PR 13:** the once-a-minute check with the walker (it uses PR 11's run contract): re-POST chats owed a reply with no live claim, take-back (never for a chat at its `max_replies`), and re-record a lost `chat.resolved`. No resends, no missing-line check, no `chat.unanswered`. It also starts the run for an open chat with an owed line and no run, once her old run has left (P16).
- **PR 14:** the Inbox contract of section 9, with the chat agents read (`GET /inbox/agents?merchant_id`). Resolve records `chat.resolved`, and the run leaves the agent node by `resolved` (no `end_run`). A teammate's reply is one part through `queue_reply_parts`, saved with its line in one transaction. The views and who-answers read a chat as ended once her last line is older than its `expire_after_minutes`.
- **PR 15:** the starter: a start and an agent node. The bindings read carries a display phone number beside `phone_number_id`.
- **No change:** PRs 1, 2, 5 and 10.

| # | PR | Branch | Scope | Status |
| --- | --- | --- | --- | --- |
| 1 | #1549 | `chore/inbox-drop-thread-tables` | Migration 090 drops the inbox-only tables; this plan | open |
| 2 | #1551 | `feat/inbox-reply-payloads` | WhatsApp reply bodies: payload split, adapter | open |
| 3 | #1552 | `feat/inbox-free-form-replies` | Text rows: `queue_message` takes words in `variables` with no template (from Buddy or a teammate); the dispatcher sends them as text; a customer's text rows go one at a time, and a `sending` row older than about a minute no longer holds them; an address shaped `XX.…` is refused before phone parsing | open, two fixes |
| 4 | #1553 | `feat/inbox-chat-storage` | Migration 091 and the chat data layer: line numbering under the chat lock; the claim columns on `chat_session` with claim, renew and release (no `chat_turn`); the `expired` end reason; outreach's `reply_failed` exit reason | open, rework |
| 5 | #1554 | `feat/inbox-chat-whatsapp-safe` | Existing chat code safe: website routes refuse WhatsApp chats; idle cleanup, logs and analytics skip them; history drops markers before its limit | open |
| 6 | #1555 | `feat/inbox-send-step-chat` | The agent node (new: fields with `expire_after_minutes` and `max_replies`, entry, timer, exits; no `chat_turn`); the POST client; a row may name the number it leaves from (connectivity); the Send step stays as on release | open, rework |
| 7 | #1556 | `feat/inbox-chat-events` | The three chat events; publish checks for chat workflows (one agent node, its number and channel); the chat-workflow contract; the marketing hold | open, rework |
| 8 | #1557 | `feat/inbox-her-messages` | Her messages: our number and her WhatsApp id on the event (phone first, else the business-scoped id), button titles, foreign numbers; her business-scoped id as an identity handle (migration 092); the chat step before the workflow step; the taken mark; skip replies to other workflows; POST `{chat_id}` for a chat parked at an agent node; end a chat past its `expire_after_minutes`; Redis wake-ups for the event worker, the walker and the dispatcher (its doorbell) | open, rework |
| 9 | #1558 | `feat/inbox-turn-loop` | The internal reply route on the API pods: `POST {chat_id}` with an internal token; the claim on `chat_session`; 202, 200 busy, 204 nothing owed, 401; Buddy's reply in the background; release and re-POST on shutdown (was: the responder pod's loop) | open, rework |
| 10 | #1559 | `feat/inbox-buddy-on-whatsapp` | Buddy on WhatsApp: text only, formatting, 4,096 split, approvals declined, no made-up user row, mid-turn replay order | open |
| 11 | #1564 | `feat/inbox-chat-lines` | The line step and reply contracts (CRM side): a workflow template's line saved on its row's first sent, delivered or read tick (retried while the tick names no row yet); the row behind a Meta id; queue a reply's parts inside the caller's transaction (Buddy's replies, the Inbox's teammate reply); the chat hold drops Buddy's unsent rows on take-over; end a run with a reason; `reply_failed` per stage in the run analytics report | open, rework |
| 12 | #1567 | `feat/inbox-whatsapp-turn` | The WhatsApp turn (Buddy side): the claim, the quiet wait, owed lines, the run-on-an-agent-node check, `max_replies`, the one-transaction save, the doorbell, the re-check after release, markers, handoff, holding and take-back (the busy line alone when nothing is owed), the hold, sorry and busy keys, billing, retries then team or the sorry line and exit | open, rework |
| 13 | — | `feat/inbox-chat-reconciler` | The once-a-minute check with the walker: re-POST chats owed a reply with no live claim, take-back (never at the chat's `max_replies`), re-record a lost `chat.resolved` | planned |
| 14 | — | `feat/inbox-api` | The Inbox contract of section 9, in Buddy's routes: lists, a chat with ticks, take over, reply (one part through `queue_reply_parts` and its line, in one transaction), resolve (`chat.resolved` moves the run out of its agent node), the chat agents read; live updates over Redis | planned |
| 15 | — | `feat/inbox-starter-workflow` | A starter workflow per number: a start and an agent node (created and published in one step), and the numbers page's read of chat workflows by number; a display phone number on the bindings read; removes Buddy's number setting (migration 093: the 085 index and binding settings; #1265's code). Ships with loom #435 and #436 | built, raised last |

```mermaid
flowchart LR
    R(["release"]) --> P1["1 · PR 1549<br/>drop tables, plan"]
    P1 --> P2["2 · PR 1551<br/>reply bodies"]
    P2 --> P3["3 · PR 1552<br/>text rows, two fixes"]
    P3 --> P4["4 · PR 1553<br/>chat storage, claim columns"]
    P4 --> P5["5 · PR 1554<br/>chat code safe"]
    P5 --> P6["6 · PR 1555<br/>agent node"]
    P6 --> P7["7 · PR 1556<br/>events, checks, hold"]
    P7 --> P8["8 · PR 1557<br/>her messages"]
    P8 --> P9["9 · PR 1558<br/>internal reply route"]
    P9 --> P10["10 · PR 1559<br/>Buddy on WhatsApp"]
    P10 --> P11["11 · PR 1564<br/>line step, reply contracts"]
    P11 --> P12["12 · PR 1567<br/>the WhatsApp turn"]
    P12 --> P13["13<br/>reconciler on the walker"]
    P13 --> P14["14<br/>Inbox API"]
    P14 --> P15["15<br/>starter workflow"]
    L435["loom 435 · Inbox + numbers page<br/>loom 436 · agent node in the builder"] -.->|"ship together"| P15
```

## 19. Before it ships

- **Swaroop's ruling on the corpus.** ADR 0014 chose inbox-only tables and kept CRM code out of the chat tables. This plan uses the chat tables, with five CRM writers (the chat step, the taken mark, the agent node, the line step and the reconciler) going through Buddy's data layer. PR 4 onward wait on it.
- **#1478 reaches release.** It carries #1508's merchant-access fix, which the Inbox (PR 14) needs.
- **CI.** The org's GitHub IP allow list blocks the runners from checking out the repo. An org admin must allow them.
- **The internal reply route:**
  - an internal token secret on both the CRM pods and the API pods;
  - the route kept off the public ingress;
  - a DevOps network rule so only the `crm` namespace may call it;
  - the API Service's address in config for the CRM pods.

  The API pods already have Buddy's settings (LLM keys, tool credentials) for web Assist.
- **loom #435 and #436 ship with PR 14 and PR 15.** #435 is the Inbox (PR 14's contract) and the numbers page's "Pick an agent", which creates the starter workflow (PR 15). #436 is the agent node in the builder. They replace #373.

## 20. Later

- Restarting a turn when the customer writes before Buddy sends anything.
- The typing indicator, and the "One moment, checking that for you" note.
- Waiting clocks and unanswered alerts in the Inbox.
- Buddy's replies in the run drawer.
- Assigning a chat to someone else.
- Notes.
- Round robin.
- Our row id on every send (`biz_opaque_callback_data`), to match receipts after a crash exactly.
- Sending to the business-scoped id, for username users with no phone: the address check, the STOP lookup by id, and Meta's field for an id.
- Taking shops in turn when claiming, and priority lanes for messages and chat runs.
- Deleting ended WhatsApp chats after 90 days.
- Instagram and email through the same agent node (their inbound and their text replies), and website chat in the Inbox.
- A Send step's own number, and a free-text Send step.

## 21. Not building

| Not building | Why |
| --- | --- |
| A second message table | Every line would be saved twice and kept in sync |
| A `chat_turn` table | What is owed is already on the lines (`answered_upto_idx`), and the claim fits in two columns on `chat_session`. A table of requests would be a second copy to keep in sync. "How long did Buddy take" and per-turn outcome history go with it |
| Resending failed replies | A resend could land after her newer messages and Buddy's newer replies, out of order. The failed line stays, shown by its tick, and is left out of Buddy's history |
| A cap on replies per pod | A pod at its cap would leave her waiting for the reconciler's next minute. Replies share nothing but the database, so more API pods add up; each pod logs its in-flight replies |
| Buddy's LLM call on the walker (fire-and-forget) | It would share the walker's event loop, DB pool and memory, with no backpressure; a deploy would lose replies; it crosses the `app/crm` → `app.ai` boundary |
| A background reply without a durable claim | Every reply holds the chat's claim columns, and what is owed stays on the lines, so a crash or deploy loses none |
| A second sender for replies | The dispatcher already sends; the turn and the Inbox only queue |
| An inline free-form send (`send_reply`) | Replaced by text rows on the dispatcher |
| A free-text Send step, and a number chooser on Send steps | Not needed now: the agent node owns the chat's number and its replies; Send steps stay as on release |
| Turns inline in the send loop | Seconds-long turns would push send batches past their lease and cause duplicate sends |
| Send (Buddy) and wait steps for a chat | The agent node holds the session, the handoff included |
| A stored "who answers" word | It is read from three facts that change together |
