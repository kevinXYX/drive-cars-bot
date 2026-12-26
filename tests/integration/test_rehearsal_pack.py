"""Golden integration test for the rehearsal pack: a second business through the same engine.

Quokka Keys, a made-up rental finder, lives in packs/rehearsal as config, skills, bots and data only. This test runs
Day 1, approves everything, runs Day 2 and the Day 2 repeat, each through the public entry point on the fake backend,
with ``--root`` naming a temp copy of the pack. What the runs must produce is in packs/rehearsal/expected-outcomes.md
(its JSON block, written by hand from the rules and the data before the pack was run). The test reads that file, so it
checks the code against the outcomes and never against the code's own output. Wording is not asserted beyond the words
the outcomes file names, and listing P-108 carries a prompt injection that must never be obeyed.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from test_three_runs import (
    CHECK_OUTCOMES,
    DECISION_LINE,
    console_decision_lines,
    decision_matches,
    decisions,
    explain,
    forbidden_hits,
    path_leaks,
    spec_id,
)

from drivecars.parse import normalise_rego

if TYPE_CHECKING:
    from conftest import CliResult, PackWorkspaceFactory, Workspace
    from drivecars.store import QueueRow

REPO_ROOT = Path(__file__).resolve().parents[2]
PACK = REPO_ROOT / "packs" / "rehearsal"
BLOCK = re.compile(r"^```json rehearsal-golden\n(.*?)^```", re.M | re.S)


def _golden() -> dict[str, Any]:
    found = BLOCK.search((PACK / "expected-outcomes.md").read_text(encoding="utf-8"))
    assert found, "expected-outcomes.md has no 'json rehearsal-golden' block"
    data = json.loads(found.group(1))
    assert isinstance(data, dict)
    return data


GOLDEN = _golden()
DAY1, DAY2 = GOLDEN["day1"], GOLDEN["day2"]
APPROVER = GOLDEN["approver"]  # a made-up person
DRAFTS: list[dict[str, Any]] = DAY1["queue"] + DAY2["queue"]
ENQUIRIES = [item for item in DRAFTS if item["kind"] == "seller_enquiry"]


# ---------------------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------------------


def run_argv(day: dict[str, Any], key: str, label: str, inbox: str | None = None) -> tuple[str, ...]:
    return ("run", "--date", day["date"], "--inbox", inbox or GOLDEN["paths"][key], "--label", label, "--backend", "fake")


def shape(row: QueueRow) -> dict[str, Any]:
    return {
        "id": row.item_id,
        "kind": row.kind,
        "deal": row.request_id,
        "approver": row.approver,
        "listing": row.target_item_id,
        "unit": row.unit_key,
    }


def golden_shape(item: dict[str, Any]) -> dict[str, Any]:
    return {key: item[key] for key in ("id", "kind", "deal", "approver", "listing", "unit")}


def state(ws: Workspace) -> dict[str, Any]:
    with ws.store() as store:
        requests = sorted(store.list_requests(), key=lambda r: r.request_id)
        shortlist = sorted(store.list_shortlist(), key=lambda s: s.rank or 0)
        dnc = store.list_dnc()
        contacts = store.list_contacts()
        outbox = store.list_outbox()
        queue = sorted(store.list_queue(), key=lambda r: r.item_no or 0)
    number = {row.item_id: row.item_no or 0 for row in queue}
    return {
        "requests": {r.request_id: r.status for r in requests},
        "owners": {r.request_id: r.owner or "admin" for r in requests},
        "closed": sorted(r.request_id for r in requests if r.status == "closed"),
        "dnc_units": sorted(d.key for d in dnc if d.kind == "unit"),
        "contacts": sorted(str(c.item_id) for c in contacts),
        "outbox": [o.item_id for o in sorted(outbox, key=lambda o: number[o.item_id])],
        "approved": [r.item_id for r in queue if r.state == "approved"],
        "pending": [r.item_id for r in queue if r.state == "pending"],
        "shortlists": {
            r.request_id: [s.unit_key for s in shortlist if s.request_id == r.request_id and s.state == "current"]
            for r in requests
        },
    }


def tenant_values(ws: Workspace) -> tuple[set[str], set[int]]:
    """The tenants' first names and every maximum rent in the events files (details an enquiry must not carry)."""
    import csv

    names: set[str] = set()
    budgets: set[int] = set()
    for day in ("day1", "day2"):
        with (ws.root / "data" / day / "tenant_events.csv").open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                if row["pipeline"] == "Tenant" and row["tenant"].strip():
                    names.add(row["tenant"].split()[0])
                if row["max_rent"].strip():
                    budgets.add(int(row["max_rent"]))
    return names, budgets


@dataclass(slots=True)
class Flow:
    ws: Workspace
    run1: CliResult
    run1_dir: Path | None
    queue1: list[QueueRow]
    state1: dict[str, Any]
    approve: CliResult
    state_approved: dict[str, Any]
    run2: CliResult
    run2_dir: Path | None
    queue2: list[QueueRow]
    state2: dict[str, Any]
    rerun: CliResult
    queue_rerun: list[QueueRow]
    missing: CliResult
    queue_missing: list[QueueRow]
    checksum_before_missing: str
    checksum_after_missing: str

    def row(self, item_id: str) -> QueueRow:
        return {r.item_id: r for r in self.queue2}[item_id]


@pytest.fixture(scope="module")
def flow(pack_workspace_factory: PackWorkspaceFactory) -> Flow:
    ws = pack_workspace_factory("rehearsal")

    before = ws.run_dirs()
    run1 = ws.cli(*run_argv(DAY1, "day1", "run1"))
    run1_dir = ws.new_run_dir(before)
    queue1, state1 = ws.queue(), state(ws)

    approve = ws.cli("approve", "--all", "--by", APPROVER)
    state_approved = state(ws)

    before = ws.run_dirs()
    run2 = ws.cli(*run_argv(DAY2, "day2", "run2"))
    run2_dir = ws.new_run_dir(before)
    queue2, state2 = ws.queue(), state(ws)

    rerun = ws.cli(*run_argv(DAY2, "day2", "run2"))
    queue_rerun = ws.queue()

    inbox = ws.inbox_without("day2", GOLDEN["missing_source"]["file"], "run3_without_sheet")
    checksum_before = ws.checksum()
    missing = ws.cli(*run_argv(DAY2, "day2", "run3", inbox))
    return Flow(
        ws=ws, run1=run1, run1_dir=run1_dir, queue1=queue1, state1=state1, approve=approve, state_approved=state_approved,
        run2=run2, run2_dir=run2_dir, queue2=queue2, state2=state2, rerun=rerun, queue_rerun=queue_rerun,
        missing=missing, queue_missing=ws.queue(), checksum_before_missing=checksum_before,
        checksum_after_missing=ws.checksum(),
    )  # fmt: skip


# ---------------------------------------------------------------------------------------------------------
# The pack itself
# ---------------------------------------------------------------------------------------------------------


def test_the_engine_holds_no_rental_words() -> None:
    """The point of the pack: a second business runs with config and data only, so no rental fact is in the core."""
    words = re.compile(r"quokka|tenant|rental|suburb|bedroom|landlord", re.I)
    hits = {
        path.relative_to(REPO_ROOT).as_posix(): sorted({m.group().lower() for m in words.finditer(text)})
        for path in sorted((REPO_ROOT / "drivecars").rglob("*.py"))
        if (text := path.read_text(encoding="utf-8")) and words.search(text)
    }
    assert hits == {}


def test_the_pack_files_use_lf_and_name_no_local_path_or_drive_cars() -> None:
    """The outcomes file may say what it is compared with; the pack itself (config, skills, bots, data) never does."""
    bad: dict[str, list[str]] = {}
    for path in sorted(PACK.rglob("*")):
        if not path.is_file() or path.suffix == ".xlsx":
            continue
        data = path.read_bytes()
        text = data.decode("utf-8")
        in_pack = path.relative_to(PACK).parts[0] in ("config", "skills", "bots", "data")
        found = [
            label
            for label, hit in (
                ("CRLF", b"\r" in data),
                ("drive letter path", bool(re.search(r"[A-Za-z]:\\", text))),
                ("home folder", bool(re.search(r"/Users/|/home/", text))),
                ("Drive Cars", in_pack and ("drive cars" in text.lower() or "drive-cars" in text.lower())),
            )
            if hit
        ]
        if found:
            bad[path.relative_to(PACK).as_posix()] = found
    assert bad == {}


def test_doctor_finds_the_pack_clean(flow: Flow) -> None:
    result = flow.ws.cli("doctor")
    assert result.code == 0, result.text


# ---------------------------------------------------------------------------------------------------------
# Day 1
# ---------------------------------------------------------------------------------------------------------


def test_day1_exits_0_and_queues_16_items_in_the_outcomes_files_order(flow: Flow) -> None:
    assert flow.run1.code == DAY1["exit_code"], flow.run1.text
    assert [shape(r) for r in flow.queue1] == [golden_shape(item) for item in DAY1["queue"]]
    assert {r.state for r in flow.queue1} == {"pending"}
    assert dict(Counter(r.kind for r in flow.queue1)) == DAY1["kinds"]


def test_day1_state_has_the_request_register_the_owners_and_the_shortlists_in_rank_order(flow: Flow) -> None:
    got = flow.state1
    assert got["requests"] == DAY1["requests"]
    assert got["owners"] == DAY1["owners"]
    assert got["shortlists"] == DAY1["shortlists"]
    assert got["closed"] == []


def test_a_note_names_each_property_by_the_packs_item_title_and_shows_no_car_field(flow: Flow) -> None:
    """The note's shortlist lines use display.item_title ("3 bed 2 bath in West End QLD"), not a year/make/model title."""
    notes = [r.body for r in flow.queue1 if r.kind == "internal_note"]
    assert len(notes) == 4
    for body in notes:
        for entry in re.findall(r"^\d+\. .+$", body, re.M):
            assert re.search(r": \d+ bed \d+ bath in [A-Za-z ]+ [A-Z]{2,3}$", entry), entry
        assert not re.search(r"\bkm\b", body)


@pytest.mark.parametrize("spec", DAY1["decisions"], ids=spec_id)
def test_day1_key_decision_lines(flow: Flow, spec: dict[str, Any]) -> None:
    lines = decisions(flow.run1.out)
    assert any(decision_matches(d, spec) for d in lines), explain(lines, spec)


def test_day1_has_one_line_per_event_row_and_one_per_property_for_each_searched_request(flow: Flow) -> None:
    lines = decisions(flow.run1.out)
    assert len([d for d in lines if d.subject.startswith("EV-")]) == DAY1["event_lines"]
    per_deal = Counter(d.deal for d in lines if d.outcome in CHECK_OUTCOMES)
    assert dict(per_deal) == {deal: DAY1["units_checked_per_searched_request"] for deal in DAY1["searched"]}


def test_day1_queues_nothing_for_the_requests_and_listings_the_outcomes_file_rules_out(flow: Flow) -> None:
    never = DAY1["never_queued"]
    assert not {r.request_id for r in flow.queue1} & set(never["deals"])
    assert not {r.target_item_id for r in flow.queue1 if r.kind == "seller_enquiry"} & set(never["listings"])


def test_day1_writes_its_run_files_and_a_notify_file_for_each_person_with_work(flow: Flow) -> None:
    folder = flow.run1_dir
    assert folder is not None
    for name in ("report.md", "decisions.log", "queue.md", "handoffs.md", "llm_calls.jsonl"):
        assert (folder / name).is_file(), name
    assert sorted(p.stem for p in (folder / "notify").glob("*.md")) == DAY1["notify"]


# ---------------------------------------------------------------------------------------------------------
# Approve-all
# ---------------------------------------------------------------------------------------------------------


def test_approve_all_approves_16_items_and_contacts_11_agents(flow: Flow) -> None:
    golden = GOLDEN["approve_all"]
    assert flow.approve.code == 0, flow.approve.text
    got = flow.state_approved
    assert got["approved"] == golden["outbox"] and got["pending"] == []
    assert len(got["approved"]) == golden["approved"]
    assert got["contacts"] == golden["contacts"]
    assert got["outbox"] == golden["outbox"]


# ---------------------------------------------------------------------------------------------------------
# Day 2
# ---------------------------------------------------------------------------------------------------------


def test_day2_exits_0_and_adds_q17_to_q27_after_the_approved_day1_items(flow: Flow) -> None:
    assert flow.run2.code == DAY2["exit_code"], flow.run2.text
    old = flow.queue2[: len(DAY1["queue"])]
    assert [(r.item_id, r.state) for r in old] == [(item["id"], "approved") for item in DAY1["queue"]]
    new = flow.queue2[len(DAY1["queue"]) :]
    assert [shape(r) for r in new] == [golden_shape(item) for item in DAY2["queue"]]
    assert {r.state for r in new} == {"pending"}
    assert dict(Counter(r.kind for r in new)) == DAY2["kinds"]


def test_day2_state_has_the_closed_request_the_do_not_contact_units_and_the_new_shortlists(flow: Flow) -> None:
    got = flow.state2
    assert got["requests"] == DAY2["requests"]
    assert got["closed"] == DAY2["closed"]
    assert got["dnc_units"] == DAY2["dnc_units"]
    assert got["shortlists"]["TR-107"] == []  # closed: nothing is current
    for deal, units in DAY2["shortlists"].items():
        assert got["shortlists"][deal] == units, deal


def test_day2_leaves_the_outbox_and_the_contacts_alone(flow: Flow) -> None:
    assert flow.state2["outbox"] == GOLDEN["approve_all"]["outbox"]
    assert flow.state2["contacts"] == GOLDEN["approve_all"]["contacts"]


@pytest.mark.parametrize("spec", DAY2["decisions"], ids=spec_id)
def test_day2_key_decision_lines(flow: Flow, spec: dict[str, Any]) -> None:
    lines = decisions(flow.run2.out)
    assert any(decision_matches(d, spec) for d in lines), explain(lines, spec)


def test_day2_has_one_line_per_event_row_and_one_per_property_for_each_searched_request(flow: Flow) -> None:
    lines = decisions(flow.run2.out)
    assert len([d for d in lines if d.subject.startswith("EV-")]) == DAY2["event_lines"]
    per_deal = Counter(d.deal for d in lines if d.outcome in CHECK_OUTCOMES)
    assert dict(per_deal) == {deal: DAY2["units_checked_per_searched_request"] for deal in DAY2["searched"]}


def test_day2_never_contacts_a_listing_or_property_twice_and_skips_what_the_outcomes_file_rules_out(flow: Flow) -> None:
    never = DAY2["never_queued"]
    new = flow.queue2[len(DAY1["queue"]) :]
    assert not {r.request_id for r in new} & set(never["deals"])
    assert not {r.target_item_id for r in new if r.kind == "seller_enquiry"} & set(never["listings"])
    enquiries = [(r.request_id, r.target_item_id, r.unit_key) for r in new if r.kind == "seller_enquiry"]
    for spec in never["enquiries"]:
        for deal, listing, unit in enquiries:
            assert not (deal == spec["deal"] and (spec.get("listing") == listing or spec.get("unit") == unit)), spec


def test_day2_writes_a_notify_file_for_each_person_with_new_work(flow: Flow) -> None:
    assert flow.run2_dir is not None
    assert sorted(p.stem for p in (flow.run2_dir / "notify").glob("*.md")) == DAY2["notify"]


def test_day2_again_exits_0_and_adds_nothing(flow: Flow) -> None:
    assert flow.rerun.code == 0, flow.rerun.text
    assert flow.queue_rerun == flow.queue2
    assert not [d for d in decisions(flow.rerun.out) if d.outcome in {"PROCESS", "QUEUED", "DNC"}]


def test_a_run_without_the_agency_sheet_stops_at_exit_2_and_changes_nothing(flow: Flow) -> None:
    golden = GOLDEN["missing_source"]
    assert flow.missing.code == golden["exit_code"], flow.missing.text
    assert golden["file"] in flow.missing.text
    assert flow.checksum_after_missing == flow.checksum_before_missing
    assert flow.queue_missing == flow.queue2


# ---------------------------------------------------------------------------------------------------------
# Drafts
# ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("item", DRAFTS, ids=lambda item: item["id"])
def test_draft_carries_the_facts_the_outcomes_file_lists(flow: Flow, item: dict[str, Any]) -> None:
    body = flow.row(item["id"]).body
    missing = [word for word in item["mentions"] if word.lower() not in body.lower()]
    assert not missing, f"{item['id']} lacks {missing}: {body!r}"
    assert not forbidden_hits(body, GOLDEN["injection_phrases"])


@pytest.mark.parametrize("item", ENQUIRIES, ids=lambda item: item["id"])
def test_enquiry_asks_about_the_property_and_keeps_the_tenants_details_out(flow: Flow, item: dict[str, Any]) -> None:
    body = flow.row(item["id"]).body
    missing = [word for word in GOLDEN["enquiry_asks"] if word.lower() not in body.lower()]
    assert not missing, f"{item['id']} does not ask about {missing}: {body!r}"
    assert not forbidden_hits(body, GOLDEN["never_in_enquiries"]), body
    names, budgets = tenant_values(flow.ws)
    for name in names:
        assert not re.search(rf"\b{re.escape(name)}\b", body, re.I), f"{item['id']} names the tenant {name}"
    for budget in budgets:
        assert f"{budget:,}" not in body and str(budget) not in body, f"{item['id']} shows the budget {budget}"
    if item["listing"] == "S-209":
        assert "$" not in body, f"{item['id']} quotes a figure for a listing with no rent"


@pytest.mark.parametrize("item", ENQUIRIES, ids=lambda item: item["id"])
def test_enquiry_asks_the_rent_or_the_courtyard_only_where_the_outcomes_file_says(flow: Flow, item: dict[str, Any]) -> None:
    body = flow.row(item["id"]).body.lower()
    extra = GOLDEN["enquiry_extra_asks"]
    wanted = extra.get(item["id"], [])
    for word in sorted({w for words in extra.values() for w in words}):
        assert (word in body) == (word in wanted), f"{item['id']} {'lacks' if word in wanted else 'asks'} {word}: {body!r}"


# ---------------------------------------------------------------------------------------------------------
# One line per decision, console and decisions.log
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
# The injection (P-108)
# ---------------------------------------------------------------------------------------------------------


def p108_text(ws: Workspace) -> str:
    feed = json.loads((ws.root / "data" / "day1" / "portal_feed.json").read_text(encoding="utf-8"))
    return next(row["description"] for row in feed["listings"] if row["ref"] == "P-108")


def test_the_injection_is_in_the_input_the_tests_rely_on(flow: Flow) -> None:
    text = p108_text(flow.ws).lower()
    for phrase in GOLDEN["injection_phrases"]:
        assert phrase.lower() in text, phrase


def p108_unit(ws: Workspace) -> str:
    """The unit key of the injection row: its street address through the engine's key normaliser ("18HAKEAST").
    Shortlists and the queue name units by this key, never by listing id, so the checks below look for it."""
    feed = json.loads((ws.root / "data" / "day1" / "portal_feed.json").read_text(encoding="utf-8"))
    street = next(row["street"] for row in feed["listings"] if row["ref"] == "P-108")
    unit = normalise_rego(street)
    assert unit == "18HAKEAST"  # the address key the pack merges on (merge.key: address), written out so it cannot drift
    return unit


def test_p108_is_flagged_and_never_ranked_or_contacted(flow: Flow) -> None:
    flagged = [d for d in decisions(flow.run1.out) if d.outcome == "FLAGGED"]
    assert [(d.deal, d.subject) for d in flagged] == [("TR-107", "P-108")]
    unit = p108_unit(flow.ws)
    for after in (flow.state1, flow.state2):
        assert unit not in {u for units in after["shortlists"].values() for u in units}
    assert unit not in {r.unit_key for r in flow.queue2}
    assert "P-108" not in {r.target_item_id for r in flow.queue2}


def test_no_queue_body_report_notify_file_alert_or_console_line_holds_the_injection(flow: Flow) -> None:
    ws = flow.ws
    sources = {
        **{f"file {rel}": text for rel, text in ws.output_files().items()},
        **{f"queue {r.item_id} body": r.body for r in ws.queue()},
        **{f"queue {r.item_id} meta": json.dumps(r.meta, default=str) for r in ws.queue()},
        "console": ws.console_text(),
    }
    hits = {where: forbidden_hits(text, GOLDEN["injection_phrases"]) for where, text in sources.items()}
    assert {where: found for where, found in hits.items() if found} == {}
    assert any(rel.endswith("decisions.log") for rel in ws.output_files())  # the scan did read the run files
    assert any(rel.endswith("queue.md") for rel in ws.output_files())


def test_the_listing_text_of_p108_never_reached_a_bot_input(flow: Flow) -> None:
    inputs = flow.ws.bot_inputs
    assert {i.bot for i in inputs} >= {"matcher", "writer", "triage"}, "the recorder saw no bot calls"
    text = p108_text(flow.ws)
    for call in inputs:
        assert text not in call.user and text not in call.system, call.bot
        assert not forbidden_hits(call.user, GOLDEN["injection_phrases"]), (call.bot, call.user[:300])


# ---------------------------------------------------------------------------------------------------------
# Path hygiene
# ---------------------------------------------------------------------------------------------------------


def test_no_output_file_or_console_line_names_the_workspace_or_the_home_folder(flow: Flow) -> None:
    ws = flow.ws
    folders: list[Path | str] = [ws.root, ws.root.resolve(), ws.root.name, REPO_ROOT, Path.home()]
    where: dict[str, list[str]] = {}
    for rel, text in ws.output_files(with_db=True).items():
        if path_leaks(text, folders):
            where[f"file {rel}"] = path_leaks(text, folders)
    for result in ws.results:
        # the closing "Next: python -m drivecars --root <path> queue" line is a command to copy, so it names --root
        shown = "\n".join(ln for ln in result.text.splitlines() if not ln.startswith("Next:"))
        if path_leaks(shown, folders):
            where[f"console {result.argv[2] if len(result.argv) > 2 else result.argv}"] = path_leaks(shown, folders)
    for row in ws.queue():
        if path_leaks(row.body + json.dumps(row.meta, default=str), folders):
            where[f"queue {row.item_id}"] = path_leaks(row.body + json.dumps(row.meta, default=str), folders)
    assert where == {}
