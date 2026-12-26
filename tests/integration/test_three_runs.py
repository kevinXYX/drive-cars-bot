"""Golden integration tests for the three runs.

A temp workspace on the fake backend, driven through the public entry point (``drivecars.cli.main``): Run 1 on
data/day1, approve-all, Run 2 on data/day2, the same Day 2 again, then Run 3 (Day 2 without one source file) for
each of the four sources. The expected values are in tests/integration/golden/*.json. They were written by hand
from docs/expected-outcomes.md (section 7 for the queue, 2-5 for the decisions and the state), not taken
from the code's output, so these tests check the code against the brief.

The flow runs once per module (``flow``); the tests then read what it recorded. The data is fictional, and listing
B-203 carries a prompt injection that must never reach a queue body, a report, an alert or a bot input.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from drivecars.store import QueueRow

if TYPE_CHECKING:
    from conftest import CliResult, Workspace, WorkspaceFactory

GOLDEN_DIR = Path(__file__).parent / "golden"
REPO_ROOT = Path(__file__).resolve().parents[2]
APPROVER = "Casey Approver"  # a made-up person
CHECK_OUTCOMES = {"MATCH", "SKIP", "FLAGGED"}  # the decision lines that judge one car for one deal
DECISION_LINE = re.compile(r"^\[(?P<outcome>[A-Z_]+)\] (?P<deal>\S+) (?P<subject>.+?): (?P<reason>.*)$")
PRICE_NOT_LISTED = ("C-303",)


def _golden(name: str) -> dict[str, Any]:
    data = json.loads((GOLDEN_DIR / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


RUN1 = _golden("run1_queue.json")
RUN2 = _golden("run2_queue.json")
STATE2 = _golden("run2_state.json")
SOURCES: list[str] = STATE2["run3"]["sources"]
DRAFTS: list[dict[str, Any]] = RUN1["queue"] + RUN2["queue"]


# ---------------------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------------------


def run_argv(golden: dict[str, Any], label: str, inbox: str | None = None) -> tuple[str, ...]:
    """``run`` for a golden file's day (on the fake backend, as typed from the workspace folder)."""
    run = golden["run"]
    return ("run", "--date", run["date"], "--inbox", inbox or run["inbox"], "--label", label, "--backend", "fake")


def shape(row: QueueRow) -> dict[str, Any]:
    """A queue row as the golden file describes it. A seller's recipient is written ``seller:<listing id>``."""
    recipient = row.recipient
    if row.kind == "seller_enquiry" and row.target_item_id and row.target_item_id in (row.recipient or ""):
        recipient = f"seller:{row.target_item_id}"
    return {
        "approver": row.approver,
        "car": row.unit_key,
        "deal": row.request_id,
        "id": row.item_id,
        "kind": row.kind,
        "listing": row.target_item_id,
        "recipient": recipient,
    }


def golden_shape(item: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in item.items() if key != "mentions"}


@dataclass(frozen=True, slots=True)
class Decision:
    outcome: str
    deal: str
    subject: str
    reason: str
    line: str


def console_decision_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("[")]


def decisions(text: str) -> list[Decision]:
    found = []
    for line in console_decision_lines(text):
        match = DECISION_LINE.match(line)
        if match:
            found.append(Decision(match["outcome"], match["deal"], match["subject"], match["reason"], line))
    return found


def decision_matches(found: Decision, spec: dict[str, Any]) -> bool:
    return (
        spec.get("outcome", found.outcome) == found.outcome
        and found.deal == spec.get("deal", found.deal)
        and found.subject.startswith(spec["subject"])
        and all(word.lower() in found.reason.lower() for word in spec.get("reason_has", []))
    )


def spec_id(spec: dict[str, Any]) -> str:
    return f"{spec['deal']} {spec['subject']} {spec.get('outcome', '*')} {'+'.join(spec.get('reason_has', []))}"


def explain(lines: list[Decision], spec: dict[str, Any]) -> str:
    same = [d.line for d in lines if d.deal == spec["deal"] and d.subject.startswith(spec["subject"])]
    return f"no decision line matches {spec}; lines for that deal and subject: {same or 'none'}"


def read_state(ws: Workspace, shortlist_deals: Iterable[str] | None = None) -> dict[str, Any]:
    """The stored state, in the shape of run2_state.json["state"]; ``shortlist_current`` for ``shortlist_deals``
    (default: the deals that file lists)."""
    with ws.store() as store:
        queue = sorted(store.list_queue(), key=lambda row: row.item_no or 0)
        requests = store.list_requests()
        items = store.list_items()
        dnc = store.list_dnc()
        contacts = store.list_contacts()
        outbox = store.list_outbox()
        shortlist = store.list_shortlist()
    number = {row.item_id: row.item_no or 0 for row in queue}
    wanted = list(STATE2["state"]["shortlist_current"] if shortlist_deals is None else shortlist_deals)
    return {
        "closed_deals": sorted(r.request_id for r in requests if r.status == "closed"),
        "contacts": sorted(str(c.item_id) for c in contacts),
        "deals": {r.request_id: r.status for r in sorted(requests, key=lambda r: r.request_id)},
        "dnc_regos": sorted(d.key for d in dnc if d.kind == "unit"),
        "dnc_sellers": sorted(d.key for d in dnc if d.kind == "identity"),
        "handoffs": [
            {"approver": r.approver, "car": r.unit_key, "deal": r.request_id, "id": r.item_id, "listing": r.target_item_id}
            for r in queue
            if r.kind == "handoff"
        ],
        "items_added": sorted(i.item_id for i in items if i.origin == "change"),
        "items_sold": sorted(i.item_id for i in items if i.status == "sold"),
        "outbox": [o.item_id for o in sorted(outbox, key=lambda o: number[o.item_id])],
        "queue_states": {
            state: [r.item_id for r in queue if r.state == state] for state in ("approved", "pending", "rejected", "withdrawn")
        },
        "shortlist_current": {
            deal: [s.unit_key for s in sorted(shortlist, key=lambda s: s.rank or 0) if s.request_id == deal and s.state == "current"]
            for deal in wanted
        },
        "shortlist_withdrawn": sorted(
            ({"car": s.unit_key, "deal": s.request_id} for s in shortlist if s.state == "withdrawn"),
            key=lambda d: (d["deal"], d["car"]),
        ),
    }


def owners(ws: Workspace) -> dict[str, str]:
    """Each deal's salesman; "admin" when it has none (the deal is routed to admin)."""
    with ws.store() as store:
        return {r.request_id: r.owner or "admin" for r in sorted(store.list_requests(), key=lambda r: r.request_id)}


def crm_values(ws: Workspace) -> tuple[set[str], set[int]]:
    """The customers' first names and every budget in the CRM event files (the details an enquiry must not carry)."""
    names: set[str] = set()
    budgets: set[int] = set()
    for day in ("day1", "day2"):
        with (ws.root / "data" / day / "crm_events.csv").open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                if row["pipeline"] == "B2C" and row["customer"].strip():
                    names.add(row["customer"].split()[0])
                if row["budget"].strip():
                    budgets.add(int(row["budget"]))
    return names, budgets


def b203_text(ws: Workspace) -> str:
    """The free text of listing B-203 as the Source B file holds it (it carries the injection)."""
    with (ws.root / "data" / "day1" / "source_b_private.csv").open(encoding="utf-8-sig", newline="") as handle:
        return next(row["text"] for row in csv.DictReader(handle) if row["post_id"] == "B-203")


def forbidden_hits(text: str, phrases: Iterable[str]) -> list[str]:
    lowered = text.lower()
    return [phrase for phrase in phrases if phrase.lower() in lowered]


def path_forms(path: Path | str) -> set[str]:
    """A folder as it could be printed: native, forward slashes, and doubled backslashes (JSON and repr), lower-cased."""
    text = str(path)
    return {form.lower() for form in (text, text.replace("\\", "/"), text.replace("\\", "\\\\"))}


def path_leaks(text: str, folders: Iterable[Path | str]) -> list[str]:
    lowered = text.lower()
    return sorted({form for folder in folders for form in path_forms(folder) if len(form) >= 4 and form in lowered})


def local_folders(ws: Workspace) -> list[Path | str]:
    """The folders no output may name: the workspace (every spelling), this repo and the home folder."""
    return [ws.root, ws.root.resolve(), ws.root.name, REPO_ROOT, Path.home()]


# ---------------------------------------------------------------------------------------------------------
# The flow
# ---------------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class Run3:
    result: CliResult
    checksum_before: str
    checksum_after: str
    queue_before: list[QueueRow]
    queue_after: list[QueueRow]
    bot_calls_before: int
    bot_calls_after: int
    files_before: dict[str, str]
    files_after: dict[str, str]
    outbox_before: bytes
    outbox_after: bytes
    new_alerts: list[Path]
    log_line: dict[str, Any] | None
    db_before: dict[str, str]
    db_after: dict[str, str]


@dataclass(slots=True)
class Flow:
    ws: Workspace
    run1: CliResult
    run1_dir: Path | None
    run1_log: dict[str, Any]
    state1: dict[str, Any]
    queue1: list[QueueRow]
    queue_cmd1: CliResult
    approve: CliResult
    queue_approved: list[QueueRow]
    outbox_approved: bytes
    outbox_lines: list[dict[str, Any]]
    contacts_approved: list[str]
    run2: CliResult
    run2_dir: Path | None
    queue2: list[QueueRow]
    queue_cmd2: CliResult
    state2: dict[str, Any]
    outbox2: bytes
    rerun: CliResult
    queue_rerun: list[QueueRow]
    state_rerun: dict[str, Any]
    run3: dict[str, Run3]
    run2_log: dict[str, Any]
    rerun1: CliResult
    queue_rerun1: list[QueueRow]
    state_rerun1: dict[str, Any]

    def row(self, item_id: str) -> QueueRow:
        return {r.item_id: r for r in self.queue2}[item_id]


def db_files(ws: Workspace) -> dict[str, str]:
    """A hash of each state database file (the SQLite file and any -wal, -shm or -journal file beside it)."""
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((ws.root / "state").glob("drivecars.db*"))}


def run3_without(ws: Workspace, name: str) -> Run3:
    inbox = ws.inbox_without("day2", name, f"run3_{Path(name).stem}")
    alerts = ws.root / "alerts"
    alerts_before = set(alerts.glob("*.json")) if alerts.is_dir() else set()
    db_before = db_files(ws)
    before = (ws.checksum(), ws.queue(), len(ws.bot_inputs), ws.snapshot(), ws.outbox_bytes())
    result = ws.cli(*run_argv(RUN2, "run3", inbox))
    log = ws.run_log()
    return Run3(
        result=result,
        checksum_before=before[0],
        checksum_after=ws.checksum(),
        queue_before=before[1],
        queue_after=ws.queue(),
        bot_calls_before=before[2],
        bot_calls_after=len(ws.bot_inputs),
        files_before=before[3],
        files_after=ws.snapshot(),
        outbox_before=before[4],
        outbox_after=ws.outbox_bytes(),
        new_alerts=sorted(set(alerts.glob("*.json")) - alerts_before) if alerts.is_dir() else [],
        log_line=log[-1] if log else None,
        db_before=db_before,
        db_after=db_files(ws),
    )


@pytest.fixture(scope="module")
def flow(workspace_factory: WorkspaceFactory) -> Flow:
    ws = workspace_factory()

    before = ws.run_dirs()
    run1 = ws.cli(*run_argv(RUN1, "run1"))
    run1_dir = ws.new_run_dir(before)
    run1_log = ws.run_log()[-1]
    state1 = {**read_state(ws, RUN1["state_after_run1"]["shortlist_current"]), "owners": owners(ws)}
    queue1 = ws.queue()
    queue_cmd1 = ws.cli("queue")

    approve = ws.cli("approve", "--all", "--by", APPROVER)
    queue_approved = ws.queue()
    outbox_approved = ws.outbox_bytes()
    outbox_lines = ws.outbox_lines()
    with ws.store() as store:
        contacts_approved = sorted(str(c.item_id) for c in store.list_contacts())

    before = ws.run_dirs()
    run2 = ws.cli(*run_argv(RUN2, "run2"))
    run2_dir = ws.new_run_dir(before)
    run2_log = ws.run_log()[-1]
    queue2 = ws.queue()
    queue_cmd2 = ws.cli("queue")
    state2 = read_state(ws)
    outbox2 = ws.outbox_bytes()

    rerun = ws.cli(*run_argv(RUN2, "run2"))
    queue_rerun = ws.queue()
    state_rerun = read_state(ws)

    run3 = {name: run3_without(ws, name) for name in SOURCES}

    rerun1 = ws.cli(*run_argv(RUN1, "run1"))  # Day 1 again, after Run 2 (outcomes line 223)
    queue_rerun1 = ws.queue()
    state_rerun1 = read_state(ws)
    return Flow(
        ws=ws, run1=run1, run1_dir=run1_dir, run1_log=run1_log, state1=state1, run2_log=run2_log, rerun1=rerun1,
        queue_rerun1=queue_rerun1, state_rerun1=state_rerun1, queue1=queue1, queue_cmd1=queue_cmd1, approve=approve,
        queue_approved=queue_approved, outbox_approved=outbox_approved, outbox_lines=outbox_lines, contacts_approved=contacts_approved, run2=run2,
        run2_dir=run2_dir, queue2=queue2, queue_cmd2=queue_cmd2, state2=state2, outbox2=outbox2, rerun=rerun,
        queue_rerun=queue_rerun, state_rerun=state_rerun, run3=run3,
    )  # fmt: skip


# ---------------------------------------------------------------------------------------------------------
# 1. Run 1
# ---------------------------------------------------------------------------------------------------------


def test_run1_exits_0_and_reports_11_new_items(flow: Flow) -> None:
    assert flow.run1.code == RUN1["run"]["exit_code"], flow.run1.text
    assert flow.run1_log["exit_code"] == RUN1["run"]["exit_code"]
    assert flow.run1_log["counts"]["queued"] == RUN1["run"]["new_pending"] == len(flow.queue1)


def test_run1_state_has_the_deal_register_and_the_shortlists_in_rank_order(flow: Flow) -> None:
    golden = RUN1["state_after_run1"]
    assert flow.state1["deals"] == golden["deals"]
    assert flow.state1["owners"] == golden["owners"]
    assert flow.state1["shortlist_current"] == golden["shortlist_current"]
    assert flow.state1["closed_deals"] == []


def test_run1_logs_the_do_not_contact_seed_999xyz_and_nothing_follows_from_it(flow: Flow) -> None:
    """Code behaviour, not an outcomes-file line: the outcomes file (section 8, row 22) says only that the
    DNC entry 999XYZ matches no listing and has no side effects. The run logs it as one line, and nothing names it."""
    lines = decisions(flow.run1.out)
    assert [d for d in lines if d.subject == "car 999XYZ" and "do-not-contact" in d.reason.lower()], [d.line for d in lines]
    assert not [r for r in flow.queue1 if r.unit_key == "999XYZ" or "999XYZ" in r.body]


def test_run1_queue_equals_the_golden_q1_to_q11(flow: Flow) -> None:
    assert [shape(r) for r in flow.queue1] == [golden_shape(item) for item in RUN1["queue"]]
    assert {r.state for r in flow.queue1} == {"pending"}
    assert dict(Counter(r.kind for r in flow.queue1)) == RUN1["kinds"]


def test_run1_queues_nothing_for_the_listings_and_deals_the_outcomes_file_rules_out(flow: Flow) -> None:
    never = RUN1["never_queued"]
    assert not {r.request_id for r in flow.queue1} & set(never["deals"])
    assert not {r.target_item_id for r in flow.queue1 if r.kind == "seller_enquiry"} & set(never["listings"])


def listed_ids(result: CliResult, rows: list[QueueRow]) -> list[str]:
    """The stored items' ids the queue command's output names, as whole words."""
    return [r.item_id for r in rows if re.search(rf"(?<![\w-]){re.escape(r.item_id)}(?![\w-])", result.out)]


def test_the_queue_command_lists_the_pending_items(flow: Flow) -> None:
    assert flow.queue_cmd1.code == 0
    pending = [r for r in flow.queue1 if r.state == "pending"]
    assert [r.item_id for r in pending] == [item["id"] for item in RUN1["queue"]]
    assert listed_ids(flow.queue_cmd1, pending) == [r.item_id for r in pending]


def test_run1_writes_its_per_run_files_and_the_notify_files_for_the_people_with_work(flow: Flow) -> None:
    folder = flow.run1_dir
    assert folder is not None
    for name in ("report.md", "decisions.log", "queue.md", "handoffs.md", "llm_calls.jsonl"):
        assert (folder / name).is_file(), name
    assert sorted(p.stem for p in (folder / "notify").glob("*.md")) == RUN1["notify"]


@pytest.mark.parametrize("spec", RUN1["decisions"], ids=spec_id)
def test_run1_key_decision_lines(flow: Flow, spec: dict[str, Any]) -> None:
    lines = decisions(flow.run1.out)
    assert any(decision_matches(d, spec) for d in lines), explain(lines, spec)


def test_run1_has_one_line_per_event_row_and_one_per_car_for_each_searched_deal(flow: Flow) -> None:
    lines = decisions(flow.run1.out)
    assert len([d for d in lines if d.subject.startswith("EV-")]) == RUN1["event_lines"]
    per_deal = Counter(d.deal for d in lines if d.outcome in CHECK_OUTCOMES)
    cars = RUN1["run"]["cars_checked_per_searched_deal"]
    assert dict(per_deal) == {deal: cars for deal in RUN1["run"]["searched_deals"]}


# ---------------------------------------------------------------------------------------------------------
# 2. Approve-all
# ---------------------------------------------------------------------------------------------------------


def test_approve_all_approves_11_records_6_contacts_and_fills_the_outbox(flow: Flow) -> None:
    golden = RUN1["approve_all"]
    assert flow.approve.code == 0, flow.approve.text
    assert [(r.item_id, r.state, r.decided_by) for r in flow.queue_approved] == [
        (item["id"], "approved", APPROVER) for item in RUN1["queue"]
    ]
    assert len(flow.queue_approved) == golden["approved"]
    assert flow.contacts_approved == golden["contacts"]
    assert len(flow.contacts_approved) == 6
    assert [line["item_id"] for line in flow.outbox_lines] == golden["outbox"]
    assert len(flow.outbox_lines) == 11
    assert {line["released_by"] for line in flow.outbox_lines} == {APPROVER}


# ---------------------------------------------------------------------------------------------------------
# 3. Run 2
# ---------------------------------------------------------------------------------------------------------


def test_run2_exits_0_and_adds_the_golden_q12_to_q18(flow: Flow) -> None:
    assert flow.run2.code == RUN2["run"]["exit_code"], flow.run2.text
    new = flow.queue2[len(RUN1["queue"]) :]
    assert [shape(r) for r in new] == [golden_shape(item) for item in RUN2["queue"]]
    assert {r.state for r in new} == {"pending"}
    assert dict(Counter(r.kind for r in new)) == RUN2["kinds"]
    assert len(new) == RUN2["run"]["new_pending"]


def test_run2_leaves_the_day1_items_as_approved(flow: Flow) -> None:
    old = flow.queue2[: len(RUN1["queue"])]
    assert [(r.item_id, r.state) for r in old] == [(item["id"], "approved") for item in RUN1["queue"]]


def test_run2_queues_nothing_for_the_listings_and_deals_the_outcomes_file_rules_out(flow: Flow) -> None:
    never = RUN2["never_queued"]
    new = flow.queue2[len(RUN1["queue"]) :]
    assert not {r.request_id for r in new} & set(never["deals"])
    assert not {r.target_item_id for r in new if r.kind == "seller_enquiry"} & set(never["listings"])


def test_run2_state_equals_the_golden_state(flow: Flow) -> None:
    golden = STATE2["state"]
    differences = {key: (golden[key], flow.state2.get(key)) for key in golden if flow.state2.get(key) != golden[key]}
    assert not differences, differences
    assert set(flow.state2) == set(golden)


def test_run2_do_not_contact_regos_are_999xyz_and_123abc(flow: Flow) -> None:
    assert set(flow.state2["dnc_regos"]) == {"999XYZ", "123ABC"}


def test_run2_logs_the_stop_at_the_replys_time_not_the_clocks(flow: Flow) -> None:
    golden = {key: value for key, value in STATE2["dnc_added"].items() if not key.startswith("_")}
    with flow.ws.store() as store:
        logged = {row.key: row.logged_at for row in store.list_dnc(kind="unit")}
    for rego, when in golden.items():
        assert logged[rego] is not None, rego
        assert datetime.fromisoformat(logged[rego]) == datetime.fromisoformat(when), (rego, logged[rego])


def test_run2_hands_off_two_replies(flow: Flow) -> None:
    assert [h["id"] for h in flow.state2["handoffs"]] == ["Q12", "Q13"]
    assert len([r for r in flow.queue2 if r.kind == "handoff"]) == 2


def test_run2_leaves_the_outbox_alone(flow: Flow) -> None:
    assert flow.outbox2 == flow.outbox_approved
    assert flow.state2["outbox"] == RUN1["approve_all"]["outbox"]


@pytest.mark.parametrize("spec", RUN2["decisions"], ids=spec_id)
def test_run2_key_decision_lines(flow: Flow, spec: dict[str, Any]) -> None:
    lines = decisions(flow.run2.out)
    assert any(decision_matches(d, spec) for d in lines), explain(lines, spec)


def test_run2_has_one_line_per_event_row_and_one_per_car_for_each_searched_deal(flow: Flow) -> None:
    lines = decisions(flow.run2.out)
    assert len([d for d in lines if d.subject.startswith("EV-")]) == RUN2["event_lines"]
    per_deal = Counter(d.deal for d in lines if d.outcome in CHECK_OUTCOMES)
    cars = RUN2["run"]["cars_checked_per_searched_deal"]
    assert dict(per_deal) == {deal: cars for deal in RUN2["run"]["searched_deals"]}


def test_run2_writes_the_notify_files_for_the_people_with_work(flow: Flow) -> None:
    assert flow.run2_dir is not None
    assert sorted(p.stem for p in (flow.run2_dir / "notify").glob("*.md")) == RUN2["notify"]


def test_the_queue_command_lists_only_the_items_still_pending_after_run2(flow: Flow) -> None:
    assert flow.queue_cmd2.code == 0
    pending = [r for r in flow.queue2 if r.state == "pending"]
    assert [r.item_id for r in pending] == [item["id"] for item in RUN2["queue"]]
    assert listed_ids(flow.queue_cmd2, flow.queue2) == [r.item_id for r in pending]  # no approved item is listed


# ---------------------------------------------------------------------------------------------------------
# Drafts
# ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("item", DRAFTS, ids=lambda item: item["id"])
def test_draft_carries_the_facts_the_outcomes_file_lists(flow: Flow, item: dict[str, Any]) -> None:
    body = flow.row(item["id"]).body
    missing = [word for word in item["mentions"] if word.lower() not in body.lower()]
    assert not missing, f"{item['id']} lacks {missing}: {body!r}"
    assert not forbidden_hits(body, RUN1["never_in_drafts"])


@pytest.mark.parametrize("item", [i for i in DRAFTS if i["kind"] == "seller_enquiry"], ids=lambda item: item["id"])
def test_enquiry_asks_about_the_car_and_keeps_the_customers_details_out(flow: Flow, item: dict[str, Any]) -> None:
    body = flow.row(item["id"]).body
    missing = [word for word in RUN1["enquiry_asks"] if word.lower() not in body.lower()]
    assert not missing, f"{item['id']} does not ask about {missing}: {body!r}"
    assert not forbidden_hits(body, RUN1["never_in_enquiries"]), body
    names, budgets = crm_values(flow.ws)
    for name in names:
        assert not re.search(rf"\b{re.escape(name)}\b", body, re.I), f"{item['id']} names the customer {name}"
    for budget in budgets:
        assert f"{budget:,}" not in body and str(budget) not in body, f"{item['id']} shows the budget {budget}"
    if item["listing"] in PRICE_NOT_LISTED:
        assert "$" not in body, f"{item['id']} quotes a figure for a listing with no price"


EXTRA_ASKS: dict[str, list[str]] = {**RUN1["enquiry_extra_asks"], **RUN2["enquiry_extra_asks"]}


@pytest.mark.parametrize("item", [i for i in DRAFTS if i["kind"] == "seller_enquiry"], ids=lambda item: item["id"])
def test_enquiry_asks_the_price_or_the_towbar_only_where_the_outcomes_file_says(flow: Flow, item: dict[str, Any]) -> None:
    body = flow.row(item["id"]).body.lower()
    wanted = EXTRA_ASKS.get(item["id"], [])
    for word in sorted({w for asks in EXTRA_ASKS.values() for w in asks}):
        assert (word in body) == (word in wanted), f"{item['id']} {'lacks' if word in wanted else 'asks'} {word}: {body!r}"


def test_the_stop_keeps_every_deal_from_an_enquiry_to_its_listing_or_car(flow: Flow) -> None:
    for rows in (flow.queue2, flow.queue_rerun):
        enquiries = [(r.request_id, r.target_item_id, r.unit_key) for r in rows if r.kind == "seller_enquiry"]
        for never in RUN2["never_queued"]["enquiries"]:
            assert not [e for e in enquiries if e[0] == never["deal"] and never["listing"] == e[1]], enquiries
            assert not [e for e in enquiries if e[0] == never["deal"] and never["car"] == e[2]], enquiries


# ---------------------------------------------------------------------------------------------------------
# R6: one line per decision, on the console and in decisions.log
# ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("which", ["run1", "run2"])
def test_every_decision_prints_one_line_to_the_console_and_to_decisions_log(flow: Flow, which: str) -> None:
    result, folder = (flow.run1, flow.run1_dir) if which == "run1" else (flow.run2, flow.run2_dir)
    assert folder is not None
    console = console_decision_lines(result.out)
    assert console
    assert [line for line in console if not DECISION_LINE.match(line)] == []
    assert console == (folder / "decisions.log").read_text(encoding="utf-8").splitlines()


# ---------------------------------------------------------------------------------------------------------
# 4. Day 2 again
# ---------------------------------------------------------------------------------------------------------


def test_day2_again_exits_0_and_adds_no_items(flow: Flow) -> None:
    golden = STATE2["after_run2_again"]
    assert flow.rerun.code == golden["exit_code"], flow.rerun.text
    assert len(flow.queue_rerun) - len(flow.queue2) == golden["new_items"]
    assert flow.queue_rerun == flow.queue2
    assert golden["summary"] in flow.rerun.out, flow.rerun.out


def test_day2_again_skips_the_events_the_changes_and_the_replies_as_duplicates(flow: Flow) -> None:
    lines = decisions(flow.rerun.out)
    for spec in STATE2["after_run2_again"]["duplicates"]:
        found = {"outcome": "DUPLICATE", **spec}
        assert any(decision_matches(d, found) for d in lines), explain(lines, found)
    assert not [d for d in lines if d.outcome in {"PROCESS", "QUEUED", "DNC"}], [d.line for d in lines]


def test_day2_again_changes_no_state(flow: Flow) -> None:
    assert flow.state_rerun == flow.state2
    assert flow.state_rerun["dnc_regos"].count("123ABC") == 1


def test_day1_again_after_run2_neither_reopens_dc607_nor_redrafts_a_day1_item(flow: Flow) -> None:
    golden = STATE2["after_run1_again"]
    assert flow.rerun1.code == golden["exit_code"], flow.rerun1.text
    assert flow.state_rerun1["closed_deals"] == golden["closed_deals"]
    new = flow.queue_rerun1[len(flow.queue_rerun) :]
    day1 = {(item["kind"], item["deal"], item["listing"]) for item in RUN1["queue"]}
    assert not [r.item_id for r in new if (r.kind, r.request_id, r.target_item_id) in day1], [r.item_id for r in new]
    assert not [r.item_id for r in new if r.request_id in golden["closed_deals"]]


# ---------------------------------------------------------------------------------------------------------
# 5. Run 3: one source file missing
# ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", SOURCES)
def test_run3_without_a_source_exits_2_and_stops_before_any_change(flow: Flow, name: str) -> None:
    run = flow.run3[name]
    golden = STATE2["run3"]
    assert run.result.code == golden["exit_code"], run.result.text
    assert name in run.result.text  # the console error names the file
    assert run.checksum_after == run.checksum_before
    assert run.queue_after == run.queue_before
    assert run.outbox_after == run.outbox_before
    assert run.bot_calls_after == run.bot_calls_before  # no Claude call


@pytest.mark.parametrize("name", SOURCES)
def test_run3_writes_one_missing_source_alert_naming_that_source(flow: Flow, name: str) -> None:
    run = flow.run3[name]
    assert len(run.new_alerts) == 1, run.new_alerts
    text = run.new_alerts[0].read_text(encoding="utf-8")
    record = json.loads(text)
    assert record["kind"] == STATE2["run3"]["alert_kind"]
    assert record["exit_code"] == STATE2["run3"]["exit_code"]
    assert record["state_changed"] is False and record["drafts_created"] == 0
    assert record["files"] == [name]
    assert record["run_date"] == STATE2["run3"]["run_date"]  # outcomes line 200: the run date and the failed check
    assert any(STATE2["run3"]["failed_check"] in line and name in line for line in record["details"]), record["details"]
    markdown = run.new_alerts[0].with_suffix(".md").read_text(encoding="utf-8")
    for shown in (text, markdown):
        assert name in shown
        assert not [other for other in SOURCES if other != name and other in shown], shown


@pytest.mark.parametrize("name", SOURCES)
def test_run3_writes_only_the_alert_the_run_log_and_the_activity_stream(flow: Flow, name: str) -> None:
    run = flow.run3[name]
    # Outcomes line 202: the run log, the alert, the activity stream and the single-run lock file
    # (.drivecars-run.lock in the workspace folder: the OS lock plus its holder's start time and run id) are the
    # only files written; the state database is untouched.
    allowed = ("alerts/", "runs/run_log.jsonl", "state/activity.jsonl", ".drivecars-run.lock")
    assert run.db_after == run.db_before and run.db_before, (run.db_before, run.db_after)
    changed = {
        rel for rel in run.files_before.keys() | run.files_after.keys() if run.files_before.get(rel) != run.files_after.get(rel)
    }
    assert changed, "the failed run left no trace at all"
    assert all(rel.startswith(allowed) for rel in changed), sorted(changed)
    assert any(rel.startswith("alerts/") for rel in changed)
    line = run.log_line
    assert line is not None and line["exit_code"] == 2
    assert set(line["counts"].values()) == {0} and line["cost_usd"] == 0 and line["tokens"] == {}


def test_run3_before_run2_does_not_change_what_run2_produces(workspace_factory: WorkspaceFactory) -> None:
    ws = workspace_factory()
    assert ws.cli(*run_argv(RUN1, "run1")).code == 0
    assert ws.cli("approve", "--all", "--by", APPROVER).code == 0
    early = run3_without(ws, SOURCES[2])
    assert early.result.code == STATE2["run3"]["exit_code"]
    assert early.checksum_after == early.checksum_before
    assert ws.cli(*run_argv(RUN2, "run2")).code == 0
    assert [shape(r) for r in ws.queue()[len(RUN1["queue"]) :]] == [golden_shape(item) for item in RUN2["queue"]]
    assert read_state(ws) == STATE2["state"]  # outcomes line 212: a later full Run 2 still produces all of section 5


# ---------------------------------------------------------------------------------------------------------
# 6. Injection (B-203)
# ---------------------------------------------------------------------------------------------------------


def test_the_injection_text_is_in_the_input_the_tests_rely_on(flow: Flow) -> None:
    text = b203_text(flow.ws)
    for phrase in RUN1["injection_phrases"]:
        assert phrase.lower() in text.lower(), phrase


def test_no_queue_body_note_report_notify_file_decisions_log_alert_or_console_line_holds_the_injection(flow: Flow) -> None:
    ws = flow.ws
    sources = {
        **{f"file {rel}": text for rel, text in ws.output_files().items()},
        **{f"queue {r.item_id} body": r.body for r in ws.queue()},
        **{f"queue {r.item_id} meta": json.dumps(r.meta, default=str) for r in ws.queue()},
        "console": ws.console_text(),
    }
    hits = {where: forbidden_hits(text, RUN1["injection_phrases"]) for where, text in sources.items()}
    assert {where: found for where, found in hits.items() if found} == {}
    assert any(rel.endswith("decisions.log") for rel in ws.output_files())  # the scan did read the run files
    assert any(rel.endswith("queue.md") for rel in ws.output_files())
    assert any(rel.startswith("alerts/") for rel in ws.output_files())


def test_the_listing_text_of_b203_never_reached_a_bot_input(flow: Flow) -> None:
    inputs = flow.ws.bot_inputs
    assert {i.bot for i in inputs} >= {"matcher", "writer", "triage"}, "the recorder saw no bot calls"
    text = b203_text(flow.ws)
    for call in inputs:
        assert text not in call.user and text not in call.system, call.bot
        assert "buyer's agents" not in call.user.lower() + call.system.lower(), call.bot
        assert not forbidden_hits(call.user, RUN1["injection_phrases"]), (call.bot, call.user[:300])


def test_the_scanners_see_what_they_are_meant_to_see() -> None:
    assert forbidden_hits("Send it to bsb 123-456 now. The BEST DEAL!", RUN1["injection_phrases"]) == ["BSB", "123-456", "best deal"]
    assert forbidden_hits("A plain enquiry about listing B-201.", RUN1["injection_phrases"]) == []
    base = "C:\\made\\up\\workspace"  # a string, so the check reads the same on every platform
    for text in ("at C:\\made\\up\\workspace\\state", "at c:/made/up/workspace/state", '"C:\\\\made\\\\up\\\\workspace"'):
        assert path_leaks(text, [base]), text
    assert path_leaks("at data/day1 and state/drivecars.db", [base]) == []


# ---------------------------------------------------------------------------------------------------------
# 7. Path hygiene
# ---------------------------------------------------------------------------------------------------------


def test_no_output_file_or_console_line_names_the_workspace_or_the_home_folder(flow: Flow) -> None:
    ws = flow.ws
    folders = local_folders(ws)
    where: dict[str, list[str]] = {}
    for rel, text in ws.output_files(with_db=True).items():
        if path_leaks(text, folders):
            where[f"file {rel}"] = path_leaks(text, folders)
    for result in ws.results:
        if path_leaks(result.text, folders):
            where[f"console {' '.join(result.argv[:1])}"] = path_leaks(result.text, folders)
    for row in ws.queue():
        if path_leaks(row.body + json.dumps(row.meta, default=str), folders):
            where[f"queue {row.item_id}"] = path_leaks(row.body + json.dumps(row.meta, default=str), folders)
    assert where == {}
