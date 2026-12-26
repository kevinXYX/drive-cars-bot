"""The approval queue and the outbox: enqueue, approve, reject, withdraw, the approvals file,
the outbox file and the stale-draft flag.

R2, nothing leaves without a person: every outbound item waits here as pending until a person
approves or rejects it, or the system withdraws it. Only approved items reach the outbox. A
person can reject anything, but cannot approve a seller enquiry that now breaks policy. Three
sets of checks run first, inside the same transaction as the approval:
- the contact checks always run, whatever the policy says: do-not-contact on the unit key and
  on the contact identity (R3, a STOP is permanent even for a person), and contacts already
  made with that identity or about that unit (never contact twice);
- the status checks (the listing or its unit sold, the deal no longer open) run when
  ``recheck_on_approve`` is on, and only they are switched off by it;
- the draft checks, on any kind of item, when the caller passes ``draft_check`` (approve, the approvals file and a
  run's auto-approve do): the text that would go out, under today's rules (each check runs
  ``validators.draft_problems``, the list a run applies to the item's kind). An edit is not checked by it: its
  validator checks the edited text instead.
Approving an enquiry records its contact ("contacted means approved into the outbox"): that is the only moment a
contact row is written. ``approve --via-mcp`` records it through the MCP tool ``log_contact`` (``record_contact``).

Every refusal is a returned ``Outcome`` with a reason, never an exception: an unknown id, an
item that is no longer pending, a failed check, an edit the validator rejects, or a bad row or
header in the approvals file. Only programming errors raise (a wrong argument type, a missing
decision time, a malformed draft). The module never reads the clock: every decision time and
run date comes in as a parameter. Policy values arrive as an ``ApprovalPolicy``; the caller builds it
from the ``approvals`` block of the config.

Text from people is data. An id that is not a queue id is echoed only through repr, clipped.
``by`` is NFKC-normalised, then must be a plain name (1-64 letters, digits, spaces and . ' - _,
starting with a letter or digit, letters from one script) and never a reserved system name
("system", the auto-approver), which only withdraw and auto_approve_internal use. A note has
no control characters and at most 500 characters. The approvals file is refused whole above
1 MiB or 5,000 rows, before any row is parsed.

Files are written after commit. ``export_outbox`` refuses to run inside a transaction, so the
caller approves (one transaction), then exports (atomically, a temp file and os.replace).

Contract with the pipeline: a seller enquiry carries its contact identity in
``meta["contact_key"]`` (the first ``contacts.identity`` field the source maps, else
``<source code>:<listing id>``), plus request_id, target_item_id and unit_key. Attention flags
live in ``meta["flags"]``, and policy refusals are appended to ``meta["refusals"]``.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import re
import tempfile
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Final, Literal

from drivecars.config import QUEUE_KINDS
from drivecars.store import ContactRow, OutboxRow, QueueRow, Store
from drivecars.words import Words

KINDS: Final = QUEUE_KINDS  # defined once, in config.py, with the other engine ids a pack may give a label
ENQUIRY: Final = "seller_enquiry"
INTERNAL_KINDS: Final = tuple(kind for kind in KINDS if kind != ENQUIRY)  # addressed to staff only
ALL: Final = "all"  # approve(store, ALL, ...) approves every pending item
SYSTEM: Final = "system"  # decided_by for withdrawals
AUTO_APPROVER: Final = "auto-approve (approvals.auto_approve_internal)"
STALE_DRAFT: Final = "stale_draft"  # an attention flag (config.ATTENTION_FLAGS holds it; pipeline.py checks that)
APPROVALS_COLUMNS: Final = ("item_id", "decision", "by", "note")
_REQUIRED_COLUMNS: Final = ("item_id", "decision", "by")
_FILE_DECISIONS: Final = ("approve", "reject")
_TARGET_STATE: Final = {"approve": "approved", "reject": "rejected", "withdraw": "withdrawn"}

MAX_BY_CHARS: Final = 64
MAX_NOTE_CHARS: Final = 500
MAX_APPROVALS_BYTES: Final = 1_048_576  # 1 MiB
MAX_APPROVALS_ROWS: Final = 5_000
_ECHO_CHARS: Final = 40  # untrusted text echoed in a reason: repr of at most this many characters
_ITEM_ID: Final = re.compile(r"Q[1-9][0-9]{0,9}")
_BY_NAME: Final = re.compile(r"[^\W_][\w .'-]*")  # \w: Unicode letters and digits, plus _
_RESERVED_BY: Final = frozenset({SYSTEM.casefold(), AUTO_APPROVER.casefold()})
_CONTROL_CATEGORIES: Final = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})  # includes bidi overrides
BY_RULE: Final = (
    f"by must be 1-{MAX_BY_CHARS} characters: letters, digits, spaces and . ' - _,"
    " starting with a letter or digit"
)
BY_RESERVED: Final = "by is reserved for decisions the system makes"
BY_MIXED: Final = "by mixes letters from different scripts"
NOTE_CONTROL: Final = "note may not contain control characters (line breaks, tabs, escapes)"

Action = Literal["approve", "reject", "withdraw"]
Validator = Callable[[str, str], Sequence[str]]
ContactRecorder = Callable[[str], None]  # item id -> records that enquiry's contact, or raises (approve --via-mcp)
"""validate(kind, body) -> problems; an empty list means the body may go out."""
DraftCheck = Callable[[QueueRow], Sequence[str]]
"""check(item) -> why its text may not go out under today's rules (each a line of code text); empty when it may."""


def edit_hint(row: QueueRow) -> str:
    """How a person fixes or replaces a refused item's text: ``approve --edit`` with placeholders for the file, the
    day's files (an enquiry's edit is checked against them) and the name, and no --root or folder, as the line is kept
    with the item. A console fills them in where it knows them. The id is the store's own ("Q" and its number)."""
    inbox = " --inbox DIR" if row.kind == ENQUIRY else ""
    return f"approve --edit {row.item_id} --body-file FILE{inbox} --by NAME"


@dataclass(frozen=True, slots=True, kw_only=True)
class ApprovalPolicy:
    """The ``approvals`` block of the config, as plain values. The defaults fail closed."""

    recheck_on_approve: bool = True
    stale_after_days: int = 3
    auto_approve_internal: bool = False
    words: Words = Words()  # the pack's words for the refusal texts (unit, request, counterparty, sold)

    def __post_init__(self) -> None:
        for name in ("recheck_on_approve", "auto_approve_internal"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"ApprovalPolicy.{name} must be true or false")
        days = self.stale_after_days
        if isinstance(days, bool) or not isinstance(days, int) or days < 0:
            raise ValueError("ApprovalPolicy.stale_after_days must be a whole number of days, 0 or more")


@dataclass(frozen=True, slots=True)
class Outcome:
    """What happened to one item, or to one row of an approvals file.

    ``state`` is the item's state afterwards (None when the item was not found or not looked
    up). ``reason`` says why it was refused. ``line`` is the approvals-file line.
    """

    item_id: str | None
    action: str | None
    ok: bool
    state: str | None = None
    reason: str | None = None
    line: int | None = None

    @property
    def message(self) -> str:
        where = f"line {self.line}: " if self.line is not None else ""
        subject = f"{self.item_id} " if self.item_id else ""
        if self.ok:
            return f"{where}{subject}{self.state}"
        return f"{where}{subject}refused: {self.reason}"


@dataclass(frozen=True, slots=True)
class ItemView:
    """One queue item with its release and, for an approved enquiry, the contact it made."""

    row: QueueRow
    outbox: OutboxRow | None
    contact: ContactRow | None

    @property
    def flags(self) -> tuple[str, ...]:
        return attention_flags(self.row)

    @property
    def refusals(self) -> tuple[dict[str, Any], ...]:
        return refusal_history(self.row)


# --- small helpers --------------------------------------------------------------------


def _meta_dict(row: QueueRow) -> dict[str, Any]:
    if row.meta is None:
        return {}
    if not isinstance(row.meta, dict):
        raise TypeError(f"queue item {row.item_id}: meta must be a JSON object")
    return dict(row.meta)


def contact_key_of(row: QueueRow) -> str | None:
    """The contact identity an enquiry was drafted for (``meta["contact_key"]``), or None."""
    value = row.meta.get("contact_key") if isinstance(row.meta, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def attention_flags(row: QueueRow) -> tuple[str, ...]:
    flags = row.meta.get("flags") if isinstance(row.meta, dict) else None
    return tuple(str(flag) for flag in flags) if isinstance(flags, list) else ()


def refusal_history(row: QueueRow) -> tuple[dict[str, Any], ...]:
    """Policy refusals recorded on a pending item: {"at", "by", "reason"}, oldest first."""
    history = row.meta.get("refusals") if isinstance(row.meta, dict) else None
    return tuple(dict(entry) for entry in history if isinstance(entry, dict)) if isinstance(history, list) else ()


def _enquiry_gaps(row: QueueRow) -> list[str]:
    gaps = [name for name in ("request_id", "target_item_id", "unit_key") if not (getattr(row, name) or "").strip()]
    if contact_key_of(row) is None:
        gaps.append("meta.contact_key")
    return gaps


def _stamp(at: str | datetime) -> str:
    if isinstance(at, datetime):
        return at.isoformat(timespec="seconds")
    if isinstance(at, str) and at.strip():
        return at.strip()
    raise ValueError("a decision time (at) is required; the queue never reads the clock")


def _echo(text: str) -> str:
    """Untrusted text, safe to put in a reason: escaped by repr and clipped."""
    return repr(text[:_ECHO_CHARS]) + ("..." if len(text) > _ECHO_CHARS else "")


def _parse_id(value: str) -> tuple[str | None, str | None]:
    """(the item id, None) for a queue id such as "Q2" or " q2 ", else (None, why not)."""
    if not isinstance(value, str):
        raise TypeError(f"queue item ids are strings, not {type(value).__name__}")
    text = value.strip()
    if not text:
        return None, "item_id is blank"
    if _ITEM_ID.fullmatch(text.upper()):
        return text.upper(), None
    return None, f"not a queue item id: {_echo(text)}"


def _has_control(text: str) -> bool:
    return any(unicodedata.category(char) in _CONTROL_CATEGORIES for char in text)


def _scripts(text: str) -> set[str]:
    """The scripts of the letters in text: the first word of each letter's Unicode name
    (LATIN, CYRILLIC, GREEK ...)."""
    return {unicodedata.name(char, "?").split()[0] for char in text if char.isalpha()}


def _person_problem(by: str, note: str) -> str | None:
    """Why a person's ``by`` or note cannot be recorded, or None.

    Both arrive stripped, and ``by`` arrives NFKC-normalised, so fullwidth or compatibility
    forms of a reserved name are caught. A name whose letters mix scripts is refused, so a
    look-alike such as "system" with a Cyrillic first letter cannot pass for another name.
    """
    if by.casefold() in _RESERVED_BY:
        return BY_RESERVED
    if len(by) > MAX_BY_CHARS or not _BY_NAME.fullmatch(by):
        return BY_RULE
    if len(_scripts(by)) > 1:
        return BY_MIXED
    if _has_control(note):
        return NOTE_CONTROL
    if len(note) > MAX_NOTE_CHARS:
        return f"note is longer than {MAX_NOTE_CHARS} characters"
    return None


def _id_list(ids: Iterable[str] | str, *, allow_all: bool) -> list[str] | None:
    """The ids to act on, or None for ALL."""
    if isinstance(ids, str):
        if allow_all and ids == ALL:
            return None
        raise TypeError("pass a list of item ids" + (", or ALL" if allow_all else ""))
    return list(ids)


def _kind_set(kinds: Iterable[str] | None) -> frozenset[str] | None:
    if kinds is None:
        return None
    if isinstance(kinds, str):
        raise TypeError("kinds is a list of kinds, not one string")
    selected = frozenset(kinds)
    unknown = sorted(selected - set(KINDS))
    if unknown:
        raise ValueError(f"unknown queue kind(s): {', '.join(unknown)}; expected {', '.join(KINDS)}")
    return selected


def _day(stamp: str | None) -> str | None:
    return stamp[:10] if stamp else None


def _shown(name: str) -> str:
    return _echo(name) if name else "(blank)"


@contextmanager
def _atomic(store: Store, name: str) -> Iterator[None]:
    """A transaction of its own, or a savepoint inside the caller's (the run's) transaction."""
    if store.in_transaction:
        with store.savepoint(name):
            yield
    else:
        with store.transaction():
            yield


# --- enqueue --------------------------------------------------------------------------


def enqueue(store: Store, draft: QueueRow, *, words: Words | None = None) -> tuple[QueueRow, bool]:
    """Add a pending item, or return the existing one with the same idem_key (the first wins).

    Returns (row, created). A malformed draft is a programming error and raises ValueError; its message can reach a
    person (a crash alert), so it names the kind through ``words`` (the pack's label; the id itself without a pack).
    """
    if not isinstance(draft, QueueRow):
        raise TypeError(f"enqueue takes a QueueRow, not {type(draft).__name__}")
    label = draft.idem_key or "draft"
    names = words or Words()
    if draft.kind not in KINDS:
        raise ValueError(f"{label}: unknown queue kind {draft.kind!r}; expected {', '.join(names.label(k) for k in KINDS)}")
    if not isinstance(draft.idem_key, str) or not draft.idem_key.strip():
        raise ValueError("queue draft: idem_key is blank")
    if not isinstance(draft.body, str) or not draft.body.strip():
        raise ValueError(f"{label}: body is blank")
    if draft.meta is not None and not isinstance(draft.meta, dict):
        raise TypeError(f"{label}: meta must be a JSON object")
    if draft.kind == ENQUIRY:
        gaps = _enquiry_gaps(draft)
        if gaps:
            raise ValueError(f"{label}: {names.label(ENQUIRY)} needs {', '.join(gaps)}")
    return store.enqueue(draft)


# --- the approval re-check ------------------------------------------------------------


def _contact_details(contact: ContactRow, words: Words) -> str:
    parts = [
        contact.queue_item_id,
        f"{words.request} {contact.request_id}" if contact.request_id else None,
        _day(contact.contacted_at),
    ]
    shown = [part for part in parts if part]
    return f" ({', '.join(shown)})" if shown else ""


def _contact_blocks(store: Store, row: QueueRow, words: Words) -> list[str]:
    """Do-not-contact on the unit key and the contact identity, then contacts already made with
    that identity or about that unit. These run on every approval of a seller enquiry, whatever
    the policy says. A contact recorded for this same item does not count (it is the item's own: logging it again,
    or approving after ``log_contact``, changes nothing).
    """
    unit = str(row.unit_key)
    identity = contact_key_of(row) or ""
    reasons: list[str] = []
    for key in dict.fromkeys((unit, identity)):
        entry = store.get_dnc(key)
        if entry is not None:
            since = f" since {_day(entry.logged_at)}" if entry.logged_at else ""
            reasons.append(f"{key} is on do-not-contact{since}")

    contact = store.get_contact(identity)
    if contact is not None and contact.queue_item_id != row.item_id:
        reasons.append(f"{identity} was already contacted{_contact_details(contact, words)}")
    for other in store.list_contacts(unit_key=unit):
        if other.contact_key != identity and other.queue_item_id != row.item_id:
            through = other.item_id or other.contact_key
            reasons.append(f"{words.unit} {unit} was already contacted through {through}{_contact_details(other, words)}")
            break
    return reasons


def _status_blocks(store: Store, row: QueueRow, words: Words) -> list[str]:
    """The listing or its unit sold, and the request no longer open: what recheck_on_approve controls."""
    unit = str(row.unit_key)
    listing = str(row.target_item_id)
    request_id = str(row.request_id)
    reasons: list[str] = []
    target = store.get_item(listing)
    sold = [item.item_id for item in store.list_items(unit_key=unit, status="sold")]
    if target is not None and target.status == "sold":
        reasons.append(f"listing {listing} is {words.sold}")
    elif sold:
        reasons.append(f"{words.unit} {unit} is {words.sold} ({', '.join(sold)})")

    request = store.get_request(request_id)
    if request is None:
        reasons.append(f"{words.request} {request_id} is not tracked")
    elif request.status != "open":
        stage = f" (stage {request.stage})" if request.stage else ""
        reasons.append(f"{words.request} {request_id} is {request.status.replace('_', ' ')}{stage}")
    return reasons


def _approval_blocks(store: Store, row: QueueRow, *, statuses: bool, words: Words) -> list[str]:
    gaps = _enquiry_gaps(row)  # the checks and the contact record need all of these
    if gaps:
        return [f"{words.counterparty} enquiry is missing {', '.join(gaps)}"]
    return _contact_blocks(store, row, words) + (_status_blocks(store, row, words) if statuses else [])


def recheck(store: Store, row: QueueRow, words: Words = Words()) -> list[str]:
    """Why this seller enquiry cannot be approved with recheck_on_approve on; empty if it can.

    In order: do-not-contact on the unit key and the contact identity, contacts already made
    with that identity or about that unit, the listing or its unit sold, and the deal no longer
    open. With the switch off, approval still runs the first two. Other kinds are addressed to
    staff and are never blocked.
    """
    if row.kind != ENQUIRY:
        return []
    return _approval_blocks(store, row, statuses=True, words=words)


def _contact_row(row: QueueRow, item_id: str, at: str) -> ContactRow:
    """The contact a seller enquiry makes: its identity, its unit and listing, the queue item, and when."""
    return ContactRow(
        contact_key=contact_key_of(row) or "",
        unit_key=row.unit_key,
        item_id=row.target_item_id,
        request_id=row.request_id,
        queue_item_id=item_id,
        contacted_at=at,
    )


def log_contact(
    store: Store, item_id: str, *, at: str | datetime, words: Words = Words()
) -> tuple[Outcome, bool]:
    """Record the contact one seller enquiry makes (the MCP tool ``log_contact``, which ``approve --via-mcp`` calls
    for each enquiry it has just approved). Returns (outcome, created).

    Only a pending or approved seller enquiry makes a contact. The contact is recorded once: logging the same item
    again is fine and changes nothing (created False). Everything else goes through the contact checks that approving
    runs whatever the policy says: do-not-contact on the unit key and the contact identity, and a contact already
    made with that identity or about that unit through another item. A refusal is an outcome with its reason, and
    nothing is written. Inside a run it is a savepoint of the run's transaction, so a rollback takes the contact too.
    """
    stamp = _stamp(at)
    parsed, id_problem = _parse_id(item_id)
    if parsed is None:
        return Outcome(None, "log_contact", False, reason=id_problem), False
    row = store.get_queue_item(parsed)
    if row is None:
        return Outcome(parsed, "log_contact", False, reason=f"unknown item {parsed}"), False

    def refused(reason: str) -> tuple[Outcome, bool]:
        return Outcome(parsed, "log_contact", False, state=row.state, reason=reason), False

    if row.kind != ENQUIRY:
        return refused(f"{words.label(row.kind)} is not a {words.counterparty} enquiry; only an enquiry makes a contact")
    if row.state not in ("pending", "approved"):
        return refused(f"already {row.state}, so it makes no contact")
    gaps = _enquiry_gaps(row)
    if gaps:
        return refused(f"{words.counterparty} enquiry is missing {', '.join(gaps)}")
    with _atomic(store, "queue_log_contact"):
        existing = store.get_contact(contact_key_of(row) or "")
        if existing is not None and existing.queue_item_id == parsed:
            return Outcome(parsed, "log_contact", True, state=row.state), False
        blocks = _contact_blocks(store, row, words)
        if blocks:
            return refused("; ".join(blocks))
        contact, created = store.add_contact(_contact_row(row, parsed, stamp))
        if not created:  # the checks above ran in this transaction, so this is a bug: undo it
            raise RuntimeError(f"{parsed}: {contact.contact_key} is already recorded for another item")
    return Outcome(parsed, "log_contact", True, state=row.state), True


# --- decisions ------------------------------------------------------------------------


def _record_refusal(store: Store, row: QueueRow, *, by: str, at: str, reason: str) -> None:
    meta = _meta_dict(row)
    history = meta.get("refusals")
    meta["refusals"] = [*(history if isinstance(history, list) else []), {"at": at, "by": by, "reason": reason}]
    store.update_queue_item(str(row.item_id), meta=meta)


def _decide(
    store: Store,
    raw_id: str,
    action: Action,
    *,
    by: str,
    at: str,
    note: str | None = None,
    policy: ApprovalPolicy | None = None,
    kinds: frozenset[str] | None = None,
    edit: str | None = None,
    validate: Validator | None = None,
    warnings: Sequence[str] = (),
    line: int | None = None,
    person: bool = True,
    record_contact: ContactRecorder | None = None,
    draft_check: DraftCheck | None = None,
) -> Outcome:
    """One decision on one item, inside the caller's transaction or savepoint.

    ``person`` is False only for the system's own decisions (withdraw, auto-approve), which may
    use the reserved names and are not held to the rules for people's names and notes.
    ``record_contact`` (approve only) records an approved enquiry's contact in place of the direct write; it runs
    after the item is approved, in the same transaction, and an exception from it undoes the whole batch.
    ``draft_check`` (approve and auto-approve, never with an edit) checks the item's text; what it returns refuses
    the item and is recorded with the contact and status checks' reasons as one refusal.
    """
    item_id, id_problem = _parse_id(raw_id)
    if item_id is None:
        return Outcome(None, action, False, reason=id_problem, line=line)
    row = store.get_queue_item(item_id)
    if row is None:
        return Outcome(item_id, action, False, reason=f"unknown item {item_id}", line=line)

    def refused(reason: str) -> Outcome:
        return Outcome(item_id, action, False, state=row.state, reason=reason, line=line)

    if row.state != "pending":
        return refused(f"already {row.state}")
    if not isinstance(by, str):
        raise TypeError("by is the name of the person (or process) deciding")
    by = unicodedata.normalize("NFKC", by).strip()
    if not by:
        return refused("a decision needs a name (by)")
    if note is not None and not isinstance(note, str):
        raise TypeError("a note is text")
    note = (note or "").strip()
    if person:
        problem = _person_problem(by, note)
        if problem:
            return refused(problem)
    if kinds is not None and row.kind not in kinds:
        shown = (policy or ApprovalPolicy()).words.label
        return refused(f"{shown(row.kind)} is not a selected kind ({', '.join(sorted(shown(k) for k in kinds))})")

    changes: dict[str, Any] = {
        "state": _TARGET_STATE[action],
        "decided_by": by,
        "decided_at": at,
        "decision_note": note or None,
    }
    if action == "approve":
        if policy is None:
            raise TypeError("approving needs an ApprovalPolicy")
        problems: list[str] = []
        blocks = (
            _approval_blocks(store, row, statuses=policy.recheck_on_approve, words=policy.words)
            if row.kind == ENQUIRY
            else []
        )
        if edit is None and draft_check is not None:  # an edit's text is checked by ``validate`` below
            blocks += [str(problem) for problem in draft_check(row)]
        if blocks:
            _record_refusal(store, row, by=by, at=at, reason="; ".join(blocks))
            problems.extend(blocks)
        if edit is not None:
            if validate is None:
                raise TypeError("an edited body needs a validator")
            body = edit.strip()
            if not body:
                problems.append("edited body is empty")
            else:
                found = [str(problem) for problem in validate(row.kind, body)]
                if found:
                    problems.append(f"edited body rejected: {'; '.join(found)}")
                else:
                    changes["body"] = body
                    if warnings:  # approved with warnings: kept with the approval, in the item's meta
                        meta = _meta_dict(row)
                        meta["edit_warnings"] = [str(warning) for warning in warnings]
                        changes["meta"] = meta
        if problems:
            return refused("; ".join(problems))

    store.update_queue_item(item_id, **changes)  # keeps the first draft in body_original on an edit
    if action == "approve":
        store.insert_outbox(item_id, released_by=by, released_at=at)
        if row.kind == ENQUIRY and record_contact is not None:
            record_contact(item_id)  # --via-mcp: the log_contact tool writes the same row, in this transaction
        elif row.kind == ENQUIRY:
            contact, created = store.add_contact(_contact_row(row, item_id, at))
            if not created and contact.queue_item_id != item_id:
                # The contact checks above ran in this transaction, so this is a bug: undo the batch.
                raise RuntimeError(f"{item_id}: {contact.contact_key} is already recorded for another item")
    return Outcome(item_id, action, True, state=_TARGET_STATE[action], line=line)


def approve(
    store: Store,
    ids: Iterable[str] | Literal["all"],
    *,
    by: str,
    at: str | datetime,
    policy: ApprovalPolicy,
    kinds: Iterable[str] | None = None,
    note: str | None = None,
    record_contact: ContactRecorder | None = None,
    draft_check: DraftCheck | None = None,
) -> list[Outcome]:
    """Approve the given ids (in that order), or ALL pending items in queue order.

    ``kinds`` limits which kinds may be approved. Approved items go to the outbox table, and an
    approved enquiry records its contact (directly, or through ``record_contact`` when given: the MCP ``log_contact``
    of ``approve --via-mcp``). ``draft_check``, when given, checks each item's text first (the CLI always gives one).
    One transaction (or a savepoint inside the caller's):
    refusals are outcomes and keep the rest, while an exception undoes the whole batch. Call
    ``export_outbox`` after this returns. ``by`` names a person, never a reserved system name.
    """
    return _approve_batch(
        store, ids, by=by, at=at, policy=policy, kinds=kinds, note=note, person=True, record_contact=record_contact,
        draft_check=draft_check,
    )


def _approve_batch(
    store: Store,
    ids: Iterable[str] | Literal["all"],
    *,
    by: str,
    at: str | datetime,
    policy: ApprovalPolicy,
    kinds: Iterable[str] | None,
    note: str | None,
    person: bool,
    record_contact: ContactRecorder | None = None,
    draft_check: DraftCheck | None = None,
) -> list[Outcome]:
    stamp = _stamp(at)
    selected = _kind_set(kinds)
    wanted = _id_list(ids, allow_all=True)
    with _atomic(store, "queue_approve"):
        if wanted is None:
            wanted = [
                str(row.item_id)
                for row in store.list_queue(state="pending")
                if selected is None or row.kind in selected
            ]
        return [
            _decide(
                store, item_id, "approve", by=by, at=stamp, note=note, policy=policy, kinds=selected, person=person,
                record_contact=record_contact, draft_check=draft_check,
            )
            for item_id in wanted
        ]


def approve_edited(
    store: Store,
    item_id: str,
    body: str,
    *,
    by: str,
    at: str | datetime,
    policy: ApprovalPolicy,
    validate: Validator,
    note: str | None = None,
    warnings: Sequence[str] = (),
    record_contact: ContactRecorder | None = None,
) -> Outcome:
    """``approve <id> --edit <file>``: re-validate the edited body, then approve it.

    The body is stripped of surrounding whitespace. If the validator returns problems, or the
    re-check refuses, the item stays exactly as it was (a re-check refusal is recorded in
    meta.refusals). The first draft is kept in body_original. ``warnings`` (a person's edit that
    leaves out a question the enquiry must ask) never refuse: an approved edit keeps them in
    meta.edit_warnings.
    """
    if not callable(validate):
        raise TypeError("validate(kind, body) -> problems is required for an edit")
    if not isinstance(body, str):
        raise TypeError("the edited body is text")
    stamp = _stamp(at)
    with _atomic(store, "queue_approve_edited"):
        return _decide(
            store, item_id, "approve", by=by, at=stamp, note=note, policy=policy, edit=body, validate=validate,
            warnings=warnings, record_contact=record_contact,
        )


def reject(
    store: Store, ids: Iterable[str], *, by: str, at: str | datetime, reason: str | None = None
) -> list[Outcome]:
    """Reject the given ids. A person can reject any pending item; no re-check applies."""
    stamp = _stamp(at)
    wanted = _id_list(ids, allow_all=False) or []
    with _atomic(store, "queue_reject"):
        return [_decide(store, item_id, "reject", by=by, at=stamp, note=reason) for item_id in wanted]


def withdraw(store: Store, item_id: str, *, reason: str, at: str | datetime, by: str = SYSTEM) -> Outcome:
    """The system takes back a pending item that no longer holds (sold, deal left Sourcing).

    Only pending items can be withdrawn; anything already decided is refused.
    """
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("a withdrawal needs a reason")
    stamp = _stamp(at)
    with _atomic(store, "queue_withdraw"):
        return _decide(store, item_id, "withdraw", by=by, at=stamp, note=reason, person=False)


def auto_approve_internal(
    store: Store, *, policy: ApprovalPolicy, at: str | datetime, draft_check: DraftCheck | None = None
) -> list[Outcome]:
    """With ``auto_approve_internal`` on, approve every pending internal item (notes, criteria
    requests, hand-offs) as AUTO_APPROVER. Seller enquiries always wait for a person. Off: does
    nothing. It takes every pending one, older items included, so the run passes ``draft_check`` (its own draft
    checks, under today's rules): an item that fails is refused, recorded as approve records it, and stays pending."""
    if not policy.auto_approve_internal:
        return []
    return _approve_batch(
        store, ALL, by=AUTO_APPROVER, at=at, policy=policy, kinds=INTERNAL_KINDS, note=None, person=False,
        draft_check=draft_check,
    )


# --- the approvals file ---------------------------------------------------------------


class _FileRefused(Exception):
    def __init__(self, reason: str, line: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.line = line


def _read_approvals(path: Path) -> tuple[list[str], list[tuple[int, list[str]]]]:
    """The normalised header and the non-blank data rows, each with the line it starts on.

    The size limits are checked on the raw bytes, before any row is parsed: the read stops one
    byte past MAX_APPROVALS_BYTES, and physical lines (LF, CRLF or CR) are counted.
    """
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_APPROVALS_BYTES + 1)
    except FileNotFoundError:
        raise _FileRefused(f"approvals file not found: {path}") from None
    except OSError as exc:
        raise _FileRefused(f"approvals file cannot be read: {exc.strerror or exc}") from None
    if len(data) > MAX_APPROVALS_BYTES:
        raise _FileRefused(
            f"approvals file is larger than {MAX_APPROVALS_BYTES:,} bytes; split it into smaller files"
        )
    if len(data.splitlines()) - 1 > MAX_APPROVALS_ROWS:
        raise _FileRefused(f"approvals file has more than {MAX_APPROVALS_ROWS:,} rows; split it into smaller files")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise _FileRefused("approvals file is not valid UTF-8") from None
    reader = csv.reader(io.StringIO(text, newline=""))
    records: list[tuple[int, list[str]]] = []
    start = 1
    try:
        for values in reader:
            records.append((start, values))
            start = reader.line_num + 1
    except csv.Error as exc:
        raise _FileRefused(f"approvals file is not valid CSV: {exc}", start) from None
    records = [(line, values) for line, values in records if any(value.strip() for value in values)]
    if not records:
        raise _FileRefused(f"approvals file is empty: it needs the header {','.join(APPROVALS_COLUMNS)}")
    header_line, header = records[0]
    names = [name.strip().lower() for name in header]
    problems: list[str] = []
    unknown = sorted({name for name in names if name not in APPROVALS_COLUMNS})
    if unknown:
        problems.append(f"unknown column(s) in the header: {', '.join(_shown(name) for name in unknown)}")
    missing = [name for name in _REQUIRED_COLUMNS if name not in names]
    if missing:
        problems.append(f"missing column(s) in the header: {', '.join(_shown(name) for name in missing)}")
    repeated = sorted({name for name in names if name and names.count(name) > 1})
    if repeated:
        problems.append(f"repeated column(s) in the header: {', '.join(_shown(name) for name in repeated)}")
    if problems:
        raise _FileRefused("; ".join(problems), header_line)
    return names, records[1:]


def _apply_row(
    store: Store, line: int, names: list[str], values: list[str], *, at: str, policy: ApprovalPolicy,
    draft_check: DraftCheck | None = None,
) -> Outcome:
    record = dict(zip(names, values, strict=False))
    item_id, id_problem = _parse_id(record.get("item_id", ""))
    word = record.get("decision", "").strip().lower()
    action: Action | None = "approve" if word == "approve" else "reject" if word == "reject" else None
    if len(values) > len(names):
        reason = f"the row has {len(values)} values but the header has {len(names)} columns"
        return Outcome(item_id, action, False, reason=reason, line=line)
    if item_id is None:
        return Outcome(None, action, False, reason=id_problem, line=line)
    if action is None:
        expected = " or ".join(_FILE_DECISIONS)
        if word:
            reason = f"unknown decision {_echo(word)} (expected {expected})"
        else:
            reason = f"decision is blank (expected {expected})"
        return Outcome(item_id, None, False, reason=reason, line=line)
    by = record.get("by", "")
    note = record.get("note", "")
    if action == "approve":
        return _decide(store, item_id, "approve", by=by, at=at, note=note, policy=policy, line=line, draft_check=draft_check)
    return _decide(store, item_id, "reject", by=by, at=at, note=note, line=line)


def apply_approvals_file(
    store: Store, path: str | Path, *, at: str | datetime, policy: ApprovalPolicy, draft_check: DraftCheck | None = None
) -> list[Outcome]:
    """Apply a CSV of decisions: ``item_id,decision,by,note`` (note optional), in file order.

    The file is data. A bad row (unknown or malformed id, decision other than approve or
    reject, a blank, malformed or reserved by, a bad note, extra values) is refused on its own
    and the other rows still apply. A file that cannot be read, is too large, or whose header
    is wrong, is refused whole and nothing applies. Approvals get the same checks as
    ``approve``, the draft checks (``draft_check``) included. Call ``export_outbox`` after this returns.
    """
    stamp = _stamp(at)
    try:
        names, rows = _read_approvals(Path(path))
    except _FileRefused as refusal:
        return [Outcome(None, None, False, reason=refusal.reason, line=refusal.line)]
    with _atomic(store, "queue_approvals_file"):
        return [
            _apply_row(store, line, names, values, at=stamp, policy=policy, draft_check=draft_check) for line, values in rows
        ]


# --- the outbox file ------------------------------------------------------------------


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def export_outbox(store: Store, path: str | Path) -> int:
    """Rewrite the outbox JSONL file from the outbox table; returns the number of items.

    One line per released item in queue order, keys sorted, UTF-8 with LF line ends, so the
    same table always gives the same bytes. Written to a temp file in the same folder, then
    moved over the old file with os.replace. Refuses inside a transaction: the file holds
    committed approvals only.
    """
    if store.in_transaction:
        raise RuntimeError("export_outbox: commit first; the outbox file holds committed approvals only")
    lines: list[str] = []
    for released in store.list_outbox():
        row = store.get_queue_item(released.item_id)
        if row is None:  # the outbox references the queue, so this means a damaged database
            raise RuntimeError(f"outbox item {released.item_id} has no queue row")
        record = {
            "item_id": row.item_id,
            "kind": row.kind,
            "request_id": row.request_id,
            "recipient": row.recipient,
            "approver": row.approver,
            "target_item_id": row.target_item_id,
            "unit_key": row.unit_key,
            "body": row.body,
            "edited": row.body_original is not None,
            "decision_note": row.decision_note,
            "released_by": released.released_by,
            "released_at": released.released_at,
        }
        lines.append(json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
    _write_atomic(Path(path), "".join(f"{line}\n" for line in lines).encode("utf-8"))
    return len(lines)


# --- stale drafts ---------------------------------------------------------------------


def _as_date(value: date | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value.strip()).date()
    raise TypeError(f"run_date must be a date or an ISO date string, not {type(value).__name__}")


def _run_day(store: Store, run_id: str) -> date | None:
    run = store.get_run(run_id)
    if run is None or not run.run_date:
        return None
    try:
        return datetime.fromisoformat(run.run_date).date()
    except ValueError:
        return None


def flag_stale_drafts(store: Store, *, run_date: date | str, policy: ApprovalPolicy) -> list[str]:
    """Add the attention flag ``stale_draft`` to every item pending for longer than
    ``stale_after_days`` (whole days from its run's date to ``run_date``). Run at each run.

    Returns the ids flagged now; an item is flagged once. Items whose creating run has no
    known date are left alone.
    """
    today = _as_date(run_date)
    days: dict[str, date | None] = {}
    flagged: list[str] = []
    with _atomic(store, "queue_stale"):
        for row in store.list_queue(state="pending"):
            if not row.created_run:
                continue
            if row.created_run not in days:
                days[row.created_run] = _run_day(store, row.created_run)
            created = days[row.created_run]
            if created is None or (today - created).days <= policy.stale_after_days:
                continue
            meta = _meta_dict(row)
            flags = meta.get("flags", [])
            if not isinstance(flags, list):
                raise TypeError(f"queue item {row.item_id}: meta.flags must be a list")
            if STALE_DRAFT in flags:
                continue
            meta["flags"] = [*flags, STALE_DRAFT]
            store.update_queue_item(str(row.item_id), meta=meta)
            flagged.append(str(row.item_id))
    return flagged


# --- list and show --------------------------------------------------------------------


def list_queue(
    store: Store, *, state: str | None = "pending", kind: str | None = None, request_id: str | None = None
) -> list[QueueRow]:
    """Queue items in Q-number order; pending only by default, every state with state=None."""
    return store.list_queue(state=state, kind=kind, request_id=request_id)


def show(store: Store, item_id: str) -> ItemView | None:
    """One item with its outbox release and the contact it recorded; None for an unknown id."""
    parsed, _ = _parse_id(item_id)
    row = store.get_queue_item(parsed) if parsed else None
    if row is None or row.item_id is None:
        return None
    contact = None
    key = contact_key_of(row) if row.kind == ENQUIRY else None
    if key is not None:
        found = store.get_contact(key)
        contact = found if found is not None and found.queue_item_id == row.item_id else None
    return ItemView(row, store.get_outbox(row.item_id), contact)
