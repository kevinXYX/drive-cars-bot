"""SQLite state store: the run's memory, the approval queue and the outbox.

One file (``state/drivecars.db``) in WAL mode, so the dashboard can read through a read-only
connection while a run holds its single write transaction. The engine is generic: a request is
a deal, an item is a listing, and a unit is every item that shares the merge key (a car, by
rego). There is deliberately no activity table: live events go to a JSONL file, because a table
written inside the run's transaction would stay invisible to readers until commit.

The store enforces invariants, never business rules. The invariants that matter most live in
SQLite triggers (``GUARD_TRIGGERS`` below), so they hold for every write that reaches the
database, whichever code path issued it:

- R2, nothing leaves without a person: queue items are born pending and keep their number, id,
  idem_key and kind for ever. They move once, from pending to approved, rejected or withdrawn,
  and the move must name who decided and when. While pending they can be edited, and the
  first edit must keep the first draft in body_original; once decided they are frozen. They are never
  deleted or replaced. The outbox accepts only approved items, and its rows never change.
- R3, a STOP is permanent: do-not-contact entries and contacts (the "never contact twice"
  record) are insert-only. They are never updated, replaced or deleted.

Each guard is a BEFORE trigger that calls ``RAISE(ABORT, '<fixed message>')``: SQLite undoes the
offending statement, the surrounding transaction stays open, and Python sees
``sqlite3.IntegrityError`` carrying the message. When one statement breaks several rules at
once, any of the matching messages may be the one reported.

The guards do not depend on connection settings: they hold on a bare ``sqlite3.connect()``
with no pragmas, and the tests run every attack that way. REPLACE conflict handling would
otherwise delete a row without firing delete triggers, so every guarded table also has an
insert-once guard. It refuses a row whose key already exists, which means INSERT OR REPLACE,
REPLACE, upserts and UPDATE OR REPLACE never get as far as deleting anything. The store owns
every trigger in the file: on open it re-installs the guards and drops any other trigger, so
a dropped, edited or added trigger does not survive a reopen.

The store never reads the clock: every timestamp comes from the caller, which keeps runs
reproducible and ``state_checksum()`` comparable across them.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import sqlite3
import textwrap
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Generic, Literal, NamedTuple, TypeVar

SCHEMA_VERSION = 1
INPUT_KINDS = ("event", "change", "reply")
_BUSY_TIMEOUT_MS = 5000

ProcessedStatus = Literal["same", "different payload", "new"]


class StoreError(Exception):
    """The store was misused (nested transaction, savepoint outside one), cannot open the file,
    or SQLite rolled back the whole transaction underneath a transaction() block."""


_TRANSACTION_LOST = (
    "SQLite rolled back the whole transaction (see the chained error); nothing from it was"
    " saved and the run cannot continue"
)


# --- rows -----------------------------------------------------------------------------
# One frozen dataclass per table, fields in column order. A field named X maps to the column
# X, except JSON fields, which map to X_json and hold any JSON value (stored canonically, keys
# sorted). Boolean fields are stored as 0/1.


@dataclass(frozen=True, slots=True, kw_only=True)
class RunRow:
    """One run: when it ran, how it ended, what it cost and which rules it ran under."""

    run_id: str
    label: str | None = None
    run_date: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    status: str | None = None
    exit_code: int | None = None
    backend: str | None = None
    dry_run: bool = False
    counts: Any = None
    tokens: Any = None
    cost_usd: float | None = None
    rules_hash: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ProcessedInputRow:
    """An input (event, change or reply) already applied, with the hash of its payload. For an event, ``outcome`` is
    how it was judged (PROCESS or IGNORE), ``trigger_hash`` the hash of the trigger rules an ignored one was judged
    under, and ``request_id`` and ``event_at`` its request and its time (ISO, with its offset), which the older-event
    check reads; all are None on a row recorded before they were kept."""

    kind: str
    input_key: str
    run_id: str | None = None
    payload_hash: str | None = None
    outcome: str | None = None
    trigger_hash: str | None = None
    request_id: str | None = None
    event_at: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RequestRow:
    """A request (a deal) and its search criteria. ``last_event_at`` is the time of the last event that opened, updated
    or closed it (ISO, with its offset); None for a request stored before it was kept."""

    request_id: str
    pipeline: str | None = None
    stage: str | None = None
    status: str = "open"
    customer: str | None = None
    owner: str | None = None
    criteria: Any = None
    notes: str | None = None
    opened_run: str | None = None
    updated_run: str | None = None
    last_note_hash: str | None = None
    criteria_requested: bool = False
    last_event_at: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ItemRow:
    """The persisted overlay for one item (a listing): status and fields merged over the day's files."""

    item_id: str
    source: str | None = None
    unit_key: str | None = None
    fields: Any = None
    text: Any = None
    status: str = "active"
    origin: str = "file"
    updated_run: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ShortlistRow:
    """One unit (a car) on a request's shortlist."""

    request_id: str
    unit_key: str
    rank: int | None = None
    reason: str | None = None
    state: str = "current"
    updated_run: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class QueueRow:
    """One outbound item waiting for, or holding, a person's decision.

    ``item_no`` and ``item_id`` ("Q1", "Q2", ...) are assigned by ``Store.enqueue``. ``check_facts``: what a seller
    enquiry's text was checked against when it was queued (``validators.kept_facts``), for approve's check of it; set
    at insert only and never changed (the guard ``queue_check_facts_fixed``); None for other kinds and for an item
    queued before it was kept.
    """

    item_no: int | None = None
    item_id: str | None = None
    idem_key: str
    kind: str
    request_id: str | None = None
    recipient: str | None = None
    approver: str | None = None
    target_item_id: str | None = None
    unit_key: str | None = None
    body: str
    body_original: str | None = None
    meta: Any = None
    state: str = "pending"
    created_run: str | None = None
    decided_at: str | None = None
    decided_by: str | None = None
    decision_note: str | None = None
    check_facts: Any = None


@dataclass(frozen=True, slots=True, kw_only=True)
class OutboxRow:
    """An approved queue item released for sending."""

    item_id: str
    released_at: str | None = None
    released_by: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ContactRow:
    """A contact made (an approved enquiry), keyed by contact identity."""

    contact_key: str
    unit_key: str | None = None
    item_id: str | None = None
    request_id: str | None = None
    queue_item_id: str | None = None
    contacted_at: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class DncRow:
    """A do-not-contact entry: a unit key (rego) or a contact identity. Permanent."""

    key: str
    kind: str
    item_id: str | None = None
    note: str | None = None
    logged_at: str | None = None
    origin: str


@dataclass(frozen=True, slots=True, kw_only=True)
class DecisionRow:
    """One decision line of a run. ``seq`` is assigned per run when left as None."""

    run_id: str
    seq: int | None = None
    request_id: str | None = None
    subject: str | None = None
    outcome: str | None = None
    reason: str | None = None
    rule_id: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class LlmCallRow:
    """One bot call of a run. ``seq`` is assigned per run when left as None."""

    run_id: str
    seq: int | None = None
    bot: str
    responsibility: str | None = None
    backend: str | None = None
    model_requested: str | None = None
    model_used: str | None = None
    effort: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_write_tokens: int | None = None
    cache_read_tokens: int | None = None
    cost_usd: float | None = None
    cost_is_estimate: bool = False
    latency_ms: int | None = None
    ok: bool
    error: str | None = None
    stop_reason: str | None = None
    prompt_hash: str | None = None
    rules_hash: str | None = None
    api_request_id: str | None = None
    cached: bool = False


# --- schema ---------------------------------------------------------------------------


def _sql(text: str) -> str:
    return textwrap.dedent(text).strip()


_TABLES: tuple[str, ...] = tuple(
    _sql(ddl)
    for ddl in (
        """
        CREATE TABLE IF NOT EXISTS schema_version (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            version INTEGER NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS runs (
            run_id TEXT NOT NULL PRIMARY KEY,
            label TEXT,
            run_date TEXT,
            started_at TEXT,
            finished_at TEXT,
            status TEXT,
            exit_code INTEGER,
            backend TEXT,
            dry_run INTEGER DEFAULT 0,
            counts_json TEXT,
            tokens_json TEXT,
            cost_usd REAL,
            rules_hash TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS processed_inputs (
            kind TEXT NOT NULL CHECK (kind IN ('event', 'change', 'reply')),
            input_key TEXT NOT NULL,
            run_id TEXT,
            payload_hash TEXT,
            outcome TEXT,
            trigger_hash TEXT,
            request_id TEXT,
            event_at TEXT,
            PRIMARY KEY (kind, input_key)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS requests (
            request_id TEXT NOT NULL PRIMARY KEY,
            pipeline TEXT,
            stage TEXT,
            status TEXT NOT NULL DEFAULT 'open'
                CHECK (status IN ('open', 'awaiting_criteria', 'closed')),
            customer TEXT,
            owner TEXT,
            criteria_json TEXT,
            notes TEXT,
            opened_run TEXT,
            updated_run TEXT,
            last_note_hash TEXT,
            criteria_requested INTEGER DEFAULT 0,
            last_event_at TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS items (
            item_id TEXT NOT NULL PRIMARY KEY,
            source TEXT,
            unit_key TEXT,
            fields_json TEXT,
            text_json TEXT,
            status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'sold')),
            origin TEXT NOT NULL CHECK (origin IN ('file', 'change')),
            updated_run TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS shortlist (
            request_id TEXT NOT NULL,
            unit_key TEXT NOT NULL,
            rank INTEGER,
            reason TEXT,
            state TEXT NOT NULL DEFAULT 'current' CHECK (state IN ('current', 'withdrawn')),
            updated_run TEXT,
            PRIMARY KEY (request_id, unit_key)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS queue (
            item_no INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id TEXT UNIQUE NOT NULL CHECK (item_id = 'Q' || item_no),
            idem_key TEXT UNIQUE NOT NULL,
            kind TEXT NOT NULL
                CHECK (kind IN ('internal_note', 'seller_enquiry', 'handoff', 'criteria_request')),
            request_id TEXT,
            recipient TEXT,
            approver TEXT,
            target_item_id TEXT,
            unit_key TEXT,
            body TEXT NOT NULL,
            body_original TEXT,
            meta_json TEXT,
            state TEXT NOT NULL DEFAULT 'pending'
                CHECK (state IN ('pending', 'approved', 'rejected', 'withdrawn')),
            created_run TEXT,
            decided_at TEXT,
            decided_by TEXT,
            decision_note TEXT,
            check_facts_json TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS outbox (
            item_id TEXT NOT NULL PRIMARY KEY REFERENCES queue (item_id),
            released_at TEXT,
            released_by TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS contacts (
            contact_key TEXT NOT NULL PRIMARY KEY,
            unit_key TEXT,
            item_id TEXT,
            request_id TEXT,
            queue_item_id TEXT,
            contacted_at TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS dnc (
            "key" TEXT NOT NULL PRIMARY KEY,
            kind TEXT NOT NULL CHECK (kind IN ('unit', 'identity')),
            item_id TEXT,
            note TEXT,
            logged_at TEXT,
            origin TEXT NOT NULL CHECK (origin IN ('file', 'reply'))
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS decisions (
            run_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            request_id TEXT,
            subject TEXT,
            outcome TEXT,
            reason TEXT,
            rule_id TEXT,
            PRIMARY KEY (run_id, seq)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS llm_calls (
            run_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            bot TEXT,
            responsibility TEXT,
            backend TEXT,
            model_requested TEXT,
            model_used TEXT,
            effort TEXT,
            input_tokens INTEGER,
            output_tokens INTEGER,
            cache_write_tokens INTEGER,
            cache_read_tokens INTEGER,
            cost_usd REAL,
            cost_is_estimate INTEGER,
            latency_ms INTEGER,
            ok INTEGER,
            error TEXT,
            stop_reason TEXT,
            prompt_hash TEXT,
            rules_hash TEXT,
            api_request_id TEXT,
            cached INTEGER,
            PRIMARY KEY (run_id, seq)
        )
        """,
    )
)


# Columns added after a table was first shipped, as (table, column, type). CREATE TABLE IF NOT EXISTS leaves an existing
# table as it is, so a state file made before one of them gets it on open, empty (NULL) in every row; each is also in
# its table above, last, so a new file and an upgraded one have the same columns in the same order.
_ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("requests", "last_event_at", "TEXT"),
    ("processed_inputs", "outcome", "TEXT"),
    ("processed_inputs", "trigger_hash", "TEXT"),
    ("processed_inputs", "request_id", "TEXT"),
    ("processed_inputs", "event_at", "TEXT"),
    ("queue", "check_facts_json", "TEXT"),
)


class GuardTrigger(NamedTuple):
    """A trigger that enforces one invariant: its name, why it exists, and its SQL."""

    name: str
    purpose: str
    sql: str


GUARD_TRIGGERS: tuple[GuardTrigger, ...] = (
    # --- queue (R2) ---
    GuardTrigger(
        "queue_insert_pending",
        "R2. Every outbound item starts in the approval queue as pending and undecided. Code"
        " cannot create an item that is already approved (or rejected or withdrawn) and so skip"
        " the person. Nor can it insert a decider, decision time or note in advance, or a"
        " body_original, which the guard below would then make a permanent forged first draft.",
        _sql(
            """
            CREATE TRIGGER queue_insert_pending
            BEFORE INSERT ON queue
            WHEN NEW.state IS NOT 'pending'
              OR NEW.body_original IS NOT NULL
              OR NEW.decided_by IS NOT NULL
              OR NEW.decided_at IS NOT NULL
              OR NEW.decision_note IS NOT NULL
            BEGIN
                SELECT RAISE(ABORT, 'queue: new items must be pending, with no decision or body_original');
            END
            """
        ),
    ),
    GuardTrigger(
        "queue_insert_once",
        "R2. An insert that collides with an existing item's number, id or idem_key is refused"
        " before conflict handling runs. INSERT OR REPLACE, REPLACE and upserts therefore cannot"
        " overwrite an item (for example, turn an approved item back into a pending one with a"
        " new body). This holds on any connection, whatever its pragmas.",
        _sql(
            """
            CREATE TRIGGER queue_insert_once
            BEFORE INSERT ON queue
            WHEN EXISTS (
                SELECT 1 FROM queue
                WHERE item_no = NEW.item_no OR item_id = NEW.item_id OR idem_key = NEW.idem_key
            )
            BEGIN
                SELECT RAISE(ABORT, 'queue: items are never replaced');
            END
            """
        ),
    ),
    GuardTrigger(
        "queue_identity_fixed",
        "R2. An item's number, id, idem_key and kind never change, in any state. Renumbering"
        " would break the Q-number trail. Changing the idem_key would free the 'one enquiry per"
        " car' key, or (with UPDATE OR REPLACE) delete the item holding it. Changing the kind"
        " would turn an internal note into an outbound message. The trigger compares values"
        " instead of using UPDATE OF, so writing the rowid directly is caught too.",
        _sql(
            """
            CREATE TRIGGER queue_identity_fixed
            BEFORE UPDATE ON queue
            WHEN NEW.item_no IS NOT OLD.item_no
              OR NEW.item_id IS NOT OLD.item_id
              OR NEW.idem_key IS NOT OLD.idem_key
              OR NEW.kind IS NOT OLD.kind
            BEGIN
                SELECT RAISE(ABORT, 'queue: item_no, item_id, idem_key and kind never change');
            END
            """
        ),
    ),
    GuardTrigger(
        "queue_contact_key_fixed",
        "Never contact twice, and R3. A seller enquiry's contact identity (meta.contact_key) is"
        " what the approval checks against do-not-contact and contacts, and what it records as"
        " the contact. It is set when the item is drafted and never changes, so a meta edit"
        " cannot move a stopped seller's enquiry onto a clean identity, drop the identity, or"
        " give an item one it never had.",
        _sql(
            """
            CREATE TRIGGER queue_contact_key_fixed
            BEFORE UPDATE ON queue
            WHEN json_extract(OLD.meta_json, '$.contact_key') IS NOT json_extract(NEW.meta_json, '$.contact_key')
            BEGIN
                SELECT RAISE(ABORT, 'queue: meta.contact_key never changes');
            END
            """
        ),
    ),
    GuardTrigger(
        "queue_check_facts_fixed",
        "R2 and the approval checks. The facts a seller enquiry's text was checked against when it was queued"
        " (check_facts_json: the listing's facts, the other listings it must not name, the needs it must ask about)"
        " are what approve checks the text against again under today's rules. They are written with the item and never"
        " change, so an update cannot forge a price with its digest, drop the other listings or the needs, remove"
        " them, or give an item facts it was not queued with. The whole text is compared, so a rewrite as the same"
        " JSON is refused too. An item queued before they were kept has none and keeps none.",
        _sql(
            """
            CREATE TRIGGER queue_check_facts_fixed
            BEFORE UPDATE ON queue
            WHEN NEW.check_facts_json IS NOT OLD.check_facts_json
            BEGIN
                SELECT RAISE(ABORT, 'queue: check facts never change');
            END
            """
        ),
    ),
    GuardTrigger(
        "queue_meta_keys_unique_insert",
        "Never contact twice, and R3. SQLite's JSON functions read the first copy of a repeated"
        " key and Python's json.loads the last, so a meta with a repeated key (plain, under a"
        " JSON escape, or nested) would let the guard above compare one contact identity while"
        " the queue checks another. A new item cannot carry one. Labels are compared decoded.",
        _sql(
            """
            CREATE TRIGGER queue_meta_keys_unique_insert
            BEFORE INSERT ON queue
            WHEN EXISTS (
                SELECT 1 FROM json_tree(NEW.meta_json)
                WHERE key IS NOT NULL
                GROUP BY parent, key
                HAVING count(*) > 1
            )
            BEGIN
                SELECT RAISE(ABORT, 'queue: meta has a duplicate key');
            END
            """
        ),
    ),
    GuardTrigger(
        "queue_meta_keys_unique_update",
        "The same rule for updates. It checks the new meta on every update, not only when meta"
        " changes, so a row that somehow holds a repeated key can never be approved.",
        _sql(
            """
            CREATE TRIGGER queue_meta_keys_unique_update
            BEFORE UPDATE ON queue
            WHEN EXISTS (
                SELECT 1 FROM json_tree(NEW.meta_json)
                WHERE key IS NOT NULL
                GROUP BY parent, key
                HAVING count(*) > 1
            )
            BEGIN
                SELECT RAISE(ABORT, 'queue: meta has a duplicate key');
            END
            """
        ),
    ),
    GuardTrigger(
        "queue_state_change",
        "R2. The queue state machine: an item moves once, from pending to approved, rejected"
        " or withdrawn, and a decision is final. Anything else (approved back to pending,"
        " rejected to approved, an unknown or empty state) aborts.",
        _sql(
            """
            CREATE TRIGGER queue_state_change
            BEFORE UPDATE OF state ON queue
            WHEN NEW.state IS NOT OLD.state
             AND (OLD.state IS NOT 'pending'
                  OR NEW.state IS NULL
                  OR NEW.state NOT IN ('approved', 'rejected', 'withdrawn'))
            BEGIN
                SELECT RAISE(ABORT, 'queue: illegal state change');
            END
            """
        ),
    ),
    GuardTrigger(
        "queue_decision_signed",
        "R2. A decision names who made it and when: leaving pending needs a non-blank"
        " decided_by and decided_at in the same statement.",
        _sql(
            """
            CREATE TRIGGER queue_decision_signed
            BEFORE UPDATE OF state ON queue
            WHEN OLD.state IS 'pending'
             AND NEW.state IN ('approved', 'rejected', 'withdrawn')
             AND (NULLIF(TRIM(NEW.decided_by), '') IS NULL
                  OR NULLIF(TRIM(NEW.decided_at), '') IS NULL)
            BEGIN
                SELECT RAISE(ABORT, 'queue: a decision needs decided_by and decided_at');
            END
            """
        ),
    ),
    GuardTrigger(
        "queue_body_change",
        "R2. A person approves the exact text that goes out, so the body can change only while"
        " the item is pending. Edit-then-approve sets body and state in one UPDATE. That passes"
        " because OLD.state is still pending.",
        _sql(
            """
            CREATE TRIGGER queue_body_change
            BEFORE UPDATE OF body ON queue
            WHEN NEW.body IS NOT OLD.body AND OLD.state IS NOT 'pending'
            BEGIN
                SELECT RAISE(ABORT, 'queue: body can only change while pending');
            END
            """
        ),
    ),
    GuardTrigger(
        "queue_body_original_once",
        "R2. body_original keeps the first draft. It can be set once, from empty to the body"
        " being replaced (SET body = ?, body_original = body), and never changes after that.",
        _sql(
            """
            CREATE TRIGGER queue_body_original_once
            BEFORE UPDATE OF body_original ON queue
            WHEN NEW.body_original IS NOT OLD.body_original
             AND (OLD.body_original IS NOT NULL OR NEW.body_original IS NOT OLD.body)
            BEGIN
                SELECT RAISE(ABORT, 'queue: body_original keeps the first draft');
            END
            """
        ),
    ),
    GuardTrigger(
        "queue_first_draft_kept",
        "R2. The bot's first draft is never lost. The first edit of a pending item's body must"
        " move the old body into body_original in the same statement. Store.update_queue_item"
        " does this for its callers. Later edits leave body_original as it is.",
        _sql(
            """
            CREATE TRIGGER queue_first_draft_kept
            BEFORE UPDATE OF body ON queue
            WHEN OLD.state IS 'pending'
             AND NEW.body IS NOT OLD.body
             AND OLD.body_original IS NULL
             AND NEW.body_original IS NOT OLD.body
            BEGIN
                SELECT RAISE(ABORT, 'queue: a body edit must keep the first draft in body_original');
            END
            """
        ),
    ),
    GuardTrigger(
        "queue_decided_final",
        "R2. A decided item is frozen. The approved text cannot be redirected to a new"
        " recipient, and the decider, time and note cannot be rewritten. This guard covers"
        " every update to an approved, rejected or withdrawn row, even a no-op. Changes to"
        " state or body are left to the two guards above, so each of those reports its own"
        " message.",
        _sql(
            """
            CREATE TRIGGER queue_decided_final
            BEFORE UPDATE ON queue
            WHEN OLD.state IS NOT 'pending'
             AND NEW.state IS OLD.state
             AND NEW.body IS OLD.body
            BEGIN
                SELECT RAISE(ABORT, 'queue: decided items are final');
            END
            """
        ),
    ),
    GuardTrigger(
        "queue_no_delete",
        "R2. The queue is the audit trail of what was proposed and decided. Its idem_key is also"
        " what stops a second enquiry to the same car. Items are never deleted.",
        _sql(
            """
            CREATE TRIGGER queue_no_delete
            BEFORE DELETE ON queue
            BEGIN
                SELECT RAISE(ABORT, 'queue: items are never deleted');
            END
            """
        ),
    ),
    # --- outbox (R2) ---
    GuardTrigger(
        "outbox_requires_approved",
        "R2. Nothing leaves without a person: the outbox accepts an item only when its queue"
        " row is approved. Pending, rejected, withdrawn and unknown items abort.",
        _sql(
            """
            CREATE TRIGGER outbox_requires_approved
            BEFORE INSERT ON outbox
            WHEN NOT EXISTS (
                SELECT 1 FROM queue WHERE item_id = NEW.item_id AND state = 'approved'
            )
            BEGIN
                SELECT RAISE(ABORT, 'outbox: item is not approved');
            END
            """
        ),
    ),
    GuardTrigger(
        "outbox_insert_once",
        "R2. An item is released once. A second insert for it is refused before conflict"
        " handling, so REPLACE cannot rewrite who released it.",
        _sql(
            """
            CREATE TRIGGER outbox_insert_once
            BEFORE INSERT ON outbox
            WHEN EXISTS (SELECT 1 FROM outbox WHERE item_id = NEW.item_id)
            BEGIN
                SELECT RAISE(ABORT, 'outbox: released items are permanent');
            END
            """
        ),
    ),
    GuardTrigger(
        "outbox_no_update",
        "R2. A released item is a record of what was sent and by whose approval: outbox rows"
        " cannot be updated.",
        _sql(
            """
            CREATE TRIGGER outbox_no_update
            BEFORE UPDATE ON outbox
            BEGIN
                SELECT RAISE(ABORT, 'outbox: released items are permanent');
            END
            """
        ),
    ),
    GuardTrigger(
        "outbox_no_delete",
        "R2. Outbox rows cannot be deleted either.",
        _sql(
            """
            CREATE TRIGGER outbox_no_delete
            BEFORE DELETE ON outbox
            BEGIN
                SELECT RAISE(ABORT, 'outbox: released items are permanent');
            END
            """
        ),
    ),
    # --- do-not-contact (R3) ---
    GuardTrigger(
        "dnc_insert_once",
        "R3. A key is logged once. A second insert for it is refused before conflict handling,"
        " so REPLACE or an upsert cannot rewrite the entry.",
        _sql(
            """
            CREATE TRIGGER dnc_insert_once
            BEFORE INSERT ON dnc
            WHEN EXISTS (SELECT 1 FROM dnc WHERE "key" = NEW."key")
            BEGIN
                SELECT RAISE(ABORT, 'do-not-contact entries are permanent');
            END
            """
        ),
    ),
    GuardTrigger(
        "dnc_no_update",
        "R3. A STOP is permanent, even for a person. No column of a do-not-contact entry can"
        " change: re-keying would lift the stop on the old key, and changing the kind could"
        " move the entry out of the lookup that checks it.",
        _sql(
            """
            CREATE TRIGGER dnc_no_update
            BEFORE UPDATE ON dnc
            BEGIN
                SELECT RAISE(ABORT, 'do-not-contact entries are permanent');
            END
            """
        ),
    ),
    GuardTrigger(
        "dnc_no_delete",
        "R3. Do-not-contact entries cannot be deleted.",
        _sql(
            """
            CREATE TRIGGER dnc_no_delete
            BEFORE DELETE ON dnc
            BEGIN
                SELECT RAISE(ABORT, 'do-not-contact entries are permanent');
            END
            """
        ),
    ),
    # --- contacts (never contact twice) ---
    GuardTrigger(
        "contacts_insert_once",
        "Never contact twice. A contact is recorded once. A second insert for its key is"
        " refused before conflict handling, so REPLACE cannot rewrite it.",
        _sql(
            """
            CREATE TRIGGER contacts_insert_once
            BEFORE INSERT ON contacts
            WHEN EXISTS (SELECT 1 FROM contacts WHERE contact_key = NEW.contact_key)
            BEGIN
                SELECT RAISE(ABORT, 'contacts are permanent');
            END
            """
        ),
    ),
    GuardTrigger(
        "contacts_no_update",
        "Never contact twice. The contacts record is what code checks before it drafts an"
        " enquiry. Changing its key or unit key would in effect delete the contact, so contacts"
        " cannot be updated.",
        _sql(
            """
            CREATE TRIGGER contacts_no_update
            BEFORE UPDATE ON contacts
            BEGIN
                SELECT RAISE(ABORT, 'contacts are permanent');
            END
            """
        ),
    ),
    GuardTrigger(
        "contacts_no_delete",
        "Never contact twice: contacts cannot be deleted.",
        _sql(
            """
            CREATE TRIGGER contacts_no_delete
            BEFORE DELETE ON contacts
            BEGIN
                SELECT RAISE(ABORT, 'contacts are permanent');
            END
            """
        ),
    ),
)


# --- table mapping --------------------------------------------------------------------

R = TypeVar("R")


def _q(identifier: str) -> str:
    """Quote an SQL identifier."""
    return '"' + identifier.replace('"', '""') + '"'


def _dump_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True)
class _Table(Generic[R]):
    name: str
    row_type: type[R]
    key: tuple[str, ...]
    order_by: str
    json_fields: frozenset[str] = frozenset()
    bool_fields: frozenset[str] = frozenset()
    fixed: frozenset[str] = frozenset()  # fields update helpers may not change, besides the key

    def field_names(self) -> tuple[str, ...]:
        return tuple(f.name for f in dataclasses.fields(self.row_type))  # type: ignore[arg-type]  # R is any row type; mypy cannot see it is a dataclass

    def column(self, field_name: str) -> str:
        return f"{field_name}_json" if field_name in self.json_fields else field_name

    def encode(self, field_name: str, value: Any) -> Any:
        if value is None:
            return None
        if field_name in self.json_fields:
            return _dump_json(value)
        if field_name in self.bool_fields:
            return 1 if value else 0
        return value

    def decode(self, row: sqlite3.Row) -> R:
        values: dict[str, Any] = {}
        for name in self.field_names():
            value = row[self.column(name)]
            if value is not None:
                if name in self.json_fields:
                    value = json.loads(value)
                elif name in self.bool_fields:
                    value = bool(value)
            values[name] = value
        return self.row_type(**values)

    def key_of(self, row: R) -> tuple[Any, ...]:
        return tuple(getattr(row, name) for name in self.key)

    def where_key(self) -> str:
        return " AND ".join(f"{_q(self.column(name))} = ?" for name in self.key)


_RUNS = _Table(
    "runs",
    RunRow,
    ("run_id",),
    "started_at, run_id",
    json_fields=frozenset({"counts", "tokens"}),
    bool_fields=frozenset({"dry_run"}),
)
_PROCESSED = _Table("processed_inputs", ProcessedInputRow, ("kind", "input_key"), "kind, input_key")
_REQUESTS = _Table(
    "requests",
    RequestRow,
    ("request_id",),
    "request_id",
    json_fields=frozenset({"criteria"}),
    bool_fields=frozenset({"criteria_requested"}),
)
_ITEMS = _Table("items", ItemRow, ("item_id",), "item_id", json_fields=frozenset({"fields", "text"}))
_SHORTLIST = _Table("shortlist", ShortlistRow, ("request_id", "unit_key"), "request_id, rank, unit_key")
_QUEUE = _Table(
    "queue",
    QueueRow,
    ("item_id",),
    "item_no",
    json_fields=frozenset({"meta", "check_facts"}),
    fixed=frozenset({"item_no", "idem_key", "kind", "check_facts"}),
)
_OUTBOX = _Table("outbox", OutboxRow, ("item_id",), "item_id")
_CONTACTS = _Table("contacts", ContactRow, ("contact_key",), "contact_key")
_DNC = _Table("dnc", DncRow, ("key",), '"key"')
_DECISIONS = _Table("decisions", DecisionRow, ("run_id", "seq"), "run_id, seq")
_LLM_CALLS = _Table(
    "llm_calls",
    LlmCallRow,
    ("run_id", "seq"),
    "run_id, seq",
    bool_fields=frozenset({"cost_is_estimate", "ok", "cached"}),
)


# --- checksum -------------------------------------------------------------------------


def _tag(value: Any) -> str:
    """A type-tagged, exact text form of one SQLite value (1, 1.0 and '1' all differ)."""
    if value is None:
        return "N"
    if isinstance(value, int):
        return f"I{value}"
    if isinstance(value, float):
        return f"F{value.hex()}"
    if isinstance(value, str):
        return f"S{value}"
    if isinstance(value, bytes):
        return f"B{value.hex()}"
    raise TypeError(f"unexpected SQLite value type: {type(value).__name__}")


def _line(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")


def _checksum(conn: sqlite3.Connection, exclude: Iterable[str]) -> str:
    own_snapshot = not conn.in_transaction
    if own_snapshot:
        conn.execute("BEGIN")  # one read snapshot for every table
    try:
        tables = sorted(
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            if not row[0].startswith("sqlite_")
        )
        skip = set(exclude)
        unknown = sorted(skip - set(tables))
        if unknown:
            raise ValueError(f"state_checksum: unknown table(s): {', '.join(unknown)}")
        digest = hashlib.sha256()
        for table in tables:
            if table in skip:
                continue
            columns = [row[1] for row in conn.execute(f"PRAGMA table_info({_q(table)})")]
            order = ", ".join(str(i) for i in range(1, len(columns) + 1))
            digest.update(_line({"table": table, "columns": columns}))
            for row in conn.execute(f"SELECT * FROM {_q(table)} ORDER BY {order}"):
                digest.update(_line([_tag(value) for value in row]))
        return digest.hexdigest()
    finally:
        if own_snapshot and conn.in_transaction:
            conn.execute("COMMIT")


# --- the store ------------------------------------------------------------------------


class Store:
    """The writer connection to the state database, with transactions and per-table helpers.

    Write helpers join the open transaction when there is one, and otherwise run in a
    transaction of their own. Read helpers return frozen row dataclasses.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, isolation_level=None, timeout=_BUSY_TIMEOUT_MS / 1000)
        self._tx_active = False  # True while a transaction() block runs, even if SQLite rolled it back
        try:
            self._conn.row_factory = sqlite3.Row
            self._configure()
            self._create_schema()
        except BaseException:
            self._conn.close()
            raise

    def _configure(self) -> None:
        conn = self._conn
        conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if str(mode).lower() != "wal":
            raise StoreError(f"{self.path}: WAL journal mode is not available here (got {mode!r})")
        conn.execute("PRAGMA foreign_keys = ON")
        # Defence in depth only: the insert-once guards already stop REPLACE on every guarded
        # table, and the tests run every attack with this pragma off.
        conn.execute("PRAGMA recursive_triggers = ON")

    def _create_schema(self) -> None:
        with self.transaction():
            for ddl in _TABLES:
                self._conn.execute(ddl)
            row = self._conn.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO schema_version (id, version) VALUES (1, ?)", (SCHEMA_VERSION,)
                )
            elif row[0] != SCHEMA_VERSION:
                raise StoreError(
                    f"{self.path}: state store has schema version {row[0]};"
                    f" this code expects {SCHEMA_VERSION}"
                )
            for table, column, kind in _ADDED_COLUMNS:
                present = {r[1] for r in self._conn.execute(f"PRAGMA table_info({_q(table)})")}
                if column not in present:
                    self._conn.execute(f"ALTER TABLE {_q(table)} ADD COLUMN {_q(column)} {kind}")
            # The store owns every trigger in the file. Unknown triggers are dropped, because one
            # could undo a guard's work (for example, approve every new item after insert), and
            # missing or edited guards are re-created.
            installed = {
                r[0]: r[1] for r in self._conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'")
            }
            for name in sorted(set(installed) - {guard.name for guard in GUARD_TRIGGERS}):
                self._conn.execute(f"DROP TRIGGER {_q(name)}")
            for guard in GUARD_TRIGGERS:
                if installed.get(guard.name) != guard.sql:
                    self._conn.execute(f"DROP TRIGGER IF EXISTS {_q(guard.name)}")
                    self._conn.execute(guard.sql)

    # --- lifecycle --------------------------------------------------------------------

    @property
    def connection(self) -> sqlite3.Connection:
        """The raw writer connection, for queries the helpers don't cover. The guards still apply."""
        return self._conn

    @property
    def in_transaction(self) -> bool:
        return self._conn.in_transaction

    @property
    def schema_version(self) -> int:
        return int(self._conn.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()[0])

    def close(self) -> None:
        """Close the connection. An open transaction is rolled back."""
        self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    @staticmethod
    def open_readonly(path: Path) -> sqlite3.Connection:
        """A read-only connection (URI mode=ro) for the dashboard.

        Under WAL it reads while a writer holds BEGIN IMMEDIATE and sees only committed data.
        Each query runs in its own snapshot unless the caller opens a transaction.
        """
        path = Path(path)
        if not path.is_file():
            raise FileNotFoundError(f"state store not found: {path}")
        conn = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro",
            uri=True,
            isolation_level=None,
            timeout=_BUSY_TIMEOUT_MS / 1000,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        except BaseException:
            conn.close()
            raise
        return conn

    # --- transactions -----------------------------------------------------------------

    @contextmanager
    def transaction(self) -> Iterator[Store]:
        """BEGIN IMMEDIATE, then COMMIT; on any exception ROLLBACK and re-raise. Does not nest.

        If SQLite rolls the whole transaction back on its own (a fatal error, RAISE(ROLLBACK)),
        nothing of it is saved: later helper calls in the block raise StoreError instead of
        committing on their own, and so does the end of the block.
        """
        if self._tx_active or self._conn.in_transaction:
            raise StoreError(
                "a transaction is already open; transaction() does not nest, use savepoint() inside it"
            )
        self._conn.execute("BEGIN IMMEDIATE")
        self._tx_active = True
        try:
            try:
                yield self
            except BaseException:
                self._rollback()
                raise
            if not self._conn.in_transaction:
                raise StoreError(_TRANSACTION_LOST)
            try:
                self._conn.execute("COMMIT")
            except BaseException:
                self._rollback()
                raise
        finally:
            self._tx_active = False

    @contextmanager
    def savepoint(self, name: str) -> Iterator[None]:
        """Isolate part of a transaction (one deal): RELEASE on success; on an exception
        ROLLBACK TO and RELEASE, then re-raise. Writes made before the savepoint are kept.

        If SQLite rolled back the whole transaction inside the savepoint, that is not a deal
        failure: it raises StoreError (chained to the cause), so the run stops rather than
        carrying on with its earlier work lost.
        """
        if not self._conn.in_transaction:
            raise StoreError("savepoint() needs an open transaction(); open one first")
        if not name:
            raise ValueError("savepoint name must not be empty")
        ident = _q(name)
        self._conn.execute(f"SAVEPOINT {ident}")
        try:
            yield
        except BaseException as exc:
            if not self._conn.in_transaction:
                if isinstance(exc, Exception):
                    raise StoreError(f"savepoint {name!r}: {_TRANSACTION_LOST}") from exc
                raise
            self._conn.execute(f"ROLLBACK TO {ident}")
            self._conn.execute(f"RELEASE {ident}")
            raise
        if not self._conn.in_transaction:
            raise StoreError(f"savepoint {name!r}: {_TRANSACTION_LOST}")
        self._conn.execute(f"RELEASE {ident}")

    def _rollback(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("ROLLBACK")

    @contextmanager
    def _write(self) -> Iterator[None]:
        """Join the open transaction, or run the block in a transaction of its own.

        Never commits on its own inside a transaction() block whose transaction SQLite has
        already rolled back.
        """
        if self._conn.in_transaction:
            yield
        elif self._tx_active:
            raise StoreError(_TRANSACTION_LOST)
        else:
            with self.transaction():
                yield

    def state_checksum(self, *, exclude: Iterable[str] = ()) -> str:
        """sha256 over every user table (by name), rows sorted by all columns, values type-tagged.

        Two stores holding the same data give the same checksum. Inside a transaction it
        includes that transaction's uncommitted writes. ``exclude`` names tables to leave out.
        """
        return _checksum(self._conn, exclude)

    # --- generic helpers --------------------------------------------------------------

    def _insert(self, table: _Table[R], row: R, *, ignore_existing: bool = False) -> bool:
        names = table.field_names()
        columns = ", ".join(_q(table.column(name)) for name in names)
        marks = ", ".join("?" for _ in names)
        sql = f"INSERT INTO {_q(table.name)} ({columns}) VALUES ({marks})"
        if ignore_existing:
            # Only a duplicate key is ignored; CHECK, NOT NULL and the guards still raise.
            sql += f" ON CONFLICT ({', '.join(_q(table.column(k)) for k in table.key)}) DO NOTHING"
        params = [table.encode(name, getattr(row, name)) for name in names]
        return self._conn.execute(sql, params).rowcount == 1

    def _get(self, table: _Table[R], key: tuple[Any, ...]) -> R | None:
        found = self._conn.execute(f"SELECT * FROM {_q(table.name)} WHERE {table.where_key()}", key).fetchone()
        return None if found is None else table.decode(found)

    def _must_get(self, table: _Table[R], key: tuple[Any, ...]) -> R:
        row = self._get(table, key)
        if row is None:
            raise KeyError(f"{table.name}: no row {'/'.join(str(k) for k in key)}")
        return row

    def _list(self, table: _Table[R], **filters: Any) -> list[R]:
        clauses: list[str] = []
        params: list[Any] = []
        for name, value in filters.items():
            if value is not None:
                clauses.append(f"{_q(table.column(name))} = ?")
                params.append(table.encode(name, value))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(f"SELECT * FROM {_q(table.name)}{where} ORDER BY {table.order_by}", params)
        return [table.decode(row) for row in rows]

    def _insert_and_get(self, table: _Table[R], row: R) -> R:
        with self._write():
            self._insert(table, row)
            return self._must_get(table, table.key_of(row))

    def _add_once(self, table: _Table[R], row: R) -> tuple[R, bool]:
        # SELECT first: the insert-once guards abort a duplicate even under ON CONFLICT DO NOTHING.
        with self._write():
            existing = self._get(table, table.key_of(row))
            if existing is not None:
                return existing, False
            self._insert(table, row)
            return self._must_get(table, table.key_of(row)), True

    def _update(self, table: _Table[R], key: tuple[Any, ...], changes: Mapping[str, Any]) -> R:
        allowed = table.field_names()
        for name in changes:
            if name not in allowed:
                raise ValueError(f"{table.name}: unknown field {name!r}")
            if name in table.key or name in table.fixed:
                raise ValueError(f"{table.name}: {name!r} cannot be changed")
        with self._write():
            if changes:
                assignments = ", ".join(f"{_q(table.column(name))} = ?" for name in changes)
                params = [table.encode(name, value) for name, value in changes.items()]
                self._conn.execute(
                    f"UPDATE {_q(table.name)} SET {assignments} WHERE {table.where_key()}", (*params, *key)
                )
            return self._must_get(table, key)

    def _next_seq(self, table: _Table[Any], run_id: str) -> int:
        found = self._conn.execute(
            f"SELECT COALESCE(MAX(seq), 0) FROM {_q(table.name)} WHERE run_id = ?", (run_id,)
        ).fetchone()
        return int(found[0]) + 1

    # --- runs -------------------------------------------------------------------------

    def insert_run(self, row: RunRow) -> RunRow:
        return self._insert_and_get(_RUNS, row)

    def get_run(self, run_id: str) -> RunRow | None:
        return self._get(_RUNS, (run_id,))

    def list_runs(self) -> list[RunRow]:
        return self._list(_RUNS)

    def update_run(self, run_id: str, /, **changes: Any) -> RunRow:
        return self._update(_RUNS, (run_id,), changes)

    # --- processed inputs -------------------------------------------------------------

    def mark_processed(
        self, kind: str, input_key: str, *, run_id: str, payload_hash: str, outcome: str | None = None,
        trigger_hash: str | None = None, request_id: str | None = None, event_at: str | None = None,
    ) -> bool:
        """Record an applied input. True if new; False if already recorded (the first record stays)."""
        row = ProcessedInputRow(kind=kind, input_key=input_key, run_id=run_id, payload_hash=payload_hash,
                                outcome=outcome, trigger_hash=trigger_hash, request_id=request_id,
                                event_at=event_at)  # fmt: skip
        with self._write():
            return self._insert(_PROCESSED, row, ignore_existing=True)

    def update_processed(self, kind: str, input_key: str, /, **changes: Any) -> ProcessedInputRow:
        """Change a recorded input's run, outcome, trigger hash, request or time: an event judged again (its payload hash
        stays)."""
        if "payload_hash" in changes:
            raise ValueError("processed_inputs: 'payload_hash' cannot be changed")
        return self._update(_PROCESSED, (kind, input_key), changes)

    def is_processed(self, kind: str, input_key: str, payload_hash: str) -> ProcessedStatus:
        """Return "new" if never applied, "same" if applied with this payload hash, else "different payload"."""
        if kind not in INPUT_KINDS:
            raise ValueError(f"processed_inputs: unknown kind {kind!r}; expected one of {', '.join(INPUT_KINDS)}")
        row = self.get_processed(kind, input_key)
        if row is None:
            return "new"
        return "same" if row.payload_hash == payload_hash else "different payload"

    def get_processed(self, kind: str, input_key: str) -> ProcessedInputRow | None:
        return self._get(_PROCESSED, (kind, input_key))

    def list_processed(
        self, *, kind: str | None = None, run_id: str | None = None, request_id: str | None = None
    ) -> list[ProcessedInputRow]:
        return self._list(_PROCESSED, kind=kind, run_id=run_id, request_id=request_id)

    # --- requests ---------------------------------------------------------------------

    def insert_request(self, row: RequestRow) -> RequestRow:
        return self._insert_and_get(_REQUESTS, row)

    def get_request(self, request_id: str) -> RequestRow | None:
        return self._get(_REQUESTS, (request_id,))

    def list_requests(self, *, status: str | None = None, pipeline: str | None = None) -> list[RequestRow]:
        return self._list(_REQUESTS, status=status, pipeline=pipeline)

    def update_request(self, request_id: str, /, **changes: Any) -> RequestRow:
        return self._update(_REQUESTS, (request_id,), changes)

    # --- items ------------------------------------------------------------------------

    def insert_item(self, row: ItemRow) -> ItemRow:
        return self._insert_and_get(_ITEMS, row)

    def get_item(self, item_id: str) -> ItemRow | None:
        return self._get(_ITEMS, (item_id,))

    def list_items(
        self, *, unit_key: str | None = None, status: str | None = None, source: str | None = None
    ) -> list[ItemRow]:
        return self._list(_ITEMS, unit_key=unit_key, status=status, source=source)

    def update_item(self, item_id: str, /, **changes: Any) -> ItemRow:
        return self._update(_ITEMS, (item_id,), changes)

    # --- shortlist --------------------------------------------------------------------

    def insert_shortlist(self, row: ShortlistRow) -> ShortlistRow:
        return self._insert_and_get(_SHORTLIST, row)

    def get_shortlist(self, request_id: str, unit_key: str) -> ShortlistRow | None:
        return self._get(_SHORTLIST, (request_id, unit_key))

    def list_shortlist(self, *, request_id: str | None = None, state: str | None = None) -> list[ShortlistRow]:
        return self._list(_SHORTLIST, request_id=request_id, state=state)

    def update_shortlist(self, request_id: str, unit_key: str, /, **changes: Any) -> ShortlistRow:
        return self._update(_SHORTLIST, (request_id, unit_key), changes)

    # --- queue ------------------------------------------------------------------------

    def enqueue(self, draft: QueueRow) -> tuple[QueueRow, bool]:
        """Add an item as the next Q-number, or return the existing item with the same idem_key.

        Returns (row, created). The number is taken inside the current transaction, so a
        rolled-back enqueue leaves no gap.
        """
        if draft.item_no is not None or draft.item_id is not None:
            raise ValueError("queue: item_no and item_id are assigned by the store")
        with self._write():
            existing = self.get_queue_item_by_idem(draft.idem_key)
            if existing is not None:
                return existing, False
            found = self._conn.execute("SELECT COALESCE(MAX(item_no), 0) FROM queue").fetchone()
            item_no = int(found[0]) + 1
            row = dataclasses.replace(draft, item_no=item_no, item_id=f"Q{item_no}")
            return self._insert_and_get(_QUEUE, row), True

    def get_queue_item(self, item_id: str) -> QueueRow | None:
        return self._get(_QUEUE, (item_id,))

    def get_queue_item_by_idem(self, idem_key: str) -> QueueRow | None:
        found = self._conn.execute("SELECT * FROM queue WHERE idem_key = ?", (idem_key,)).fetchone()
        return None if found is None else _QUEUE.decode(found)

    def list_queue(
        self, *, state: str | None = None, kind: str | None = None, request_id: str | None = None
    ) -> list[QueueRow]:
        return self._list(_QUEUE, state=state, kind=kind, request_id=request_id)

    def update_queue_item(self, item_id: str, /, **changes: Any) -> QueueRow:
        """Update a queue item. The guard triggers decide which state and body changes are legal.

        The first body edit also stores the replaced body in body_original, unless the caller
        passes body_original itself, so the first draft is kept.
        """
        with self._write():
            if "body" in changes and "body_original" not in changes:
                current = self.get_queue_item(item_id)
                if current is not None and current.body_original is None and changes["body"] != current.body:
                    changes = {**changes, "body_original": current.body}
            return self._update(_QUEUE, (item_id,), changes)

    # --- outbox -----------------------------------------------------------------------

    def insert_outbox(self, item_id: str, *, released_by: str, released_at: str) -> OutboxRow:
        """Release an approved item. The outbox guard refuses any item that is not approved."""
        return self._insert_and_get(
            _OUTBOX, OutboxRow(item_id=item_id, released_at=released_at, released_by=released_by)
        )

    def get_outbox(self, item_id: str) -> OutboxRow | None:
        return self._get(_OUTBOX, (item_id,))

    def list_outbox(self) -> list[OutboxRow]:
        """Released items in queue order."""
        rows = self._conn.execute(
            "SELECT o.* FROM outbox AS o JOIN queue AS q ON q.item_id = o.item_id ORDER BY q.item_no"
        )
        return [_OUTBOX.decode(row) for row in rows]

    # --- contacts ---------------------------------------------------------------------

    def add_contact(self, row: ContactRow) -> tuple[ContactRow, bool]:
        """Record a contact once. Returns (row, created); an existing row is never overwritten."""
        return self._add_once(_CONTACTS, row)

    def get_contact(self, contact_key: str) -> ContactRow | None:
        return self._get(_CONTACTS, (contact_key,))

    def list_contacts(self, *, unit_key: str | None = None, request_id: str | None = None) -> list[ContactRow]:
        return self._list(_CONTACTS, unit_key=unit_key, request_id=request_id)

    # --- do-not-contact ---------------------------------------------------------------

    def add_dnc(self, row: DncRow) -> tuple[DncRow, bool]:
        """Log a do-not-contact entry once. Returns (row, created); the first entry is kept."""
        return self._add_once(_DNC, row)

    def get_dnc(self, key: str) -> DncRow | None:
        return self._get(_DNC, (key,))

    def list_dnc(self, *, kind: str | None = None) -> list[DncRow]:
        return self._list(_DNC, kind=kind)

    # --- decisions and bot calls ------------------------------------------------------

    def add_decision(self, row: DecisionRow) -> DecisionRow:
        """Append a decision line; a None seq becomes the run's next number."""
        with self._write():
            if row.seq is None:
                row = dataclasses.replace(row, seq=self._next_seq(_DECISIONS, row.run_id))
            return self._insert_and_get(_DECISIONS, row)

    def list_decisions(self, *, run_id: str | None = None, request_id: str | None = None) -> list[DecisionRow]:
        return self._list(_DECISIONS, run_id=run_id, request_id=request_id)

    def add_llm_call(self, row: LlmCallRow) -> LlmCallRow:
        """Append a bot call record; a None seq becomes the run's next number."""
        with self._write():
            if row.seq is None:
                row = dataclasses.replace(row, seq=self._next_seq(_LLM_CALLS, row.run_id))
            return self._insert_and_get(_LLM_CALLS, row)

    def list_llm_calls(self, *, run_id: str | None = None, bot: str | None = None) -> list[LlmCallRow]:
        return self._list(_LLM_CALLS, run_id=run_id, bot=bot)
