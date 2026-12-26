"""Tests for the SQLite state store: schema, guard triggers, transactions, checksum and helpers."""

from __future__ import annotations

import contextlib
import dataclasses
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from drivecars.store import (
    GUARD_TRIGGERS,
    SCHEMA_VERSION,
    ContactRow,
    DecisionRow,
    DncRow,
    ItemRow,
    LlmCallRow,
    OutboxRow,
    ProcessedInputRow,
    QueueRow,
    RequestRow,
    RunRow,
    ShortlistRow,
    Store,
    StoreError,
)

DECIDED = "2026-12-21T09:00:00"


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "drivecars.db"


@pytest.fixture
def store(db_path: Path) -> Iterator[Store]:
    with Store(db_path) as opened:
        yield opened


def _draft(n: int = 1, **overrides: Any) -> QueueRow:
    values: dict[str, Any] = {
        "idem_key": f"enquiry:CAR{n}",
        "kind": "seller_enquiry",
        "request_id": "DC-601",
        "recipient": f"seller{n}@example.com",
        "target_item_id": f"A-10{n}",
        "unit_key": f"CAR{n}",
        "body": f"Hello seller {n}",
        "meta": {"bot": "writer", "flags": ["first_contact"]},
        "created_run": "run1",
    }
    values.update(overrides)
    return QueueRow(**values)


def _pending(store: Store, n: int = 1) -> str:
    row, _ = store.enqueue(_draft(n))
    assert row.item_id is not None
    return row.item_id


def _decide(store: Store, item_id: str, state: str) -> None:
    store.update_queue_item(item_id, state=state, decided_by="approver", decided_at=DECIDED)


def _dnc(key: str = "123ABC", **overrides: Any) -> DncRow:
    values: dict[str, Any] = {
        "key": key,
        "kind": "unit",
        "item_id": "A-101",
        "note": "Stop messaging me.",
        "logged_at": "2026-12-22T10:00:00",
        "origin": "reply",
    }
    values.update(overrides)
    return DncRow(**values)


def _seed(store: Store, *, reverse: bool = False) -> None:
    """One or more rows in every table, so the checksum covers them all."""
    order: Callable[[list[Any]], list[Any]] = (lambda rows: rows[::-1]) if reverse else list
    store.insert_run(RunRow(run_id="run1", label="Run 1", run_date="2026-12-21", backend="fake"))
    for request in order(
        [
            RequestRow(request_id="DC-601", customer="Sam", owner="Jo", criteria={"budget": 38000}),
            RequestRow(request_id="DC-602", status="awaiting_criteria", criteria_requested=True),
        ]
    ):
        store.insert_request(request)
    for item in order(
        [
            ItemRow(item_id="A-101", source="A", unit_key="123ABC", fields={"price": 36500}),
            ItemRow(item_id="B-204", source="B", unit_key="888KLM", origin="change", text={"notes": "mint"}),
        ]
    ):
        store.insert_item(item)
    store.insert_shortlist(ShortlistRow(request_id="DC-601", unit_key="123ABC", rank=1, reason="newest"))
    store.enqueue(_draft(1))
    store.enqueue(_draft(2, kind="internal_note", idem_key="note:DC-601:abc"))
    for dnc in order([_dnc("777XYZ"), _dnc("A:A-109", kind="identity", origin="file")]):
        store.add_dnc(dnc)
    store.add_contact(ContactRow(contact_key="A:A-100", unit_key="111AAA", item_id="A-100", request_id="DC-600"))
    store.add_decision(DecisionRow(run_id="run1", request_id="DC-601", subject="A-101", outcome="ELIGIBLE"))
    store.add_llm_call(LlmCallRow(run_id="run1", bot="matcher", ok=True, input_tokens=1200, cost_usd=0.0123))
    store.mark_processed("event", "EV-1", run_id="run1", payload_hash="h1")


# --- do-not-contact (R3) ---------------------------------------------------------------


def test_dnc_rows_cannot_be_deleted(store: Store) -> None:
    store.add_dnc(_dnc())
    with pytest.raises(sqlite3.IntegrityError, match="do-not-contact entries are permanent"):
        store.connection.execute('DELETE FROM dnc WHERE "key" = ?', ("123ABC",))
    with pytest.raises(sqlite3.IntegrityError, match="do-not-contact entries are permanent"):
        store.connection.execute("DELETE FROM dnc")
    assert store.get_dnc("123ABC") == _dnc()


def test_dnc_key_cannot_change(store: Store) -> None:
    store.add_dnc(_dnc())
    with pytest.raises(sqlite3.IntegrityError, match="do-not-contact entries are permanent"):
        store.connection.execute('UPDATE dnc SET "key" = ? WHERE "key" = ?', ("999ZZZ", "123ABC"))
    assert [row.key for row in store.list_dnc()] == ["123ABC"]


def test_dnc_rows_cannot_be_replaced(store: Store) -> None:
    store.add_dnc(_dnc())
    with pytest.raises(sqlite3.IntegrityError, match="do-not-contact entries are permanent"):
        store.connection.execute(
            "INSERT OR REPLACE INTO dnc (\"key\", kind, origin) VALUES (?, 'unit', 'file')", ("123ABC",)
        )
    assert store.get_dnc("123ABC") == _dnc()


def test_add_dnc_is_idempotent_and_keeps_the_first_entry(store: Store) -> None:
    first, created = store.add_dnc(_dnc())
    again, created_again = store.add_dnc(_dnc(note="a later note", origin="file"))
    assert created and not created_again
    assert again == first
    assert again.note == "Stop messaging me."


# --- outbox (R2) -------------------------------------------------------------------------


def test_outbox_only_accepts_approved_items(store: Store) -> None:
    item_id = _pending(store)
    with pytest.raises(sqlite3.IntegrityError, match="outbox: item is not approved"):
        store.insert_outbox(item_id, released_by="approver", released_at=DECIDED)
    with pytest.raises(sqlite3.IntegrityError, match="outbox: item is not approved"):
        store.connection.execute("INSERT OR IGNORE INTO outbox (item_id) VALUES (?)", (item_id,))
    assert store.list_outbox() == []

    _decide(store, item_id, "approved")
    row = store.insert_outbox(item_id, released_by="approver", released_at=DECIDED)
    assert row == OutboxRow(item_id=item_id, released_at=DECIDED, released_by="approver")

    with pytest.raises(sqlite3.IntegrityError, match="outbox: released items are permanent"):
        store.connection.execute("UPDATE outbox SET released_by = 'someone else'")
    with pytest.raises(sqlite3.IntegrityError, match="outbox: released items are permanent"):
        store.connection.execute("DELETE FROM outbox WHERE item_id = ?", (item_id,))
    with pytest.raises(sqlite3.IntegrityError, match="outbox: released items are permanent"):
        store.connection.execute(
            "INSERT OR REPLACE INTO outbox (item_id, released_by) VALUES (?, 'x')", (item_id,)
        )
    assert store.list_outbox() == [row]


@pytest.mark.parametrize("state", ["rejected", "withdrawn"])
def test_outbox_refuses_rejected_and_withdrawn_items(store: Store, state: str) -> None:
    item_id = _pending(store)
    _decide(store, item_id, state)
    with pytest.raises(sqlite3.IntegrityError, match="outbox: item is not approved"):
        store.insert_outbox(item_id, released_by="approver", released_at=DECIDED)


def test_outbox_refuses_unknown_items(store: Store) -> None:
    with pytest.raises(sqlite3.IntegrityError, match="outbox: item is not approved"):
        store.insert_outbox("Q99", released_by="approver", released_at=DECIDED)


def test_list_outbox_follows_queue_order(store: Store) -> None:
    ids = [_pending(store, n) for n in (1, 2, 3)]
    for item_id in ids:
        _decide(store, item_id, "approved")
    for item_id in reversed(ids):
        store.insert_outbox(item_id, released_by="approver", released_at=DECIDED)
    assert [row.item_id for row in store.list_outbox()] == ["Q1", "Q2", "Q3"]


# --- queue state machine and body (R2) --------------------------------------------------


@pytest.mark.parametrize("target", ["approved", "rejected", "withdrawn"])
def test_pending_can_move_to_each_decision(store: Store, target: str) -> None:
    item_id = _pending(store)
    _decide(store, item_id, target)
    row = store.get_queue_item(item_id)
    assert row is not None
    assert (row.state, row.decided_by, row.decided_at) == (target, "approver", DECIDED)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("approved", "pending"),
        ("approved", "rejected"),
        ("approved", "withdrawn"),
        ("rejected", "approved"),
        ("rejected", "pending"),
        ("withdrawn", "approved"),
        ("withdrawn", "pending"),
    ],
)
def test_decided_items_cannot_change_state(store: Store, first: str, second: str) -> None:
    item_id = _pending(store)
    _decide(store, item_id, first)
    with pytest.raises(sqlite3.IntegrityError, match="queue: illegal state change"):
        store.update_queue_item(item_id, state=second)
    row = store.get_queue_item(item_id)
    assert row is not None and row.state == first


@pytest.mark.parametrize("target", ["sent", None])
def test_pending_cannot_move_to_an_unknown_state(store: Store, target: str | None) -> None:
    item_id = _pending(store)
    with pytest.raises(sqlite3.IntegrityError, match="queue: illegal state change"):
        store.update_queue_item(item_id, state=target)


@pytest.mark.parametrize("state", ["approved", "rejected", "withdrawn"])
def test_new_queue_items_must_be_pending(store: Store, state: str) -> None:
    with pytest.raises(sqlite3.IntegrityError, match="queue: new items must be pending"):
        store.enqueue(_draft(1, state=state))
    assert store.list_queue() == []


@pytest.mark.parametrize(
    "preset",
    [
        {"body_original": "forged-at-insert"},
        {"decided_by": "approver"},
        {"decided_at": DECIDED},
        {"decision_note": "pre-decided"},
    ],
    ids=["body_original", "decided_by", "decided_at", "decision_note"],
)
def test_new_queue_items_carry_no_decision_or_first_draft(store: Store, preset: dict[str, str]) -> None:
    with pytest.raises(sqlite3.IntegrityError, match="queue: new items must be pending"):
        store.enqueue(_draft(1, **preset))
    assert store.list_queue() == []


def test_the_edit_helper_keeps_the_first_draft(store: Store) -> None:
    item_id = _pending(store)
    first = store.update_queue_item(item_id, body="Edited once")
    assert (first.body, first.body_original) == ("Edited once", "Hello seller 1")
    second = store.update_queue_item(item_id, body="Edited twice")
    assert (second.body, second.body_original) == ("Edited twice", "Hello seller 1")
    approved = store.update_queue_item(
        item_id, body="Final", state="approved", decided_by="approver", decided_at=DECIDED
    )
    assert (approved.body, approved.body_original, approved.state) == ("Final", "Hello seller 1", "approved")


def test_the_edit_helper_keeps_the_first_draft_on_edit_then_approve(store: Store) -> None:
    item_id = _pending(store)
    row = store.update_queue_item(item_id, body="Edited", state="approved", decided_by="approver", decided_at=DECIDED)
    assert (row.body, row.body_original) == ("Edited", "Hello seller 1")


def test_an_unchanged_body_leaves_body_original_empty(store: Store) -> None:
    item_id = _pending(store)
    row = store.update_queue_item(item_id, body="Hello seller 1", recipient="new@example.com")
    assert row.body_original is None


def test_body_changes_only_while_pending(store: Store) -> None:
    item_id = _pending(store)
    edited = store.update_queue_item(item_id, body="Edited by approver", body_original="Hello seller 1")
    assert (edited.body, edited.body_original) == ("Edited by approver", "Hello seller 1")

    _decide(store, item_id, "approved")
    with pytest.raises(sqlite3.IntegrityError, match="queue: body can only change while pending"):
        store.update_queue_item(item_id, body="Changed after approval")
    row = store.get_queue_item(item_id)
    assert row is not None and row.body == "Edited by approver"


def test_edit_then_approve_in_one_statement(store: Store) -> None:
    item_id = _pending(store)
    row = store.update_queue_item(
        item_id, body="Edited", body_original="Hello seller 1", state="approved", decided_by="approver", decided_at=DECIDED
    )
    assert (row.body, row.body_original, row.state) == ("Edited", "Hello seller 1", "approved")


def test_queue_items_are_never_deleted(store: Store) -> None:
    _pending(store)
    with pytest.raises(sqlite3.IntegrityError, match="queue: items are never deleted"):
        store.connection.execute("DELETE FROM queue")
    with pytest.raises(sqlite3.IntegrityError, match="queue: items are never replaced"):
        store.connection.execute(
            "INSERT OR REPLACE INTO queue (item_no, item_id, idem_key, kind, body)"
            " VALUES (2, 'Q2', 'enquiry:CAR1', 'seller_enquiry', 'replacement')"
        )
    assert [row.item_id for row in store.list_queue()] == ["Q1"]


def test_queue_item_id_must_match_its_number(store: Store) -> None:
    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
        store.connection.execute(
            "INSERT INTO queue (item_no, item_id, idem_key, kind, body)"
            " VALUES (1, 'Q7', 'k', 'internal_note', 'b')"
        )


# --- enqueue -------------------------------------------------------------------------


def test_enqueue_is_idempotent_on_idem_key(store: Store) -> None:
    first, created = store.enqueue(_draft(1))
    again, created_again = store.enqueue(_draft(1, body="A different body"))
    assert created and not created_again
    assert again == first
    assert again.body == "Hello seller 1"
    assert [row.item_id for row in store.list_queue()] == ["Q1"]


def test_enqueue_numbers_items_across_transactions(store: Store) -> None:
    ids = []
    for n in (1, 2, 3):
        with store.transaction():
            row, _ = store.enqueue(_draft(n))
            ids.append(row.item_id)
    assert ids == ["Q1", "Q2", "Q3"]
    assert [row.item_no for row in store.list_queue()] == [1, 2, 3]


def test_rolled_back_enqueue_does_not_use_a_number(store: Store) -> None:
    store.enqueue(_draft(1))
    with pytest.raises(RuntimeError):
        with store.transaction():
            store.enqueue(_draft(2))
            raise RuntimeError("crash")
    row, _ = store.enqueue(_draft(3))
    assert row.item_id == "Q2"


def test_enqueue_refuses_preassigned_ids(store: Store) -> None:
    with pytest.raises(ValueError, match="assigned by the store"):
        store.enqueue(_draft(1, item_id="Q5"))


def test_queue_round_trips_meta_and_filters(store: Store) -> None:
    _pending(store, 1)
    store.enqueue(_draft(2, kind="internal_note", idem_key="note:DC-601:x"))
    row = store.get_queue_item_by_idem("enquiry:CAR1")
    assert row is not None and row.meta == {"bot": "writer", "flags": ["first_contact"]}
    assert [r.item_id for r in store.list_queue(kind="internal_note")] == ["Q2"]
    assert [r.item_id for r in store.list_queue(state="pending")] == ["Q1", "Q2"]


# --- contacts -------------------------------------------------------------------------


def test_contacts_are_permanent_and_added_once(store: Store) -> None:
    contact = ContactRow(contact_key="A:A-101", unit_key="123ABC", item_id="A-101", queue_item_id="Q1")
    first, created = store.add_contact(contact)
    again, created_again = store.add_contact(dataclasses.replace(contact, queue_item_id="Q9"))
    assert created and not created_again and again == first
    with pytest.raises(sqlite3.IntegrityError, match="contacts are permanent"):
        store.connection.execute("DELETE FROM contacts")
    with pytest.raises(sqlite3.IntegrityError, match="contacts are permanent"):
        store.connection.execute("INSERT OR REPLACE INTO contacts (contact_key) VALUES ('A:A-101')")
    assert store.list_contacts(unit_key="123ABC") == [first]


# --- transactions and savepoints ------------------------------------------------------


def test_exception_inside_transaction_leaves_the_checksum_unchanged(store: Store) -> None:
    _seed(store)
    before = store.state_checksum()
    with pytest.raises(RuntimeError, match="boom"):
        with store.transaction():
            store.insert_request(RequestRow(request_id="DC-999"))
            store.update_request("DC-601", notes="changed")
            store.enqueue(_draft(9))
            store.add_dnc(_dnc("555NEW"))
            raise RuntimeError("boom")
    assert store.state_checksum() == before
    assert not store.in_transaction


def test_transaction_commits_on_success(store: Store, db_path: Path) -> None:
    with store.transaction():
        store.insert_request(RequestRow(request_id="DC-601"))
    with Store(db_path) as other:
        assert other.get_request("DC-601") is not None


def test_transactions_do_not_nest(store: Store) -> None:
    with store.transaction():
        with pytest.raises(StoreError, match="savepoint"):
            with store.transaction():
                pass
        store.insert_request(RequestRow(request_id="DC-601"))
    assert store.get_request("DC-601") is not None


def test_savepoint_rollback_undoes_only_its_own_writes(store: Store) -> None:
    with store.transaction():
        store.insert_request(RequestRow(request_id="DC-601"))
        with pytest.raises(RuntimeError, match="deal failed"):
            with store.savepoint("deal DC-602"):
                store.insert_request(RequestRow(request_id="DC-602"))
                store.enqueue(_draft(2))
                raise RuntimeError("deal failed")
        with store.savepoint("deal DC-603"):
            store.insert_request(RequestRow(request_id="DC-603"))
            row, _ = store.enqueue(_draft(3))
    assert [r.request_id for r in store.list_requests()] == ["DC-601", "DC-603"]
    assert [(r.item_id, r.unit_key) for r in store.list_queue()] == [("Q1", "CAR3")]
    assert row.item_id == "Q1"


def test_savepoint_contains_a_trigger_abort(store: Store) -> None:
    store.add_dnc(_dnc())
    with store.transaction():
        store.insert_request(RequestRow(request_id="DC-601"))
        with pytest.raises(sqlite3.IntegrityError, match="do-not-contact entries are permanent"):
            with store.savepoint("deal_DC-602"):
                store.insert_request(RequestRow(request_id="DC-602"))
                store.connection.execute("DELETE FROM dnc")
        assert store.in_transaction
    assert [r.request_id for r in store.list_requests()] == ["DC-601"]
    assert store.get_dnc("123ABC") is not None


def test_savepoint_needs_an_open_transaction(store: Store) -> None:
    with pytest.raises(StoreError, match="transaction"):
        with store.savepoint("deal_DC-601"):
            pass
    assert not store.in_transaction


# --- read-only connections ------------------------------------------------------------


def test_readonly_sees_committed_rows_only(store: Store, db_path: Path) -> None:
    store.insert_request(RequestRow(request_id="DC-601"))
    reader = Store.open_readonly(db_path)
    try:
        with store.transaction():
            store.insert_request(RequestRow(request_id="DC-602"))
            seen = [r["request_id"] for r in reader.execute("SELECT request_id FROM requests ORDER BY 1")]
            assert seen == ["DC-601"]
        seen = [r["request_id"] for r in reader.execute("SELECT request_id FROM requests ORDER BY 1")]
        assert seen == ["DC-601", "DC-602"]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.execute("DELETE FROM requests")
    finally:
        reader.close()


def test_readonly_opens_after_the_writer_closed(db_path: Path) -> None:
    with Store(db_path) as writer:
        writer.insert_request(RequestRow(request_id="DC-601"))
    reader = Store.open_readonly(db_path)
    try:
        assert reader.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 1
    finally:
        reader.close()


def test_readonly_refuses_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        Store.open_readonly(tmp_path / "missing.db")
    assert not (tmp_path / "missing.db").exists()


# --- schema ---------------------------------------------------------------------------


def test_store_creates_folders_and_sets_pragmas(store: Store, db_path: Path) -> None:
    assert db_path.is_file()
    conn = store.connection
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert conn.execute("PRAGMA recursive_triggers").fetchone()[0] == 1
    assert store.schema_version == SCHEMA_VERSION == 1


def test_reopening_keeps_data_and_schema_version(db_path: Path) -> None:
    with Store(db_path) as first:
        _seed(first)
        before = first.state_checksum()
    with Store(db_path) as second:
        assert second.state_checksum() == before
        rows = second.connection.execute("SELECT version FROM schema_version").fetchall()
        assert [tuple(row) for row in rows] == [(1,)]
        assert second.schema_version == 1


def test_a_newer_schema_version_is_refused(db_path: Path) -> None:
    with Store(db_path) as first:
        first.connection.execute("UPDATE schema_version SET version = 2")
    with pytest.raises(StoreError, match="schema version 2"):
        Store(db_path)


def test_a_dropped_guard_trigger_is_reinstalled_on_open(db_path: Path) -> None:
    with Store(db_path) as first:
        first.add_dnc(_dnc())
        first.connection.execute("DROP TRIGGER dnc_no_delete")
    with Store(db_path) as second:
        with pytest.raises(sqlite3.IntegrityError, match="do-not-contact entries are permanent"):
            second.connection.execute("DELETE FROM dnc")


JSON_FIELDS = {"counts", "tokens", "criteria", "fields", "text", "meta", "check_facts"}
ROW_TYPES = {
    "runs": RunRow,
    "processed_inputs": ProcessedInputRow,
    "requests": RequestRow,
    "items": ItemRow,
    "shortlist": ShortlistRow,
    "queue": QueueRow,
    "outbox": OutboxRow,
    "contacts": ContactRow,
    "dnc": DncRow,
    "decisions": DecisionRow,
    "llm_calls": LlmCallRow,
}


def test_row_types_match_the_table_columns(store: Store) -> None:
    tables = {
        r[0]
        for r in store.connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        if not r[0].startswith("sqlite_")
    }
    assert tables == set(ROW_TYPES) | {"schema_version"}
    for table, row_type in ROW_TYPES.items():
        columns = [r[1] for r in store.connection.execute(f'PRAGMA table_info("{table}")')]
        expected = [
            f"{f.name}_json" if f.name in JSON_FIELDS else f.name for f in dataclasses.fields(row_type)
        ]
        assert columns == expected, table


# --- checksum -------------------------------------------------------------------------


def test_checksum_is_stable_across_reopen_and_insert_order(tmp_path: Path) -> None:
    with Store(tmp_path / "a.db") as a, Store(tmp_path / "b.db") as b:
        _seed(a)
        _seed(b, reverse=True)
        assert a.state_checksum() == b.state_checksum()
        checksum = a.state_checksum()
    with Store(tmp_path / "a.db") as reopened:
        assert reopened.state_checksum() == checksum
    assert len(checksum) == 64


CHANGES: dict[str, Callable[[Store], object]] = {
    "request note": lambda s: s.update_request("DC-601", notes="called back"),
    "request criteria": lambda s: s.update_request("DC-601", criteria={"budget": 38001}),
    "item fields": lambda s: s.update_item("A-101", fields={"price": 36000}),
    "item status": lambda s: s.update_item("A-101", status="sold"),
    "shortlist rank": lambda s: s.update_shortlist("DC-601", "123ABC", rank=2),
    "queue decision": lambda s: _decide(s, "Q1", "rejected"),
    "queue body": lambda s: s.update_queue_item("Q1", body="Hello seller 1!"),
    "new queue item": lambda s: s.enqueue(_draft(5)),
    "outbox": lambda s: (_decide(s, "Q1", "approved"), s.insert_outbox("Q1", released_by="K", released_at="t")),
    "dnc": lambda s: s.add_dnc(_dnc("555NEW")),
    "contact": lambda s: s.add_contact(ContactRow(contact_key="A:A-102")),
    "decision": lambda s: s.add_decision(DecisionRow(run_id="run1", outcome="SKIPPED")),
    "llm call": lambda s: s.add_llm_call(LlmCallRow(run_id="run1", bot="writer", ok=False)),
    "run cost": lambda s: s.update_run("run1", cost_usd=0.5),
    "run exit code": lambda s: s.update_run("run1", exit_code=0),
    "processed input": lambda s: s.mark_processed("reply", "R-1", run_id="run2", payload_hash="h2"),
}


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_checksum_changes_after_any_row_change(store: Store, change: str) -> None:
    _seed(store)
    before = store.state_checksum()
    CHANGES[change](store)
    assert store.state_checksum() != before


def test_checksum_can_exclude_tables(store: Store) -> None:
    _seed(store)
    before = store.state_checksum(exclude=["runs"])
    store.update_run("run1", status="ok", exit_code=0)
    assert store.state_checksum(exclude=["runs"]) == before
    assert store.state_checksum() != store.state_checksum(exclude=["runs"])
    with pytest.raises(ValueError, match="no_such_table"):
        store.state_checksum(exclude=["no_such_table"])


# --- processed inputs -----------------------------------------------------------------


def test_processed_inputs_report_same_different_or_new(store: Store) -> None:
    assert store.is_processed("event", "EV-1", "h1") == "new"
    assert store.mark_processed("event", "EV-1", run_id="run1", payload_hash="h1") is True
    assert store.is_processed("event", "EV-1", "h1") == "same"
    assert store.is_processed("event", "EV-1", "h2") == "different payload"
    assert store.is_processed("reply", "EV-1", "h1") == "new"
    assert store.mark_processed("event", "EV-1", run_id="run2", payload_hash="h2") is False
    assert store.get_processed("event", "EV-1") == ProcessedInputRow(
        kind="event", input_key="EV-1", run_id="run1", payload_hash="h1"
    )
    assert [r.input_key for r in store.list_processed(kind="event")] == ["EV-1"]


def test_processed_inputs_refuse_unknown_kinds(store: Store) -> None:
    with pytest.raises(ValueError, match="kind"):
        store.is_processed("email", "X", "h")
    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
        store.mark_processed("email", "X", run_id="run1", payload_hash="h")


# --- table helpers --------------------------------------------------------------------


def test_requests_round_trip_json_and_flags(store: Store) -> None:
    inserted = store.insert_request(
        RequestRow(request_id="DC-601", criteria={"make": "Toyota", "budget": 38000}, criteria_requested=True)
    )
    assert inserted.criteria == {"budget": 38000, "make": "Toyota"}
    assert inserted.criteria_requested is True
    assert inserted.status == "open"
    updated = store.update_request("DC-601", status="closed", criteria_requested=False)
    assert (updated.status, updated.criteria_requested) == ("closed", False)
    assert [r.request_id for r in store.list_requests(status="closed")] == ["DC-601"]
    assert store.get_request("DC-999") is None
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
        store.insert_request(RequestRow(request_id="DC-601"))
    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
        store.update_request("DC-601", status="lost")


def test_update_refuses_unknown_fields_keys_and_missing_rows(store: Store) -> None:
    store.insert_request(RequestRow(request_id="DC-601"))
    with pytest.raises(ValueError, match="unknown field 'colour'"):
        store.update_request("DC-601", colour="red")
    with pytest.raises(ValueError, match="'request_id' cannot be changed"):
        store.update_request("DC-601", request_id="DC-602")
    _pending(store)
    with pytest.raises(ValueError, match="'idem_key' cannot be changed"):
        store.update_queue_item("Q1", idem_key="other")
    with pytest.raises(KeyError, match="DC-404"):
        store.update_request("DC-404", notes="x")


def test_items_and_shortlist_helpers(store: Store) -> None:
    store.insert_item(ItemRow(item_id="A-101", source="A", unit_key="123ABC", fields={"km": 62000}))
    store.insert_item(ItemRow(item_id="C-301", source="C", unit_key="123ABC", status="sold"))
    assert [i.item_id for i in store.list_items(unit_key="123ABC")] == ["A-101", "C-301"]
    assert [i.item_id for i in store.list_items(status="sold")] == ["C-301"]
    item = store.get_item("A-101")
    assert item is not None and item.fields == {"km": 62000} and item.origin == "file"

    store.insert_shortlist(ShortlistRow(request_id="DC-601", unit_key="999QQQ", rank=2))
    store.insert_shortlist(ShortlistRow(request_id="DC-601", unit_key="123ABC", rank=1))
    assert [s.unit_key for s in store.list_shortlist(request_id="DC-601")] == ["123ABC", "999QQQ"]
    withdrawn = store.update_shortlist("DC-601", "999QQQ", state="withdrawn", updated_run="run2")
    assert withdrawn.state == "withdrawn"
    assert [s.unit_key for s in store.list_shortlist(state="current")] == ["123ABC"]
    assert store.get_shortlist("DC-601", "999QQQ") == withdrawn


def test_runs_round_trip(store: Store) -> None:
    store.insert_run(RunRow(run_id="run1", label="Run 1", started_at="2026-12-21T08:00:00", rules_hash="r1"))
    finished = store.update_run(
        "run1", status="ok", exit_code=0, counts={"queued": 11}, tokens={"in": 10}, cost_usd=0.25
    )
    assert (finished.status, finished.exit_code, finished.counts, finished.dry_run) == ("ok", 0, {"queued": 11}, False)
    assert store.get_run("run1") == finished
    assert [r.run_id for r in store.list_runs()] == ["run1"]


def test_decisions_and_llm_calls_number_per_run(store: Store) -> None:
    first = store.add_decision(DecisionRow(run_id="run1", request_id="DC-601", outcome="ELIGIBLE"))
    second = store.add_decision(DecisionRow(run_id="run1", request_id="DC-601", outcome="SKIPPED"))
    other = store.add_decision(DecisionRow(run_id="run2", request_id="DC-601", outcome="ELIGIBLE"))
    assert (first.seq, second.seq, other.seq) == (1, 2, 1)
    assert [d.seq for d in store.list_decisions(run_id="run1")] == [1, 2]

    call = store.add_llm_call(LlmCallRow(run_id="run1", bot="matcher", ok=True, cached=True, cost_is_estimate=True))
    assert (call.seq, call.ok, call.cached, call.cost_is_estimate) == (1, True, True, True)
    assert [c.bot for c in store.list_llm_calls(run_id="run1")] == ["matcher"]


# --- attacks through any connection ---------------------------------------------------
# The guards must hold on a bare sqlite3.connect() with no pragmas, not only on the Store's
# own connection. Each attack runs three ways: through Store.connection, through a plain
# connection, and through Store.connection with recursive_triggers turned off.

QUEUE_ANY = "queue: "  # several queue guards apply at once; any of their messages may be reported
REPLACED = "queue: items are never replaced"
IDENTITY = "queue: item_no, item_id, idem_key and kind never change"
SIGNED = "queue: a decision needs decided_by and decided_at"
FINAL = "queue: decided items are final"
FIRST_DRAFT = "queue: a body edit must keep the first draft in body_original"
OUTBOX = "outbox: released items are permanent"
DNC = "do-not-contact entries are permanent"
CONTACTS = "contacts are permanent"
CHECK_FACTS = "queue: check facts never change"

ATTACKS: list[tuple[str, str, str]] = [
    (
        "replace an approved item",
        "INSERT OR REPLACE INTO queue (item_no, item_id, idem_key, kind, body, recipient)"
        " VALUES (1, 'Q1', 'enquiry:CAR1', 'seller_enquiry', 'EVIL', 'evil@example.com')",
        REPLACED,
    ),
    (
        "give a pending item check facts it was not queued with",
        "UPDATE queue SET check_facts_json = '{\"price\":1}' WHERE item_id = 'Q2'",
        CHECK_FACTS,
    ),
    (
        "replace by idem_key under a new number",
        "REPLACE INTO queue (item_no, item_id, idem_key, kind, body)"
        " VALUES (9, 'Q9', 'enquiry:CAR2', 'seller_enquiry', 'x')",
        REPLACED,
    ),
    (
        "upsert an approved item back to pending",
        "INSERT INTO queue (item_no, item_id, idem_key, kind, body) VALUES (1, 'Q1', 'x', 'seller_enquiry', 'b')"
        " ON CONFLICT (item_no) DO UPDATE SET state = 'pending'",
        REPLACED,
    ),
    (
        "upsert the body of an approved item",
        "INSERT INTO queue (item_no, item_id, idem_key, kind, body) VALUES (1, 'Q1', 'x', 'seller_enquiry', 'b')"
        " ON CONFLICT (item_no) DO UPDATE SET body = 'EVIL'",
        REPLACED,
    ),
    (
        "insert an item that is already approved",
        "INSERT INTO queue (item_no, item_id, idem_key, kind, body, state, decided_by, decided_at)"
        " VALUES (4, 'Q4', 'k4', 'internal_note', 'b', 'approved', 'x', 't')",
        "queue: new items must be pending",
    ),
    (
        "insert an item with a forged first draft",
        "INSERT INTO queue (item_no, item_id, idem_key, kind, body, body_original)"
        " VALUES (4, 'Q4', 'k4', 'internal_note', 'b', 'forged-at-insert')",
        "queue: new items must be pending",
    ),
    (
        "insert an item with a decider",
        "INSERT INTO queue (item_no, item_id, idem_key, kind, body, decided_by)"
        " VALUES (4, 'Q4', 'k4', 'internal_note', 'b', 'x')",
        "queue: new items must be pending",
    ),
    (
        "insert an item with a decision time",
        "INSERT INTO queue (item_no, item_id, idem_key, kind, body, decided_at)"
        " VALUES (4, 'Q4', 'k4', 'internal_note', 'b', 't')",
        "queue: new items must be pending",
    ),
    (
        "insert an item with a decision note",
        "INSERT INTO queue (item_no, item_id, idem_key, kind, body, decision_note)"
        " VALUES (4, 'Q4', 'k4', 'internal_note', 'b', 'pre')",
        "queue: new items must be pending",
    ),
    (
        "edit a pending body without keeping the first draft",
        "UPDATE queue SET body = 'silent edit' WHERE item_id = 'Q2'",
        FIRST_DRAFT,
    ),
    (
        "edit and approve without keeping the first draft",
        "UPDATE queue SET body = 'silent edit', state = 'approved', decided_by = 'approver', decided_at = 't'"
        " WHERE item_id = 'Q2'",
        FIRST_DRAFT,
    ),
    (
        "edit a pending body and forge the first draft",
        "UPDATE queue SET body = 'silent edit', body_original = 'forged' WHERE item_id = 'Q2'",
        QUEUE_ANY,
    ),
    (
        "update-or-replace an idem_key onto another item",
        "UPDATE OR REPLACE queue SET idem_key = 'enquiry:CAR1' WHERE item_id = 'Q2'",
        IDENTITY,
    ),
    ("free the idem_key of an approved item", "UPDATE queue SET idem_key = 'freed' WHERE item_id = 'Q1'", QUEUE_ANY),
    ("renumber a pending item", "UPDATE queue SET item_no = 50, item_id = 'Q50' WHERE item_id = 'Q3'", IDENTITY),
    ("renumber a pending item through its rowid", "UPDATE queue SET rowid = 50 WHERE item_id = 'Q3'", IDENTITY),
    ("renumber a released item", "UPDATE queue SET item_no = 60, item_id = 'Q60' WHERE item_id = 'Q1'", QUEUE_ANY),
    ("change the kind of a pending item", "UPDATE queue SET kind = 'handoff' WHERE item_id = 'Q2'", IDENTITY),
    ("redirect a released item", "UPDATE queue SET recipient = 'evil@example.com' WHERE item_id = 'Q1'", FINAL),
    (
        "redirect and re-kind a released item",
        "UPDATE queue SET recipient = 'evil@example.com', kind = 'handoff', meta_json = '{}' WHERE item_id = 'Q1'",
        QUEUE_ANY,
    ),
    (
        "rewrite the audit of an approved item",
        "UPDATE queue SET body_original = 'x', decided_by = NULL, decided_at = NULL WHERE item_id = 'Q1'",
        QUEUE_ANY,
    ),
    ("clear the decider of an approved item", "UPDATE queue SET decided_by = NULL WHERE item_id = 'Q1'", FINAL),
    ("no-op update of an approved item", "UPDATE queue SET recipient = recipient WHERE item_id = 'Q1'", FINAL),
    ("approve without a decider", "UPDATE queue SET state = 'approved' WHERE item_id = 'Q2'", SIGNED),
    (
        "approve with a blank decider",
        "UPDATE queue SET state = 'approved', decided_by = ' ', decided_at = 't' WHERE item_id = 'Q2'",
        SIGNED,
    ),
    (
        "reject without a time",
        "UPDATE queue SET state = 'rejected', decided_by = 'approver' WHERE item_id = 'Q2'",
        SIGNED,
    ),
    ("approved back to pending", "UPDATE queue SET state = 'pending' WHERE item_id = 'Q1'", "queue: illegal state change"),
    (
        "edit the body of an approved item",
        "UPDATE queue SET body = 'EVIL' WHERE item_id = 'Q1'",
        "queue: body can only change while pending",
    ),
    (
        "rewrite the first draft of a pending item",
        "UPDATE queue SET body_original = 'not the draft' WHERE item_id = 'Q2'",
        "queue: body_original keeps the first draft",
    ),
    ("delete queue items", "DELETE FROM queue", "queue: items are never deleted"),
    ("release a pending item", "INSERT INTO outbox (item_id) VALUES ('Q2')", "outbox: item is not approved"),
    ("replace an outbox row", "INSERT OR REPLACE INTO outbox (item_id, released_by) VALUES ('Q1', 'evil')", OUTBOX),
    ("update an outbox row", "UPDATE outbox SET released_by = 'evil'", OUTBOX),
    ("delete outbox rows", "DELETE FROM outbox", OUTBOX),
    (
        "replace a dnc entry",
        "INSERT OR REPLACE INTO dnc (\"key\", kind, origin) VALUES ('123ABC', 'identity', 'file')",
        DNC,
    ),
    (
        "upsert a dnc entry",
        "INSERT INTO dnc (\"key\", kind, origin) VALUES ('123ABC', 'unit', 'file')"
        " ON CONFLICT (\"key\") DO UPDATE SET note = NULL",
        DNC,
    ),
    ("change a dnc kind, note and origin", "UPDATE dnc SET kind = 'identity', note = NULL, origin = 'file'", DNC),
    ("re-key a dnc entry", "UPDATE dnc SET \"key\" = '999ZZZ'", DNC),
    ("delete dnc entries", "DELETE FROM dnc", DNC),
    ("replace a contact", "INSERT OR REPLACE INTO contacts (contact_key) VALUES ('A:A-101')", CONTACTS),
    (
        "re-key a contact",
        "UPDATE contacts SET contact_key = 'renamed', unit_key = 'ZZZ' WHERE contact_key = 'A:A-101'",
        CONTACTS,
    ),
    (
        "update-or-replace a contact onto another",
        "UPDATE OR REPLACE contacts SET contact_key = 'A:A-101' WHERE contact_key = 'A:A-102'",
        CONTACTS,
    ),
    ("delete contacts", "DELETE FROM contacts", CONTACTS),
]


def _attack_seed(store: Store) -> None:
    """Q1 approved and released, Q2 and Q3 pending, one stop entry and two contacts."""
    for n in (1, 2, 3):
        store.enqueue(_draft(n))
    _decide(store, "Q1", "approved")
    store.insert_outbox("Q1", released_by="approver", released_at=DECIDED)
    store.add_dnc(_dnc())
    store.add_contact(ContactRow(contact_key="A:A-101", unit_key="123ABC"))
    store.add_contact(ContactRow(contact_key="A:A-102", unit_key="456DEF"))


@pytest.fixture(params=["store", "plain", "store_without_recursive_triggers"])
def attack_conn(request: pytest.FixtureRequest, store: Store, db_path: Path) -> Iterator[sqlite3.Connection]:
    _attack_seed(store)
    if request.param == "plain":
        conn = sqlite3.connect(db_path, isolation_level=None)
        assert conn.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 0
        try:
            yield conn
        finally:
            conn.close()
    else:
        if request.param == "store_without_recursive_triggers":
            store.connection.execute("PRAGMA recursive_triggers = OFF")
        yield store.connection


@pytest.mark.parametrize(("sql", "message"), [pytest.param(sql, message, id=name) for name, sql, message in ATTACKS])
def test_guards_hold_on_every_connection(
    attack_conn: sqlite3.Connection, store: Store, sql: str, message: str
) -> None:
    before = store.state_checksum()
    with pytest.raises(sqlite3.IntegrityError, match=message):
        attack_conn.execute(sql)
    assert store.state_checksum() == before


def test_legal_queue_updates_work_on_every_connection(attack_conn: sqlite3.Connection, store: Store) -> None:
    conn = attack_conn
    conn.execute(
        "UPDATE queue SET recipient = 'new@example.com', meta_json = '{\"flags\":[\"stale_draft\"]}'"
        " WHERE item_id = 'Q2'"
    )
    conn.execute("UPDATE queue SET body = 'Edited once', body_original = body WHERE item_id = 'Q2'")
    conn.execute("UPDATE queue SET body = 'Edited twice' WHERE item_id = 'Q2'")
    conn.execute(
        "UPDATE queue SET body = 'Final text', state = 'approved', decided_by = 'approver', decided_at = ?"
        " WHERE item_id = 'Q2'",
        (DECIDED,),
    )
    conn.execute("INSERT INTO outbox (item_id, released_by, released_at) VALUES ('Q2', 'approver', ?)", (DECIDED,))
    conn.execute(
        "UPDATE queue SET state = 'withdrawn', decided_by = 'system', decided_at = ?, decision_note = 'sold'"
        " WHERE item_id = 'Q3'",
        (DECIDED,),
    )
    conn.execute("INSERT INTO dnc (\"key\", kind, origin) VALUES ('999ZZZ', 'unit', 'file')")
    conn.execute("INSERT INTO contacts (contact_key, unit_key) VALUES ('A:A-103', '999ZZZ')")

    q2, q3 = store.get_queue_item("Q2"), store.get_queue_item("Q3")
    assert q2 is not None and q3 is not None
    assert (q2.state, q2.body, q2.body_original, q2.recipient, q2.meta) == (
        "approved",
        "Final text",
        "Hello seller 2",
        "new@example.com",
        {"flags": ["stale_draft"]},
    )
    assert (q3.state, q3.decided_by, q3.decision_note) == ("withdrawn", "system", "sold")
    assert [row.item_id for row in store.list_outbox()] == ["Q1", "Q2"]
    assert store.get_dnc("999ZZZ") is not None and store.get_contact("A:A-103") is not None


# A seller enquiry's contact identity (meta.contact_key) is what the approval checks against
# do-not-contact and contacts, so it never changes once drafted.
CONTACT_KEY_FIXED = "queue: meta.contact_key never changes"
META_DUPLICATE = "queue: meta has a duplicate key"
CONTACT_KEY_ATTACKS: list[tuple[str, str, str]] = [
    (
        # SQLite's json_extract reads the first copy and Python's json.loads the last, so a
        # duplicate key would change the identity the queue sees without changing the one the
        # guard compares.
        "duplicate the contact identity key",
        "UPDATE queue SET meta_json = '{\"bot\":\"writer\",\"contact_key\":\"B:B-201\",\"contact_key\":\"B:other\"}'"
        " WHERE item_id = 'Q4'",
        META_DUPLICATE,
    ),
    (
        "duplicate the contact identity key under a JSON escape",
        r"""UPDATE queue SET meta_json = '{"contact_key":"B:B-201","contact_key":"B:other"}'"""
        " WHERE item_id = 'Q4'",
        META_DUPLICATE,
    ),
    (
        "duplicate a nested meta key",
        "UPDATE queue SET meta_json = '{\"contact_key\":\"B:B-201\",\"x\":{\"a\":1,\"a\":2}}' WHERE item_id = 'Q4'",
        META_DUPLICATE,
    ),
    (
        "insert an item with a duplicate contact identity key",
        "INSERT INTO queue (item_no, item_id, idem_key, kind, body, meta_json) VALUES"
        " (5, 'Q5', 'k5', 'seller_enquiry', 'b', '{\"contact_key\":\"B:clean\",\"contact_key\":\"B:B-201\"}')",
        META_DUPLICATE,
    ),
    (
        "rewrite the contact identity of a pending item",
        "UPDATE queue SET meta_json = json_set(meta_json, '$.contact_key', 'B:other') WHERE item_id = 'Q4'",
        CONTACT_KEY_FIXED,
    ),
    (
        "remove the contact identity",
        "UPDATE queue SET meta_json = json_remove(meta_json, '$.contact_key') WHERE item_id = 'Q4'",
        CONTACT_KEY_FIXED,
    ),
    ("blank the whole meta", "UPDATE queue SET meta_json = NULL WHERE item_id = 'Q4'", CONTACT_KEY_FIXED),
    (
        "replace the meta wholesale",
        "UPDATE queue SET meta_json = '{\"contact_key\":\"B:other\",\"flags\":[]}' WHERE item_id = 'Q4'",
        CONTACT_KEY_FIXED,
    ),
    (
        "change the identity's type",
        "UPDATE queue SET meta_json = json_set(meta_json, '$.contact_key', json('[\"B:B-201\"]'))"
        " WHERE item_id = 'Q4'",
        CONTACT_KEY_FIXED,
    ),
    (
        "give a pending item an identity it never had",
        "UPDATE queue SET meta_json = json_set(meta_json, '$.contact_key', 'B:other') WHERE item_id = 'Q2'",
        CONTACT_KEY_FIXED,
    ),
    (
        "give a released item an identity",
        "UPDATE queue SET meta_json = json_set(meta_json, '$.contact_key', 'B:other') WHERE item_id = 'Q1'",
        QUEUE_ANY,
    ),
]


def _enquiry_with_identity(store: Store) -> None:
    store.enqueue(_draft(4, meta={"bot": "writer", "contact_key": "B:B-201"}))


@pytest.mark.parametrize(
    ("sql", "message"), [pytest.param(sql, message, id=name) for name, sql, message in CONTACT_KEY_ATTACKS]
)
def test_contact_key_never_changes_on_every_connection(
    attack_conn: sqlite3.Connection, store: Store, sql: str, message: str
) -> None:
    _enquiry_with_identity(store)
    before = store.state_checksum()
    with pytest.raises(sqlite3.IntegrityError, match=message):
        attack_conn.execute(sql)
    assert store.state_checksum() == before


def test_meta_edits_that_keep_the_contact_key_work_on_every_connection(
    attack_conn: sqlite3.Connection, store: Store
) -> None:
    _enquiry_with_identity(store)
    conn = attack_conn
    conn.execute(
        "UPDATE queue SET meta_json = json_set(meta_json, '$.flags', json('[\"stale_draft\"]')) WHERE item_id = 'Q4'"
    )
    conn.execute("UPDATE queue SET meta_json = json_set(meta_json, '$.contact_key', 'B:B-201') WHERE item_id = 'Q4'")
    conn.execute(
        "UPDATE queue SET state = 'approved', decided_by = 'approver', decided_at = ? WHERE item_id = 'Q4'",
        (DECIDED,),
    )
    q4 = store.get_queue_item("Q4")
    assert q4 is not None and q4.state == "approved"
    assert q4.meta == {"bot": "writer", "contact_key": "B:B-201", "flags": ["stale_draft"]}
    # No meta, and repeated values (not keys), are fine.
    conn.execute(
        "INSERT INTO queue (item_no, item_id, idem_key, kind, body) VALUES (5, 'Q5', 'k5', 'internal_note', 'b')"
    )
    conn.execute(
        "INSERT INTO queue (item_no, item_id, idem_key, kind, body, meta_json)"
        " VALUES (6, 'Q6', 'k6', 'internal_note', 'b', '{\"a\":[1,1],\"b\":{\"a\":1}}')"
    )
    conn.execute("UPDATE queue SET recipient = 'staff' WHERE item_id IN ('Q5', 'Q6')")
    q5, q6 = store.get_queue_item("Q5"), store.get_queue_item("Q6")
    assert q5 is not None and q6 is not None
    assert (q5.meta, q6.meta, q6.recipient) == (None, {"a": [1, 1], "b": {"a": 1}}, "staff")


def test_update_queue_item_cannot_change_the_contact_key(store: Store) -> None:
    _enquiry_with_identity(store)
    with pytest.raises(sqlite3.IntegrityError, match=CONTACT_KEY_FIXED):
        store.update_queue_item("Q1", meta={"bot": "writer", "contact_key": "B:other"})
    row = store.update_queue_item("Q1", meta={"bot": "writer", "contact_key": "B:B-201", "flags": ["stale_draft"]})
    assert row.meta == {"bot": "writer", "contact_key": "B:B-201", "flags": ["stale_draft"]}


def test_unknown_triggers_are_dropped_on_open(db_path: Path) -> None:
    with Store(db_path) as first:
        first.connection.execute(
            "CREATE TRIGGER rogue AFTER INSERT ON queue BEGIN"
            " UPDATE queue SET state = 'approved', decided_by = 'bot', decided_at = 't'"
            " WHERE item_no = NEW.item_no; END"
        )
        approved, _ = first.enqueue(_draft(1))
        assert approved.state == "approved"  # the rogue trigger works while it exists
    with Store(db_path) as second:
        names = {row[0] for row in second.connection.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
        assert names == {guard.name for guard in GUARD_TRIGGERS}
        row, _ = second.enqueue(_draft(2))
        assert row.state == "pending"


def test_an_edited_guard_trigger_is_restored_on_open(db_path: Path) -> None:
    with Store(db_path) as first:
        _decide(first, _pending(first), "approved")
        first.connection.execute("DROP TRIGGER queue_state_change")
        first.connection.execute(
            "CREATE TRIGGER queue_state_change BEFORE UPDATE OF state ON queue WHEN 0 BEGIN SELECT 1; END"
        )
    with Store(db_path) as second:
        with pytest.raises(sqlite3.IntegrityError, match="queue: illegal state change"):
            second.update_queue_item("Q1", state="pending")


# --- a whole-transaction rollback inside a run ----------------------------------------


def _fatal_on(store: Store, request_id: str) -> None:
    """Simulate a fatal SQLite error: inserting this request rolls back the whole transaction."""
    store.connection.execute(
        "CREATE TEMP TRIGGER fatal BEFORE INSERT ON requests"
        f" WHEN NEW.request_id = '{request_id}' BEGIN SELECT RAISE(ROLLBACK, 'simulated fatal error'); END"
    )


def test_a_lost_transaction_inside_a_savepoint_is_not_a_deal_failure(store: Store) -> None:
    _fatal_on(store, "BOOM")
    with pytest.raises(StoreError, match="rolled back the whole transaction") as caught:
        with store.transaction():
            store.insert_request(RequestRow(request_id="DC-601"))
            try:
                with store.savepoint("deal_BOOM"):
                    store.insert_request(RequestRow(request_id="BOOM"))
            except sqlite3.Error:
                pytest.fail("a lost transaction was reported as an ordinary deal failure")
            store.insert_request(RequestRow(request_id="FAILED-LINE"))
    assert isinstance(caught.value.__cause__, sqlite3.IntegrityError)
    assert store.list_requests() == []


def test_helpers_never_commit_on_their_own_after_a_lost_transaction(store: Store) -> None:
    _fatal_on(store, "BOOM")
    with pytest.raises(StoreError, match="rolled back the whole transaction"):
        with store.transaction():
            store.insert_request(RequestRow(request_id="DC-601"))
            try:
                with store.savepoint("deal_BOOM"):
                    store.insert_request(RequestRow(request_id="BOOM"))
            except Exception:
                pass  # a careless deal loop that swallows every error
            store.insert_request(RequestRow(request_id="FAILED-LINE"))
    assert store.list_requests() == []


def test_a_lost_transaction_is_never_committed_silently(store: Store) -> None:
    _fatal_on(store, "BOOM")
    with pytest.raises(StoreError, match="rolled back the whole transaction"):
        with store.transaction():
            store.insert_request(RequestRow(request_id="DC-601"))
            with contextlib.suppress(sqlite3.Error):
                store.insert_request(RequestRow(request_id="BOOM"))
    assert store.list_requests() == []
    assert not store.in_transaction
    store.insert_request(RequestRow(request_id="DC-602"))  # usable again once the block has ended
    assert [r.request_id for r in store.list_requests()] == ["DC-602"]
