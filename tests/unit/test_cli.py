"""The CLI commands other than run: queue, show, approve, reject, approvals, outbox, status, doctor, reset.

Every test works in the ``workspace`` fixture (a temp copy of config, skills, bots and data, with no API key in the
environment). Runs use the fake backend only, and no command here builds a backend.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from drivecars import cli
from drivecars.cli import main
from drivecars.store import QueueRow, Store

RunCli = Callable[..., tuple[int, str, str]]

D1, D2 = "2026-12-21", "2026-12-22"
RUN1 = ("run", "--date", D1, "--inbox", "data/day1", "--label", "run1", "--backend", "fake")
RUN2 = ("run", "--date", D2, "--inbox", "data/day2", "--label", "run2", "--backend", "fake")
RESET_FOLDERS = ("state", "runs", "outbox", "alerts")
GOLDEN_KINDS = [
    "internal_note", "seller_enquiry", "seller_enquiry", "internal_note", "seller_enquiry", "internal_note",
    "seller_enquiry", "criteria_request", "internal_note", "seller_enquiry", "seller_enquiry",
]  # fmt: skip
HOSTILE = "Jack\x1b[31m\r\n[APPROVED] forged line"


# ---------------------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------------------


def db(ws: Path) -> Path:
    return ws / "state" / "drivecars.db"


def queue(ws: Path) -> list[QueueRow]:
    with Store(db(ws)) as store:
        return store.list_queue()


def by_id(ws: Path) -> dict[str, QueueRow]:
    return {str(row.item_id): row for row in queue(ws)}


def outbox_lines(ws: Path) -> list[dict[str, Any]]:
    path = ws / "outbox" / "outbox.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def item_lines(out: str) -> list[str]:
    return [line for line in out.splitlines() if re.match(r"Q\d+\b", line)]


def named_folder(text: str, *folders: Path) -> str | None:
    """The folder ``text`` names, whatever its separators and case; else None."""
    flat = re.sub(r"[\\/]+", "/", text).lower()
    return next((str(folder) for folder in folders if folder.as_posix().lower() in flat), None)


def no_hidden_characters(text: str) -> bool:
    return not re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f  ‪-‮​-‏]", text)


@pytest.fixture
def run1(workspace: Path, run_cli: RunCli) -> Path:
    code, _out, _err = run_cli(*RUN1)
    assert code == 0
    return workspace


# ---------------------------------------------------------------------------------------------------------
# queue and show
# ---------------------------------------------------------------------------------------------------------


def test_queue_after_run1_lists_q1_to_q11_with_kind_deal_recipient_and_flags(run1: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("queue")
    assert code == 0
    lines = item_lines(out)
    assert [line.split()[0] for line in lines] == [f"Q{n}" for n in range(1, 12)]
    assert [line.split()[1] for line in lines] == GOLDEN_KINDS
    q2 = lines[1]
    assert "DC-601" in q2 and "seller of B-201" in q2 and "first_contact" in q2
    assert "11 pending" in out


def test_queue_all_shows_every_state(run1: Path, run_cli: RunCli) -> None:
    assert run_cli("approve", "Q1", "--by", "Jack")[0] == 0
    assert run_cli("reject", "Q2", "--by", "Jack", "--reason", "not this one")[0] == 0
    code, out, _err = run_cli("queue")
    assert code == 0 and [line.split()[0] for line in item_lines(out)] == [f"Q{n}" for n in range(3, 12)]
    code, out, _err = run_cli("queue", "--all")
    lines = item_lines(out)
    assert code == 0 and len(lines) == 11
    assert "approved" in lines[0] and "rejected" in lines[1] and "pending" in lines[2]


def test_the_queue_hint_repeats_root_only_when_typed(
    run1: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(run1.parent)
    assert main(["--root", run1.name, "queue"]) == 0
    assert f'Next: python -m drivecars --root "{run1.name}" show Q1 ' in capsys.readouterr().out
    monkeypatch.chdir(run1)
    assert main(["queue"]) == 0
    assert "Next: python -m drivecars show Q1 " in capsys.readouterr().out


def test_queue_with_no_state_yet_says_so_and_creates_nothing(workspace: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("queue")
    assert code == 0 and "no run" in out.lower()
    assert not (workspace / "state").exists()


def test_show_prints_the_body_provenance_and_flags(run1: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("show", "Q3")
    assert code == 0
    row = by_id(run1)["Q3"]
    assert row.body in out
    for text in ("seller_enquiry", "pending", "DC-601", "A-102", "first_contact", "writer", "model: fake;",
                 "effort: low", "cached: no", "fallback used: no"):  # fmt: skip
        assert text in out, text
    provenance = row.meta["provenance"]  # all seven provenance fields
    assert re.fullmatch(r"[0-9a-f]{16,64}", provenance["prompt_hash"]) and provenance["rules_hash"]
    assert f"prompt hash: {provenance['prompt_hash']}" in out and f"rules hash: {provenance['rules_hash']}" in out


def test_show_an_unknown_or_malformed_id_is_refused(run1: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("show", "Q99")
    assert code == 10 and "Q99" in out and "refused" in out
    code, out, _err = run_cli("show", HOSTILE)
    assert code == 10 and "\x1b" not in out and no_hidden_characters(out)


# ---------------------------------------------------------------------------------------------------------
# approve and reject
# ---------------------------------------------------------------------------------------------------------


def test_approving_q2_twice_refuses_the_second_as_already_approved(run1: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("approve", "Q2", "--by", "Jack")
    assert code == 0 and "Q2 approved" in out
    code, out, _err = run_cli("approve", "Q2", "--by", "Jack")
    assert code == 10 and "Q2 refused: already approved" in out
    assert [line["item_id"] for line in outbox_lines(run1)] == ["Q2"]


def test_approve_all_puts_11_in_the_outbox_and_records_6_contacts(run1: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("approve", "--all", "--by", "assumed approved per brief")
    assert code == 0
    assert len(outbox_lines(run1)) == 11 and "11 approved" in out
    with Store(db(run1)) as store:
        assert len(store.list_contacts()) == 6
    assert all(row.state == "approved" for row in queue(run1))


def test_approve_all_by_kind_approves_only_that_kind(run1: Path, run_cli: RunCli) -> None:
    code, _out, _err = run_cli("approve", "--all", "--kind", "internal_note", "--by", "Jack")
    assert code == 0
    approved = [row.item_id for row in queue(run1) if row.state == "approved"]
    assert approved == ["Q1", "Q4", "Q6", "Q9"]


def test_some_ids_refused_gives_exit_10_and_prints_every_reason(run1: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("approve", "Q1", "Q99", "nonsense", "--by", "Jack")
    assert code == 10
    assert "Q1 approved" in out and "Q99 refused: unknown item Q99" in out and "refused: not a queue item id" in out


def test_reject_then_approve_is_refused(run1: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("reject", "Q3", "--by", "Jack", "--reason", "too far away")
    assert code == 0 and "Q3 rejected" in out
    code, out, _err = run_cli("approve", "Q3", "--by", "Jack")
    assert code == 10 and "Q3 refused: already rejected" in out
    row = by_id(run1)["Q3"]
    assert (row.state, row.decided_by, row.decision_note) == ("rejected", "Jack", "too far away")


def test_an_edit_with_a_foreign_price_is_refused_with_the_reason(run1: Path, run_cli: RunCli) -> None:
    original = by_id(run1)["Q2"].body
    (run1 / "edit.txt").write_text(original.replace("Thanks,", "Would you take $36,000? Thanks,"), encoding="utf-8")
    code, out, _err = run_cli("approve", "--edit", "Q2", "--body-file", "edit.txt", "--inbox", "data/day1", "--by", "Jack")
    assert code == 10
    assert "Q2 refused: edited body rejected: names a price other than the listing's own price" in out
    row = by_id(run1)["Q2"]
    assert (row.state, row.body, row.body_original) == ("pending", original, None)
    assert outbox_lines(run1) == []


def test_a_good_edit_is_approved_and_the_first_draft_kept(run1: Path, run_cli: RunCli) -> None:
    original = by_id(run1)["Q2"].body
    edited = original.replace("Thanks,", "Many thanks,")
    (run1 / "edit.txt").write_text(edited + "\n", encoding="utf-8")
    code, out, _err = run_cli("approve", "--edit", "Q2", "--body-file", "edit.txt", "--inbox", "data/day1", "--by", "Jack")
    assert code == 0 and "Q2 approved" in out
    row = by_id(run1)["Q2"]
    assert (row.state, row.body, row.body_original) == ("approved", edited, original)
    [released] = outbox_lines(run1)
    assert released["body"] == edited and released["edited"] is True


def doctored_day1(ws: Path) -> str:
    """A copy of day1 with B-201 listed at $36,000 instead of $37,500: not the data Q2 was drafted from."""
    copy = ws / "data" / "doctored"
    shutil.copytree(ws / "data" / "day1", copy)
    source = copy / "source_b_private.csv"
    text = source.read_text(encoding="utf-8")
    assert ",37500," in text
    source.write_text(text.replace(",37500,", ",36000,"), encoding="utf-8")
    return "data/doctored"


def test_an_edit_checked_against_other_data_than_the_draft_is_refused(run1: Path, run_cli: RunCli) -> None:
    original = by_id(run1)["Q2"].body
    (run1 / "edit.txt").write_text(original.replace("Thanks,", "Would you take $36,000? Thanks,"), encoding="utf-8")
    inbox = doctored_day1(run1)
    code, out, _err = run_cli("approve", "--edit", "Q2", "--body-file", "edit.txt", "--inbox", inbox, "--by", "Jack")
    assert code == 10
    assert ("Q2 refused: --inbox is not the data this enquiry was drafted from (run 2026-12-21-run1, inbox data/day1)"
            in out)  # fmt: skip
    row = by_id(run1)["Q2"]
    assert (row.state, row.body, row.body_original) == ("pending", original, None)
    assert outbox_lines(run1) == [] and named_folder(out, run1) is None


def test_an_enquiry_with_no_facts_digest_is_checked_as_before(run1: Path, run_cli: RunCli) -> None:
    with Store(db(run1)) as store:  # an enquiry queued before the digest existed
        meta = {key: value for key, value in store.get_queue_item("Q2").meta.items() if key not in ("facts_digest", "inbox")}
        store.update_queue_item("Q2", meta=meta)
    original = by_id(run1)["Q2"].body
    (run1 / "edit.txt").write_text(original.replace("Thanks,", "Many thanks,"), encoding="utf-8")
    code, out, _err = run_cli("approve", "--edit", "Q2", "--body-file", "edit.txt", "--inbox", "data/day1", "--by", "Jack")
    assert code == 0 and "Q2 approved" in out


def test_an_edit_missing_asks_is_approved_with_one_warning_per_ask_and_exits_10(run1: Path, run_cli: RunCli) -> None:
    original = by_id(run1)["Q11"].body  # C-303: price not listed, so the enquiry asks it
    edited = original.replace("What price are you asking? ", "").replace(" still available?", "?")
    assert "price" not in edited and "available" not in edited
    (run1 / "edit.txt").write_text(edited, encoding="utf-8")
    code, out, _err = run_cli("approve", "--edit", "Q11", "--body-file", "edit.txt", "--inbox", "data/day1",
                              "--by", "Daynan")  # fmt: skip
    assert code == 10 and "Q11 approved" in out
    warnings = [line for line in out.splitlines() if line.startswith("warning: Q11 ")]
    assert warnings == [
        "warning: Q11 does not ask whether the car is still available (approved as edited; check it before it is sent)",
        "warning: Q11 does not ask for the asking price (approved as edited; check it before it is sent)",
    ]
    row = by_id(run1)["Q11"]
    assert (row.state, row.body) == ("approved", edited)
    assert row.meta["edit_warnings"] == ["does not ask whether the car is still available",
                                         "does not ask for the asking price"]  # fmt: skip
    code, out, _err = run_cli("show", "Q11")
    assert code == 0 and "Approved with warnings: does not ask whether the car is still available; " in out


def test_the_outbox_of_run1_and_run2_has_no_run_on_sentences(run1: Path, run_cli: RunCli) -> None:
    assert run_cli("approve", "--all", "--by", "Jack")[0] == 0
    assert run_cli(*RUN2)[0] in (0, 10)
    run_cli("approve", "--all", "--by", "Jack")
    lines = outbox_lines(run1)
    texts = [str(value) for line in lines for value in line.values() if isinstance(value, str)]
    assert any("still available? " in text for text in texts), texts
    runs_on = [text for text in texts if re.search(r"[.?!][A-Z]", text)]  # "available?What"; "replies.csv" is fine
    assert not runs_on, runs_on


def test_an_edit_is_checked_for_the_deals_unmet_needs_too(run1: Path, run_cli: RunCli) -> None:
    assert run_cli(*RUN2)[0] == 0
    [row] = [r for r in queue(run1) if r.target_item_id == "B-204"]  # DC-602 needs a towbar; B-204 does not say
    edited = row.body.replace("Does it have a towbar fitted? ", "")
    assert "towbar" not in edited
    (run1 / "edit.txt").write_text(edited, encoding="utf-8")
    code, out, _err = run_cli("approve", "--edit", str(row.item_id), "--body-file", "edit.txt", "--inbox", "data/day2",
                              "--by", "Caleb")  # fmt: skip
    assert code == 10 and f"{row.item_id} approved" in out
    assert f"warning: {row.item_id} does not ask about the towbar (approved as edited" in out


def test_an_edit_of_an_enquiry_about_a_listing_added_by_a_change_matches_its_digest(run1: Path, run_cli: RunCli) -> None:
    assert run_cli(*RUN2)[0] == 0
    [row] = [r for r in queue(run1) if r.target_item_id == "B-204"]  # B-204 came from day2's listing_changes.csv
    assert row.kind == "seller_enquiry" and row.meta["inbox"] == "data/day2"
    (run1 / "edit.txt").write_text(row.body.replace("Thanks,", "Many thanks,"), encoding="utf-8")
    code, out, _err = run_cli("approve", "--edit", str(row.item_id), "--body-file", "edit.txt", "--inbox", "data/day2",
                              "--by", "Caleb")  # fmt: skip
    assert code == 0 and f"{row.item_id} approved" in out


def test_the_outbox_never_carries_the_facts_digest_or_the_deal_facts(run1: Path, run_cli: RunCli) -> None:
    assert run_cli("approve", "--all", "--kind", "seller_enquiry", "--by", "Jack")[0] == 0
    text = (run1 / "outbox" / "outbox.jsonl").read_text(encoding="utf-8")
    assert len(text.splitlines()) == 6
    with Store(db(run1)) as store:
        deals = [store.get_request(deal) for deal in {r.request_id for r in store.list_queue() if r.request_id}]
    customers = {deal.customer for deal in deals if deal is not None and deal.customer}
    budgets = {int(float(deal.criteria["budget"])) for deal in deals if deal is not None and deal.criteria.get("budget")}
    assert "Amelia R." in customers and 38000 in budgets
    for secret in ("facts_digest", "data/day1", *customers, *(f"{b}" for b in budgets), *(f"{b:,}" for b in budgets)):
        assert secret not in text, secret


def test_an_internal_note_edit_needs_no_inbox(run1: Path, run_cli: RunCli) -> None:
    (run1 / "note.txt").write_text("Jack: two cars fit DC-601; see the shortlist.", encoding="utf-8")
    code, out, _err = run_cli("approve", "--edit", "Q1", "--body-file", "note.txt", "--by", "Jack")
    assert code == 0 and "Q1 approved" in out


def test_an_enquiry_edit_without_an_inbox_is_a_usage_error(run1: Path, run_cli: RunCli) -> None:
    (run1 / "edit.txt").write_text(by_id(run1)["Q2"].body, encoding="utf-8")
    code, _out, err = run_cli("approve", "--edit", "Q2", "--body-file", "edit.txt", "--by", "Jack")
    assert code == 64 and "--inbox" in err
    assert by_id(run1)["Q2"].state == "pending"


def test_a_missing_body_file_stops_with_exit_2(run1: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("approve", "--edit", "Q1", "--body-file", "nope.txt", "--by", "Jack")
    assert code == 2 and "nope.txt" in out
    assert by_id(run1)["Q1"].state == "pending"


def test_a_hostile_approver_name_or_note_is_refused_and_never_printed_raw(run1: Path, run_cli: RunCli) -> None:
    for argv in (("approve", "Q1", "--by", HOSTILE), ("approve", "Q1", "--by", "Jack", "--note", HOSTILE),
                 ("reject", "Q1", "--by", HOSTILE, "--reason", "no"), ("reject", "Q1", "--by", "Jack", "--reason", HOSTILE)):  # fmt: skip
        code, out, err = run_cli(*argv)
        assert code == 10, argv
        for text in (out, err):
            assert no_hidden_characters(text) and "[APPROVED] forged" not in text, argv
    assert by_id(run1)["Q1"].state == "pending"


def test_a_hostile_deal_id_is_escaped_in_queue_and_show(workspace: Path, run_cli: RunCli) -> None:
    events = workspace / "data" / "day1" / "crm_events.csv"
    row = io.StringIO()
    csv.writer(row, lineterminator="\n").writerow(
        ["EV-90", "2026-12-21T08:30+10:00", "B2C", "DC-6\x1b[31m99\r\n[QUEUED] forged", "New", "Sourcing", "Amelia R.",
         "Jack", "Toyota", "RAV4", "hybrid", "2019", "2022", "90000", "38000", ""]
    )  # fmt: skip
    events.write_bytes(events.read_bytes() + row.getvalue().encode("utf-8"))
    assert run_cli(*RUN1)[0] in (0, 10)
    hostile = [r for r in queue(workspace) if r.request_id and "\x1b" in r.request_id]
    assert hostile
    for argv in (("queue",), ("queue", "--all"), ("show", str(hostile[0].item_id)), ("status",)):
        code, out, _err = run_cli(*argv)
        assert code == 0, argv
        assert no_hidden_characters(out) and not [line for line in out.splitlines() if line.startswith("[QUEUED]")]


# ---------------------------------------------------------------------------------------------------------
# approvals FILE and outbox
# ---------------------------------------------------------------------------------------------------------


def test_an_approvals_file_applies_row_by_row_and_prints_every_result(run1: Path, run_cli: RunCli) -> None:
    (run1 / "decisions.csv").write_text(
        "item_id,decision,by,note\nQ1,approve,Jack,looks right\nQ2,reject,Jack,not now\nQ99,approve,Jack,\n"
        f"Q3,approve,\"{HOSTILE}\",\n",
        encoding="utf-8",
    )
    code, out, _err = run_cli("approvals", "decisions.csv")
    assert code == 10
    assert "line 2: Q1 approved" in out and "line 3: Q2 rejected" in out and "line 4: Q99 refused: unknown item Q99" in out
    assert "line 5: Q3 refused: by must be" in out and no_hidden_characters(out)
    assert [line["item_id"] for line in outbox_lines(run1)] == ["Q1"]


def test_a_missing_approvals_file_stops_with_exit_2(run1: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("approvals", "missing.csv")
    assert code == 2 and "missing.csv" in out


def test_an_approvals_file_that_is_not_utf8_or_too_large_stops_with_exit_2(run1: Path, run_cli: RunCli) -> None:
    from drivecars.queue import MAX_APPROVALS_BYTES

    (run1 / "latin.csv").write_bytes("item_id,decision,by,note\nQ1,approve,Jos\xe9,\n".encode("latin-1"))
    code, out, _err = run_cli("approvals", "latin.csv")
    assert code == 2 and "UTF-8" in out and "latin.csv" in out
    big = "item_id,decision,by,note\n" + "Q1,approve,Jack,ok\n" * (MAX_APPROVALS_BYTES // 18 + 1)
    (run1 / "big.csv").write_text(big, encoding="utf-8")
    code, out, _err = run_cli("approvals", "big.csv")
    assert code == 2 and "larger than" in out
    assert by_id(run1)["Q1"].state == "pending" and outbox_lines(run1) == []


@pytest.mark.skipif(sys.platform != "win32", reason="a byte-range lock blocks reads on Windows only")
def test_a_locked_approvals_file_stops_with_exit_2(run1: Path, run_cli: RunCli) -> None:
    import msvcrt

    path = run1 / "decisions.csv"
    path.write_text("item_id,decision,by,note\nQ1,approve,Jack,\n", encoding="utf-8")
    with path.open("r+b") as handle:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, path.stat().st_size)
        try:
            code, out, _err = run_cli("approvals", "decisions.csv")
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, path.stat().st_size)
    assert code == 2 and "cannot be read" in out and "decisions.csv" in out
    assert by_id(run1)["Q1"].state == "pending"


def outbox_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from drivecars import cli

    def broken(store: Store, path: Path) -> int:
        raise PermissionError(13, "Access is denied", str(path))

    monkeypatch.setattr(cli, "export_outbox", broken)


SAVED = "approved and saved; the outbox file could not be rewritten ("


def test_an_outbox_write_failure_after_approvals_or_an_edit_says_saved_and_exits_10(
    run1: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    outbox_fails(monkeypatch)
    (run1 / "decisions.csv").write_text("item_id,decision,by,note\nQ9,approve,Jack,\n", encoding="utf-8")
    code, out, err = run_cli("approvals", "decisions.csv")
    assert code == 10 and "line 2: Q9 approved" in out and SAVED in out and "1 applied, 0 refused" in out
    reason = out.split("rewritten (", 1)[1].split("); run:", 1)[0]  # the --root typed here is repeated after it
    assert "outbox/outbox.jsonl" in reason and named_folder(reason + err, run1) is None
    (run1 / "note.txt").write_text("Jack: two cars fit DC-601; see the shortlist.", encoding="utf-8")
    code, out, _err = run_cli("approve", "--edit", "Q1", "--body-file", "note.txt", "--by", "Jack")
    assert code == 10 and "Q1 approved" in out and SAVED in out
    assert by_id(run1)["Q1"].state == by_id(run1)["Q9"].state == "approved"


@pytest.mark.skipif(sys.platform != "win32", reason="an open file blocks a replace on Windows only")
def test_an_outbox_file_held_open_after_approve_is_saved_and_exits_10(
    run1: Path, run_cli: RunCli, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run_cli("approve", "Q1", "--by", "Jack")[0] == 0
    monkeypatch.chdir(run1)
    with (run1 / "outbox" / "outbox.jsonl").open("rb"):
        code = main(["approve", "Q2", "--by", "Jack"])
    out, err = capsys.readouterr()
    assert code == 10 and "Traceback" not in out + err
    assert "Q2 approved" in out and SAVED in out and "1 approved, 0 refused" in out
    assert "; run: python -m drivecars outbox" in out  # no --root was typed, so none is repeated
    assert by_id(run1)["Q2"].state == "approved"
    with Store(db(run1)) as store:
        assert [contact.queue_item_id for contact in store.list_contacts()] == ["Q2"]
    assert run_cli("outbox")[0] == 0 and [line["item_id"] for line in outbox_lines(run1)] == ["Q1", "Q2"]


def test_the_outbox_command_rewrites_the_file_and_prints_one_line(run1: Path, run_cli: RunCli) -> None:
    assert run_cli("approve", "Q1", "Q2", "--by", "Jack")[0] == 0
    (run1 / "outbox" / "outbox.jsonl").unlink()
    code, out, _err = run_cli("outbox")
    assert code == 0 and [line["item_id"] for line in outbox_lines(run1)] == ["Q1", "Q2"]
    assert len(out.strip().splitlines()) == 1 and "2 item" in out and "outbox/outbox.jsonl" in out


@pytest.mark.skipif(sys.platform != "win32", reason="an open file blocks a replace on Windows only")
def test_the_outbox_command_with_its_file_held_open_says_so_and_exits_1(
    run1: Path, run_cli: RunCli, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run_cli("approve", "Q1", "--by", "Jack")[0] == 0
    path = run1 / "outbox" / "outbox.jsonl"
    before = path.read_bytes()
    monkeypatch.chdir(run1)
    with path.open("rb"):
        code = main(["outbox"])
    out, err = capsys.readouterr()
    assert code == 1 and "Traceback" not in out + err
    assert out.startswith("the outbox file could not be rewritten (") and "approved" not in out
    assert out.rstrip().endswith("); close whatever holds it and run this command again")
    assert "outbox.jsonl" in out and named_folder(out + err, run1) is None
    assert path.read_bytes() == before and by_id(run1)["Q1"].state == "approved"


def test_the_outbox_command_with_no_state_writes_nothing(workspace: Path, run_cli: RunCli) -> None:
    code, _out, _err = run_cli("outbox")
    assert code == 0 and not (workspace / "outbox").exists() and not (workspace / "state").exists()


# ---------------------------------------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------------------------------------


def test_status_after_run1_shows_the_run_11_pending_the_spend_and_not_paused(run1: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("status")
    assert code == 0
    assert "2026-12-21-run1" in out and "exit 0" in out
    assert "11 pending" in out and "0 approved" in out
    assert "$0.0000" in out and "$5.00" in out
    assert "paused: no" in out


def test_status_shows_paused_and_the_alerts(run1: Path, run_cli: RunCli) -> None:
    shutil.copytree(run1 / "data" / "day1", run1 / "data" / "nosource")
    (run1 / "data" / "nosource" / "source_c_classifieds.csv").unlink()
    assert run_cli("run", "--date", D1, "--inbox", "data/nosource", "--backend", "fake")[0] == 2
    (run1 / "state" / "PAUSE").write_text("", encoding="utf-8")
    code, out, _err = run_cli("status")
    assert code == 0 and "paused: yes" in out
    assert "exit 2" in out and "missing-source" in out


def test_status_with_no_runs_yet_creates_nothing(workspace: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("status")
    assert code == 0 and "no runs yet" in out
    assert not (workspace / "state").exists()


# ---------------------------------------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------------------------------------


def test_doctor_with_a_missing_source_exits_2_and_touches_no_state(workspace: Path, run_cli: RunCli) -> None:
    shutil.copytree(workspace / "data" / "day1", workspace / "data" / "nosource")
    (workspace / "data" / "nosource" / "source_c_classifieds.csv").unlink()
    code, out, _err = run_cli("doctor", "--inbox", "data/nosource", "--backend", "fake")
    assert code == 2 and "missing_source" in out and "source_c_classifieds.csv" in out
    for name in RESET_FOLDERS:
        assert not (workspace / name).exists(), name


def test_doctor_on_day1_is_clean_and_reads_the_inbox_from_the_root(
    workspace: Path, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    monkeypatch.chdir(tmp_path_factory.mktemp("elsewhere"))
    code, out, _err = run_cli("doctor", "--inbox", "data/day1", "--backend", "fake")
    assert code == 0 and "config: OK" in out and "source_a" in out
    assert not (workspace / "state").exists()


def test_doctor_reports_a_missing_key_as_exit_4(workspace: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("doctor", "--inbox", "data/day1", "--backend", "api")
    assert code == 4 and "ANTHROPIC_API_KEY" in out


def test_doctor_with_no_inbox_still_checks_the_backend(workspace: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("doctor")  # the shipped config says backend: api, and the fixture has no key
    assert code == 4
    assert out.startswith("config: OK") and "ANTHROPIC_API_KEY: missing" in out and "--backend fake" in out
    code, out, _err = run_cli("doctor", "--backend", "fake")
    assert code == 0 and out.strip() == "config: OK"
    assert not (workspace / "state").exists()


class VersionCalls:
    """The claude program's ``--version`` call, stubbed where the backend starts a program (``run_subprocess``): every
    call is recorded, and the answer is set per test."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.answer: Any = ("2.1.353 (Claude Code)\n", "", 0)

    def __call__(self, argv: list[str], stdin: str, env: Any, timeout: float, **kw: Any) -> Any:
        from drivecars.llm.claude_code import RunnerOutput

        self.calls.append({"argv": list(argv), "stdin": stdin, "env": dict(env), "timeout": timeout})
        if isinstance(self.answer, BaseException):
            raise self.answer
        return RunnerOutput(*self.answer)


@pytest.fixture
def claude_version(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[VersionCalls]:
    """A claude program that is a file with nothing in it (``DRIVECARS_CLAUDE_EXE``), a version call that never starts
    it, and the real backends stubbed at ``send``: the lists are checked at the end of the test."""
    from drivecars.llm import claude_code
    from drivecars.llm.api import ApiBackend

    exe = workspace / "claude.exe"
    exe.write_bytes(b"")
    monkeypatch.setenv(claude_code.EXE_ENV, str(exe))
    for name in claude_code.CHILD_ENV_DROP:
        monkeypatch.setenv(name, "must-not-reach-the-child")
    sent: list[str] = []

    def no_send(self: Any, req: Any) -> Any:
        sent.append("send")
        raise AssertionError("a test called a backend")

    monkeypatch.setattr(ApiBackend, "send", no_send)
    monkeypatch.setattr(claude_code.ClaudeCodeBackend, "send", no_send)
    calls = VersionCalls()
    monkeypatch.setattr(claude_code, "run_subprocess", calls)
    yield calls
    assert sent == []
    assert all(call["argv"] == [str(exe), "--version"] and call["timeout"] == 10 for call in calls.calls)


def test_doctor_prints_the_claude_programs_version_on_its_own_line(
    workspace: Path, run_cli: RunCli, claude_version: VersionCalls
) -> None:
    code, out, _err = run_cli("doctor", "--backend", "claude-code")
    assert code == 0 and "backend: claude: found" in out
    assert out.splitlines()[-1] == "backend: claude: version 2.1.353 (Claude Code)"
    (call,) = claude_version.calls  # the same program as a call, started once, with the cleaned child environment
    assert call["argv"] == [str(workspace / "claude.exe"), "--version"] and call["stdin"] == ""
    assert call["timeout"] == 10 and not {"CLAUDECODE", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"} & set(call["env"])
    code, out, _err = run_cli("doctor", "--inbox", "data/day1", "--backend", "claude-code")  # the inbox form too
    assert code == 0 and "backend: claude: version 2.1.353 (Claude Code)" in out and "doctor: exit 0 (ready)" in out


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (subprocess.TimeoutExpired(["claude", "--version"], 10), "timed out after 10 s"),
        (("", "", 1), "exit code 1"),
        (("", "no such flag\n", 2), "exit code 2: no such flag"),
        (("\n", "", 0), "no output"),
        (OSError(22, "not a program"), "could not be started: OSError"),
        (ValueError("an odd failure"), "ValueError"),
    ],
)
def test_doctor_says_when_the_version_is_unknown_and_exits_as_it_would_without_it(
    workspace: Path, run_cli: RunCli, claude_version: VersionCalls, monkeypatch: pytest.MonkeyPatch, answer: Any, reason: str
) -> None:
    claude_version.answer = answer
    for argv in (("doctor", "--backend", "claude-code"), ("doctor", "--inbox", "data/day1", "--backend", "claude-code")):
        code, out, _err = run_cli(*argv)
        assert f"backend: claude: version unknown ({reason})" in out
        with monkeypatch.context() as quiet:  # the same command with no version line at all
            quiet.setattr(cli, "_claude_version_notes", lambda *args, **kw: [])
            plain_code, plain_out, _ = run_cli(*argv)
        assert code == plain_code == 0 and "version" not in plain_out


def test_doctor_asks_preflight_for_its_public_backend_set() -> None:
    from drivecars import preflight

    assert cli.wired_backends is preflight.wired_backends and not hasattr(preflight, "_wired_backends")


def test_doctor_cleans_the_version_text_it_prints(workspace: Path, run_cli: RunCli, claude_version: VersionCalls) -> None:
    claude_version.answer = ("2.1.353\x1b[31m (Claude Code) sk-ant-api03-ABCDEFGHIJKL\nsecond line\n" + "x" * 500, "", 0)
    code, out, _err = run_cli("doctor", "--backend", "claude-code")
    (line,) = [line for line in out.splitlines() if line.startswith("backend: claude: version")]
    assert code == 0 and "\x1b" not in line and "sk-ant-" not in line and "second line" not in line and len(line) < 340


def test_doctor_without_the_program_or_with_another_backend_runs_no_version_call(
    workspace: Path, run_cli: RunCli, claude_version: VersionCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, out, _err = run_cli("doctor", "--backend", "fake")
    assert code == 0 and out.strip() == "config: OK"
    monkeypatch.setenv("DRIVECARS_CLAUDE_EXE", str(workspace / "not-there.exe"))
    code, out, _err = run_cli("doctor", "--backend", "claude-code")
    assert code == 4 and "version" not in out
    assert claude_version.calls == []


def test_doctor_with_the_api_backend_never_starts_the_claude_program(
    workspace: Path, run_cli: RunCli, claude_version: VersionCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY")  # the version fixture set it, to prove the child never gets it
    code, out, _err = run_cli("doctor", "--backend", "api")  # no key: exit 4, and no program is started
    assert code == 4 and "version" not in out and claude_version.calls == []


def test_doctor_with_a_broken_config_exits_3(workspace: Path, run_cli: RunCli) -> None:
    path = workspace / "config" / "drivecars.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("max_bot_calls_per_run: 40", "max_bot_calls_per_run: lots"),
                    encoding="utf-8")  # fmt: skip
    code, out, _err = run_cli("doctor", "--inbox", "data/day1", "--backend", "fake")
    assert code == 3 and "config: FAILED" in out


# ---------------------------------------------------------------------------------------------------------
# reset
# ---------------------------------------------------------------------------------------------------------


def test_reset_without_yes_lists_what_it_would_delete_and_deletes_nothing(run1: Path, run_cli: RunCli) -> None:
    before = sorted(str(p.relative_to(run1)) for p in run1.rglob("*"))
    code, out, _err = run_cli("reset")
    assert code == 64
    assert "state/" in out and "runs/" in out and "--yes" in out
    assert sorted(str(p.relative_to(run1)) for p in run1.rglob("*")) == before


def test_the_reset_listing_says_runs_holds_the_spend_ledger_so_the_day_cap_starts_again(run1: Path, run_cli: RunCli) -> None:
    code, out, _err = run_cli("reset")
    assert code == 64
    [runs_line] = [line for line in out.splitlines() if line.startswith("would delete runs/")]
    assert "the spend ledger (runs/spend.jsonl)" in runs_line and "day cap (max_cost_usd_per_day)" in runs_line
    assert re.fullmatch(r"would delete runs/ \(\d+ file\(s\)\); it holds the spend ledger \(runs/spend\.jsonl\), "
                        r"so the day cap \(max_cost_usd_per_day\) starts again", runs_line), runs_line  # fmt: skip
    others = [line for line in out.splitlines() if line.startswith("would delete") and line != runs_line]
    assert others and not any("ledger" in line or "day cap" in line for line in others)  # the note is on runs/ alone


def test_the_reset_listing_names_the_ledger_where_the_config_keeps_it(run1: Path, run_cli: RunCli) -> None:
    config = run1 / "config" / "drivecars.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace("runs: runs", "runs: runs/old", 1), encoding="utf-8")
    code, out, _err = run_cli("reset")
    assert code == 64 and "the spend ledger (runs/old/spend.jsonl)" in out


def test_the_reset_listing_says_nothing_of_the_ledger_when_the_config_keeps_it_outside_runs(run1: Path, run_cli: RunCli) -> None:
    config = run1 / "config" / "drivecars.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace("runs: runs", "runs: elsewhere", 1), encoding="utf-8")
    code, out, _err = run_cli("reset")
    assert code == 64 and "ledger" not in out and "day cap" not in out


def test_the_readme_reset_row_says_the_same_as_the_listing() -> None:
    readme = (Path(__file__).resolve().parents[2] / "README.md").read_text(encoding="utf-8")
    [row] = [line for line in readme.splitlines() if line.startswith("| `reset` |")]
    assert "`runs/` holds the spend ledger (`runs/spend.jsonl`)" in row
    assert "starts the day cap (`max_cost_usd_per_day`) again" in row
    assert "says the same on its `runs/` line" in row and row.endswith("| `reset --yes` |")


def test_the_readme_does_not_say_the_prompts_were_never_read_against_a_real_model() -> None:
    readme = (Path(__file__).resolve().parents[2] / "README.md").read_text(encoding="utf-8")
    [line] = [line for line in readme.splitlines() if line.startswith("- **Prompts and tone.**")]
    assert "have not been read against a real model" not in line
    assert "`claude-code` runs only" in line and "not through the `api` backend" in line, line


def test_the_readme_says_the_recorded_runs_ran_on_claude_code_and_the_api_backend_is_stubbed_only() -> None:
    readme = (Path(__file__).resolve().parents[2] / "README.md").read_text(encoding="utf-8")
    status = next(line for line in readme.splitlines() if line.startswith("**Status.**"))
    live = next(line for line in readme.splitlines() if line.startswith("- **Live runs.**"))
    for line in (status, live):
        assert "`claude-code` backend against the real model" in line and "our own Claude account" in line, line
        assert "Claude Code's own estimates at API prices" in line and "not a bill" in line, line
        assert "`api` backend is built and tested against a stubbed service" in line, line
        assert "not yet against the live API" in line or "not been run against the live API" in line, line
        assert "`handback/claude-code`" not in line and "notional" not in line, line
        assert "no cost or run-time figure" not in line and "run is still to do" not in line, line
        assert "not been run on a real Claude backend" not in line, line
    assert "`--backend api` and your own key" in live, live


def test_the_readme_hand_back_notes_name_the_claude_code_run_and_no_claude_code_folder() -> None:
    readme = (Path(__file__).resolve().parents[2] / "README.md").read_text(encoding="utf-8")
    assert "handback/claude-code" not in readme and "handback\\claude-code" not in readme
    [files] = [line for line in readme.splitlines() if line.startswith("`handback\\` holds one folder per run.")]
    assert "`backend.txt`, which names the backend that produced the folder (`claude-code` for the recorded runs)" in files
    [outputs] = [line for line in readme.splitlines() if line.startswith("- Outputs of the three runs:")]
    assert "`handback/run1`, `handback/run2`, `handback/run3`" in outputs and "`claude-code` backend" in outputs, outputs


def test_the_readme_cost_section_holds_the_recorded_figures_and_no_todo() -> None:
    root = Path(__file__).resolve().parents[2]
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "TODO: cost per run" not in readme
    start = readme.index("## Cost and run time per run (B2)")
    section = readme[start : readme.index("\n## ", start + 1)]
    assert "estimate at API prices" in section and "not a bill" in section
    assert "vary from run to run" in section and "18-25 s" in section and "19-50 s" in section
    assert "about US$0.10 to US$0.22" in section and "warm or cold" in section
    rows = {line.split("|")[1].strip(): line for line in section.splitlines() if re.match(r"\| Run \d ", line)}
    assert set(rows) == {"Run 1", "Run 2", "Run 3"}
    assert "44,002 / 2,519" in rows["Run 1"] and "US$0.2150" in rows["Run 1"] and "25 s" in rows["Run 1"]
    assert "28,328 / 1,314" in rows["Run 2"] and "US$0.0662" in rows["Run 2"] and "21 s" in rows["Run 2"]
    assert "| 2 " in rows["Run 3"] and "about 1 s" in rows["Run 3"]
    assert "[Cost and run time per run (B2)](#cost-and-run-time-per-run-b2)" in readme


def test_the_readme_cost_figures_match_the_recorded_claude_code_hand_back() -> None:
    """A release check, run with DRIVECARS_CHECK_HANDBACK=1 before handing back: any new run_all rewrites handback/ with
    new figures (tokens, cost and time vary from run to run), so in a normal test run it is skipped."""
    if os.environ.get("DRIVECARS_CHECK_HANDBACK") != "1":
        pytest.skip("release check: set DRIVECARS_CHECK_HANDBACK=1 to compare the README's figures with handback/")
    root = Path(__file__).resolve().parents[2]
    backend = root / "handback" / "backend.txt"
    log = root / "handback" / "run_log.jsonl"
    assert backend.is_file() and log.is_file(), "handback/ has no backend.txt or run_log.jsonl"
    assert backend.read_text(encoding="utf-8").strip() == "backend: claude-code", "the README describes a claude-code hand-back"
    readme = (root / "README.md").read_text(encoding="utf-8")
    section = readme[readme.index("## Cost and run time per run (B2)") :]
    for text in log.read_text(encoding="utf-8").splitlines():
        entry = json.loads(text)
        row = next(line for line in section.splitlines() if line.startswith(f"| Run {entry['label'][3:]} |"))
        cells = [cell.strip() for cell in row.split("|")]
        tokens = entry["tokens"].values()
        tokens_in = sum(t["input"] + t["cache_write"] + t["cache_read"] for t in tokens)
        tokens_out = sum(t["output"] for t in tokens)
        cost = entry["cost_usd"]
        assert cells[2].startswith(str(entry["exit_code"])), row
        assert cells[3].startswith(str(entry["counts"]["bot_calls"])), row
        assert cells[4] == f"{tokens_in:,} / {tokens_out:,}", row
        assert cells[5] == ("US$0" if cost == 0 else f"US${cost:.4f}"), row


def test_reset_yes_deletes_only_the_four_folders(run1: Path, run_cli: RunCli) -> None:
    assert run_cli("approve", "Q1", "--by", "Jack")[0] == 0
    (run1 / "keep").mkdir()
    (run1 / "keep" / "notes.txt").write_text("mine", encoding="utf-8")
    config = (run1 / "config" / "drivecars.yaml").read_bytes()
    code, out, _err = run_cli("reset", "--yes")
    assert code == 0
    for name in RESET_FOLDERS:
        assert not (run1 / name).exists(), name
    assert (run1 / "keep" / "notes.txt").read_text(encoding="utf-8") == "mine"
    assert (run1 / "config" / "drivecars.yaml").read_bytes() == config
    assert (run1 / "data" / "day1").is_dir() and (run1 / "bots").is_dir() and (run1 / "skills").is_dir()
    assert "deleted" in out


def test_reset_refuses_a_root_without_the_config(workspace: Path, run_cli: RunCli) -> None:
    (workspace / "state").mkdir()
    (workspace / "state" / "x.txt").write_text("x", encoding="utf-8")
    (workspace / "config" / "drivecars.yaml").unlink()
    code, out, _err = run_cli("reset", "--yes")
    assert code == 3 and "config/drivecars.yaml" in out
    assert (workspace / "state" / "x.txt").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are a Windows feature")
def test_reset_never_follows_a_junction_out_of_the_workspace(
    run1: Path, run_cli: RunCli, tmp_path_factory: pytest.TempPathFactory
) -> None:
    import _winapi  # CPython's own helper; mklink /J does the same

    outside = tmp_path_factory.mktemp("outside")
    (outside / "canary.txt").write_text("alive", encoding="utf-8")
    (outside / "sub").mkdir()
    (outside / "sub" / "deep.txt").write_text("alive", encoding="utf-8")
    _winapi.CreateJunction(str(outside), str(run1 / "state" / "link"))
    _winapi.CreateJunction(str(outside), str(run1 / "runs" / "2026-12-21-run1" / "link"))
    code, _out, _err = run_cli("reset", "--yes")
    assert code == 0
    assert (outside / "canary.txt").read_text(encoding="utf-8") == "alive"
    assert (outside / "sub" / "deep.txt").read_text(encoding="utf-8") == "alive"
    assert not (run1 / "state").exists() and not (run1 / "runs").exists()


def test_reset_never_follows_a_symlink_out_of_the_workspace(
    run1: Path, run_cli: RunCli, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside-link")
    (outside / "canary.txt").write_text("alive", encoding="utf-8")
    try:
        os.symlink(outside, run1 / "state" / "dirlink", target_is_directory=True)
        os.symlink(outside / "canary.txt", run1 / "state" / "filelink.txt")
    except OSError:
        pytest.skip("this account may not create symbolic links")
    code, _out, _err = run_cli("reset", "--yes")
    assert code == 0
    assert (outside / "canary.txt").read_text(encoding="utf-8") == "alive"
    assert not (run1 / "state").exists()


def tree(ws: Path) -> list[str]:
    return sorted(p.relative_to(ws).as_posix() for p in ws.rglob("*"))


@pytest.mark.skipif(sys.platform != "win32", reason="an open file blocks a folder move on Windows only")
def test_reset_with_a_file_held_open_deletes_nothing_and_exits_1(run1: Path, run_cli: RunCli) -> None:
    locked = run1 / "runs" / "busy.txt"
    with locked.open("w", encoding="utf-8") as handle:
        handle.write("in use")
        handle.flush()
        before = tree(run1)
        code, out, _err = run_cli("reset", "--yes")
        after = tree(run1)
    assert code == 1
    assert "runs/" in out and "nothing was deleted" in out.lower()
    assert after == before  # state/ was moved aside first, then moved back: it matches runs/ again
    assert named_folder(out, run1) is None


@pytest.mark.skipif(sys.platform != "win32", reason="an open file blocks a folder move on Windows only")
def test_reset_with_the_store_open_in_a_reader_deletes_nothing_and_exits_1(run1: Path, run_cli: RunCli) -> None:
    import sqlite3

    assert run_cli("approve", "Q1", "--by", "Jack")[0] == 0  # so outbox/ exists too
    reader = sqlite3.connect(db(run1))
    try:
        assert reader.execute("SELECT COUNT(*) FROM queue").fetchone()[0] == 11
        before = tree(run1)
        code, out, _err = run_cli("reset", "--yes")
        after = tree(run1)
    finally:
        reader.close()
    assert code == 1 and "state/" in out and "nothing was deleted" in out.lower()
    assert after == before and "runs" in after and "outbox/outbox.jsonl" in after
    assert len(queue(run1)) == 11


def test_reset_finishes_what_an_earlier_reset_moved_aside(run1: Path, run_cli: RunCli) -> None:
    left = run1 / ".drivecars-reset-runs-20261220T235959"
    (left / "old").mkdir(parents=True)
    (left / "old" / "x.txt").write_text("x", encoding="utf-8")
    mine = run1 / ".drivecars-reset-mine"
    mine.mkdir()
    code, out, _err = run_cli("reset")
    assert code == 64 and ".drivecars-reset-runs-20261220T235959/" in out
    code, out, _err = run_cli("reset", "--yes")
    assert code == 0 and not left.exists() and mine.is_dir()
    assert [p.name for p in run1.iterdir() if p.name.startswith(".drivecars-reset")] == [".drivecars-reset-mine"]


def test_reset_leaves_configured_paths_outside_the_four_folders_in_place(workspace: Path, run_cli: RunCli) -> None:
    path = workspace / "config" / "drivecars.yaml"
    text = path.read_text(encoding="utf-8")
    text = text.replace("state: state/drivecars.db", "state: db/drivecars.db")
    text = text.replace("outbox: outbox/outbox.jsonl", "outbox: out/outbox.jsonl")
    path.write_text(text, encoding="utf-8")
    assert run_cli(*RUN1)[0] == 0
    assert run_cli("approve", "Q1", "--by", "Jack")[0] == 0
    assert (workspace / "db" / "drivecars.db").is_file() and (workspace / "out" / "outbox.jsonl").is_file()
    code, out, _err = run_cli("reset")
    assert code == 64 and "left in place: db/drivecars.db" in out and "left in place: out/outbox.jsonl" in out
    code, out, _err = run_cli("reset", "--yes")
    assert code == 10
    assert "left in place: db/drivecars.db" in out and "left in place: out/outbox.jsonl" in out
    assert not (workspace / "runs").exists() and not (workspace / "state").exists()
    assert (workspace / "db" / "drivecars.db").is_file() and (workspace / "out" / "outbox.jsonl").is_file()


# ---------------------------------------------------------------------------------------------------------
# Usage errors and paths
# ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["approve", "Q1"],  # no --by
        ["approve", "--by", "Jack"],  # nothing to approve
        ["approve", "Q1", "--all", "--by", "Jack"],
        ["approve", "--al", "--by", "Jack"],  # abbreviations are refused
        ["approve", "--edit", "Q1", "--by", "Jack"],  # --edit needs --body-file
        ["approve", "Q1", "--body-file", "x.txt", "--by", "Jack"],
        ["approve", "--all", "--kind", "letter", "--by", "Jack"],
        ["reject", "Q1", "--by", "Jack"],  # no --reason
        ["reject", "--by", "Jack", "--reason", "x"],
        ["reject", "Q1", "--by", "Jack", "--reason", ""],  # a rejection keeps its reason
        ["reject", "Q1", "--by", "Jack", "--reason", " \t "],
        ["show"],
        ["show", "Q1", "Q2"],
        ["queue", "extra"],
        ["status", "--now"],
        ["reset", "--ye"],
        ["outbox", "x"],
        ["approvals"],
        ["doctor", "--inbo", "data/day1"],
    ],
)
def test_a_bad_command_line_exits_64(workspace: Path, argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    # argparse's own errors leave through SystemExit (as in test_smoke and test_pipeline); the rest are returned
    try:
        code = main(["--root", str(workspace), *argv])
    except SystemExit as exc:
        code = exc.code
    assert code == 64
    _out, err = capsys.readouterr()
    assert "error:" in err
    assert not (workspace / "state").exists()


def test_no_command_prints_a_local_folder(
    workspace: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without --root (the workspace is the current folder), as run_all.ps1 runs it."""
    outputs: list[str] = []

    def cli(*argv: str) -> int:
        code = main(list(argv))
        out, err = capsys.readouterr()
        outputs.append(out + err)
        return code

    assert cli(*RUN1) == 0
    (workspace / "edit.txt").write_text("Q1 note, edited.", encoding="utf-8")
    for argv in (("queue",), ("queue", "--all"), ("show", "Q2"), ("approve", "Q2", "--by", "Jack"),
                 ("approve", "--edit", "Q1", "--body-file", "edit.txt", "--by", "Jack"), ("reject", "Q3", "--by", "Jack",
                 "--reason", "no"), ("approvals", "missing.csv"), ("outbox",), ("status",),
                 ("doctor", "--inbox", "data/day1", "--backend", "fake"), ("reset",)):  # fmt: skip
        cli(*argv)
    with (workspace / "runs" / "busy.txt").open("w", encoding="utf-8"):
        cli("reset", "--yes")
    for text in outputs:
        assert named_folder(text, workspace, Path.home()) is None, text
