"""A stray quote in a listing file, and an odometer that is not believed, through a whole run.

Read leniently, a row such as ``"2021 Toyota RAV4 GX Hybrid,"50,000 km"`` came out with its cells shifted and its
odometer cell as ``000 km"``, which read as 0 km: the listing matched a deal and got an enquiry, with exit 0 and no
warning. The delimited reader is strict now (``sources._delimited``), so the row is quarantined with its reason, the
run counts it (a WARN line, the report's warnings, exit 10) and no enquiry is drafted for it.

The replies file, the do-not-contact log, the CRM events and the listing changes are the exception: such a row is
never dropped for its content (a missed STOP, entry, Lost or sold fails open), so those four keep the lenient reading.
A row that only the lenient reading can read is kept as read, and so is a record that runs over lines; the run prints a
notice that names it, with the line range (a WARN line that changes no exit code, and a line under report.md's
Warnings).

Every run here is on the fake backend in the ``workspace`` fixture. The names are the fictional pack's.
"""

from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from drivecars import pipeline
from drivecars.exitcodes import EXIT_OK, EXIT_WARNINGS
from drivecars.queue import ApprovalPolicy, approve
from drivecars.store import Store

D1, D2 = "2026-12-21", "2026-12-22"
A104 = 'A-104,2026-12-17,2020 Mazda CX-5 Touring,"65,000 km","$29,990",Brisbane QLD,321JKL,dealer,'
A104_STRAY = 'A-104,2026-12-17,"2020 Mazda CX-5 Touring,"65,000 km","$29,990",Brisbane QLD,321JKL,dealer,'
A199_STRAY = 'A-199,2026-12-20,"2021 Toyota RAV4 GX Hybrid,"50,000 km","$30,000",Brisbane QLD,199ZZZ,dealer,\n'
QUOTE_REASON = "has a quote that is never closed or badly placed"
SOURCE_A = Path("data") / "day1" / "source_a_dealer.csv"
MUST_CHECK = "a person must check it"


def run(ws: Path, label: str, run_date: str = D1, inbox: str = "data/day1") -> pipeline.RunResult:
    options = pipeline.RunOptions(root=ws, run_date=date.fromisoformat(run_date), inbox=inbox, label=label, backend="fake")
    return pipeline.run(options)


def append(path: Path, text: str) -> None:
    raw = path.read_bytes()
    path.write_bytes(raw + (b"" if raw.endswith(b"\n") else b"\n") + text.encode("utf-8"))


def dnc_keys(ws: Path) -> set[tuple[str, str]]:
    with Store(ws / "state" / "drivecars.db") as store:
        return {(r.key, r.kind) for r in store.list_dnc()}


def queue(ws: Path) -> list[Any]:
    with Store(ws / "state" / "drivecars.db") as store:
        return store.list_queue()


def shape(ws: Path) -> list[tuple[Any, ...]]:
    """What a run drafted: kind, deal, listing, car and body of every queue row, in order."""
    return [(r.kind, r.request_id, r.target_item_id, r.unit_key, r.body) for r in queue(ws)]


def twin(ws: Path, factory: pytest.TempPathFactory) -> Path:
    """A second workspace with the same files, for the control run."""
    other = factory.mktemp("control") / "ws"
    shutil.copytree(ws, other)
    return other


def day2_edited(ws: Path, name: str, old: str, new: str) -> str:
    """A copy of the brief's Day 2 folder with one file changed (``old`` must be in it once): the inbox to run."""
    folder = ws / "data" / "day2t"
    shutil.copytree(ws / "data" / "day2", folder)
    raw = (folder / name).read_bytes()
    assert raw.count(old.encode()) == 1, (name, old)
    (folder / name).write_bytes(raw.replace(old.encode(), new.encode()))
    return "data/day2t"


def read_notices(out: str) -> list[str]:
    """The notices about a row read as written or over lines: a quote that is not right, or a record over lines."""
    return [line for line in warn_lines(out) if MUST_CHECK in line and (QUOTE_REASON in line or "is one record" in line)]


def warn_lines(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("WARN: ")]


def quarantine_warnings(out: str) -> list[str]:
    return [line for line in warn_lines(out) if "rows quarantined" in line]


def report_warnings(result: pipeline.RunResult) -> str:
    assert result.folder is not None
    report = (result.folder / "report.md").read_text(encoding="utf-8")
    return report.split("## Warnings", 1)[1].split("## Alerts", 1)[0]


def test_a_stray_quote_row_in_the_middle_of_a_file_gets_no_enquiry_and_is_counted(
    workspace: Path, tmp_path_factory: pytest.TempPathFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    control_ws = twin(workspace, tmp_path_factory)
    source = workspace / SOURCE_A
    raw = source.read_bytes()
    assert raw.count(A104.encode()) == 1
    source.write_bytes(raw.replace(A104.encode(), A104_STRAY.encode()))
    # the control: the same file with that row left out, which is what the strict reader makes of it
    kept = [line for line in (control_ws / SOURCE_A).read_bytes().splitlines(keepends=True) if not line.startswith(b"A-104,")]
    (control_ws / SOURCE_A).write_bytes(b"".join(kept))
    capsys.readouterr()

    control = run(control_ws, "run1")
    capsys.readouterr()
    result = run(workspace, "run1")
    out = capsys.readouterr().out

    assert control.exit_code == EXIT_OK
    assert result.exit_code == EXIT_WARNINGS  # a quarantined row: finished, with a warning
    assert [r for r in queue(workspace) if r.target_item_id == "A-104" or r.unit_key == "321JKL"] == []  # no enquiry for it
    assert shape(workspace) == shape(control_ws)  # the other rows read as before
    warned = quarantine_warnings(out)
    assert len(warned) == 1 and "1 of 5 rows quarantined" in warned[0]
    assert f"source_a_dealer.csv:5: {QUOTE_REASON}" in warned[0]
    assert "rows were quarantined in preflight" in report_warnings(result)  # the report counts it


@pytest.mark.parametrize("odometer", ["0 km", "000", "050,000 km", "0,500 km", "0,050 km"])
def test_a_zero_or_leading_zero_odometer_is_skipped_as_not_given_and_gets_no_enquiry(
    workspace: Path, odometer: str
) -> None:
    """A-104 (65,000 km, a match for DC-607 with an enquiry) with an odometer that is not believed: the same path as a
    km that cannot be read. The reason is the item's parse note; the run says "odometer not given" and exits 0."""
    source = workspace / SOURCE_A
    raw = source.read_bytes()
    assert raw.count(b'"65,000 km"') == 1
    source.write_bytes(raw.replace(b'"65,000 km"', f'"{odometer}"'.encode()))

    result = run(workspace, "run1")

    assert result.exit_code == EXIT_OK
    assert [r for r in queue(workspace) if r.target_item_id == "A-104"] == []
    assert result.folder is not None
    lines = (result.folder / "decisions.log").read_text(encoding="utf-8").splitlines()
    assert "[SKIP] DC-607 A-104: odometer not given [rule: km]" in lines
    assert not [line for line in lines if line.startswith("[MATCH] DC-607 A-104")]


def test_a_stray_quote_row_on_the_last_line_of_a_file_gets_no_enquiry_and_is_counted(
    workspace: Path, tmp_path_factory: pytest.TempPathFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    control_ws = twin(workspace, tmp_path_factory)
    source = workspace / SOURCE_A
    raw = source.read_bytes()
    source.write_bytes(raw + (b"" if raw.endswith(b"\n") else b"\n") + A199_STRAY.encode())
    capsys.readouterr()

    control = run(control_ws, "run1")  # the brief's Day 1 file, untouched
    capsys.readouterr()
    result = run(workspace, "run1")
    out = capsys.readouterr().out

    assert control.exit_code == EXIT_OK and result.exit_code == EXIT_WARNINGS
    assert [r for r in queue(workspace) if r.target_item_id == "A-199" or r.unit_key == "199ZZZ"] == []
    assert shape(workspace) == shape(control_ws)  # as the brief's Day 1: the extra row changed nothing
    warned = quarantine_warnings(out)
    assert len(warned) == 1 and "1 of 6 rows quarantined" in warned[0]
    assert f"source_a_dealer.csv:7: {QUOTE_REASON}" in warned[0]
    assert "rows were quarantined in preflight" in report_warnings(result)


# ---------------------------------------------------------------------------------------------------------
# Replies and do-not-contact rows keep the lenient reading, and say so
# ---------------------------------------------------------------------------------------------------------


def test_a_reply_with_a_stray_quote_still_applies_its_stop_and_prints_a_notice(
    workspace: Path, tmp_path_factory: pytest.TempPathFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(workspace, "run1").exit_code == EXIT_OK  # nothing approved: Q3 (A-102, car 456DEF) is pending
    q3 = next(r for r in queue(workspace) if r.item_id == "Q3")
    assert (q3.kind, q3.target_item_id, q3.unit_key, q3.state) == ("seller_enquiry", "A-102", "456DEF", "pending")
    control_ws = twin(workspace, tmp_path_factory)
    # the same stop, written with a stray quote and, for the control, with its quotes doubled as CSV asks
    for ws, message in ((workspace, '"STOP" messaging me'), (control_ws, '"""STOP"" messaging me"')):
        shutil.copytree(ws / "data" / "day2", ws / "data" / "day2t")
        append(ws / "data" / "day2t" / "replies.csv", f"A-102,2026-12-22T08:00+10:00,{message}\n")
    capsys.readouterr()

    control = run(control_ws, "run2", D2, "data/day2t")
    control_out = capsys.readouterr().out
    result = run(workspace, "run2", D2, "data/day2t")
    out = capsys.readouterr().out

    assert result.exit_code == control.exit_code == EXIT_OK  # the notice changes no exit code
    assert ("456DEF", "unit") in dnc_keys(workspace) and dnc_keys(workspace) == dnc_keys(control_ws)
    assert {r.item_id: r.state for r in queue(workspace)}["Q3"] == "withdrawn"  # the unsent enquiry is withdrawn
    with Store(workspace / "state" / "drivecars.db") as store:
        outcomes = approve(store, ["Q3"], by="approver", at="2026-12-22T18:00:00+10:00", policy=ApprovalPolicy())
        sent = {row.item_id for row in store.list_outbox()}
    assert [o.ok for o in outcomes] == [False] and "Q3" not in sent  # and approving it is refused
    notices = [line for line in warn_lines(out) if QUOTE_REASON in line]
    assert len(notices) == 1 and "reply replies.csv:5" in notices[0] and MUST_CHECK in notices[0]
    assert not [line for line in warn_lines(control_out) if QUOTE_REASON in line]  # a properly quoted row has none
    section = report_warnings(result)
    assert QUOTE_REASON in section and "None." not in section
    report = (result.folder / "report.md").read_text(encoding="utf-8") if result.folder else ""
    assert "- Exit code: 0 (ok)" in report and "- warnings: 0" in report  # the count is the exit code's


def test_a_do_not_contact_row_with_a_stray_quote_still_blocks_its_rego_and_prints_a_notice(
    workspace: Path, tmp_path_factory: pytest.TempPathFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    control_ws = twin(workspace, tmp_path_factory)
    # A-102's car, with a quote closed too early in the note; the control has the note as the lenient reading gives it
    append(workspace / "data" / "day1" / "seller_dnc.csv", '456DEF,"asked to stop"please,2026-12-20T10:00+10:00\n')
    append(control_ws / "data" / "day1" / "seller_dnc.csv", "456DEF,asked to stopplease,2026-12-20T10:00+10:00\n")
    capsys.readouterr()

    control = run(control_ws, "run1")
    control_out = capsys.readouterr().out
    result = run(workspace, "run1")
    out = capsys.readouterr().out

    assert result.exit_code == control.exit_code == EXIT_OK  # the notice changes no exit code
    assert ("456DEF", "unit") in dnc_keys(workspace) and dnc_keys(workspace) == dnc_keys(control_ws)
    assert [r for r in queue(workspace) if r.unit_key == "456DEF"] == []  # no enquiry to that car
    assert shape(workspace) == shape(control_ws)
    notices = [line for line in warn_lines(out) if QUOTE_REASON in line]
    assert len(notices) == 1 and "do-not-contact seller_dnc.csv:3" in notices[0] and MUST_CHECK in notices[0]
    assert not [line for line in warn_lines(control_out) if QUOTE_REASON in line]
    assert QUOTE_REASON in report_warnings(result)
    report = (result.folder / "report.md").read_text(encoding="utf-8") if result.folder else ""
    assert "- warnings: 0" in report


def test_a_notice_is_printed_once_and_not_again_when_the_same_row_is_read_again(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    append(workspace / "data" / "day1" / "seller_dnc.csv", '456DEF,"asked to stop"please,2026-12-20T10:00+10:00\n')
    capsys.readouterr()
    assert run(workspace, "run1").exit_code == EXIT_OK
    assert len([line for line in warn_lines(capsys.readouterr().out) if QUOTE_REASON in line]) == 1
    assert run(workspace, "run1b").exit_code == EXIT_OK  # the same file again: the entry is already on the list
    assert not [line for line in warn_lines(capsys.readouterr().out) if QUOTE_REASON in line]


# ---------------------------------------------------------------------------------------------------------
# CRM events and listing changes keep the lenient reading too: a Lost or a sold is never dropped
# ---------------------------------------------------------------------------------------------------------

# EV-08 moves DC-607 to Lost: the deal closes and its two unsent enquiries (Q10, Q11) are withdrawn. A stray quote in
# that row must not stop it, or the enquiries stay pending and an approver can send them for a deal that is lost.
EV08_EDITS = {
    "customer": ("Sourcing,Lost,Grace H.,", 'Sourcing,Lost,"Grace H."x,', "crm_events.csv:2"),
    "stage": ("Sourcing,Lost,Grace H.,", 'Sourcing,"Lost"x,Grace H.,', "crm_events.csv:2"),
    "notes": ("Bought elsewhere.", '"Bought elsewhere.', "crm_events.csv:2-3"),  # the open quote takes EV-09's line too
}


@pytest.mark.parametrize("name", sorted(EV08_EDITS))
def test_a_lost_event_with_a_stray_quote_still_closes_its_deal_withdraws_its_enquiries_and_prints_a_notice(
    workspace: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    old, new, where = EV08_EDITS[name]
    assert run(workspace, "run1").exit_code == EXIT_OK
    assert {r.item_id: r.state for r in queue(workspace)}["Q10"] == "pending"  # DC-607's enquiries to A-104 and C-303
    inbox = day2_edited(workspace, "crm_events.csv", old, new)
    capsys.readouterr()

    result = run(workspace, "run2", D2, inbox)
    out = capsys.readouterr().out

    assert result.exit_code == EXIT_OK  # the notice changes no exit code
    states = {r.item_id: r.state for r in queue(workspace)}
    assert states["Q10"] == states["Q11"] == "withdrawn"
    with Store(workspace / "state" / "drivecars.db") as store:
        deal = store.get_request("DC-607")
        outcomes = approve(store, ["Q10", "Q11"], by="approver", at="2026-12-22T18:00:00+10:00", policy=ApprovalPolicy())
        sent = {row.item_id for row in store.list_outbox()}
    assert deal is not None and deal.status == "closed"
    assert [o.ok for o in outcomes] == [False, False] and not sent & {"Q10", "Q11"}
    notices = read_notices(out)
    assert len(notices) == 1 and f"event {where}:" in notices[0] and MUST_CHECK in notices[0]
    assert QUOTE_REASON in report_warnings(result)
    report = (result.folder / "report.md").read_text(encoding="utf-8") if result.folder else ""
    assert "- warnings: 0" in report


def test_an_event_with_a_stray_quote_in_its_deal_id_is_read_as_written_and_prints_a_notice(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """DC-607 typed as "DC-607"x is read as DC-607x, a deal nobody tracks: the event is ignored, and the notice says why
    a person should look at the row."""
    assert run(workspace, "run1").exit_code == EXIT_OK
    inbox = day2_edited(workspace, "crm_events.csv", "B2C,DC-607,Sourcing,Lost", 'B2C,"DC-607"x,Sourcing,Lost')
    capsys.readouterr()
    result = run(workspace, "run2", D2, inbox)
    notices = read_notices(capsys.readouterr().out)
    assert result.exit_code == EXIT_OK
    assert len(notices) == 1 and "event crm_events.csv:2:" in notices[0]


def test_a_sold_change_with_a_stray_quote_still_sells_the_listing_and_prints_a_notice(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(workspace, "run1").exit_code == EXIT_OK
    inbox = day2_edited(workspace, "listing_changes.csv", "A,A-101,sold", 'A,"A-101" ,sold')
    capsys.readouterr()

    result = run(workspace, "run2", D2, inbox)
    out = capsys.readouterr().out

    assert result.exit_code == EXIT_OK
    assert result.folder is not None
    lines = (result.folder / "decisions.log").read_text(encoding="utf-8").splitlines()
    assert any(line.startswith("[CHANGE] - change A-101: sold (listing_changes.csv:2)") for line in lines)
    notices = read_notices(out)
    assert len(notices) == 1 and "change listing_changes.csv:2:" in notices[0] and MUST_CHECK in notices[0]
    assert QUOTE_REASON in report_warnings(result)


def test_the_briefs_own_files_print_no_notice_about_a_row_read_as_written_or_over_lines(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert run(workspace, "run1").exit_code == EXIT_OK
    assert run(workspace, "run2", D2, "data/day2").exit_code == EXIT_OK
    assert read_notices(capsys.readouterr().out) == []


# ---------------------------------------------------------------------------------------------------------
# A record over lines is named by its whole range
# ---------------------------------------------------------------------------------------------------------

# A-103's reply opens a quote on line 5 and A-102's STOP is on line 6. Valid CSV reads both lines as one reply, A-103's,
# and A-102's STOP is lost in it; with a stray quote on line 6 the lenient reading does the same. Either way the notice
# names lines 5 and 6, so that a person looks.
A103_OPEN = 'A-103,2026-12-22T08:00+10:00,"Interested'


@pytest.mark.parametrize(
    ("second", "why"),
    [
        ("A-102,2026-12-22T08:01+10:00,STOP\"", "is one record over lines 5 to 6"),
        ('A-102,2026-12-22T08:01+10:00,"STOP" now', QUOTE_REASON),
    ],
    ids=["valid-quotes", "stray-quote"],
)
def test_a_reply_record_over_two_lines_prints_a_notice_naming_both_lines(
    workspace: Path, capsys: pytest.CaptureFixture[str], second: str, why: str
) -> None:
    assert run(workspace, "run1").exit_code == EXIT_OK
    shutil.copytree(workspace / "data" / "day2", workspace / "data" / "day2t")
    append(workspace / "data" / "day2t" / "replies.csv", f"{A103_OPEN}\n{second}\n")
    capsys.readouterr()

    result = run(workspace, "run2", D2, "data/day2t")
    out = capsys.readouterr().out

    assert result.exit_code == EXIT_OK  # a notice changes no exit code, and no behavior either
    assert ("456DEF", "unit") not in dnc_keys(workspace)  # A-102's STOP was lost inside A-103's reply, as it always was
    notices = read_notices(out)
    assert len(notices) == 1 and "reply replies.csv:5-6:" in notices[0] and "lines 5 to 6" in notices[0]
    assert why in notices[0] and MUST_CHECK in notices[0]
    assert "over lines 5 to 6" in report_warnings(result)  # the report lists it too (it writes the ref with escapes)


def test_a_do_not_contact_record_over_two_lines_prints_a_notice_naming_both_lines(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    append(workspace / "data" / "day1" / "seller_dnc.csv", '456DEF,"asked\nto stop",2026-12-20T10:00+10:00\n')
    capsys.readouterr()
    result = run(workspace, "run1")
    notices = read_notices(capsys.readouterr().out)
    assert result.exit_code == EXIT_OK and ("456DEF", "unit") in dnc_keys(workspace)
    assert len(notices) == 1 and "do-not-contact seller_dnc.csv:3-4:" in notices[0] and "is one record" in notices[0]


def test_a_change_record_over_two_lines_prints_a_notice_naming_both_lines(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(workspace, "run1").exit_code == EXIT_OK
    inbox = day2_edited(workspace, "listing_changes.csv", "A,A-101,sold", 'A,"A-101\n",sold')
    capsys.readouterr()
    result = run(workspace, "run2", D2, inbox)
    notices = read_notices(capsys.readouterr().out)
    assert result.exit_code == EXIT_OK
    assert len(notices) == 1 and "change listing_changes.csv:2-3:" in notices[0] and "is one record" in notices[0]


def test_a_notice_for_a_record_over_lines_is_printed_once_and_not_again_on_a_second_run(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    append(workspace / "data" / "day1" / "seller_dnc.csv", '456DEF,"asked\nto stop",2026-12-20T10:00+10:00\n')
    capsys.readouterr()
    assert run(workspace, "run1").exit_code == EXIT_OK
    assert len(read_notices(capsys.readouterr().out)) == 1
    assert run(workspace, "run1b").exit_code == EXIT_OK
    assert read_notices(capsys.readouterr().out) == []
