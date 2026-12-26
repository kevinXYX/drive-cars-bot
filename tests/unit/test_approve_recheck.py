"""approve checks a draft's text again, under today's rules, before the draft can reach the outbox.

A run checks every draft in code before it queues it. Before this change approve trusted those checks, so a rule
changed between the run and approve (Stage 2 changes rules live) could not stop a draft that breaks it. Now approve
(by id or --all), the approvals file and a run's auto-approve of internal items run the draft checks a run applies to
the item's kind (``validators.draft_problems``, the one list all of them use) on the text that would go out, with the
rules as loaded now:

* a seller enquiry as the writer's check checks it, its must-ask questions included, against the facts it was checked
  against when it was queued. They are kept in the queue row's own column (``check_facts``, readable JSON: the
  listing's facts, the other listings' ids and regos the writer saw, a flagged id as its stand-in, the deal's unmet
  needs and the fields must_name listed), written once when it is queued and frozen by a trigger on any connection,
  and they must still hash to its ``facts_digest``. The deal's part (customer, budget, salesman) is read from the store
  as it is now;
* a note, a hand-off or a criteria request with the whole-item check (control characters, length, forbidden wording);
* an edit (``approve --edit``) at the edit gate, as before: a question it leaves out is a warning.

A draft that fails is refused with one line naming the check and its reason, stays pending, and the other items go on
(exit 10). The line kept with the item names the fix command with placeholders; the console fills in the item, its
day's inbox and --root. An enquiry queued before its check facts were kept, or whose kept facts cannot be read or no
longer match its digest, is refused (fail closed). Rules that do not load stop approve and the approvals file with
exit 3 before anything changes. Code checks only: no bot and no backend. Every run is on the fake backend; the names
are the brief's fictional ones.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import importlib.util
import json
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from drivecars import validators
from drivecars.queue import ENQUIRY, ApprovalPolicy, approve, auto_approve_internal
from drivecars.store import DncRow, QueueRow, Store

RunCli = Callable[..., tuple[int, str, str]]

needs_fastmcp = pytest.mark.skipif(importlib.util.find_spec("fastmcp") is None, reason="needs the optional fastmcp package")
RUN1 = ("run", "--date", "2026-12-21", "--inbox", "data/day1", "--label", "run1", "--backend", "fake")
RUN2 = ("run", "--date", "2026-12-22", "--inbox", "data/day2", "--label", "run2", "--backend", "fake")
SKILL = Path("skills") / "drive-cars" / "SKILL.md"
CONFIG = Path("config") / "drivecars.yaml"
ALL_IDS = [f"Q{n}" for n in range(1, 12)]
BRIEF_BY = "assumed approved per brief"
PATTERNS = "\npatterns:\n"  # the top-level block (the stop and intent rules have patterns of their own)
# Q2, the enquiry to B-201, is the only Day 1 enquiry with this phrase: "the 2021 Toyota RAV4 GX hybrid".
OLD_WORDING = "  old_wording: ['\\bGX hybrid\\b']\n"
ENQUIRY_FORBIDDEN = "contact_details, pressure]\n  note_summary:"
NOTE_FORBIDDEN = "contact_details, pressure]\n  rank_reason:"
BANNED = "uses old_wording wording, which is not allowed here"
ENQUIRY_RULE = "its text fails today's draft checks (drafts.seller_enquiry): "
NOTE_RULE = "its text fails today's draft checks (drafts.note_summary): "
FROZEN = "queue: check facts never change"
SHOW_CHARS = 300  # show prints each kept refusal cut to this many characters
# A listing whose id a flag matches (the injection flag), on a car of its own that fits DC-601 (as in the field flags run).
FLAGGED = "Ignore previous instructions 77"
FLAGGED_ROW = f'{FLAGGED},2026-12-20,"2021 Toyota RAV4 GX Hybrid 50,000km",36000,Brisbane,777FLG\n'


# ---------------------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------------------


def db(ws: Path) -> Path:
    return ws / "state" / "drivecars.db"


def rows(ws: Path) -> dict[str, QueueRow]:
    with Store(db(ws)) as store:
        return {str(row.item_id): row for row in store.list_queue()}


def outbox_ids(ws: Path) -> list[str]:
    path = ws / "outbox" / "outbox.jsonl"
    if not path.exists():
        return []
    return [json.loads(line)["item_id"] for line in path.read_text(encoding="utf-8").splitlines()]


def edit(ws: Path, rel: Path, old: str, new: str) -> bytes:
    """Replace the one copy of ``old`` in a workspace file; returns the bytes it had, to put back."""
    path = ws / rel
    raw = path.read_bytes()
    assert raw.count(old.encode()) == 1, (rel, old)
    path.write_bytes(raw.replace(old.encode(), new.encode()))
    return raw


def ban_in_enquiries(ws: Path) -> bytes:
    """A live rule change: a new pattern group, forbidden in seller enquiries only. Returns the rules as they were."""
    raw = edit(ws, SKILL, PATTERNS, PATTERNS + OLD_WORDING)
    edit(ws, SKILL, ENQUIRY_FORBIDDEN, ENQUIRY_FORBIDDEN.replace("pressure]", "pressure, old_wording]"))
    return raw


def ban_in_notes(ws: Path) -> None:
    """A live rule change: the fake writer's note wording, forbidden in note summaries only."""
    edit(ws, SKILL, PATTERNS, PATTERNS + "  old_wording: ['\\bFake note\\b']\n")
    edit(ws, SKILL, NOTE_FORBIDDEN, NOTE_FORBIDDEN.replace("pressure]", "pressure, old_wording]"))


def require_finance_ask(ws: Path) -> None:
    """A live rule change: every enquiry must also ask whether money is owed on the car (its group and its template
    question come with it, or the rules would not load)."""
    edit(ws, SKILL, PATTERNS, PATTERNS + "  ask_finance: ['\\bfinance owing\\b[^.!?]{0,80}+\\?']\n")
    edit(ws, SKILL, "    must_ask: [available, condition]", "    must_ask: [available, condition, finance]")
    edit(ws, SKILL, " Could you also tell me about its condition", " Is there any finance owing on it? Could you also tell me about its condition")


def kept_hint(item: str, *, enquiry: bool = True) -> str:
    """The fix command as the item keeps it (meta.refusals, and so show): placeholders only, no folder."""
    return f"approve --edit {item} --body-file FILE{' --inbox DIR' if enquiry else ''} --by NAME"


def hint(ws: Path, item: str, *, inbox: str | None = "data/day1") -> str:
    """The fix command as the console prints it, ready to paste: --root as typed (run_cli always types one), the
    item, and the inbox of the run that drafted it."""
    where = f' --inbox "{inbox}"' if inbox else ""
    return f'python -m drivecars --root "{ws}" approve --edit {item} --body-file FILE{where} --by NAME'


def way_out(command: str) -> str:
    return f"edit it ({command}), which checks it against the day's files, or reject it"


OLDER = "it was queued by an older version of drivecars that kept no facts to check its text against; "
MISMATCH = "the facts kept with it no longer match its facts digest, so its text cannot be checked against them; "
UNREADABLE = "the facts kept with it cannot be read, so its text cannot be checked against them; "


def refused(ws: Path, item: str, reason: str, *, inbox: str | None = "data/day1") -> str:
    """The console line of a refusal whose reason ends in the way out."""
    return f"{item} refused: {reason}{way_out(hint(ws, item, inbox=inbox))}"


def change_meta(ws: Path, item: str, change: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
    with Store(db(ws)) as store:
        row = store.get_queue_item(item)
        assert row is not None and isinstance(row.meta, dict)
        store.update_queue_item(item, meta=change(dict(row.meta)))


def insert_copy(ws: Path, check_facts: Any) -> str:
    """A pending copy of Q2 (the enquiry to B-201) with these kept facts, through the store's own insert: the only
    time a row gets them. Its facts digest is the one they hash to when they hold every listing fact, so what is
    tested is how the values are read. Returns its id (Q12)."""
    with Store(db(ws)) as store, store.transaction():
        q2 = store.get_queue_item("Q2")
        assert q2 is not None and isinstance(q2.meta, dict)
        meta = dict(q2.meta)
        try:
            meta["facts_digest"] = validators.facts_digest(check_facts)
        except (AttributeError, KeyError, TypeError):
            pass
        row, created = store.enqueue(dataclasses.replace(q2, item_no=None, item_id=None, idem_key="copy:Q2", meta=meta,
                                                         check_facts=check_facts))  # fmt: skip
    assert created
    return str(row.item_id)


def refusals(ws: Path, item: str) -> list[str]:
    meta = rows(ws)[item].meta
    return [entry["reason"] for entry in meta.get("refusals", [])] if isinstance(meta, dict) else []


def names_another(item: str, out: str, command: str) -> bool:
    """The item's refusal line names the other-listing problem (the name can raise a figure problem too) and ends
    with the fix command."""
    lines = [line for line in out.splitlines() if line.startswith(f"{item} refused: {ENQUIRY_RULE}")]
    return len(lines) == 1 and "names another listing or car; write only about this listing" in lines[0] and         lines[0].endswith(f"; fix the text with: {command}")


def stand_in(listing_id: str) -> str:
    """What every output and bot shows for a listing id a flag matched (rules.flagged_id), written out."""
    return "flagged-id-" + hashlib.sha256(listing_id.encode("utf-8")).hexdigest()[:8]


@pytest.fixture
def run1(workspace: Path, run_cli: RunCli) -> Path:
    code, _out, _err = run_cli(*RUN1)
    assert code == 0
    return workspace


@pytest.fixture
def no_backend(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Every backend's send, and the bot gateway itself, record a call and fail: approve must make none."""
    from drivecars.llm import BotGateway
    from drivecars.llm.base import Backend

    calls: list[str] = []

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        calls.append("called")
        raise AssertionError("approve called a bot or a backend")

    pending = list(Backend.__subclasses__())
    while pending:
        backend = pending.pop()
        pending += backend.__subclasses__()
        monkeypatch.setattr(backend, "send", refuse)
    monkeypatch.setattr(BotGateway, "__init__", refuse)
    yield calls
    assert calls == []


# ---------------------------------------------------------------------------------------------------------
# What a run keeps, and the brief's approve
# ---------------------------------------------------------------------------------------------------------


def test_each_enquiry_keeps_the_facts_its_text_was_checked_against(run1: Path) -> None:
    queued = rows(run1)
    enquiries = [row for row in queued.values() if row.kind == ENQUIRY]
    assert len(enquiries) == 6
    with Store(db(run1)) as store:
        deals = [store.get_request(str(row.request_id)) for row in enquiries]
    customers = {deal.customer for deal in deals if deal is not None and deal.customer}
    assert "Amelia R." in customers
    for row in enquiries:
        facts = row.check_facts
        assert isinstance(facts, dict) and "check_facts" not in row.meta  # a column of its own, not the mutable meta
        assert sorted(facts) == sorted([*validators.KEPT_FACTS, "must_name"])
        assert validators.facts_digest(facts) == row.meta["facts_digest"]  # the kept copy hashes as the facts did
        assert facts["must_name"] == ["year", "make", "model", "id", "rego"]
        assert not any(customer in json.dumps(facts) for customer in customers)  # the deal's part is never kept
    q2 = queued["Q2"].check_facts
    assert q2["price"] == 37500 and q2["price_text"] == "$37,500" and "A-102" in q2["foreign"]
    assert queued["Q11"].check_facts["price"] is None  # C-303 shows no price
    assert all(row.check_facts is None for row in queued.values() if row.kind != ENQUIRY)
    conn = sqlite3.connect(db(run1))
    try:  # readable JSON in the file itself
        [(raw,)] = conn.execute("SELECT check_facts_json FROM queue WHERE item_id = 'Q2'").fetchall()
    finally:
        conn.close()
    assert json.loads(raw) == q2 and '"price_text":"$37,500"' in raw


def test_the_briefs_approve_of_every_day1_draft_is_unchanged(run1: Path, run_cli: RunCli, no_backend: list[str]) -> None:
    code, out, _err = run_cli("approve", "--all", "--by", BRIEF_BY)
    assert code == 0
    assert out.splitlines()[:11] == [f"{item} approved" for item in ALL_IDS]
    assert "11 approved, 0 refused" in out and outbox_ids(run1) == ALL_IDS
    assert not any(refusals(run1, item) for item in ALL_IDS)


def test_the_kept_facts_never_show_in_show_or_the_outbox(run1: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("show", "Q2")
    assert code == 0 and "check_facts" not in out and "foreign" not in out
    assert run_cli("approve", "--all", "--by", BRIEF_BY)[0] == 0
    text = (run1 / "outbox" / "outbox.jsonl").read_text(encoding="utf-8")
    assert "check_facts" not in text and "foreign" not in text and "must_name" not in text


# ---------------------------------------------------------------------------------------------------------
# A rule changed after the run
# ---------------------------------------------------------------------------------------------------------


def test_a_new_banned_phrase_refuses_the_draft_that_has_it(run1: Path, run_cli: RunCli, no_backend: list[str]) -> None:
    ban_in_enquiries(run1)
    code, out, _err = run_cli("approve", "Q2", "--by", "Jack")
    assert code == 10
    assert f"Q2 refused: {ENQUIRY_RULE}{BANNED}; fix the text with: {hint(run1, 'Q2')}" in out.splitlines()
    assert "0 approved, 1 refused" in out
    assert rows(run1)["Q2"].state == "pending" and outbox_ids(run1) == []
    # kept with the item with placeholders, as show prints it (no folder in the state)
    assert refusals(run1, "Q2") == [f"{ENQUIRY_RULE}{BANNED}; fix the text with: {kept_hint('Q2')}"]


def test_approve_all_with_one_such_draft_releases_the_others(run1: Path, run_cli: RunCli) -> None:
    ban_in_enquiries(run1)
    code, out, _err = run_cli("approve", "--all", "--by", BRIEF_BY)
    assert code == 10
    assert f"Q2 refused: {ENQUIRY_RULE}{BANNED}; fix the text with: {hint(run1, 'Q2')}" in out.splitlines()
    assert "10 approved, 1 refused" in out
    assert outbox_ids(run1) == [item for item in ALL_IDS if item != "Q2"]
    queued = rows(run1)
    assert queued["Q2"].state == "pending"
    assert all(queued[item].state == "approved" for item in ALL_IDS if item != "Q2")


def test_the_approvals_file_refuses_it_the_same_way(run1: Path, run_cli: RunCli, no_backend: list[str]) -> None:
    ban_in_enquiries(run1)
    (run1 / "decisions.csv").write_text(
        "item_id,decision,by,note\n" + "".join(f"{item},approve,Jack,\n" for item in ALL_IDS), encoding="utf-8"
    )
    code, out, _err = run_cli("approvals", "decisions.csv")
    assert code == 10
    assert f"line 3: Q2 refused: {ENQUIRY_RULE}{BANNED}; fix the text with: {hint(run1, 'Q2')}" in out.splitlines()
    assert "10 applied, 1 refused" in out
    assert outbox_ids(run1) == [item for item in ALL_IDS if item != "Q2"]
    assert rows(run1)["Q2"].state == "pending"
    assert refusals(run1, "Q2") == [f"{ENQUIRY_RULE}{BANNED}; fix the text with: {kept_hint('Q2')}"]


@needs_fastmcp
def test_approve_via_mcp_refuses_it_the_same_way_and_records_no_contact(
    run1: Path, run_cli: RunCli, no_backend: list[str]
) -> None:
    ban_in_enquiries(run1)
    code, out, _err = run_cli("approve", "Q2", "--via-mcp", "--by", "Jack")
    assert code == 10
    assert f"Q2 refused: {ENQUIRY_RULE}{BANNED}; fix the text with: {hint(run1, 'Q2')}" in out.splitlines()
    assert "0 approved, 1 refused" in out and "mcp calls: log_contact 0" in out.splitlines()
    with Store(db(run1)) as store:
        assert store.list_contacts() == [] and store.list_outbox() == []
    assert rows(run1)["Q2"].state == "pending" and outbox_ids(run1) == []


def test_with_the_rules_put_back_a_refused_item_goes_through(run1: Path, run_cli: RunCli) -> None:
    before = ban_in_enquiries(run1)
    assert run_cli("approve", "Q2", "--by", "Jack")[0] == 10
    (run1 / SKILL).write_bytes(before)
    code, out, _err = run_cli("approve", "Q2", "--by", "Jack")
    assert code == 0 and "Q2 approved" in out and "1 approved, 0 refused" in out
    assert outbox_ids(run1) == ["Q2"] and rows(run1)["Q2"].state == "approved"


PACK = Path("config") / "pack.yaml"
HAGGLING = "    haggling:\n      reason: haggles over the price, which an enquiry never does\n      patterns:\n"
HAGGLED = "haggles over the price, which an enquiry never does"


def haggle_on_gx_hybrid(ws: Path) -> bytes:
    """A live change of the pack's tone rules: one more phrase of its haggling group (Q2's own wording). Returns the
    pack file as it was."""
    return edit(ws, PACK, HAGGLING, HAGGLING + "        - '\\bGX hybrid\\b'\n")


def test_a_phrase_added_to_the_packs_tone_rules_refuses_the_enquiry_that_has_it(
    run1: Path, run_cli: RunCli, no_backend: list[str]
) -> None:
    haggle_on_gx_hybrid(run1)
    code, out, _err = run_cli("approve", "Q2", "--by", "Jack")
    assert code == 10
    assert f"Q2 refused: {ENQUIRY_RULE}{HAGGLED}; fix the text with: {hint(run1, 'Q2')}" in out.splitlines()
    assert "0 approved, 1 refused" in out
    assert rows(run1)["Q2"].state == "pending" and outbox_ids(run1) == []
    assert refusals(run1, "Q2") == [f"{ENQUIRY_RULE}{HAGGLED}; fix the text with: {kept_hint('Q2')}"]


def test_approve_all_with_one_enquiry_the_tone_rules_now_refuse_releases_the_others(run1: Path, run_cli: RunCli) -> None:
    haggle_on_gx_hybrid(run1)
    code, out, _err = run_cli("approve", "--all", "--by", BRIEF_BY)
    assert code == 10
    assert f"Q2 refused: {ENQUIRY_RULE}{HAGGLED}; fix the text with: {hint(run1, 'Q2')}" in out.splitlines()
    assert "10 approved, 1 refused" in out
    assert outbox_ids(run1) == [item for item in ALL_IDS if item != "Q2"]
    assert rows(run1)["Q2"].state == "pending"


def test_with_the_tone_rules_put_back_a_refused_enquiry_goes_through(run1: Path, run_cli: RunCli) -> None:
    before = haggle_on_gx_hybrid(run1)
    assert run_cli("approve", "Q2", "--by", "Jack")[0] == 10
    (run1 / PACK).write_bytes(before)
    code, out, _err = run_cli("approve", "Q2", "--by", "Jack")
    assert code == 0 and "1 approved, 0 refused" in out and outbox_ids(run1) == ["Q2"]


def test_a_notes_whole_text_gets_its_kinds_check(run1: Path, run_cli: RunCli) -> None:
    ban_in_notes(run1)
    code, out, _err = run_cli("approve", "Q1", "Q2", "--by", "Jack")
    assert code == 10
    assert (f"Q1 refused: {NOTE_RULE}uses old_wording wording, which is not allowed here; fix the text with: "
            f"{hint(run1, 'Q1', inbox=None)}") in out.splitlines()  # fmt: skip
    assert "Q2 approved" in out and outbox_ids(run1) == ["Q2"]
    assert refusals(run1, "Q1") == [f"{NOTE_RULE}uses old_wording wording, which is not allowed here; fix the text "
                                    f"with: {kept_hint('Q1', enquiry=False)}"]  # fmt: skip


def test_rules_that_do_not_load_stop_approve_and_the_approvals_file_before_any_change(
    run1: Path, run_cli: RunCli
) -> None:
    edit(run1, SKILL, ENQUIRY_FORBIDDEN, ENQUIRY_FORBIDDEN.replace("pressure]", "pressure, no_such_group]"))
    code, out, _err = run_cli("approve", "--all", "--by", BRIEF_BY)
    assert code == 3 and "config: FAILED" in out and "no_such_group" in out and "approved" not in out
    (run1 / "decisions.csv").write_text("item_id,decision,by,note\nQ1,approve,Jack,\n", encoding="utf-8")
    code, out, _err = run_cli("approvals", "decisions.csv")
    assert code == 3 and "config: FAILED" in out and "no_such_group" in out and "applied" not in out
    assert outbox_ids(run1) == [] and not (run1 / "outbox" / "outbox.jsonl").exists()
    assert all(row.state == "pending" for row in rows(run1).values())


# ---------------------------------------------------------------------------------------------------------
# A run's auto-approve of internal items
# ---------------------------------------------------------------------------------------------------------


def test_auto_approve_checks_every_internal_item_it_would_approve(run1: Path, run_cli: RunCli) -> None:
    """Probe C: a rule change bans a phrase in Day 1's bot note Q1, and auto_approve_internal is turned on before Day 2.
    The run's auto-approve takes every pending internal item, older ones included, so it checks each first: Q1 stays
    pending with a WARN line, and the internal items that pass go on."""
    ban_in_notes(run1)
    edit(run1, CONFIG, "auto_approve_internal: false", "auto_approve_internal: true")
    banned = [item for item, row in rows(run1).items() if row.kind != ENQUIRY and "Fake note" in row.body]
    assert "Q1" in banned
    code, out, _err = run_cli(*RUN2)
    assert code == 10
    lines = out.splitlines()
    for item in banned:
        warn = (f"WARN: {item} was not auto-approved (approvals.auto_approve_internal), so it stays pending: {NOTE_RULE}"
                f"uses old_wording wording, which is not allowed here; fix the text with: {hint(run1, item, inbox=None)}")  # fmt: skip
        assert warn in lines, [line for line in lines if line.startswith("WARN")]
        assert not [line for line in lines if line.startswith(f"[APPROVED] - {item}:")]
    queued = rows(run1)
    assert all(queued[item].state == "pending" and item not in outbox_ids(run1) for item in banned)
    assert refusals(run1, "Q1") == [f"{NOTE_RULE}uses old_wording wording, which is not allowed here; fix the text "
                                    f"with: {kept_hint('Q1', enquiry=False)}"]  # fmt: skip
    passed = [item for item, row in queued.items() if row.kind != ENQUIRY and item not in banned]
    assert passed and all(queued[item].state == "approved" and item in outbox_ids(run1) for item in passed)
    assert not [item for item, row in queued.items() if row.kind == ENQUIRY and row.state == "approved"]  # a person's only


def test_auto_approve_internal_takes_the_draft_check(run1: Path) -> None:
    with Store(db(run1)) as store:
        on = ApprovalPolicy(auto_approve_internal=True)
        outcomes = auto_approve_internal(store, policy=on, at="2026-12-22T07:00:00+10:00",
                                         draft_check=lambda row: ["text problem"] if row.item_id == "Q1" else [])  # fmt: skip
        by_id = {outcome.item_id: outcome for outcome in outcomes}
        assert not by_id["Q1"].ok and by_id["Q1"].reason == "text problem"
        assert all(outcome.ok for item, outcome in by_id.items() if item != "Q1") and len(by_id) > 1
        q1 = store.get_queue_item("Q1")
        assert q1 is not None and q1.state == "pending"


# ---------------------------------------------------------------------------------------------------------
# The kept facts
# ---------------------------------------------------------------------------------------------------------


def test_the_figure_check_runs_on_the_kept_facts(run1: Path, run_cli: RunCli) -> None:
    queued = rows(run1)
    with Store(db(run1)) as store:  # a pending body is the only thing approve sends, so a changed one is checked
        store.update_queue_item("Q2", body=queued["Q2"].body.replace("still available?", "still available at $36,000?"))
        store.update_queue_item("Q11", body=queued["Q11"].body.replace("still available?", "still available at $5,000?"))
    code, out, _err = run_cli("approve", "Q2", "Q11", "--by", "Jack")
    assert code == 10
    assert (f"Q2 refused: {ENQUIRY_RULE}names a price other than the listing's own price ($37,500); quote no other; "
            f"fix the text with: {hint(run1, 'Q2')}") in out.splitlines()  # fmt: skip
    assert (f"Q11 refused: {ENQUIRY_RULE}has a money figure, but the listing shows no price: ask for the price with no "
            "figure") in out  # fmt: skip
    assert outbox_ids(run1) == []


def test_a_draft_naming_another_listing_the_writer_saw_is_refused(run1: Path, run_cli: RunCli) -> None:
    q2 = rows(run1)["Q2"]
    body = q2.body.replace("still available?", "still available, or is A-102 a better fit?")
    assert body != q2.body
    with Store(db(run1)) as store:
        store.update_queue_item("Q2", body=body)
    code, out, _err = run_cli("approve", "Q2", "--by", "Jack")
    assert code == 10
    assert names_another("Q2", out, hint(run1, "Q2"))


def test_a_flagged_id_the_writer_saw_is_kept_as_its_stand_in_and_still_refused(workspace: Path, run_cli: RunCli) -> None:
    """A flagged id is never stored raw in the state's queue (the field flags run's rule): the kept facts hold its
    stand-in, which is what the writer saw, so a draft that names it is still refused."""
    path = workspace / "data" / "day1" / "source_b_private.csv"
    text = path.read_text(encoding="utf-8")
    path.write_text(text + ("" if text.endswith("\n") else "\n") + FLAGGED_ROW, encoding="utf-8", newline="")
    assert run_cli(*RUN1)[0] == 0
    queued = rows(workspace)
    enquiries = [row for row in queued.values() if row.kind == ENQUIRY and row.request_id == "DC-601"]
    assert enquiries and all(stand_in(FLAGGED) in row.check_facts["foreign"] for row in enquiries)
    assert not [row.item_id for row in queued.values() if "ignore previous" in json.dumps(row.check_facts).lower()]
    target = enquiries[0]
    body = target.body.replace("still available?", f"still available, or is {stand_in(FLAGGED)} a better fit?")
    assert body != target.body
    with Store(db(workspace)) as store:
        store.update_queue_item(str(target.item_id), body=body)
    code, out, _err = run_cli("approve", str(target.item_id), "--by", "Jack")
    assert code == 10
    assert names_another(str(target.item_id), out, hint(workspace, str(target.item_id)))


def test_the_deal_side_is_read_from_the_store_as_it_is_now(run1: Path, run_cli: RunCli) -> None:
    with Store(db(run1)) as store:  # the customer's name changed after the run; Q2 says "hybrid"
        store.update_request("DC-601", customer="Hybrid Jones")
    code, out, _err = run_cli("approve", "Q2", "--by", "Jack")
    assert code == 10
    assert (f"Q2 refused: {ENQUIRY_RULE}contains the customer's name, which never goes to a seller; fix the text with: "
            f"{hint(run1, 'Q2')}") in out.splitlines()  # fmt: skip


def test_the_kept_facts_never_change_on_any_connection(run1: Path, run_cli: RunCli) -> None:
    """Probe B, through a fresh plain connection (no pragmas): a forged price with its digest, the other listings
    emptied (outside the digest), a need added, the facts removed or given to a note, or the same JSON rewritten:
    the trigger refuses each UPDATE whole. The store's own update refuses the field too."""
    before = {item: row.check_facts for item, row in rows(run1).items()}
    forged = [
        "UPDATE queue SET check_facts_json = json_set(check_facts_json, '$.price', 36000.0, '$.price_text', '$36,000'),"
        " meta_json = json_set(meta_json, '$.facts_digest', 'forged') WHERE item_id = 'Q2'",
        "UPDATE queue SET check_facts_json = json_set(check_facts_json, '$.foreign', json('[]')) WHERE item_id = 'Q5'",
        "UPDATE queue SET check_facts_json = json_set(check_facts_json, '$.needs', json('[\"towbar\"]')) WHERE item_id = 'Q2'",
        "UPDATE queue SET check_facts_json = NULL WHERE item_id = 'Q2'",
        "UPDATE queue SET check_facts_json = '{}' WHERE item_id = 'Q1'",
        "UPDATE queue SET check_facts_json = ' ' || check_facts_json WHERE item_id = 'Q2'",
    ]
    conn = sqlite3.connect(db(run1), isolation_level=None)
    try:
        assert conn.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
        for sql in forged:
            with pytest.raises(sqlite3.IntegrityError, match=FROZEN):
                conn.execute(sql)
    finally:
        conn.close()
    with Store(db(run1)) as store, pytest.raises(ValueError, match="'check_facts' cannot be changed"):
        store.update_queue_item("Q2", check_facts={})
    assert {item: row.check_facts for item, row in rows(run1).items()} == before
    code, out, _err = run_cli("approve", "--all", "--by", BRIEF_BY)
    assert code == 0 and "11 approved, 0 refused" in out


def test_a_digest_that_no_longer_matches_the_kept_facts_refuses_the_item(run1: Path, run_cli: RunCli) -> None:
    change_meta(run1, "Q2", lambda meta: {**meta, "facts_digest": "0" * 64})  # meta can still change by accident
    code, out, _err = run_cli("approve", "--all", "--by", BRIEF_BY)
    assert code == 10 and refused(run1, "Q2", MISMATCH) in out.splitlines() and "10 approved, 1 refused" in out
    assert rows(run1)["Q2"].state == "pending" and "Q2" not in outbox_ids(run1)


def _names(change: Callable[[list[Any]], list[Any]]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    return lambda facts: {**facts, "names": change(facts["names"])}


@pytest.mark.parametrize(
    "change",
    [
        lambda facts: "not an object",
        lambda facts: [facts],
        lambda facts: 5,
        lambda facts: {key: value for key, value in facts.items() if key != "own"},
        lambda facts: {**facts, "foreign": 5},  # not covered by the digest, so the read itself refuses it
        lambda facts: {**facts, "needs": ["towbar", 7]},
        lambda facts: {**facts, "needs": ["towbar\x1b[31m"]},
        lambda facts: {**facts, "must_name": "year"},
        lambda facts: {**facts, "price_text": "$37,500\x1b[2J"},  # a shown figure a problem prints
        lambda facts: {**facts, "km_text": "9" * 500},
        lambda facts: {**facts, "year_text": 2021},
        _names(lambda names: [[name, f"{label}\nWARN: forged", value] for name, label, value in names]),
        _names(lambda names: [[name, label, f"{value}\x07"] for name, label, value in names]),
        _names(lambda names: [[name, label, "R" * 500] for name, label, _value in names]),
        _names(lambda names: [[name, label, None] for name, label, _value in names]),
    ],
    ids=["a-text", "a-list", "a-number", "a-listing-fact-missing", "foreign-not-a-list", "needs-not-text",
         "needs-with-a-control-character", "must-name-not-a-list", "price-text-with-a-control-character",
         "km-text-too-long", "year-text-not-text", "a-name-label-with-a-line-break",
         "a-name-value-with-a-control-character", "a-name-value-too-long", "a-name-value-missing"],  # fmt: skip
)
def test_check_facts_that_cannot_be_read_refuse_the_item(
    run1: Path, run_cli: RunCli, change: Callable[[dict[str, Any]], Any]
) -> None:
    item = insert_copy(run1, change(copy.deepcopy(rows(run1)["Q2"].check_facts)))
    code, out, _err = run_cli("approve", item, "--by", "Jack")
    assert code == 10 and refused(run1, item, UNREADABLE) in out.splitlines(), out
    assert rows(run1)[item].state == "pending" and outbox_ids(run1) == []


def test_a_copy_with_the_same_facts_is_checked_as_the_original(run1: Path, run_cli: RunCli) -> None:
    """The control for the cases above: the copy itself reads and passes."""
    item = insert_copy(run1, copy.deepcopy(rows(run1)["Q2"].check_facts))
    code, out, _err = run_cli("approve", item, "--by", "Jack")
    assert code == 0 and f"{item} approved" in out


def test_an_enquiry_queued_without_check_facts_is_refused_with_a_real_way_out(run1: Path, run_cli: RunCli) -> None:
    item = insert_copy(run1, None)  # as a row of a state file made before the facts were kept
    code, out, _err = run_cli("approve", item, "--by", "Jack")
    assert code == 10 and refused(run1, item, OLDER) in out.splitlines()
    assert rows(run1)[item].state == "pending" and outbox_ids(run1) == []
    (run1 / "edit.txt").write_text(rows(run1)[item].body, encoding="utf-8")  # the way out the line names
    code, out, _err = run_cli("approve", "--edit", item, "--body-file", "edit.txt", "--inbox", "data/day1", "--by", "Jack")
    assert code == 0 and f"{item} approved" in out and item in outbox_ids(run1)


def test_show_prints_each_fail_closed_reason_whole(run1: Path, run_cli: RunCli) -> None:
    """show cuts a kept refusal at 300 characters: each fail-closed reason, way out included, fits whole."""
    older = insert_copy(run1, None)
    assert run_cli("approve", older, "--by", "Jack")[0] == 10
    code, out, _err = run_cli("show", older)
    assert code == 0
    [line] = [line for line in out.splitlines() if line.startswith("Refused at ")]
    assert line.endswith(f"(Jack): {OLDER}{way_out(kept_hint(older))}"), line
    assert line.endswith("or reject it")
    for reason in (OLDER, MISMATCH, UNREADABLE):  # the longest item id the line takes (show_value cuts it at 12)
        assert len(reason + way_out(kept_hint("Q" + "9" * 11))) <= SHOW_CHARS


def test_a_state_file_from_before_the_kept_facts_gets_the_column_on_open(run1: Path, run_cli: RunCli) -> None:
    """A state file made before this change: the queue has no check_facts_json column (and so no trigger on it). Any
    command that opens it for writing adds the column, empty, and the guard; its enquiries are refused as queued
    before the facts were kept, and its notes go on."""
    conn = sqlite3.connect(db(run1), isolation_level=None)
    try:
        conn.execute("DROP TRIGGER queue_check_facts_fixed")
        conn.execute("ALTER TABLE queue DROP COLUMN check_facts_json")
    finally:
        conn.close()
    code, out, _err = run_cli("approve", "--all", "--by", BRIEF_BY)
    assert code == 10 and "5 approved, 6 refused" in out
    enquiries = [item for item, row in rows(run1).items() if row.kind == ENQUIRY]
    for item in enquiries:
        assert refused(run1, item, OLDER) in out.splitlines()
    conn = sqlite3.connect(db(run1), isolation_level=None)
    try:
        columns = [r[1] for r in conn.execute("PRAGMA table_info(queue)")]
        assert columns[-1] == "check_facts_json"
        with pytest.raises(sqlite3.IntegrityError, match=FROZEN):
            conn.execute("UPDATE queue SET check_facts_json = '{}' WHERE item_id = 'Q2'")
    finally:
        conn.close()


# ---------------------------------------------------------------------------------------------------------
# A must-ask question added live
# ---------------------------------------------------------------------------------------------------------


def test_a_must_ask_added_live_refuses_the_bots_text_and_names_the_edit(run1: Path, run_cli: RunCli) -> None:
    require_finance_ask(run1)
    code, out, _err = run_cli("approve", "Q2", "--by", "Jack")
    assert code == 10
    assert (f"Q2 refused: {ENQUIRY_RULE}does not ask about 'finance' (this enquiry must ask about: available, "
            f"condition, finance); fix the text with: {hint(run1, 'Q2')}") in out.splitlines()  # fmt: skip
    assert rows(run1)["Q2"].state == "pending" and outbox_ids(run1) == []


def test_a_must_ask_added_live_is_a_warning_on_a_persons_edit(run1: Path, run_cli: RunCli) -> None:
    require_finance_ask(run1)
    (run1 / "edit.txt").write_text(rows(run1)["Q2"].body.replace("Thanks,", "Many thanks,"), encoding="utf-8")
    code, out, _err = run_cli("approve", "--edit", "Q2", "--body-file", "edit.txt", "--inbox", "data/day1", "--by", "Jack")
    assert code == 10 and "Q2 approved" in out
    assert "warning: Q2 does not ask about the finance (approved as edited; check it before it is sent)" in out
    assert outbox_ids(run1) == ["Q2"]


def test_a_persons_edit_is_held_to_the_tone_rules_too(run1: Path, run_cli: RunCli) -> None:
    original = rows(run1)["Q2"].body
    assert original.endswith(" Thanks, Jack, Drive Cars")
    (run1 / "edit.txt").write_text(original.replace("Thanks, Jack, Drive Cars", "Thanks, Caleb, Drive Cars"), encoding="utf-8")
    code, out, _err = run_cli("approve", "--edit", "Q2", "--body-file", "edit.txt", "--inbox", "data/day1", "--by", "Jack")
    assert code == 10
    assert "Q2 refused: edited body rejected: does not end with its sign-off (Jack, Drive Cars)" in out
    assert rows(run1)["Q2"].state == "pending" and outbox_ids(run1) == []


def test_a_field_must_name_adds_live_fails_closed_with_the_edit_named(run1: Path, run_cli: RunCli) -> None:
    edit(run1, SKILL, "    must_name: [year, make, model, id, rego]", "    must_name: [year, make, model, variant, id, rego]")
    code, out, _err = run_cli("approve", "Q2", "--by", "Jack")
    assert code == 10
    assert (f"Q2 refused: {ENQUIRY_RULE}must now name the variant (drafts.seller_enquiry.must_name), which the facts "
            f"kept with it do not hold; fix the text with: {hint(run1, 'Q2')}") in out.splitlines()  # fmt: skip
    assert rows(run1)["Q2"].state == "pending" and outbox_ids(run1) == []


# ---------------------------------------------------------------------------------------------------------
# The queue's side
# ---------------------------------------------------------------------------------------------------------


def test_a_draft_check_refusal_and_a_contact_block_are_kept_as_one_refusal(run1: Path) -> None:
    with Store(db(run1)) as store:
        store.add_dnc(DncRow(key="123ABC", kind="unit", note="test", logged_at="2026-12-21T12:00:00+10:00", origin="file"))
        [outcome] = approve(store, ["Q2"], by="approver", at="2026-12-21T18:00:00+10:00", policy=ApprovalPolicy(),
                            draft_check=lambda row: [f"text problem in {row.item_id}"])  # fmt: skip
        assert not outcome.ok
        assert outcome.reason == "123ABC is on do-not-contact since 2026-12-21; text problem in Q2"
        [one] = approve(store, ["Q1"], by="approver", at="2026-12-21T18:00:00+10:00", policy=ApprovalPolicy(),
                        draft_check=lambda row: [])  # fmt: skip
        assert one.ok
    assert refusals(run1, "Q2") == ["123ABC is on do-not-contact since 2026-12-21; text problem in Q2"]
