"""The core speaks the pack's words.

Quokka Keys, the rehearsal pack, is a rental finder. Everything a person or a bot reads that names the business's
things must come from its pack: the property, the agent, the tenant request, "leased". This test runs both
rehearsal days (plus the commands a person types between them) on the fake backend and scans every output for the
words of the first business, Drive Cars: car, cars, vehicle, km, rego, dealer, seller and deal. A word that sits
inside a data value (a listing's own text, such as "1 car" in a changes row) is data and is left out of the scan.

What may stay (nothing else):

* the data values (above) and the pack's free text: a line of its bot prompts (bots/*.md) or of its skill's prose (the
  part of SKILL.md outside the fenced rules block) that holds a word is the pack author's own writing, and a bot's
  system text repeats it as it is. A config file or the rules block is not free text: an engine id in it (a key the
  config schema names) is shown through a label where the engine has one, and is otherwise listed in ``ALLOWED``;
* the exact keys, values and lines of ``ALLOWED`` below, each with the reason no person reads it, and the bot sees a key
  name there, not wording. Everything a person or a bot reads (decision lines, reports, queue files, notes, the console,
  the dashboard, the MCP tools, bot documents) names an engine id through the pack's label (``labels`` in pack.yaml, and
  ``vocabulary.sold`` for the status of a gone item) instead.

What is scanned, on the rehearsal days and on a copy where a day-2 event closes a request before its reply arrives (the
closing case): the run files (reports, queue, notify, hand-offs, decisions), alerts, the outbox, the activity stream,
the response cache, every queue row, the console text of every command (--help included), the dashboard snapshot and
page, and every bot input (system text, user message and answer schema, recorded at the fake backend's send).
"""

from __future__ import annotations

import csv
import json
import re
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree

import pytest

from drivecars.config import RULES_FENCE, engine_id_tables, label_ids, load_config
from drivecars.dashboard.snapshot import Snapshotter
from drivecars.words import Words

if TYPE_CHECKING:
    from conftest import PackWorkspaceFactory, Workspace

REPO_ROOT = Path(__file__).resolve().parents[2]

# The first business's words, in any case (plurals too: a "deals" is as wrong as a "deal"). A word is whole when no
# letter or digit touches it, so "_" and "-" end a word: seller_enquiry, deals_searched, closed_deal and rego_conflict
# are hits. "sold" is the first business's status word (the rehearsal pack says "leased").
FIRST_BUSINESS = re.compile(r"(?<![A-Za-z0-9])(?:cars?|vehicles?|km|rego|dealers?|sellers?|deals?|sold)(?![A-Za-z0-9])", re.I)
CONTEXT = 40  # characters shown each side of a hit


@dataclass(frozen=True)
class Allowed:
    """A machine-read key or value that keeps the engine's id: where it is read (a regex over the output's name), the exact
    text, and why no person or bot reads it. ``in_rules``: allowed only inside the skill's fenced rules block (the
    ```yaml drivecars-rules block a bot's system text repeats), never in the rest of the text."""

    where: str
    text: str
    reason: str
    in_rules: bool = False


# The skill's rules block inside a text, as config.py reads it from SKILL.md: the opening fence, the block, the closing one.
RULES_BLOCK = re.compile(r"(^```yaml[ \t]+" + re.escape(RULES_FENCE) + r"[ \t]*\n)(.*?)(^```[ \t]*$)", re.M | re.S)


ALLOWED: tuple[Allowed, ...] = (
    Allowed(r"file outbox/outbox\.jsonl", r'"kind":"seller_enquiry"',
            "the outbox is the sending tool's feed: its kind is the engine's stable id, and `outbox` prints it as a label"),
    Allowed(r"file runs/run_log\.jsonl", r'"(?:deals_searched|deals_held|deals_failed|queued_seller_enquiry)":',
            "run_log.jsonl keeps the engine's count ids as keys for tools; status, report.md and the dashboard print labels"),
    Allowed(r"queue Q\d+", r'"kind": "seller_enquiry"',
            "the queue row as the state store keeps it: the id is the stored key, and every command prints it as a label"),
    Allowed(r"queue Q\d+", r'"deal_closed"',
            "the queue row as the state store keeps it: its attention flags are stored as ids, and every command prints a label"),
    # The facts a queued enquiry's text was checked against (check_facts), kept for approve's check of it: their keys
    # are the engine's field names of validators.DraftFacts, read by code only. Nothing prints the kept facts.
    Allowed(r"queue Q\d+", r'"km_text": ',
            "a key of the facts kept with a queued enquiry for approve's check (check_facts), which only code reads"),
    Allowed(r"bot input \d+ \w+ system", r"(?m)^\s*seller_enquiry:",
            "a key of drafts: and of templates: that the config schema names; the bot sees a key name, not wording",
            in_rules=True),
    Allowed(r"bot input \d+ \w+ system", r"\baction: mark_sold_and_withdraw\b",
            "the action a reply intent must name in the rules block; the bot sees a key name, not wording", in_rules=True),
    Allowed(r"bot input \d+ \w+ system", r"\bstatus: sold\b",
            "the status a check must name in the rules block (the config schema's value); the bot sees a key name, not wording",
            in_rules=True),
    Allowed(r"bot input \d+ \w+ system", r"'\\bbest \(deal\|offer\|price\)\\b'",
            "a phrase the pack's own pressure check looks for in a reply: the pack author's English, not the engine's word"),
)


def data_values(root: Path) -> list[str]:
    """Every cell, field and string of the pack's data files that holds one of the words: data, not core wording."""
    found: set[str] = set()

    def keep(value: Any) -> None:
        if isinstance(value, str) and FIRST_BUSINESS.search(value):
            found.add(value.strip())

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        else:
            keep(node)

    for path in sorted((root / "data").rglob("*")):
        if path.suffix == ".csv":
            with path.open(encoding="utf-8-sig", newline="") as handle:
                for row in csv.reader(handle):
                    for cell in row:
                        keep(cell)
        elif path.suffix == ".json":
            walk(json.loads(path.read_text(encoding="utf-8")))
        elif path.suffix == ".xlsx":
            with zipfile.ZipFile(path) as book:
                for name in book.namelist():
                    if name.startswith("xl/") and name.endswith(".xml"):
                        for node in ElementTree.fromstring(book.read(name)).iter():
                            keep(node.text)
    return sorted(found, key=len, reverse=True)


def pack_lines(root: Path) -> frozenset[str]:
    """The lines of the pack's free text that hold one of the words, whitespace collapsed: the prose of its bot prompts
    (bots/*.md) and of its skill outside the fenced rules block. A bot's system text repeats them as they are. The
    config files and the rules block are not free text, so a line of them is never left out of the scan."""
    found: set[str] = set()
    for pattern in ("bots/*.md", "skills/*/SKILL.md"):
        for path in sorted(root.glob(pattern)):
            in_rules = False
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.startswith("```"):
                    in_rules = not in_rules and RULES_FENCE in line
                    continue
                if not in_rules and FIRST_BUSINESS.search(line):
                    found.add(" ".join(line.split()))
    return frozenset(found)


def hits(text: str, data: list[str], own: frozenset[str] = frozenset(), *, where: str = "") -> list[str]:
    """The first-business words in ``text`` outside the data values, the pack's own lines and the allowed machine keys,
    each with a little of its line."""
    for allowed in ALLOWED:
        if not re.fullmatch(allowed.where, where):
            continue
        if allowed.in_rules:  # inside the rules block only: the same key in the bot's prose is still a hit
            text = RULES_BLOCK.sub(lambda m, a=allowed: m.group(1) + re.sub(a.text, " ", m.group(2)) + m.group(3), text)
        else:
            text = re.sub(allowed.text, " ", text)
    if own:
        text = "\n".join(line for line in text.split("\n") if " ".join(line.split()) not in own)
    for value in data:
        text = re.sub(re.escape(value), " ", text, flags=re.I)
    return [
        text[max(0, m.start() - CONTEXT) : m.end() + CONTEXT].replace("\n", " ")
        for m in FIRST_BUSINESS.finditer(text)
    ]


@dataclass(slots=True)
class Rehearsal:
    ws: Workspace
    outputs: dict[str, str]  # where it was read -> the text
    data: list[str]
    own: frozenset[str]  # the pack's own lines that hold a word

    def found(self) -> dict[str, list[str]]:
        scanned = {
            where: hits(text, self.data, self.own if where.endswith(" system") else frozenset(), where=where)
            for where, text in self.outputs.items()
        }
        return {where: found for where, found in scanned.items() if found}


def _help_commands() -> Iterator[tuple[str, ...]]:
    yield ("--help",)
    for name in (
        "run", "queue", "show", "approve", "reject", "approvals", "outbox", "status", "doctor", "config", "sources",
        "reset", "bots", "dashboard", "eval",
    ):
        yield (name, "--help")
    for action in ("add", "set", "list", "show", "test", "remove"):
        yield ("bots", action, "--help")
    for action in ("add", "check"):
        yield ("sources", action, "--help")


@pytest.fixture(scope="module")
def rehearsal(pack_workspace_factory: PackWorkspaceFactory) -> Rehearsal:
    ws = pack_workspace_factory("rehearsal")
    run1 = ws.cli("run", "--date", "2026-12-21", "--inbox", "data/day1", "--label", "run1", "--backend", "fake")
    assert run1.code == 0, run1.text
    for command in (("queue",), ("show", "Q1"), ("show", "Q2"), ("status",)):
        assert ws.cli(*command).code == 0
    approved = ws.cli("approve", "--all", "--by", "Casey Approver")
    assert approved.code == 0, approved.text
    run2 = ws.cli("run", "--date", "2026-12-22", "--inbox", "data/day2", "--label", "run2", "--backend", "fake")
    assert run2.code == 0, run2.text
    for item in ws.queue():
        assert ws.cli("show", item.item_id).code == 0
    for command in (("queue", "--all"), ("outbox",), ("status",), ("doctor",), ("bots", "list")):
        assert ws.cli(*command).code == 0, command
    dry = ws.cli("run", "--date", "2026-12-22", "--inbox", "data/day2", "--label", "dry", "--backend", "fake", "--dry-run")
    assert dry.code in (0, 10), dry.text
    ws.cli("sources", "check", "--inbox", "data/day2")
    for bot in ("matcher", "writer", "triage", "tone_check"):
        ws.cli("bots", "show", bot)
        ws.cli("bots", "test", bot, "--backend", "fake")
    inbox = ws.inbox_without("day2", "agency_sheet.xlsx", "run3_without_sheet")
    missing = ws.cli("run", "--date", "2026-12-22", "--inbox", inbox, "--label", "run3", "--backend", "fake")
    assert missing.code == 2, missing.text
    for argv in _help_commands():
        ws.cli(*argv)
    return _scan(ws)


def _scan(ws: Workspace) -> Rehearsal:
    """Everything a person or a bot read in this workspace, ready to scan."""
    root = ws.root
    outputs: dict[str, str] = {f"file {rel}": text for rel, text in ws.output_files().items()}
    for row in ws.queue():
        outputs[f"queue {row.item_id}"] = json.dumps(asdict(row), default=str)
    for number, result in enumerate(ws.results):
        outputs[f"console {number}: {' '.join(result.argv[2:6])}"] = result.text
    snapshot = Snapshotter(root, load_config(root)).snapshot()
    outputs["dashboard snapshot"] = json.dumps(snapshot, default=str)
    for name in ("index.html", "app.js"):
        outputs[f"dashboard page {name}"] = (REPO_ROOT / "drivecars" / "dashboard" / name).read_text(encoding="utf-8")
    for number, call in enumerate(ws.bot_inputs):
        outputs[f"bot input {number} {call.bot} system"] = call.system
        outputs[f"bot input {number} {call.bot} user"] = call.user
        outputs[f"bot input {number} {call.bot} schema"] = call.schema
    return Rehearsal(ws, outputs, data_values(root), pack_lines(root))


# The closing case: the rehearsal's day 2 plus one more event, which closes TR-102 (it moves the request out of the
# stage the search runs on) before the day's reply about it is read. The hand-off for that reply carries the
# engine's "request closed" attention flag, which the first-business ids never reached in the two rehearsal days.
CLOSING_EVENT = "EV-10,2026-12-22T08:00+10:00,Tenant,TR-102,Searching,Lost,Sam T.,Marcus,Newtown or Marrickville,3,2,1100,,yes,2027-02-01,Wants a courtyard."


@pytest.fixture(scope="module")
def closing(pack_workspace_factory: PackWorkspaceFactory) -> Rehearsal:
    ws = pack_workspace_factory("rehearsal")
    events = ws.root / "data" / "day2" / "tenant_events.csv"
    text = events.read_text(encoding="utf-8")
    events.write_text(text + ("" if text.endswith("\n") else "\n") + CLOSING_EVENT + "\n", encoding="utf-8", newline="")
    run1 = ws.cli("run", "--date", "2026-12-21", "--inbox", "data/day1", "--label", "run1", "--backend", "fake")
    assert run1.code == 0, run1.text
    assert ws.cli("approve", "--all", "--by", "Casey Approver").code == 0
    run2 = ws.cli("run", "--date", "2026-12-22", "--inbox", "data/day2", "--label", "run2", "--backend", "fake")
    assert run2.code == 0, run2.text
    for command in (("queue",), ("queue", "--all"), ("outbox",), ("status",), ("doctor",)):
        assert ws.cli(*command).code == 0, command
    for item in ws.queue():
        assert ws.cli("show", item.item_id).code == 0
    for argv in _help_commands():
        ws.cli(*argv)
    return _scan(ws)


def test_the_scan_reads_every_kind_of_output(rehearsal: Rehearsal) -> None:
    """A scan that read nothing would pass: check that each kind of output is in it."""
    wheres = list(rehearsal.outputs)
    for kind in (
        "file runs/", "file alerts/", "file outbox/outbox.jsonl", "file state/activity.jsonl", "queue Q1", "console 0",
        "dashboard snapshot", "dashboard page index.html", "dashboard page app.js",
    ):
        assert any(w.startswith(kind) for w in wheres), kind
    assert any(w.endswith("report.md") for w in wheres)
    assert any(w.endswith("handoffs.md") for w in wheres)
    assert any(w.endswith("decisions.log") for w in wheres)
    assert {call.bot for call in rehearsal.ws.bot_inputs} >= {"matcher", "writer", "triage"}
    assert any("--help" in w for w in wheres) and any("bots test" in w for w in wheres)
    schemas = [text for where, text in rehearsal.outputs.items() if where.endswith(" triage schema")]
    assert schemas and all("intents" in text for text in schemas)  # the answer schema is scanned too


def test_the_data_values_that_hold_a_first_business_word_are_found(rehearsal: Rehearsal) -> None:
    """The one data value that holds a word is the changes row "... 1 car ..."; it is left out, nothing else is."""
    assert any("1 car" in value for value in rehearsal.data), rehearsal.data
    assert len(rehearsal.data) <= 3, rehearsal.data


def test_no_output_or_bot_input_of_the_rehearsal_pack_names_the_first_business(rehearsal: Rehearsal) -> None:
    found = rehearsal.found()
    shown = "\n".join(f"{where}: {lines[:3]}" for where, lines in sorted(found.items()))
    assert found == {}, f"{len(found)} outputs name the first business:\n{shown}"


def test_the_scan_catches_a_word_outside_the_data_and_ignores_one_inside() -> None:
    assert len(hits("Seller of the car", [])) == 2  # one hit for each word
    assert hits("the seller", []) == ["the seller"]
    assert hits("KM 5 deals, vehicle; rego: x dealer.", []) != []
    assert hits("about the 1 car space", ["1 car space"]) == []
    assert hits("carpet, kilometre, cardinal, discard, dealership", []) == []  # a word inside a longer word is no hit


def test_the_scan_treats_an_underscore_or_a_hyphen_as_the_end_of_a_word() -> None:
    for text in ("seller_enquiry", "deals_searched", "mark_sold_and_withdraw", "rego_conflict", "closed_deal", "car-boot", "the SOLD line"):
        assert hits(text, []) != [], text


def test_the_scan_leaves_out_only_the_pack_own_lines_the_data_and_the_allowed_keys() -> None:
    own = frozenset({"status: sold # the engine's word"})
    assert hits("a\n  status:   sold   # the engine's word\nb", [], own) == []
    assert hits("a\n  status: sold elsewhere\nb", [], own) != []
    key = '{"kind":"seller_enquiry","item_id":"Q2"}'
    assert hits(key, [], where="file outbox/outbox.jsonl") == []
    assert hits(key, [], where="file runs/run1/report.md") != []  # an allowed key is allowed only where it is read by a tool
    assert hits('"kind":"seller_enquiry" and "kind":"seller_enquiry2" and the seller', [], where="file outbox/outbox.jsonl") != []


def test_the_rules_block_keys_are_allowed_only_inside_the_rules_block_of_a_bots_system_text() -> None:
    where = "bot input 3 writer system"
    block = (f"```yaml {RULES_FENCE}\ndrafts:\n  seller_enquiry: x\nintents:\n  gone: {{action: mark_sold_and_withdraw}}\n"
             "checks:\n  - status: sold\n```\n")  # fmt: skip
    assert hits("Write the note.\n\n" + block, [], where=where) == []  # the three keys, inside the block: allowed
    for line in ("  seller_enquiry: the draft", "Use action: mark_sold_and_withdraw here.", "Set status: sold now."):
        assert hits(f"Write the note.\n{line}\n\n" + block, [], where=where) != [], line  # the same text in the prose
        assert hits(block + f"\n{line}\n", [], where=where) != [], line  # ... and after the block
    assert hits("```yaml other\nstatus: sold\n```\n", [], where=where) != []  # another fenced block is not the rules block


def test_every_allowed_key_is_still_found_where_it_is_allowed(rehearsal: Rehearsal, closing: Rehearsal) -> None:
    """A stale entry would hide nothing today and a word tomorrow: each one must match an output it names."""
    outputs = {**rehearsal.outputs, **{f"closing {where}": text for where, text in closing.outputs.items()}}
    for allowed in ALLOWED:
        assert allowed.reason.strip()
        found = [w for w, text in outputs.items() if re.fullmatch(allowed.where, w.removeprefix("closing ")) and re.search(allowed.text, text)]
        assert found, f"{allowed.where}: {allowed.text} matches no output"


# -- what a person reads is the pack's word, and the engine's id stays an internal key ---------------------------------


def _output(rehearsal: Rehearsal, ending: str) -> str:
    return next(text for where, text in rehearsal.outputs.items() if where.endswith(ending))


def test_a_person_reads_the_packs_labels_and_not_the_engines_ids(rehearsal: Rehearsal) -> None:
    decisions = _output(rehearsal, "run2/decisions.log")
    assert "[LEASED] TR-105 reply P-109" in decisions  # the tag is the pack's word for a gone item, in capitals
    assert "actions: mark_leased_and_withdraw" in decisions and "leased;" in decisions
    assert "[TRIAGED] TR-105 reply P-109: leased; actions: mark_leased_and_withdraw" in decisions
    report = _output(rehearsal, "run2/report.md")
    assert "- requests_searched: " in report and "- requests_held: " in report and "- queued_agent_enquiry: " in report
    assert "## Q23 agent_enquiry (new in this run)" in _output(rehearsal, "run2/queue.md")
    queue = next(text for where, text in rehearsal.outputs.items() if where.startswith("console") and where.endswith("queue --all"))
    assert " agent_enquiry " in queue and "seller_enquiry" not in queue
    status = [text for where, text in rehearsal.outputs.items() if where.startswith("console") and "status" in where]
    assert status and all("requests_searched" in text and "queued_agent_enquiry" in text for text in status if "counts:" in text)
    assert "queued agent_enquiry" in _output(rehearsal, "state/activity.jsonl") or '"kind":"agent_enquiry"' in _output(
        rehearsal, "state/activity.jsonl"
    )  # fmt: skip


def test_the_dashboard_snapshot_shows_labels_for_kinds_and_counts(rehearsal: Rehearsal) -> None:
    snapshot = json.loads(rehearsal.outputs["dashboard snapshot"])
    kinds = {item["kind"] for item in snapshot["queue"]["pending"]}
    assert kinds and kinds <= {"agent_enquiry", "internal_note", "handoff", "criteria_request"}
    assert "agent_enquiry" in snapshot["queue"]["pending_by_kind"]
    final = snapshot["run"]["final"]
    assert "requests_searched" in final and "deals_searched" not in final


def test_approve_takes_a_kind_by_its_label_or_its_id_and_refuses_an_unknown_one(rehearsal: Rehearsal) -> None:
    ws = rehearsal.ws
    unknown = ws.cli("approve", "--all", "--kind", "bogus", "--by", "Casey Approver")
    assert unknown.code == 64
    assert "--kind bogus: not a kind of item; use one of internal_note, agent_enquiry, handoff, criteria_request" in unknown.text
    by_id = ws.cli("approve", "--all", "--kind", "seller_enquiry", "--by", "Casey Approver")
    assert by_id.code == 0 and "approved" in by_id.text
    by_label = ws.cli("approve", "--all", "--kind", "agent_enquiry", "--by", "Casey Approver")
    assert by_label.code == 0


def test_a_word_with_capitals_keeps_them_in_every_heading(pack_workspace_factory: PackWorkspaceFactory) -> None:
    """``"RFQ".capitalize()`` is "Rfq": a heading takes the word's first letter and leaves the rest alone."""
    ws = pack_workspace_factory("rehearsal")
    path = ws.root / "config" / "pack.yaml"
    text = path.read_text(encoding="utf-8")
    assert "  request: request " in text and "request_plural: requests" in text
    path.write_text(text.replace("  request: request ", "  request: RFQ ", 1).replace("request_plural: requests", "request_plural: RFQs", 1), encoding="utf-8")
    run = ws.cli("run", "--date", "2026-12-21", "--inbox", "data/day1", "--label", "run1", "--backend", "fake")
    assert run.code == 0, run.text
    shown = ws.cli("show", "Q2")
    assert shown.code == 0 and "RFQ: TR-101" in shown.text and "Rfq" not in shown.text
    queue_md = next(text for rel, text in ws.output_files().items() if rel.endswith("queue.md"))
    assert "- RFQ: TR-101" in queue_md and "Rfq" not in queue_md
    assert any("RFQs: " in line for line in run.text.splitlines())


# -- the closing case: an attention flag, and every other id a person reads, shows the pack's word --------------------


def test_no_output_or_bot_input_of_the_closing_case_names_the_first_business(closing: Rehearsal) -> None:
    found = closing.found()
    shown = "\n".join(f"{where}: {lines[:3]}" for where, lines in sorted(found.items()))
    assert found == {}, f"{len(found)} outputs of the closing case name the first business:\n{shown}"


def test_the_closing_case_really_closes_the_request_before_its_reply(closing: Rehearsal) -> None:
    """The scan above would pass on a case that never closes anything: check that the hand-off carries the flag."""
    handoffs = _output(closing, "run2/handoffs.md")
    assert "TR-102" in handoffs and "- Flags: request_closed" in handoffs
    assert "The request is closed (stage Lost): no new enquiry goes out for it." in handoffs
    queue = [text for where, text in closing.outputs.items() if where.startswith("console") and where.endswith("queue")]
    assert any("flags: request_closed" in text for text in queue), queue
    shown = [text for where, text in closing.outputs.items() if where.startswith("console") and " show Q" in where]
    assert any("request_closed" in text for text in shown)
    stored = [where for where, text in closing.outputs.items() if "deal_closed" in text]
    assert stored and all(where.startswith("queue Q") for where in stored), stored  # only the state store's own row keeps the id


def test_the_dashboard_shows_the_flag_as_the_packs_label(closing: Rehearsal) -> None:
    snapshot = json.loads(closing.outputs["dashboard snapshot"])
    flags = {flag for item in snapshot["queue"]["pending"] for flag in item["flags"]}
    assert "request_closed" in flags and "first_contact" in flags  # a flag with no label is shown as its id
    assert "deal_closed" not in flags


# -- every engine id a person or a bot can read is either free of the first business's words or has a label -----------

# The tables of ids hold what the engine itself names: rule ids, flag codes, attention flags, queue and draft kinds, count
# names, reply intents and actions, and statuses (the MCP tools show the flag codes and the status, the reports the rest).
# A pack's own ids (its checks, flags and intents) are its own words and are checked separately.


def _shown(words: Words, name: str) -> str:
    return words.label(name)


def test_every_engine_id_with_a_first_business_word_has_a_label_in_the_rehearsal_pack() -> None:
    loaded = load_config(REPO_ROOT / "packs" / "rehearsal")
    words = Words.from_pack(loaded.pack)
    needing = sorted({name for ids in engine_id_tables().values() for name in ids if FIRST_BUSINESS.search(name)})
    assert needing, "the tables hold no id with a first-business word: has the scan lost its input?"
    for table, ids in engine_id_tables().items():
        for name in ids:
            assert not FIRST_BUSINESS.search(_shown(words, name)), f"{table}: '{name}' is shown as '{_shown(words, name)}'"
    for name in needing:
        shown = _shown(words, name)
        assert shown != name, f"'{name}' has no label in the rehearsal pack"
        assert name == "sold" or name in loaded.pack.labels  # the status of a gone item is vocabulary.sold, the rest labels


def test_the_scan_of_the_ids_fails_for_a_pack_with_no_labels() -> None:
    bare = Words()  # the engine's defaults: every id shown as it is
    shown = [name for ids in engine_id_tables().values() for name in ids if FIRST_BUSINESS.search(bare.label(name))]
    assert {"seller_enquiry", "mark_sold_and_withdraw", "deals_searched", "rego_conflict", "deal_closed", "sold"} <= set(shown)


def test_the_engine_tables_name_every_attention_flag_a_hand_off_or_an_enquiry_carries() -> None:
    from drivecars import pipeline, queue

    flags = engine_id_tables()["attention flags"]
    for constant in (
        pipeline.FLAG_FALLBACK, pipeline.FLAG_UNSOLICITED, pipeline.FLAG_REQUEST_CLOSED, pipeline.FLAG_UNSURE,
        pipeline.FLAG_REVIEW, pipeline.FLAG_UNPRICED, pipeline.FLAG_FIRST_CONTACT, queue.STALE_DRAFT,
    ):  # fmt: skip
        assert constant in flags
    assert set(label_ids()) >= set(flags) and "sold" not in label_ids()


def test_the_rehearsal_packs_own_ids_hold_no_first_business_word() -> None:
    loaded = load_config(REPO_ROOT / "packs" / "rehearsal")
    rules = loaded.rules
    own = [
        *(check.id for check in rules.checks), *(flag.id for flag in rules.flags),
        *rules.replies.intents, *loaded.pack.item_fields, *loaded.pack.request_fields,
    ]  # fmt: skip
    assert own and not [name for name in own if FIRST_BUSINESS.search(name)], own


# -- a kind that is not one, and the word for a gone item ---------------------------------------------------------------


def test_a_bad_kind_exits_64_after_the_config_loads_and_writes_nothing(
    pack_workspace_factory: PackWorkspaceFactory, workspace_factory: Callable[[], Workspace]
) -> None:
    """``--kind`` is checked against the pack's labels, so it waits for the config; before any lock, store or file."""
    for ws, listed in (
        (pack_workspace_factory("rehearsal"), "internal_note, agent_enquiry, handoff, criteria_request"),
        (workspace_factory(), "internal_note, seller_enquiry, handoff, criteria_request"),
    ):
        before = ws.snapshot()
        bad = ws.cli("approve", "--all", "--kind", "bogus", "--by", "Casey Approver")
        assert bad.code == 64, bad.text
        assert f"--kind bogus: not a kind of item; use one of {listed}" in bad.text
        assert ws.snapshot() == before and not (ws.root / "state").exists()  # no lock file, state store or output
        broken = ws.root / "config" / "pack.yaml"
        broken.write_text(broken.read_text(encoding="utf-8") + "\nunknown_key: 1\n", encoding="utf-8")
        assert ws.cli("approve", "--all", "--kind", "bogus", "--by", "Casey Approver").code == 3  # the config comes first


def test_the_tag_of_a_gone_item_is_the_packs_word_in_capitals(pack_workspace_factory: PackWorkspaceFactory) -> None:
    ws = pack_workspace_factory("rehearsal")
    path = ws.root / "config" / "pack.yaml"
    text = path.read_text(encoding="utf-8")
    assert "  sold: leased " in text
    path.write_text(text.replace("  sold: leased ", "  sold: let out ", 1), encoding="utf-8")
    assert ws.cli("run", "--date", "2026-12-21", "--inbox", "data/day1", "--label", "run1", "--backend", "fake").code == 0
    assert ws.cli("approve", "--all", "--by", "Casey Approver").code == 0
    run2 = ws.cli("run", "--date", "2026-12-22", "--inbox", "data/day2", "--label", "run2", "--backend", "fake")
    assert run2.code == 0, run2.text
    decisions = next(text for rel, text in ws.output_files().items() if rel.endswith("run2/decisions.log"))
    assert "[LET OUT] TR-105 reply P-109" in decisions and "[LEASED]" not in decisions
    words = Snapshotter(ws.root, load_config(ws.root)).snapshot()["pack"]["words"]
    assert "sold" not in words and words["unit"] == "property"  # the page names no tag, so the snapshot carries no such word
