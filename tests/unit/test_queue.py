"""Tests for the approval queue and outbox: enqueue, approve (with the approval-time re-check and
--edit), reject, withdraw, the approvals file, the outbox file and the stale-draft flag.

The examples follow the golden outcomes: Run 1 queues Q1-Q11 (5 internal items, 6 seller
enquiries), Run 2 queues Q12-Q18, and the do-not-contact set after Run 2 is {999XYZ, 123ABC}.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from drivecars import queue
from drivecars.queue import (
    ALL,
    AUTO_APPROVER,
    INTERNAL_KINDS,
    KINDS,
    ApprovalPolicy,
    Outcome,
    apply_approvals_file,
    approve,
    approve_edited,
    attention_flags,
    auto_approve_internal,
    enqueue,
    export_outbox,
    flag_stale_drafts,
    list_queue,
    recheck,
    refusal_history,
    reject,
    show,
    withdraw,
)
from drivecars.store import ContactRow, DncRow, ItemRow, QueueRow, RequestRow, RunRow, Store
from drivecars.words import Words

D1_AT = "2026-12-21T18:00:00+10:00"
D2_AT = "2026-12-22T18:00:00+10:00"
BY = "approver"
BRIEF = "assumed approved per brief"
CARS = Words(request="deal", requests="deals", unit="car", units="cars", counterparty="seller", counterparties="sellers")
POLICY = ApprovalPolicy(recheck_on_approve=True, stale_after_days=3, auto_approve_internal=False, words=CARS)
STOP_123ABC = DncRow(
    key="123ABC",
    kind="unit",
    item_id="B-201",
    note="asked us to stop (B-201 reply: Stop messaging me.)",
    logged_at="2026-12-22T07:50+10:00",
    origin="reply",
)
STOP_B201_IDENTITY = DncRow(
    key="B:B-201", kind="identity", item_id="B-201", logged_at="2026-12-22T07:50+10:00", origin="reply"
)
LAX = ApprovalPolicy(recheck_on_approve=False, words=CARS)
BY_RULE = "by must be 1-64 characters: letters, digits, spaces and . ' - _, starting with a letter or digit"
RESERVED = "by is reserved for decisions the system makes"
BY_MIXED = "by mixes letters from different scripts"
CONTROL = "note may not contain control characters (line breaks, tabs, escapes)"


class Spec(NamedTuple):
    kind: str
    deal: str
    recipient: str
    approver: str
    target: str | None = None
    unit: str | None = None
    contact: str | None = None
    idem: str | None = None


# Outcomes file section 7, after Run 1.
RUN1 = [
    Spec("internal_note", "DC-601", "Jack", "Jack"),
    Spec("seller_enquiry", "DC-601", "B-201 private seller", "Jack", "B-201", "123ABC", "B:B-201"),
    Spec("seller_enquiry", "DC-601", "A-102 dealer, Gold Coast", "Jack", "A-102", "456DEF", "A:A-102"),
    Spec("internal_note", "DC-602", "Caleb", "Caleb"),
    Spec("seller_enquiry", "DC-602", "A-103 dealer, Sydney", "Caleb", "A-103", "789GHI", "A:A-103"),
    Spec("internal_note", "DC-605", "admin", "admin"),
    Spec("seller_enquiry", "DC-605", "A-105 dealer, Melbourne", "admin", "A-105", "654MNO", "A:A-105"),
    Spec("criteria_request", "DC-606", "Mark", "Mark"),
    Spec("internal_note", "DC-607", "Daynan", "Daynan"),
    Spec("seller_enquiry", "DC-607", "A-104 dealer, Brisbane", "Daynan", "A-104", "321JKL", "A:A-104"),
    Spec("seller_enquiry", "DC-607", "C-303 seller, Nerang", "Daynan", "C-303", "555BCD", "C:C-303"),
]
RUN1_IDS = [f"Q{n}" for n in range(1, 12)]
RUN1_CONTACTS = {
    "B:B-201": "123ABC",
    "A:A-102": "456DEF",
    "A:A-103": "789GHI",
    "A:A-105": "654MNO",
    "A:A-104": "321JKL",
    "C:C-303": "555BCD",
}

# Outcomes file section 7, after Run 2.
RUN2 = [
    Spec("handoff", "DC-602", "Caleb", "Caleb", "A-103", "789GHI", idem="handoff:reply-a103"),
    Spec("handoff", "DC-601", "Jack", "Jack", "B-201", "123ABC", idem="handoff:reply-b201"),
    Spec("internal_note", "DC-601", "Jack", "Jack"),
    Spec("internal_note", "DC-602", "Caleb", "Caleb"),
    Spec("seller_enquiry", "DC-602", "B-204 private seller, Gold Coast", "Caleb", "B-204", "888KLM", "B:B-204"),
    Spec("internal_note", "DC-605", "admin", "admin"),
    Spec("internal_note", "DC-609", "Jack", "Jack"),
]
RUN2_IDS = [f"Q{n}" for n in range(12, 19)]


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store(tmp_path / "state" / "drivecars.db") as opened:
        yield opened


def _draft(spec: Spec, *, run: str = "run1", **overrides: Any) -> QueueRow:
    if spec.idem:
        idem = spec.idem
    elif spec.kind == "seller_enquiry":
        idem = f"enquiry:{spec.unit}"
    elif spec.kind == "criteria_request":
        idem = f"criteria:{spec.deal}"
    else:
        idem = f"note:{spec.deal}:{run}"
    meta: dict[str, Any] = {"bot": "writer", "flags": ["first_contact"] if spec.kind == "seller_enquiry" else []}
    if spec.contact:
        meta["contact_key"] = spec.contact
    about = f" about listing {spec.target}" if spec.target else ""
    values: dict[str, Any] = {
        "idem_key": idem,
        "kind": spec.kind,
        "request_id": spec.deal,
        "recipient": spec.recipient,
        "approver": spec.approver,
        "target_item_id": spec.target,
        "unit_key": spec.unit,
        "body": f"Draft {spec.kind} for {spec.deal}{about}.",
        "meta": meta,
        "created_run": run,
    }
    values.update(overrides)
    return QueueRow(**values)


def _seed_deals(store: Store) -> None:
    store.insert_run(RunRow(run_id="run1", label="Run 1", run_date="2026-12-21"))
    for request_id, owner, status in (
        ("DC-601", "Jack", "open"),
        ("DC-602", "Caleb", "open"),
        ("DC-605", None, "open"),
        ("DC-606", "Mark", "awaiting_criteria"),
        ("DC-607", "Daynan", "open"),
    ):
        store.insert_request(
            RequestRow(request_id=request_id, pipeline="B2C", stage="Sourcing", status=status, owner=owner)
        )
    store.add_dnc(DncRow(key="999XYZ", kind="unit", note="seed entry", logged_at="2026-12-01", origin="file"))


def _seed_run1(store: Store) -> None:
    _seed_deals(store)
    for spec in RUN1:
        enqueue(store, _draft(spec))


def _seed_run2(store: Store) -> None:
    """The Run 2 changes the queue cares about, then Q12-Q18."""
    store.insert_run(RunRow(run_id="run2", label="Run 2", run_date="2026-12-22"))
    store.update_request("DC-607", stage="Lost", status="closed")
    store.insert_request(RequestRow(request_id="DC-609", pipeline="B2C", stage="Sourcing", owner="Jack"))
    store.insert_item(ItemRow(item_id="A-101", source="A", unit_key="123ABC", status="sold"))
    store.insert_item(ItemRow(item_id="A-105", source="A", unit_key="654MNO", status="sold"))
    store.insert_item(ItemRow(item_id="B-204", source="B", unit_key="888KLM", origin="change"))
    store.add_dnc(STOP_123ABC)
    for spec in RUN2:
        enqueue(store, _draft(spec, run="run2"))


def _approve(store: Store, *ids: str, at: str = D1_AT, policy: ApprovalPolicy = POLICY) -> list[Outcome]:
    return approve(store, list(ids), by=BY, at=at, policy=policy)


def _refused(item_id: str | None, action: str | None, reason: str, **extra: Any) -> Outcome:
    return Outcome(item_id, action, False, reason=reason, **extra)


def _ok_validator(kind: str, body: str) -> list[str]:
    return []


def _no_weekly_figures(kind: str, body: str) -> list[str]:
    return ["mentions weekly repayments"] if "week" in body.lower() else []


def _write(path: Path, text: str) -> Path:
    path.write_bytes(text.encode("utf-8"))
    return path


# --- policy ---------------------------------------------------------------------------


def test_policy_defaults_fail_closed() -> None:
    policy = ApprovalPolicy()
    assert policy.recheck_on_approve is True
    assert policy.auto_approve_internal is False
    assert policy.stale_after_days == 3


@pytest.mark.parametrize("days", [-1, True, 1.5, "3"])
def test_policy_rejects_a_bad_stale_after_days(days: Any) -> None:
    with pytest.raises(ValueError, match="stale_after_days"):
        ApprovalPolicy(stale_after_days=days)


def test_policy_rejects_non_boolean_switches() -> None:
    with pytest.raises(TypeError, match="recheck_on_approve"):
        ApprovalPolicy(recheck_on_approve="yes")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="auto_approve_internal"):
        ApprovalPolicy(auto_approve_internal=1)  # type: ignore[arg-type]


# --- enqueue --------------------------------------------------------------------------


def test_enqueue_numbers_items_in_order(store: Store) -> None:
    _seed_run1(store)
    rows = list_queue(store)
    assert [r.item_id for r in rows] == RUN1_IDS
    assert [r.kind for r in rows].count("seller_enquiry") == 6
    assert all(r.state == "pending" for r in rows)


def test_enqueue_is_idempotent_on_idem_key(store: Store) -> None:
    _seed_run1(store)
    again, created = enqueue(store, _draft(RUN1[1], body="A second, different draft."))
    assert (again.item_id, created) == ("Q2", False)
    assert again.body == "Draft seller_enquiry for DC-601 about listing B-201."
    assert len(list_queue(store, state=None)) == 11


def test_enqueue_refuses_a_seller_enquiry_without_contact_identity(store: Store) -> None:
    _seed_deals(store)
    spec = RUN1[1]._replace(contact=None)
    with pytest.raises(ValueError, match="contact_key"):
        enqueue(store, _draft(spec))
    with pytest.raises(ValueError, match="unit_key"):
        enqueue(store, _draft(RUN1[1], unit_key=None))
    assert list_queue(store, state=None) == []


def test_the_enquiry_guard_names_the_kind_by_the_packs_label(store: Store) -> None:
    """The guard's message can reach a person (a crash alert), so it says the pack's word for the kind, never the id."""
    _seed_deals(store)
    words = Words(labels={"seller_enquiry": "agent_enquiry"})
    with pytest.raises(ValueError, match="agent_enquiry needs unit_key") as refused:
        enqueue(store, _draft(RUN1[1], unit_key=None), words=words)
    assert "seller" not in str(refused.value)
    with pytest.raises(ValueError, match="seller_enquiry needs meta.contact_key"):  # no pack: the id is its own label
        enqueue(store, _draft(RUN1[1]._replace(contact=None)))
    assert list_queue(store, state=None) == []


def test_the_unknown_kind_guard_lists_the_kinds_by_the_packs_labels(store: Store) -> None:
    """The same path as the enquiry guard: the kinds it expects are named by the pack's words, never by the ids."""
    _seed_deals(store)
    words = Words(labels={kind: f"word_{number}" for number, kind in enumerate(KINDS)})
    with pytest.raises(ValueError, match="expected word_0, word_1, word_2, word_3$") as refused:
        enqueue(store, _draft(RUN1[0], kind="sms_blast"), words=words)
    assert not [kind for kind in KINDS if kind in str(refused.value)]
    with pytest.raises(ValueError, match=f"expected {', '.join(KINDS)}$"):  # no pack: each id is its own label
        enqueue(store, _draft(RUN1[0], kind="sms_blast"))
    assert list_queue(store, state=None) == []


def test_enqueue_refuses_unknown_kind_and_blank_body(store: Store) -> None:
    _seed_deals(store)
    with pytest.raises(ValueError, match="kind"):
        enqueue(store, _draft(RUN1[0], kind="sms_blast"))
    with pytest.raises(ValueError, match="body"):
        enqueue(store, _draft(RUN1[0], body="   "))
    with pytest.raises(TypeError):
        enqueue(store, {"kind": "internal_note"})  # type: ignore[arg-type]


# --- golden examples ------------------------------------------------------------------


def test_golden_approve_all_after_run1_gives_11_outbox_items_and_6_contacts(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    outcomes = approve(store, ALL, by=BRIEF, at=D1_AT, policy=POLICY)
    assert outcomes == [Outcome(item_id, "approve", True, state="approved") for item_id in RUN1_IDS]
    assert list_queue(store) == []
    assert [r.item_id for r in store.list_outbox()] == RUN1_IDS
    assert {c.contact_key: c.unit_key for c in store.list_contacts()} == RUN1_CONTACTS
    b201 = store.get_contact("B:B-201")
    assert b201 == ContactRow(
        contact_key="B:B-201",
        unit_key="123ABC",
        item_id="B-201",
        request_id="DC-601",
        queue_item_id="Q2",
        contacted_at=D1_AT,
    )
    q8 = store.get_queue_item("Q8")
    assert q8 is not None and (q8.state, q8.decided_by, q8.decided_at) == ("approved", BRIEF, D1_AT)

    path = tmp_path / "outbox" / "outbox.jsonl"
    assert export_outbox(store, path) == 11
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [line["item_id"] for line in lines] == RUN1_IDS
    assert lines[1]["target_item_id"] == "B-201" and lines[1]["released_by"] == BRIEF


def test_golden_run2_items_approve_after_the_stop(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    approve(store, ALL, by=BRIEF, at=D1_AT, policy=POLICY)
    _seed_run2(store)

    # B-204 is already pending: a re-run gets the same item back, not a second enquiry.
    again, created = enqueue(store, _draft(RUN2[4], run="run2", body="Another draft."))
    assert (again.item_id, created) == ("Q16", False)
    # A naive second enquiry for car 123ABC (DC-609) collides with the approved Q2.
    naive, created = enqueue(store, _draft(RUN1[1], request_id="DC-609", run="run2"))
    assert (naive.item_id, naive.state, created) == ("Q2", "approved", False)

    assert [r.item_id for r in list_queue(store)] == RUN2_IDS
    outcomes = approve(store, ALL, by=BRIEF, at=D2_AT, policy=POLICY)
    assert outcomes == [Outcome(item_id, "approve", True, state="approved") for item_id in RUN2_IDS]
    assert len(store.list_outbox()) == 18
    assert {c.contact_key: c.unit_key for c in store.list_contacts()} == {**RUN1_CONTACTS, "B:B-204": "888KLM"}
    assert {d.key for d in store.list_dnc()} == {"999XYZ", "123ABC"}
    assert export_outbox(store, tmp_path / "outbox.jsonl") == 18


def test_golden_an_enquiry_to_the_stopped_seller_for_dc609_is_refused(store: Store) -> None:
    _seed_run1(store)
    approve(store, ALL, by=BRIEF, at=D1_AT, policy=POLICY)
    _seed_run2(store)
    # A pipeline bug that used a per-deal key would get past the idem_key; the re-check stops it.
    row, created = enqueue(
        store, _draft(RUN1[1], request_id="DC-609", run="run2", idem_key="enquiry:DC-609:123ABC")
    )
    assert created
    [out] = _approve(store, row.item_id or "", at=D2_AT)
    assert out.reason == (
        "123ABC is on do-not-contact since 2026-12-22; "
        "B:B-201 was already contacted (Q2, deal DC-601, 2026-12-21); "
        "car 123ABC is sold (A-101)"
    )
    assert store.get_outbox(row.item_id or "") is None


# --- approve: refusals ----------------------------------------------------------------


def test_approving_the_same_item_twice_is_refused(store: Store) -> None:
    _seed_run1(store)
    assert _approve(store, "Q2") == [Outcome("Q2", "approve", True, state="approved")]
    second = _approve(store, "Q2", at=D2_AT)
    assert second == [_refused("Q2", "approve", "already approved", state="approved")]
    assert second[0].message == "Q2 refused: already approved"
    assert [r.item_id for r in store.list_outbox()] == ["Q2"]
    released = store.get_outbox("Q2")
    assert released is not None and released.released_at == D1_AT
    assert len(store.list_contacts()) == 1


def test_approving_after_a_withdraw_is_refused(store: Store) -> None:
    _seed_run1(store)
    assert withdraw(store, "Q10", reason="deal DC-607 left Sourcing", at=D2_AT).ok
    assert _approve(store, "Q10", at=D2_AT) == [
        _refused("Q10", "approve", "already withdrawn", state="withdrawn")
    ]
    assert store.get_outbox("Q10") is None
    assert store.get_contact("A:A-104") is None


def test_rejecting_then_approving_is_refused(store: Store) -> None:
    _seed_run1(store)
    assert reject(store, ["Q5"], by=BY, at=D1_AT, reason="not this car") == [
        Outcome("Q5", "reject", True, state="rejected")
    ]
    assert _approve(store, "Q5") == [_refused("Q5", "approve", "already rejected", state="rejected")]
    assert store.get_outbox("Q5") is None
    assert store.get_contact("A:A-103") is None


def test_approve_all_with_nothing_pending_does_nothing(store: Store, tmp_path: Path) -> None:
    _seed_deals(store)
    checksum = store.state_checksum()
    assert approve(store, ALL, by=BRIEF, at=D1_AT, policy=POLICY) == []
    assert store.state_checksum() == checksum

    for spec in RUN1:
        enqueue(store, _draft(spec))
    approve(store, ALL, by=BRIEF, at=D1_AT, policy=POLICY)
    checksum = store.state_checksum()
    assert approve(store, ALL, by=BRIEF, at=D2_AT, policy=POLICY) == []
    assert store.state_checksum() == checksum
    assert len(store.list_outbox()) == 11


def test_approving_an_unknown_id_is_refused(store: Store) -> None:
    _seed_run1(store)
    out = _approve(store, "Q99", "q2")
    assert out == [
        _refused("Q99", "approve", "unknown item Q99"),
        Outcome("Q2", "approve", True, state="approved"),
    ]
    assert out[0].message == "Q99 refused: unknown item Q99"


def test_a_decision_needs_a_name(store: Store) -> None:
    _seed_run1(store)
    out = approve(store, ["Q1"], by="  ", at=D1_AT, policy=POLICY)
    assert out == [_refused("Q1", "approve", "a decision needs a name (by)", state="pending")]
    assert reject(store, ["Q1"], by="", at=D1_AT)[0].reason == "a decision needs a name (by)"
    row = store.get_queue_item("Q1")
    assert row is not None and row.state == "pending"


def test_a_malformed_id_is_echoed_safely(store: Store) -> None:
    _seed_run1(store)
    hostile = "Q9\x1b[2J" + "A" * 5000
    out = _approve(store, hostile, "=1+1", "Q0", " q2 ")
    assert out[:3] == [
        _refused(None, "approve", "not a queue item id: " + repr(hostile[:40]) + "..."),
        _refused(None, "approve", "not a queue item id: '=1+1'"),
        _refused(None, "approve", "not a queue item id: 'Q0'"),
    ]
    assert out[3] == Outcome("Q2", "approve", True, state="approved")
    assert "\x1b" not in out[0].message and len(out[0].message) < 100


@pytest.mark.parametrize(
    "by",
    [
        "line1\nFAKE: Q3 approved",
        '=HYPERLINK("http://example.com")',
        "+approver",
        "-approver",
        "@approver",
        "app\trover",
        "\x1b[31mapprover",
        "approver;",
        "approver, team",
        "a" * 65,
    ],
)
def test_a_bad_by_is_refused(store: Store, by: str) -> None:
    _seed_run1(store)
    assert approve(store, ["Q1"], by=by, at=D1_AT, policy=POLICY)[0].reason == BY_RULE
    assert reject(store, ["Q1"], by=by, at=D1_AT)[0].reason == BY_RULE
    row = store.get_queue_item("Q1")
    assert row is not None and (row.state, row.decided_by) == ("pending", None)


@pytest.mark.parametrize("by", ["a" * 64, "night-shift_team", "admin.desk 2", "o'approver-two", "Zoë approver", BRIEF])
def test_good_names_are_accepted(store: Store, by: str) -> None:
    _seed_run1(store)
    assert approve(store, ["Q1"], by=by, at=D1_AT, policy=POLICY)[0].ok
    row = store.get_queue_item("Q1")
    assert row is not None and row.decided_by == by


@pytest.mark.parametrize(
    "by",
    [
        "system",
        " System ",
        AUTO_APPROVER,
        AUTO_APPROVER.upper(),
        "ｓｙｓｔｅｍ",  # fullwidth "system": NFKC folds it to the reserved name
        "ＳＹＳＴＥＭ",  # fullwidth "SYSTEM"
    ],
)
def test_reserved_names_are_refused_for_people(store: Store, by: str) -> None:
    _seed_run1(store)
    assert approve(store, ["Q1"], by=by, at=D1_AT, policy=POLICY)[0].reason == RESERVED
    assert reject(store, ["Q1"], by=by, at=D1_AT)[0].reason == RESERVED
    row = store.get_queue_item("Q1")
    assert row is not None and row.state == "pending"


@pytest.mark.parametrize(
    "by",
    [
        "ѕystem",  # Cyrillic dze, then Latin: looks like "system"
        "approverа",  # Latin, then a Cyrillic a
        "desk Дмитрий",  # a Latin word and a Cyrillic word
        "Αpprover",  # Greek capital alpha, then Latin
    ],
)
def test_a_by_mixing_scripts_is_refused(store: Store, by: str) -> None:
    _seed_run1(store)
    assert approve(store, ["Q1"], by=by, at=D1_AT, policy=POLICY)[0].reason == BY_MIXED
    assert reject(store, ["Q1"], by=by, at=D1_AT)[0].reason == BY_MIXED
    row = store.get_queue_item("Q1")
    assert row is not None and row.state == "pending"


@pytest.mark.parametrize(
    ("by", "stored"),
    [
        ("Дмитрий", "Дмитрий"),  # Cyrillic only
        ("Дмитрий 2", "Дмитрий 2"),
        ("Ζωή", "Ζωή"),  # Greek only
        ("ａｐｐｒｏｖｅｒ", "approver"),  # fullwidth, stored as NFKC
        ("Zoë approver", "Zoë approver"),  # decomposed e + diaeresis, stored composed
    ],
)
def test_single_script_names_pass_and_are_stored_nfkc(store: Store, by: str, stored: str) -> None:
    _seed_run1(store)
    assert approve(store, ["Q1"], by=by, at=D1_AT, policy=POLICY)[0].ok
    row = store.get_queue_item("Q1")
    released = store.get_outbox("Q1")
    assert row is not None and released is not None
    assert (row.decided_by, released.released_by) == (stored, stored)


def test_approvals_file_by_is_normalised_and_script_checked(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    path = _write(
        tmp_path / "approvals.csv",
        "item_id,decision,by,note\n"
        "Q1,approve,ѕystem,\n"
        "Q4,approve,ｓｙｓｔｅｍ,\n"
        "Q6,approve,Дмитрий,\n",
    )
    out = apply_approvals_file(store, path, at=D1_AT, policy=POLICY)
    assert [(o.item_id, o.ok, o.reason) for o in out] == [
        ("Q1", False, BY_MIXED),
        ("Q4", False, RESERVED),
        ("Q6", True, None),
    ]


@pytest.mark.parametrize(
    ("note", "reason"),
    [
        ("line one\nline two", CONTROL),
        ("carriage\rreturn", CONTROL),
        ("tab\there", CONTROL),
        ("\x1b[2Jwiped", CONTROL),
        ("bell\x07", CONTROL),
        ("bidi ‮ override", CONTROL),
        ("x" * 501, "note is longer than 500 characters"),
    ],
)
def test_a_bad_note_is_refused(store: Store, note: str, reason: str) -> None:
    _seed_run1(store)
    assert approve(store, ["Q1"], by=BY, at=D1_AT, policy=POLICY, note=note)[0].reason == reason
    assert reject(store, ["Q1"], by=BY, at=D1_AT, reason=note)[0].reason == reason
    row = store.get_queue_item("Q1")
    assert row is not None and (row.state, row.decision_note) == ("pending", None)


def test_a_500_character_note_is_kept(store: Store) -> None:
    _seed_run1(store)
    note = "Seller called back, " + "y" * 480
    assert len(note) == 500
    assert reject(store, ["Q1"], by=BY, at=D1_AT, reason=note)[0].ok
    row = store.get_queue_item("Q1")
    assert row is not None and row.decision_note == note


def test_programming_errors_raise(store: Store) -> None:
    _seed_run1(store)
    with pytest.raises(ValueError, match="at"):
        approve(store, ["Q1"], by=BY, at=" ", policy=POLICY)
    with pytest.raises(TypeError):
        approve(store, "Q1", by=BY, at=D1_AT, policy=POLICY)
    with pytest.raises(TypeError):
        reject(store, ALL, by=BY, at=D1_AT)
    with pytest.raises(ValueError, match="kind"):
        approve(store, ALL, by=BY, at=D1_AT, policy=POLICY, kinds=["sms_blast"])


# --- approve: the re-check ------------------------------------------------------------


def test_dnc_added_between_draft_and_approval_is_refused_with_the_reason(store: Store) -> None:
    _seed_run1(store)
    store.add_dnc(STOP_123ABC)
    before = store.get_queue_item("Q2")
    [out] = _approve(store, "Q2", at=D2_AT)
    assert out == _refused("Q2", "approve", "123ABC is on do-not-contact since 2026-12-22", state="pending")
    assert out.message == "Q2 refused: 123ABC is on do-not-contact since 2026-12-22"
    row = store.get_queue_item("Q2")
    assert row is not None and before is not None
    assert (row.state, row.decided_by, row.decided_at, row.body) == ("pending", None, None, before.body)
    assert store.get_outbox("Q2") is None
    assert store.list_contacts() == []
    # The refusal is recorded on the item, so `show` and the dashboard can explain it.
    assert refusal_history(row) == ({"at": D2_AT, "by": BY, "reason": out.reason},)


def test_dnc_on_the_contact_identity_is_refused(store: Store) -> None:
    _seed_run1(store)
    store.add_dnc(
        DncRow(key="B:B-201", kind="identity", item_id="B-201", logged_at="2026-12-22T07:50+10:00", origin="reply")
    )
    [out] = _approve(store, "Q2", at=D2_AT)
    assert out.reason == "B:B-201 is on do-not-contact since 2026-12-22"


def test_same_person_already_contacted_through_another_listing_is_refused(store: Store) -> None:
    _seed_deals(store)
    shared = "email:seller@example.com"
    first, _ = enqueue(
        store, _draft(Spec("seller_enquiry", "DC-601", "dealer", "Jack", "A-112", "111AAA", shared))
    )
    second, _ = enqueue(
        store, _draft(Spec("seller_enquiry", "DC-602", "dealer", "Caleb", "A-113", "222BBB", shared))
    )
    assert _approve(store, first.item_id or "")[0].ok
    [out] = _approve(store, second.item_id or "", at=D2_AT)
    assert out.reason == "email:seller@example.com was already contacted (Q1, deal DC-601, 2026-12-21)"
    assert store.get_outbox("Q2") is None


def test_same_car_already_contacted_through_another_listing_is_refused(store: Store) -> None:
    _seed_run1(store)
    store.add_contact(
        ContactRow(
            contact_key="A:A-101",
            unit_key="123ABC",
            item_id="A-101",
            request_id="DC-601",
            contacted_at="2026-12-20T10:00+10:00",
        )
    )
    [out] = _approve(store, "Q2")
    assert out.reason == "car 123ABC was already contacted through A-101 (deal DC-601, 2026-12-20)"


def test_a_contact_recorded_for_this_same_item_does_not_block_it(store: Store) -> None:
    """A contact already recorded for this item (log_contact before the approval) is the item's own: approving works."""
    _seed_run1(store)
    store.add_contact(
        ContactRow(
            contact_key="B:B-201", unit_key="123ABC", item_id="B-201", request_id="DC-601", queue_item_id="Q2"
        )
    )
    assert _approve(store, "Q2")[0].ok
    assert len(store.list_contacts()) == 1


def test_deal_no_longer_in_sourcing_is_refused(store: Store) -> None:
    _seed_run1(store)
    store.update_request("DC-607", stage="Lost", status="closed")
    out = _approve(store, "Q10", "Q11", at=D2_AT)
    assert [o.reason for o in out] == ["deal DC-607 is closed (stage Lost)"] * 2
    assert store.get_outbox("Q10") is None and store.get_outbox("Q11") is None


def test_deal_not_tracked_is_refused(store: Store) -> None:
    _seed_deals(store)
    row, _ = enqueue(store, _draft(RUN1[1], request_id="DC-999"))
    assert _approve(store, row.item_id or "")[0].reason == "deal DC-999 is not tracked"


def test_listing_sold_is_refused(store: Store) -> None:
    _seed_run1(store)
    store.insert_item(ItemRow(item_id="A-105", source="A", unit_key="654MNO", status="sold"))
    assert _approve(store, "Q7", at=D2_AT)[0].reason == "listing A-105 is sold"


def test_car_sold_through_its_other_listing_is_refused(store: Store) -> None:
    _seed_run1(store)
    store.insert_item(ItemRow(item_id="B-201", source="B", unit_key="123ABC"))
    store.insert_item(ItemRow(item_id="A-101", source="A", unit_key="123ABC", status="sold"))
    assert _approve(store, "Q2", at=D2_AT)[0].reason == "car 123ABC is sold (A-101)"


def test_recheck_covers_seller_enquiries_only(store: Store) -> None:
    """A hand-off about a stopped seller, or a note for a closed deal, still goes to the salesman."""
    _seed_run1(store)
    approve(store, ALL, by=BRIEF, at=D1_AT, policy=POLICY)
    _seed_run2(store)
    store.update_request("DC-601", status="closed", stage="Won")
    out = _approve(store, "Q13", "Q14", at=D2_AT)
    assert [o.ok for o in out] == [True, True]
    q13 = store.get_queue_item("Q13")
    assert q13 is not None and recheck(store, q13, CARS) == []


@pytest.mark.parametrize("entry", [STOP_123ABC, STOP_B201_IDENTITY], ids=["unit", "identity"])
def test_recheck_off_still_refuses_do_not_contact(store: Store, entry: DncRow) -> None:
    """R3: a STOP holds whatever the policy says; recheck_on_approve covers only status checks."""
    _seed_run1(store)
    store.add_dnc(entry)
    [out] = _approve(store, "Q2", at=D2_AT, policy=LAX)
    assert out.reason == f"{entry.key} is on do-not-contact since 2026-12-22"
    assert store.get_outbox("Q2") is None and store.list_contacts() == []


def test_recheck_off_still_refuses_a_seller_already_contacted(store: Store) -> None:
    _seed_run1(store)
    store.add_contact(
        ContactRow(
            contact_key="A:A-101",
            unit_key="123ABC",
            item_id="A-101",
            request_id="DC-601",
            contacted_at="2026-12-20T10:00+10:00",
        )
    )
    store.add_contact(
        ContactRow(contact_key="A:A-102", unit_key="777AAA", request_id="DC-602", contacted_at="2026-12-20T11:00+10:00")
    )
    out = _approve(store, "Q2", "Q3", policy=LAX)
    assert [o.reason for o in out] == [
        "car 123ABC was already contacted through A-101 (deal DC-601, 2026-12-20)",
        "A:A-102 was already contacted (deal DC-602, 2026-12-20)",
    ]
    assert store.list_outbox() == []


def test_recheck_off_approves_a_sold_listing_and_a_closed_deal(store: Store) -> None:
    _seed_run1(store)
    store.insert_item(ItemRow(item_id="A-105", source="A", unit_key="654MNO", status="sold"))
    store.update_request("DC-607", stage="Lost", status="closed")
    assert [o.reason for o in _approve(store, "Q7", "Q10", at=D2_AT)] == [
        "listing A-105 is sold",
        "deal DC-607 is closed (stage Lost)",
    ]
    out = _approve(store, "Q7", "Q10", at=D2_AT, policy=LAX)
    assert out == [Outcome("Q7", "approve", True, state="approved"), Outcome("Q10", "approve", True, state="approved")]
    assert [r.item_id for r in store.list_outbox()] == ["Q7", "Q10"]
    assert {c.contact_key for c in store.list_contacts()} == {"A:A-105", "A:A-104"}


@pytest.mark.parametrize("policy", [POLICY, LAX], ids=["recheck_on", "recheck_off"])
def test_approve_all_releases_only_the_first_enquiry_to_one_seller(store: Store, policy: ApprovalPolicy) -> None:
    _seed_deals(store)
    shared = "email:seller@example.com"
    enqueue(store, _draft(Spec("seller_enquiry", "DC-601", "dealer", "Jack", "A-112", "111AAA", shared)))
    enqueue(store, _draft(Spec("seller_enquiry", "DC-602", "dealer", "Caleb", "A-113", "222BBB", shared)))
    out = approve(store, ALL, by=BRIEF, at=D1_AT, policy=policy)
    assert out == [
        Outcome("Q1", "approve", True, state="approved"),
        _refused(
            "Q2",
            "approve",
            "email:seller@example.com was already contacted (Q1, deal DC-601, 2026-12-21)",
            state="pending",
        ),
    ]
    assert [r.item_id for r in store.list_outbox()] == ["Q1"]
    assert [(c.contact_key, c.queue_item_id) for c in store.list_contacts()] == [(shared, "Q1")]


def test_the_contact_identity_of_a_pending_enquiry_cannot_be_rewritten(store: Store) -> None:
    _seed_run1(store)
    store.add_dnc(STOP_B201_IDENTITY)
    with pytest.raises(sqlite3.IntegrityError, match="queue: meta.contact_key never changes"):
        store.update_queue_item("Q2", meta={"contact_key": "B:other"})
    assert _approve(store, "Q2", at=D2_AT)[0].reason == "B:B-201 is on do-not-contact since 2026-12-22"


def test_recheck_runs_inside_the_approval_transaction(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_run1(store)
    seen: list[bool] = []
    real = store.get_dnc

    def spy(key: str) -> DncRow | None:
        seen.append(store.in_transaction)
        return real(key)

    monkeypatch.setattr(store, "get_dnc", spy)
    assert _approve(store, "Q2")[0].ok
    assert seen and all(seen)


def test_a_crash_mid_batch_rolls_back_the_whole_batch(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_run1(store)
    checksum = store.state_checksum()
    real = store.insert_outbox
    calls = {"n": 0}

    def flaky(item_id: str, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("disk full")
        return real(item_id, **kwargs)

    monkeypatch.setattr(store, "insert_outbox", flaky)
    with pytest.raises(RuntimeError, match="disk full"):
        approve(store, ALL, by=BRIEF, at=D1_AT, policy=POLICY)
    assert store.state_checksum() == checksum


def test_approve_joins_an_open_run_transaction(store: Store) -> None:
    _seed_run1(store)
    checksum = store.state_checksum()
    with pytest.raises(RuntimeError, match="crash"):
        with store.transaction():
            assert _approve(store, "Q1")[0].ok
            raise RuntimeError("crash")
    assert store.state_checksum() == checksum
    with store.transaction():
        assert _approve(store, "Q1")[0].ok
    assert store.get_outbox("Q1") is not None


def test_kinds_filter(store: Store) -> None:
    _seed_run1(store)
    out = approve(store, ALL, by=BY, at=D1_AT, policy=POLICY, kinds=["internal_note"])
    assert [o.item_id for o in out] == ["Q1", "Q4", "Q6", "Q9"]
    [refused] = approve(store, ["Q2"], by=BY, at=D1_AT, policy=POLICY, kinds=["internal_note"])
    assert refused.reason == "seller_enquiry is not a selected kind (internal_note)"
    assert [r.item_id for r in list_queue(store)] == ["Q2", "Q3", "Q5", "Q7", "Q8", "Q10", "Q11"]


def test_auto_approve_internal(store: Store) -> None:
    _seed_run1(store)
    assert auto_approve_internal(store, policy=POLICY, at=D1_AT) == []
    assert len(list_queue(store)) == 11
    on = ApprovalPolicy(auto_approve_internal=True)
    out = auto_approve_internal(store, policy=on, at=D1_AT)
    assert [o.item_id for o in out] == ["Q1", "Q4", "Q6", "Q8", "Q9"]
    assert all(o.ok for o in out)
    q1 = store.get_queue_item("Q1")
    assert q1 is not None and q1.decided_by == AUTO_APPROVER
    assert {r.kind for r in list_queue(store)} == {"seller_enquiry"}
    assert set(INTERNAL_KINDS) == {"internal_note", "criteria_request", "handoff"}
    assert store.list_contacts() == []


# --- approve --edit -------------------------------------------------------------------


def test_edit_with_a_valid_body_approves_and_keeps_the_first_draft(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    first = store.get_queue_item("Q3")
    calls: list[tuple[str, str]] = []

    def validate(kind: str, body: str) -> list[str]:
        calls.append((kind, body))
        return []

    edited = "Hi, is the 2019 RAV4 Cruiser Hybrid (A-102, rego 456DEF) still available?"
    out = approve_edited(store, "Q3", f"  {edited}\n", by=BY, at=D1_AT, policy=POLICY, validate=validate)
    assert out == Outcome("Q3", "approve", True, state="approved")
    assert calls == [("seller_enquiry", edited)]
    row = store.get_queue_item("Q3")
    assert row is not None and first is not None
    assert (row.body, row.body_original) == (edited, first.body)
    export_outbox(store, tmp_path / "outbox.jsonl")
    [line] = [json.loads(x) for x in (tmp_path / "outbox.jsonl").read_text(encoding="utf-8").splitlines()]
    assert (line["body"], line["edited"]) == (edited, True)


def test_edit_the_validator_rejects_is_refused_and_the_item_is_unchanged(store: Store) -> None:
    _seed_run1(store)
    before = store.get_queue_item("Q3")
    out = approve_edited(
        store, "Q3", "Only $99 per week!", by=BY, at=D1_AT, policy=POLICY, validate=_no_weekly_figures
    )
    assert out == _refused("Q3", "approve", "edited body rejected: mentions weekly repayments", state="pending")
    assert store.get_queue_item("Q3") == before
    assert store.get_outbox("Q3") is None and store.list_contacts() == []
    # Still pending, so a good edit afterwards goes through.
    again = approve_edited(
        store, "Q3", "Is it still available?", by=BY, at=D1_AT, policy=POLICY, validate=_ok_validator
    )
    assert again.ok


def test_edit_with_an_empty_body_is_refused(store: Store) -> None:
    _seed_run1(store)
    before = store.get_queue_item("Q3")
    out = approve_edited(store, "Q3", " \n ", by=BY, at=D1_AT, policy=POLICY, validate=_ok_validator)
    assert out.reason == "edited body is empty"
    assert store.get_queue_item("Q3") == before


def test_edit_of_a_decided_item_is_refused_without_validating(store: Store) -> None:
    _seed_run1(store)
    _approve(store, "Q3")

    def must_not_run(kind: str, body: str) -> list[str]:
        raise AssertionError("validator called for a decided item")

    out = approve_edited(store, "Q3", "New text", by=BY, at=D2_AT, policy=POLICY, validate=must_not_run)
    assert out.reason == "already approved"


def test_edit_does_not_get_past_the_recheck(store: Store) -> None:
    _seed_run1(store)
    store.add_dnc(STOP_123ABC)
    before = store.get_queue_item("Q2")
    out = approve_edited(store, "Q2", "A friendlier text", by=BY, at=D2_AT, policy=POLICY, validate=_ok_validator)
    assert out.reason == "123ABC is on do-not-contact since 2026-12-22"
    row = store.get_queue_item("Q2")
    assert row is not None and before is not None
    assert (row.state, row.body, row.body_original) == ("pending", before.body, None)


# --- reject and withdraw --------------------------------------------------------------


def test_reject_records_the_decision(store: Store) -> None:
    _seed_run1(store)
    out = reject(store, ["Q4", "Q99"], by=BY, at=D1_AT, reason="wrong car")
    assert out == [
        Outcome("Q4", "reject", True, state="rejected"),
        _refused("Q99", "reject", "unknown item Q99"),
    ]
    row = store.get_queue_item("Q4")
    assert row is not None
    assert (row.state, row.decided_by, row.decided_at, row.decision_note) == ("rejected", BY, D1_AT, "wrong car")
    assert store.get_outbox("Q4") is None
    assert reject(store, ["Q4"], by=BY, at=D2_AT)[0].reason == "already rejected"


def test_withdraw_is_system_and_pending_only(store: Store) -> None:
    _seed_run1(store)
    out = withdraw(store, "Q10", reason="deal DC-607 left Sourcing (Lost)", at=D2_AT)
    assert out == Outcome("Q10", "withdraw", True, state="withdrawn")
    row = store.get_queue_item("Q10")
    assert row is not None
    assert (row.decided_by, row.decision_note) == ("system", "deal DC-607 left Sourcing (Lost)")
    _approve(store, "Q11")
    assert withdraw(store, "Q11", reason="deal left Sourcing", at=D2_AT).reason == "already approved"
    assert withdraw(store, "Q99", reason="x", at=D2_AT).reason == "unknown item Q99"
    with pytest.raises(ValueError, match="reason"):
        withdraw(store, "Q9", reason=" ", at=D2_AT)


def test_withdraw_inside_a_run_rolls_back_with_it(store: Store) -> None:
    _seed_run1(store)
    checksum = store.state_checksum()
    with pytest.raises(RuntimeError, match="crash"):
        with store.transaction():
            assert withdraw(store, "Q10", reason="deal left Sourcing", at=D2_AT).ok
            raise RuntimeError("crash")
    assert store.state_checksum() == checksum


# --- the approvals file ---------------------------------------------------------------


def test_approvals_file_with_a_mix_of_good_and_bad_rows(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    path = _write(
        tmp_path / "approvals.csv",
        "item_id,decision,by,note\n"
        "Q1,approve,approver,looks fine\n"
        "Q99,approve,approver,\n"
        "Q4,maybe,approver,\n"
        "Q3,approve,approver,ok,state=approved\n"
        "Q5,reject,approver,not this one\n"
        "Q1,approve,approver,again\n"
        "Q6,approve,,\n"
        ",approve,approver,\n"
        "\n"
        "q2,APPROVE,approver\n"
        "Q7,,approver,\n",
    )
    out = apply_approvals_file(store, path, at=D1_AT, policy=POLICY)
    assert out == [
        Outcome("Q1", "approve", True, state="approved", line=2),
        _refused("Q99", "approve", "unknown item Q99", line=3),
        _refused("Q4", None, "unknown decision 'maybe' (expected approve or reject)", line=4),
        _refused("Q3", "approve", "the row has 5 values but the header has 4 columns", line=5),
        Outcome("Q5", "reject", True, state="rejected", line=6),
        _refused("Q1", "approve", "already approved", state="approved", line=7),
        _refused("Q6", "approve", "a decision needs a name (by)", state="pending", line=8),
        _refused(None, "approve", "item_id is blank", line=9),
        Outcome("Q2", "approve", True, state="approved", line=11),
        _refused("Q7", None, "decision is blank (expected approve or reject)", line=12),
    ]
    assert out[1].message == "line 3: Q99 refused: unknown item Q99"
    assert out[0].message == "line 2: Q1 approved"
    states = {r.item_id: r.state for r in list_queue(store, state=None)}
    assert (states["Q1"], states["Q2"], states["Q3"], states["Q5"], states["Q6"]) == (
        "approved",
        "approved",
        "pending",
        "rejected",
        "pending",
    )
    q1, q5 = store.get_queue_item("Q1"), store.get_queue_item("Q5")
    assert q1 is not None and q5 is not None
    assert (q1.decision_note, q5.decision_note) == ("looks fine", "not this one")
    assert [r.item_id for r in store.list_outbox()] == ["Q1", "Q2"]
    assert [c.contact_key for c in store.list_contacts()] == ["B:B-201"]


def test_approvals_file_refuses_unknown_id_second_approval_and_withdrawn(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    withdraw(store, "Q10", reason="deal left Sourcing", at=D1_AT)
    path = _write(
        tmp_path / "approvals.csv",
        "item_id,decision,by,note\n"
        "Q42,approve,approver,\n"
        "Q2,approve,approver,\n"
        "Q2,approve,approver,\n"
        "Q10,approve,approver,\n",
    )
    out = apply_approvals_file(store, path, at=D1_AT, policy=POLICY)
    assert [(o.line, o.ok, o.reason) for o in out] == [
        (2, False, "unknown item Q42"),
        (3, True, None),
        (4, False, "already approved"),
        (5, False, "already withdrawn"),
    ]


def test_approvals_file_rows_go_through_the_recheck(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    store.add_dnc(STOP_123ABC)
    path = _write(tmp_path / "approvals.csv", "item_id,decision,by,note\nQ2,approve,approver,\n")
    [out] = apply_approvals_file(store, path, at=D2_AT, policy=POLICY)
    assert out.message == "line 2: Q2 refused: 123ABC is on do-not-contact since 2026-12-22"


def test_approvals_file_with_an_injected_header_column_is_refused_whole(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    checksum = store.state_checksum()
    path = _write(tmp_path / "approvals.csv", "item_id,decision,by,note,state\nQ1,approve,approver,,approved\n")
    out = apply_approvals_file(store, path, at=D1_AT, policy=POLICY)
    assert out == [_refused(None, None, "unknown column(s) in the header: 'state'", line=1)]
    assert store.state_checksum() == checksum


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"item_id,decision\nQ1,approve\n", "missing column(s) in the header: 'by'"),
        (b"item_id,decision,by,by\nQ1,approve,a,b\n", "repeated column(s) in the header: 'by'"),
        (b"item_id,decision,by,note,\nQ1,approve,a,,\n", "unknown column(s) in the header: (blank)"),
        (b"", "approvals file is empty: it needs the header item_id,decision,by,note"),
        (b"item_id,decision,by,note\nQ1,approve,\xff\xfe,\n", "approvals file is not valid UTF-8"),
    ],
)
def test_approvals_file_level_problems_are_refusals(
    store: Store, tmp_path: Path, content: bytes, reason: str
) -> None:
    _seed_run1(store)
    checksum = store.state_checksum()
    path = tmp_path / "approvals.csv"
    path.write_bytes(content)
    [out] = apply_approvals_file(store, path, at=D1_AT, policy=POLICY)
    assert (out.ok, out.item_id, out.reason) == (False, None, reason)
    assert store.state_checksum() == checksum


def test_approvals_file_missing_is_a_refusal(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    [out] = apply_approvals_file(store, tmp_path / "nope.csv", at=D1_AT, policy=POLICY)
    assert not out.ok and out.reason is not None
    assert out.reason.startswith("approvals file not found")


def test_approvals_file_header_only_is_nothing_to_do(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    path = _write(tmp_path / "approvals.csv", "item_id,decision,by,note\n")
    assert apply_approvals_file(store, path, at=D1_AT, policy=POLICY) == []


def test_approvals_file_accepts_bom_crlf_and_loose_header(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    path = tmp_path / "approvals.csv"
    path.write_bytes(b"\xef\xbb\xbf Item_ID , Decision ,By\r\nQ1,approve,approver\r\nQ4,Reject,approver\r\n")
    out = apply_approvals_file(store, path, at=D1_AT, policy=POLICY)
    assert [(o.item_id, o.ok, o.state) for o in out] == [("Q1", True, "approved"), ("Q4", True, "rejected")]


def test_approvals_file_quoted_commas_and_formula_like_cells(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    path = _write(
        tmp_path / "approvals.csv",
        "item_id,decision,by,note\n"
        'Q1,approve,approver,"a, quoted, note"\n'
        'Q4,approve,"=HYPERLINK(""http://example.com"")",\n'
        "=1+1,approve,approver,\n"
        "Q6,approve,approver,=SUM(A1)\n"
        '"Q8",reject,"approver, team",\n',
    )
    out = apply_approvals_file(store, path, at=D1_AT, policy=POLICY)
    assert [(o.line, o.item_id, o.ok, o.reason) for o in out] == [
        (2, "Q1", True, None),
        (3, "Q4", False, BY_RULE),
        (4, None, False, "not a queue item id: '=1+1'"),
        (5, "Q6", True, None),
        (6, "Q8", False, BY_RULE),
    ]
    q1, q4, q6 = (store.get_queue_item(i) for i in ("Q1", "Q4", "Q6"))
    assert q1 is not None and q4 is not None and q6 is not None
    assert q1.decision_note == "a, quoted, note"
    assert q6.decision_note == "=SUM(A1)"  # stored as inert text; nothing evaluates it
    assert (q4.state, q4.decided_by) == ("pending", None)


def test_approvals_file_control_characters_and_reserved_names(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    checksum = store.state_checksum()
    hostile = "Q9\x1b[2J" + "A" * 5000
    path = tmp_path / "approvals.csv"
    path.write_bytes(
        (
            "item_id,decision,by,note\n"
            f'"{hostile}",approve,approver,\n'
            'Q1,approve,"line1\nFAKE: Q3 approved",\n'
            "Q4,approve,system,\n"
            f"Q6,approve,{AUTO_APPROVER},\n"
            'Q8,reject,approver,"two\nlines"\n'
            "Q9,approve,approver,bell\x07\n"
        ).encode()
    )
    out = apply_approvals_file(store, path, at=D1_AT, policy=POLICY)
    assert [(o.line, o.item_id, o.reason) for o in out] == [
        (2, None, "not a queue item id: " + repr(hostile[:40]) + "..."),
        (3, "Q1", BY_RULE),
        (5, "Q4", RESERVED),
        (6, "Q6", RESERVED),
        (7, "Q8", CONTROL),
        (9, "Q9", CONTROL),
    ]
    for outcome in out:
        assert "\x1b" not in outcome.message and "\n" not in outcome.message and "\x07" not in outcome.message
        assert len(outcome.message) < 160  # the 5,000-character id comes back clipped
    assert store.state_checksum() == checksum


def test_approvals_file_over_the_size_limit_is_refused_before_parsing(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    checksum = store.state_checksum()
    path = tmp_path / "approvals.csv"
    path.write_bytes(b"item_id,decision,by,note\nQ1,approve,approver," + b"x" * queue.MAX_APPROVALS_BYTES + b"\n")
    out = apply_approvals_file(store, path, at=D1_AT, policy=POLICY)
    assert out == [_refused(None, None, "approvals file is larger than 1,048,576 bytes; split it into smaller files")]
    assert store.state_checksum() == checksum


def test_approvals_file_over_the_row_limit_is_refused_whole(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    checksum = store.state_checksum()
    path = _write(tmp_path / "approvals.csv", "item_id,decision,by,note\n" + "Q1,approve,approver,\n" * 5001)
    out = apply_approvals_file(store, path, at=D1_AT, policy=POLICY)
    assert out == [_refused(None, None, "approvals file has more than 5,000 rows; split it into smaller files")]
    assert store.state_checksum() == checksum


def test_approvals_file_at_the_row_limit_is_applied(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    path = _write(
        tmp_path / "approvals.csv", "item_id,decision,by,note\nQ1,approve,approver,\n" + "Q99,reject,approver,\n" * 4999
    )
    out = apply_approvals_file(store, path, at=D1_AT, policy=POLICY)
    assert len(out) == 5000
    assert out[0].ok and not any(o.ok for o in out[1:])
    assert {o.reason for o in out[1:]} == {"unknown item Q99"}


# --- the outbox file ------------------------------------------------------------------


def test_export_outbox_twice_gives_the_same_file(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    approve(store, ALL, by=BRIEF, at=D1_AT, policy=POLICY)
    path = tmp_path / "outbox" / "outbox.jsonl"
    export_outbox(store, path)
    first = path.read_bytes()
    export_outbox(store, path)
    assert path.read_bytes() == first
    assert b"\r\n" not in first and first.endswith(b"\n")
    assert sorted(p.name for p in path.parent.iterdir()) == ["outbox.jsonl"]
    record = json.loads(first.splitlines()[1])
    assert record == {
        "approver": "Jack",
        "body": "Draft seller_enquiry for DC-601 about listing B-201.",
        "decision_note": None,
        "edited": False,
        "item_id": "Q2",
        "kind": "seller_enquiry",
        "recipient": "B-201 private seller",
        "released_at": D1_AT,
        "released_by": BRIEF,
        "request_id": "DC-601",
        "target_item_id": "B-201",
        "unit_key": "123ABC",
    }


def test_export_outbox_holds_only_approved_items(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    path = tmp_path / "outbox.jsonl"
    assert export_outbox(store, path) == 0
    assert path.read_bytes() == b""
    _approve(store, "Q3")
    reject(store, ["Q5"], by=BY, at=D1_AT)
    withdraw(store, "Q10", reason="left Sourcing", at=D1_AT)
    assert export_outbox(store, path) == 1
    assert [json.loads(x)["item_id"] for x in path.read_text(encoding="utf-8").splitlines()] == ["Q3"]


def test_export_outbox_replaces_atomically(store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_run1(store)
    _approve(store, "Q1")
    path = tmp_path / "outbox.jsonl"
    path.write_bytes(b"old\n")
    calls: list[tuple[Path, Path]] = []
    real_replace = queue.os.replace

    def spy(src: Any, dst: Any) -> None:
        calls.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(queue.os, "replace", spy)
    export_outbox(store, path)
    [(src, dst)] = calls
    assert dst == path and src.parent == path.parent and src != path
    assert json.loads(path.read_bytes())["item_id"] == "Q1"


def test_export_outbox_failure_keeps_the_old_file(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_run1(store)
    _approve(store, "Q1")
    path = tmp_path / "outbox.jsonl"
    path.write_bytes(b"old\n")

    def broken(src: Any, dst: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(queue.os, "replace", broken)
    with pytest.raises(OSError, match="disk full"):
        export_outbox(store, path)
    assert path.read_bytes() == b"old\n"
    assert sorted(p.name for p in tmp_path.iterdir() if p.suffix != ".db") == ["outbox.jsonl", "state"]


def test_export_outbox_refuses_inside_a_transaction(store: Store, tmp_path: Path) -> None:
    _seed_run1(store)
    with store.transaction():
        _approve(store, "Q1")
        with pytest.raises(RuntimeError, match="commit"):
            export_outbox(store, tmp_path / "outbox.jsonl")
    assert not (tmp_path / "outbox.jsonl").exists()


# --- stale drafts ---------------------------------------------------------------------


def test_stale_draft_flag_on_the_day_boundary(store: Store) -> None:
    _seed_run1(store)  # created on 2026-12-21; stale after 3 days means flagged once 4 days old
    _approve(store, "Q2")
    assert flag_stale_drafts(store, run_date=date(2026, 12, 24), policy=POLICY) == []
    pending = [i for i in RUN1_IDS if i != "Q2"]
    assert flag_stale_drafts(store, run_date=date(2026, 12, 25), policy=POLICY) == pending
    q3 = store.get_queue_item("Q3")
    assert q3 is not None and attention_flags(q3) == ("first_contact", "stale_draft")
    # At each run, but flagged once.
    assert flag_stale_drafts(store, run_date="2026-12-26", policy=POLICY) == []
    assert attention_flags(store.get_queue_item("Q3")) == ("first_contact", "stale_draft")  # type: ignore[arg-type]
    q2 = store.get_queue_item("Q2")
    assert q2 is not None and "stale_draft" not in attention_flags(q2)


def test_stale_draft_across_the_year_end_and_zero_days(store: Store) -> None:
    _seed_deals(store)
    store.insert_run(RunRow(run_id="run9", run_date="2026-12-29"))
    row, _ = enqueue(store, _draft(RUN1[0], run="run9"))
    assert flag_stale_drafts(store, run_date=date(2027, 1, 1), policy=POLICY) == []
    assert flag_stale_drafts(store, run_date=date(2027, 1, 2), policy=POLICY) == [row.item_id]

    other, _ = enqueue(store, _draft(RUN1[3], run="run9"))
    zero = ApprovalPolicy(stale_after_days=0)
    assert flag_stale_drafts(store, run_date=date(2026, 12, 29), policy=zero) == []
    assert flag_stale_drafts(store, run_date=date(2026, 12, 30), policy=zero) == [other.item_id]


def test_stale_draft_skips_items_with_an_unknown_created_run(store: Store) -> None:
    _seed_deals(store)
    enqueue(store, _draft(RUN1[0], run="not-a-run"))
    assert flag_stale_drafts(store, run_date=date(2027, 6, 1), policy=POLICY) == []


# --- list and show --------------------------------------------------------------------


def test_list_and_show(store: Store) -> None:
    _seed_run1(store)
    _approve(store, "Q2")
    assert [r.item_id for r in list_queue(store, kind="seller_enquiry")] == ["Q3", "Q5", "Q7", "Q10", "Q11"]
    assert [r.item_id for r in list_queue(store, state="approved")] == ["Q2"]
    assert len(list_queue(store, state=None)) == 11

    view = show(store, "q2")
    assert view is not None
    assert view.row.item_id == "Q2" and view.row.state == "approved"
    assert view.outbox is not None and view.outbox.released_by == BY
    assert view.contact is not None and view.contact.contact_key == "B:B-201"
    assert view.flags == ("first_contact",)
    assert view.refusals == ()

    pending = show(store, "Q3")
    assert pending is not None and pending.outbox is None and pending.contact is None
    assert show(store, "Q99") is None


def test_show_explains_a_refusal(store: Store) -> None:
    _seed_run1(store)
    store.add_dnc(STOP_123ABC)
    _approve(store, "Q2", at=D2_AT)
    view = show(store, "Q2")
    assert view is not None
    assert [r["reason"] for r in view.refusals] == ["123ABC is on do-not-contact since 2026-12-22"]


def test_outcome_is_a_plain_frozen_value() -> None:
    out = Outcome("Q1", "approve", True, state="approved")
    assert out.message == "Q1 approved"
    with pytest.raises(dataclasses.FrozenInstanceError):
        out.ok = False  # type: ignore[misc]
    file_level = _refused(None, None, "approvals file is empty", line=1)
    assert file_level.message == "line 1: refused: approvals file is empty"
