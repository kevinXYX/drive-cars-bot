"""Listing ids people type in replies and change rows.

A typed id names a known listing when the two are the same after upper-casing and dropping every character that is not
a letter or digit (``inputs.resolve_listing_id``): a-102, A102 and " a 102 " all name A-102. One match is used as the
listing's own id from then on. No match, or two or more, is never guessed: the reply or row takes today's path for an
unknown listing, a WARN line names the typed id (it changes no exit code), and a stop that could name several listings
puts every one of their cars on do-not-contact.

Every run here is on the fake backend in the ``workspace`` fixture. The names are the fictional pack's.
"""

from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from drivecars import pipeline
from drivecars.inputs import listing_id_index, resolve_listing_id
from drivecars.queue import ALL, ApprovalPolicy, approve
from drivecars.store import QueueRow, Store

D1, D2 = "2026-12-21", "2026-12-22"
STOP_ROW = "{id},2026-12-22T08:00+10:00,Stop messaging me.\n"
TWIN = 'A102,2026-12-18,2019 Toyota RAV4 Cruiser Hybrid,"88,000 km","$36,400",Gold Coast QLD,457DEF,dealer,\n'
TWIN_103 = 'A103,2026-12-16,2015 Ford Ranger XLT 4x4,"190,000 km","$19,990",Sydney NSW,777RRR,dealer,\n'
A999 = 'A-999,2026-12-22,2022 Toyota RAV4 GX Hybrid,"40,000 km","$36,000",Brisbane QLD,999AAA,dealer,\n'
MUST_CHECK = "a person must check it"


# ---------------------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------------------


def db(ws: Path) -> Path:
    return ws / "state" / "drivecars.db"


def queue(ws: Path) -> list[QueueRow]:
    with Store(db(ws)) as store:
        return store.list_queue()


def queue_view(ws: Path) -> list[tuple[Any, ...]]:
    return [(r.item_id, r.kind, r.request_id, r.approver, r.target_item_id, r.unit_key, r.state, r.body) for r in queue(ws)]


def dnc(ws: Path) -> set[tuple[str, str]]:
    with Store(db(ws)) as store:
        return {(r.key, r.kind) for r in store.list_dnc()}


def dnc_rows(ws: Path) -> set[tuple[Any, ...]]:
    with Store(db(ws)) as store:
        return {(r.key, r.kind, r.item_id, r.note) for r in store.list_dnc()}


def approve_all(ws: Path) -> None:
    with Store(db(ws)) as store:
        outcomes = approve(store, ALL, by="approver", at="2026-12-21T18:00:00+10:00", policy=ApprovalPolicy())
    assert all(o.ok for o in outcomes), [o.message for o in outcomes if not o.ok]


def run(ws: Path, run_date: str, inbox: str, label: str) -> pipeline.RunResult:
    options = pipeline.RunOptions(root=ws, run_date=date.fromisoformat(run_date), inbox=inbox, label=label, backend="fake")
    return pipeline.run(options)


def decisions(result: pipeline.RunResult) -> str:
    assert result.folder is not None
    return (result.folder / "decisions.log").read_text(encoding="utf-8")


def warn_lines(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("WARN: ")]


def day2_copy(ws: Path, name: str = "day2t") -> Path:
    folder = ws / "data" / name
    shutil.copytree(ws / "data" / "day2", folder)
    return folder


def append(path: Path, text: str) -> None:
    raw = path.read_bytes()
    path.write_bytes(raw + (b"" if raw.endswith(b"\n") else b"\n") + text.encode("utf-8"))


def respell(path: Path, old: str, new: str) -> None:
    """Respell one cell at the start of a line (a reply's listing id) or after the source code (a change row's id)."""
    raw = path.read_bytes()
    assert raw.count(old.encode("utf-8")) == 1, old
    path.write_bytes(raw.replace(old.encode("utf-8"), new.encode("utf-8")))


def clone(ws: Path, factory: pytest.TempPathFactory) -> Path:
    """A second workspace with the same state, for the run with the id spelled as the listing has it."""
    other = factory.mktemp("exact") / "ws"
    shutil.copytree(ws, other)
    return other


def add_twin(ws: Path) -> None:
    """A second source A listing whose id differs from A-102 only by the hyphen (another car, 457DEF), on both days."""
    for day in ("day1", "day2"):
        append(ws / "data" / day / "source_a_dealer.csv", TWIN)


# ---------------------------------------------------------------------------------------------------------
# The resolver
# ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("typed", ["A-102", "a-102", "A102", "a102", " a 102 ", "a_1-0.2"])
def test_every_spelling_of_an_id_names_the_one_listing(typed: str) -> None:
    index = listing_id_index(["A-101", "A-102", "B-201"])
    assert resolve_listing_id(typed, index) == ("A-102",)


@pytest.mark.parametrize("typed", ["A-999", "A-1020", "A-10", "", "-", "B 201 x"])
def test_an_id_that_names_no_listing_resolves_to_none(typed: str) -> None:
    index = listing_id_index(["A-101", "A-102", "B-201"])
    assert resolve_listing_id(typed, index) == ()


@pytest.mark.parametrize("typed", ["A-102", "A102", "a 102"])
def test_an_id_that_could_name_two_listings_returns_both_and_picks_neither(typed: str) -> None:
    index = listing_id_index(["A-101", "A-102", "A102", "A-102"])  # a repeated id is one listing
    assert resolve_listing_id(typed, index) == ("A-102", "A102")


def test_an_id_with_no_letter_or_digit_names_only_an_id_written_the_same() -> None:
    index = listing_id_index(["--", "A-1"])
    assert resolve_listing_id("--", index) == ("--",)
    assert resolve_listing_id(" -- ", index) == ("--",)
    assert resolve_listing_id("-", index) == ()


# ---------------------------------------------------------------------------------------------------------
# Replies
# ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("typed", ["a-102", "A102", " a 102 "])
def test_a_stop_naming_a_pending_enquirys_listing_in_another_spelling_blocks_it_as_the_exact_id_does(
    workspace: Path, tmp_path_factory: pytest.TempPathFactory, capsys: pytest.CaptureFixture[str], typed: str
) -> None:
    assert run(workspace, D1, "data/day1", "run1").exit_code == 0  # nothing approved: Q3 (A-102, car 456DEF) is pending
    q3 = next(r for r in queue(workspace) if r.item_id == "Q3")
    assert (q3.kind, q3.target_item_id, q3.unit_key, q3.state) == ("seller_enquiry", "A-102", "456DEF", "pending")
    exact = clone(workspace, tmp_path_factory)
    append(day2_copy(exact) / "replies.csv", STOP_ROW.format(id="A-102"))
    append(day2_copy(workspace) / "replies.csv", STOP_ROW.format(id=typed))
    capsys.readouterr()

    control = run(exact, D2, "data/day2t", "run2")
    control_out = capsys.readouterr().out
    result = run(workspace, D2, "data/day2t", "run2")
    out = capsys.readouterr().out

    assert result.exit_code == control.exit_code == 0
    assert ("456DEF", "unit") in dnc(workspace)
    assert dnc_rows(workspace) == dnc_rows(exact)
    assert {r.item_id: r.state for r in queue(workspace)}["Q3"] == "withdrawn"
    assert decisions(result) == decisions(control)  # every line shows A-102, as with the exact id
    lines = decisions(result).splitlines()
    assert any(line.startswith("[DNC] DC-601 reply A-102: car 456DEF") for line in lines)
    assert any(line.startswith("[WITHDRAWN] DC-601 Q3: enquiry to A-102 withdrawn") for line in lines)
    assert queue_view(workspace) == queue_view(exact)
    assert warn_lines(out) == warn_lines(control_out)  # one match: no WARN line about the id
    with Store(db(workspace)) as store:
        outcomes = approve(store, ["Q3"], by="approver", at="2026-12-22T18:00:00+10:00", policy=ApprovalPolicy())
        sent = {row.item_id for row in store.list_outbox()}
    assert [o.ok for o in outcomes] == [False]
    assert "Q3" not in sent


def test_a_stop_naming_no_known_listing_keeps_todays_path_and_adds_a_warn_line(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(workspace, D1, "data/day1", "run1")
    approve_all(workspace)
    append(day2_copy(workspace) / "replies.csv", STOP_ROW.format(id="A-999"))
    capsys.readouterr()
    result = run(workspace, D2, "data/day2t", "run2")
    out = capsys.readouterr().out

    assert result.exit_code == 0  # as before the change: a WARN line about a typed id changes no exit code
    lines = decisions(result).splitlines()
    at = lines.index("[TRIAGED] - reply A-999: stop; actions: dnc_and_handoff")
    assert lines[at + 1] == "[DNC] - reply A-999: the seller added to do-not-contact (permanent, every deal)"
    assert lines[at + 2].startswith("[QUEUED] - Q") and lines[at + 2].endswith(": handoff to admin (approver admin)")
    assert {("A:A-999", "identity"), ("B:A-999", "identity"), ("C:A-999", "identity"), ("D:A-999", "identity")} <= dnc(workspace)
    handoff = next(r for r in queue(workspace) if r.kind == "handoff" and r.target_item_id == "A-999")
    assert (handoff.request_id, handoff.approver) == (None, "admin") and "unsolicited" in handoff.meta["flags"]
    warned = [line for line in warn_lines(out) if "A-999" in line]
    assert len(warned) == 1 and MUST_CHECK in warned[0] and "replies.csv:5" in warned[0]
    assert result.folder is not None
    report = (result.folder / "report.md").read_text(encoding="utf-8")
    section = report.split("## Warnings", 1)[1].split("## Alerts", 1)[0]
    assert "A-999" in section and MUST_CHECK in section and "None." not in section
    assert "- Exit code: 0 (ok)" in report and "- warnings: 0" in report  # the count is the exit code's
    summary = out.split("== summary ==", 1)[1].splitlines()
    assert any(line.startswith("warning: ") and "A-999" in line and MUST_CHECK in line for line in summary)


def test_a_stop_that_could_name_two_listings_blocks_both_cars_and_withdraws_both_enquiries(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_twin(workspace)
    assert run(workspace, D1, "data/day1", "run1").exit_code == 0
    pending = {r.target_item_id: r.item_id for r in queue(workspace) if r.kind == "seller_enquiry" and r.state == "pending"}
    assert {"A-102", "A102"} <= set(pending)  # the precondition: an unsent enquiry to each
    append(day2_copy(workspace) / "replies.csv", STOP_ROW.format(id="A-102"))  # one spelling, the exact id of one
    capsys.readouterr()
    result = run(workspace, D2, "data/day2t", "run2")
    out = capsys.readouterr().out

    assert result.exit_code == 0
    assert {("456DEF", "unit"), ("457DEF", "unit")} <= dnc(workspace)
    states = {r.item_id: r.state for r in queue(workspace)}
    assert states[pending["A-102"]] == states[pending["A102"]] == "withdrawn"
    warned = [line for line in warn_lines(out) if MUST_CHECK in line]
    assert len(warned) == 1 and "A-102" in warned[0] and "A102" in warned[0] and "none was picked" in warned[0]
    handoff = next(r for r in queue(workspace) if r.kind == "handoff" and r.target_item_id == "A-102")
    assert (handoff.request_id, handoff.approver) == (None, "admin")  # treated as no match: nobody's deal is guessed
    assert "unsolicited" in handoff.meta["flags"]
    lines = decisions(result).splitlines()
    stop = next(line for line in lines if line.startswith("[DNC] - reply A-102:"))
    assert "456DEF" in stop and "457DEF" in stop


def test_a_hand_off_for_a_reply_whose_id_could_name_two_listings_names_both_and_claims_neither(workspace: Path) -> None:
    for day in ("day1", "day2"):
        append(workspace / "data" / day / "source_a_dealer.csv", TWIN_103)  # A-103 has its contact on DC-602
    run(workspace, D1, "data/day1", "run1")
    approve_all(workspace)
    result = run(workspace, D2, "data/day2", "run2")  # the brief's replies: A-103, spelled exactly

    assert result.exit_code == 0
    handoff = next(r for r in queue(workspace) if r.kind == "handoff" and r.target_item_id == "A-103")
    assert (handoff.request_id, handoff.approver) == (None, "admin")  # nobody's deal is guessed
    assert "No outbound record" not in handoff.body and "not in today's files" not in handoff.body
    note = [line for line in handoff.body.splitlines() if "could name any of" in line]
    assert len(note) == 1 and "A-103" in note[0] and "A103" in note[0]


def test_a_negotiate_reply_in_another_spelling_gets_the_same_hand_off_to_the_deals_salesman(
    workspace: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    run(workspace, D1, "data/day1", "run1")
    approve_all(workspace)
    exact = clone(workspace, tmp_path_factory)
    day2_copy(exact)
    respell(day2_copy(workspace) / "replies.csv", "\nA-103,", "\na-103,")

    control = run(exact, D2, "data/day2t", "run2")
    result = run(workspace, D2, "data/day2t", "run2")

    assert result.exit_code == control.exit_code == 0
    assert decisions(result) == decisions(control)
    assert queue_view(workspace) == queue_view(exact)
    handoff = next(r for r in queue(workspace) if r.kind == "handoff" and r.target_item_id == "A-103")
    assert (handoff.request_id, handoff.approver, handoff.unit_key) == ("DC-602", "Caleb", "789GHI")
    assert "unsolicited" not in handoff.meta["flags"]
    again = decisions(run(workspace, D2, "data/day2t", "run2b"))
    assert again == decisions(run(exact, D2, "data/day2t", "run2b"))
    assert "[DUPLICATE] - reply A-103: already handled (replies.csv:2), so it is skipped" in again.splitlines()


def test_a_stop_in_another_spelling_for_a_listing_missing_from_todays_files_still_blocks_its_car(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(workspace, D1, "data/day1", "run1")
    approve_all(workspace)
    day = day2_copy(workspace)
    source = day / "source_b_private.csv"
    source.write_bytes(b"".join(line for line in source.read_bytes().splitlines(keepends=True) if not line.startswith(b"B-201,")))
    respell(day / "replies.csv", "\nB-201,", "\nb201,")  # the listing is known from its contact row only
    capsys.readouterr()
    result = run(workspace, D2, "data/day2t", "run2")
    out = capsys.readouterr().out

    assert result.exit_code == 0
    assert {("123ABC", "unit"), ("B:B-201", "identity")} <= dnc(workspace)
    assert not any(key.endswith("b201") for key, _kind in dnc(workspace))
    assert not [line for line in warn_lines(out) if MUST_CHECK in line]
    assert any(line.startswith("[DNC] DC-601 reply B-201:") for line in decisions(result).splitlines())


# ---------------------------------------------------------------------------------------------------------
# Change rows
# ---------------------------------------------------------------------------------------------------------


def test_a_sold_change_in_another_spelling_marks_the_listing_sold_as_the_exact_id_does(
    workspace: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    run(workspace, D1, "data/day1", "run1")
    approve_all(workspace)
    exact = clone(workspace, tmp_path_factory)
    day2_copy(exact)
    respell(day2_copy(workspace) / "listing_changes.csv", "\nA,A-101,sold", "\nA,a-101,sold")

    control = run(exact, D2, "data/day2t", "run2")
    result = run(workspace, D2, "data/day2t", "run2")

    assert result.exit_code == control.exit_code == 0
    with Store(db(workspace)) as store:
        a101 = store.get_item("A-101")
        typed = store.get_item("a-101")
    assert a101 is not None and a101.status == "sold" and typed is None
    assert decisions(result) == decisions(control)
    assert queue_view(workspace) == queue_view(exact)
    assert dnc_rows(workspace) == dnc_rows(exact)
    again = decisions(run(workspace, D2, "data/day2t", "run2b"))
    assert again == decisions(run(exact, D2, "data/day2t", "run2b"))
    assert "[DUPLICATE] - change A-101: already applied (listing_changes.csv:2), so it is skipped" in again.splitlines()


def test_a_sold_change_that_could_name_two_listings_marks_neither_and_is_read_again_next_run(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_twin(workspace)
    run(workspace, D1, "data/day1", "run1")
    append(day2_copy(workspace) / "listing_changes.csv", "A,a 102,sold\n")
    capsys.readouterr()
    result = run(workspace, D2, "data/day2t", "run2")
    out = capsys.readouterr().out

    assert result.exit_code == 0
    with Store(db(workspace)) as store:
        rows = {name: store.get_item(name) for name in ("A-102", "A102", "a 102")}
    assert not any(row is not None and row.status == "sold" for row in rows.values())
    warned = [line for line in warn_lines(out) if MUST_CHECK in line]
    assert len(warned) == 1 and "A-102" in warned[0] and "A102" in warned[0]
    again = run(workspace, D2, "data/day2t", "run2b")
    lines = decisions(again).splitlines()
    assert not any(line.startswith("[DUPLICATE] - change") and "a 102" in line for line in lines)
    assert any(line.startswith("[CHANGE] - change 'a 102'") or line.startswith("[CHANGE] - change a 102") for line in lines)


def test_a_new_listing_row_in_another_spelling_of_a_known_id_is_not_added_a_second_time(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(workspace, D1, "data/day1", "run1")
    row = 'A,"a-104: 2020 Mazda CX-5 Touring 65,000km, $29,990, Brisbane QLD, rego 321JKL, posted 2026-12-17",new listing\n'
    append(day2_copy(workspace) / "listing_changes.csv", row)
    capsys.readouterr()
    result = run(workspace, D2, "data/day2t", "run2")
    out = capsys.readouterr().out

    assert result.exit_code == 0
    with Store(db(workspace)) as store:
        assert store.get_item("a-104") is None
    lines = decisions(result).splitlines()
    assert "[CHANGE] - change A-104: new listing already known (listing_changes.csv:4); kept as it is" in lines
    assert not [line for line in warn_lines(out) if MUST_CHECK in line]


def test_a_sold_change_naming_no_listing_of_its_source_is_kept_as_today_with_a_warn_line(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(workspace, D1, "data/day1", "run1")
    append(day2_copy(workspace) / "listing_changes.csv", "A,A-999,sold\n")
    capsys.readouterr()
    result = run(workspace, D2, "data/day2t", "run2")
    out = capsys.readouterr().out

    assert result.exit_code == 0
    with Store(db(workspace)) as store:
        kept = store.get_item("A-999")
    assert kept is not None and kept.status == "sold"  # kept as sold for when it appears, as before
    lines = decisions(result).splitlines()
    assert any(line.startswith("[CHANGE] - change A-999: sold (listing_changes.csv:4); not in today's files") for line in lines)
    warned = [line for line in warn_lines(out) if MUST_CHECK in line]
    assert len(warned) == 1 and "A-999" in warned[0]


def test_the_placeholder_an_unmatched_sold_row_writes_is_no_listing_so_the_exact_row_later_marks_it_sold(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(workspace, D1, "data/day1", "run1")
    append(day2_copy(workspace) / "listing_changes.csv", "A,a-999,sold\n")
    assert run(workspace, D2, "data/day2t", "run2").exit_code == 0
    with Store(db(workspace)) as store:
        placeholder = store.get_item("a-999")
    assert placeholder is not None and placeholder.status == "sold" and not placeholder.fields  # kept as typed
    day3 = day2_copy(workspace, "day3t")
    append(day3 / "source_a_dealer.csv", A999)  # Day 3: A-999 is listed
    (day3 / "listing_changes.csv").write_bytes(b"source,id,change\nA,A-999,sold\n")
    (day3 / "replies.csv").write_bytes(b"reply_to_listing,received_at,message\n" + STOP_ROW.format(id="A-999").encode())
    capsys.readouterr()
    result = run(workspace, "2026-12-23", "data/day3t", "run3")
    out = capsys.readouterr().out

    assert result.exit_code == 0
    with Store(db(workspace)) as store:
        a999 = store.get_item("A-999")
    assert a999 is not None and a999.status == "sold"
    assert ("999AAA", "unit") in dnc(workspace)  # the exact reply id names A-999 alone
    assert not [line for line in warn_lines(out) if MUST_CHECK in line]
    lines = decisions(result).splitlines()
    assert "[CHANGE] - change A-999: sold (listing_changes.csv:2)" in lines
    assert any(line.startswith("[DNC] - reply A-999: car 999AAA") for line in lines)
    assert any(line.startswith("[SKIP] DC-609 A-999: sold [rule: sold]") for line in lines)
    again = decisions(run(workspace, "2026-12-23", "data/day3t", "run3b")).splitlines()
    assert "[DUPLICATE] - change A-999: already applied (listing_changes.csv:2), so it is skipped" in again
