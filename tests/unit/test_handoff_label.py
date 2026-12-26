"""The hand-off's "Written by" label says who wrote what.

A hand-off's summary is code text: the pack's ``templates.handoff_summary`` when it passes the checks, else a code
line. The triage bot only supplies the intents (and when no bot answered, the code's own patterns do). So the label
reads "template, intents from triage (<model>)", "code, intents from triage (<model>)", or, with no bot answer,
"template, intents from code patterns". Every other item keeps the label it had. A hand-off saved before the two
parts were kept says "not recorded": nothing in it tells who wrote the summary.

Roles are tested on a scripted client; the files, ``show`` and the model name on a fake run of the brief's data.
"""

from __future__ import annotations

import dataclasses
import re
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

import test_pipeline as tp
from drivecars import pipeline, report, words
from drivecars.cli import main
from drivecars.config import Loaded
from drivecars.llm.base import LLMResult, failed
from drivecars.llm.fake import FakeBackend
from drivecars.roles import TEMPLATE, TriageOutcome, triage
from drivecars.store import Store
from test_roles import Script, ctx, item, loaded, reply
from test_rules import D2 as DAY2
from test_rules import DC601, DC602

LABEL = "template, intents from triage"
NOT_RECORDED = "not recorded"
A103_REPLY = "Yes still available. $43k if you pay a deposit today."
A103_TEMPLATE_SUMMARY = (
    "A-103 (Sydney dealer, 2021 Ford Ranger XLT 4x4, listed $44,500) says it is still available, offers $43,000 and "
    "asks for a deposit. Price negotiation and deposit request; needs you."
)
A103_CODE_SUMMARY = (
    "A-103 (Sydney dealer, listed $44,500) says it is still available, offers $43,000 and asks for a deposit. "
    "Price negotiation and deposit request; needs you."
)


def a103(client: Any, ld: Loaded | None = None) -> TriageOutcome:
    return triage(reply("A-103", A103_REPLY), ctx(client, DAY2, ld), item=item("A-103"), deal=DC602)


def with_template(text: str | None) -> Loaded:
    """The shipped config with ``templates.handoff_summary`` replaced, or taken out when ``text`` is None."""
    ld = loaded()
    templates = {name: value for name, value in ld.rules.templates.items() if name != "handoff_summary"}
    if text is not None:
        templates["handoff_summary"] = text
    return dataclasses.replace(ld, rules=ld.rules.model_copy(update={"templates": templates}))


# -- who wrote the summary, who read the reply ------------------------------------------------------------------------


def test_a_summary_the_template_wrote_says_template_and_names_the_bot_that_read_the_reply() -> None:
    out = a103(Script({"intents": ["available", "negotiate", "deposit_request"]}))
    assert out.summary == A103_TEMPLATE_SUMMARY
    assert (out.text_by, out.intents_by) == ("template", "triage")


def test_a_pack_with_no_handoff_summary_template_gets_the_code_line_and_says_code() -> None:
    out = a103(Script({"intents": ["available", "negotiate", "deposit_request"]}), with_template(None))
    assert out.summary == A103_CODE_SUMMARY
    assert (out.text_by, out.intents_by) == ("code", "triage")


def test_a_template_that_cannot_be_rendered_falls_back_to_the_code_line_and_says_code() -> None:
    broken = with_template("{id:,.0f} {said}")  # a number format on text: it cannot be rendered
    out = a103(Script({"intents": ["available", "negotiate", "deposit_request"]}), broken)
    assert out.summary == A103_CODE_SUMMARY
    assert (out.text_by, out.intents_by) == ("code", "triage")


def test_a_reply_about_a_listing_not_in_the_files_has_only_the_code_line() -> None:
    out = triage(reply("Z-999", "Is it still for sale? What's the price?"), ctx(Script({"intents": ["question"]}), DAY2))
    assert out.summary.startswith("Z-999 (listing not in today's files) ")
    assert (out.text_by, out.intents_by) == ("code", "triage")


def test_with_no_bot_answer_the_code_patterns_read_the_reply() -> None:
    out = a103(Script(failed("stub", "timeout", "no answer")))
    assert out.used_fallback and out.summary_by == TEMPLATE  # unchanged: the field the queue row's bot comes from
    assert out.intents == ("negotiate", "deposit_request")
    assert out.summary == (
        "A-103 (Sydney dealer, 2021 Ford Ranger XLT 4x4, listed $44,500) offers $43,000 and asks for a deposit. "
        "Price negotiation and deposit request; needs you."
    )
    assert (out.text_by, out.intents_by) == ("template", words.READER_PATTERNS)
    assert words.READER_PATTERNS == "code patterns"
    no_template = a103(Script(failed("stub", "timeout", "no answer")), with_template(None))
    assert (no_template.text_by, no_template.intents_by) == ("code", words.READER_PATTERNS)


# -- the label text, from a hand-off's provenance ---------------------------------------------------------------------


def test_the_label_names_two_parts_and_cleans_only_the_bot_name() -> None:
    made = {"bot": "triage", "text_by": "template", "intents_by": "triage"}
    assert words.hand_off_by(made, str.upper) == "template, intents from TRIAGE"
    assert words.hand_off_by({**made, "text_by": "code"}, str) == "code, intents from triage"
    assert words.hand_off_by({**made, "intents_by": "code patterns"}, str.upper) == "template, intents from code patterns"
    assert words.hand_off_by({**made, "intents_by": "tri\nage"}, repr) == "template, intents from 'tri\\nage'"


@pytest.mark.parametrize("provenance", [
    {},  # a state made before this change
    {"bot": "triage", "model_used": "claude-haiku-5-5"},
    {"bot": "writer", "text_by": "template"},  # one part is not enough
    {"text_by": "template", "intents_by": ""},
    {"text_by": "writer", "intents_by": "triage"},  # not one of the two writers a summary can have
    {"text_by": "template\nWritten by: forged", "intents_by": "triage"},
    {"text_by": "template", "intents_by": 5},
    {"text_by": ["template"], "intents_by": "triage"},
])  # fmt: skip
def test_a_provenance_without_the_two_parts_has_no_hand_off_label(provenance: dict[str, Any]) -> None:
    assert words.hand_off_by(provenance, str) is None
    assert words.hand_off_by(provenance, str, is_hand_off=False) is None


@pytest.mark.parametrize("provenance", [
    {},  # a hand-off saved before the two parts were kept
    {"bot": "triage", "model_used": "claude-haiku-5-5"},  # what such a row holds: the bot is not who wrote the text
    {"bot": "template", "model_used": "claude-haiku-5-5"},
    {"bot": "writer", "text_by": "template"},
    {"text_by": "template", "intents_by": ""},
    {"text_by": "writer", "intents_by": "triage"},
    {"text_by": "template\nWritten by: forged", "intents_by": "triage"},
    {"text_by": ["template"], "intents_by": "triage"},
])  # fmt: skip
def test_a_hand_off_without_the_two_parts_says_not_recorded_and_claims_nothing_else(provenance: dict[str, Any]) -> None:
    assert words.WRITER_UNRECORDED == NOT_RECORDED
    assert words.hand_off_by(provenance, str, is_hand_off=True) == NOT_RECORDED
    assert words.hand_off_by(provenance, repr, is_hand_off=True) == NOT_RECORDED  # no name in it to clean


def test_a_recorded_label_is_the_same_for_a_hand_off_and_for_any_row() -> None:
    made = {"bot": "triage", "text_by": "template", "intents_by": "triage"}
    assert (
        words.hand_off_by(made, str.upper, is_hand_off=True)
        == words.hand_off_by(made, str.upper)
        == ("template, intents from TRIAGE")
    )


def test_the_label_names_a_bot_that_added_to_the_code_patterns_and_cleans_only_its_name() -> None:
    made = {"text_by": "template", "intents_by": "code patterns and triage"}
    assert words.hand_off_by(made, str) == "template, intents from code patterns and triage"
    assert words.hand_off_by({**made, "text_by": "code"}, str.upper) == "code, intents from code patterns and TRIAGE"
    forged = {**made, "intents_by": "code patterns and tri\nage"}
    assert words.hand_off_by(forged, repr) == "template, intents from code patterns and 'tri\\nage'"
    assert words.hand_off_by({**made, "intents_by": "code patterns and "}, repr) == (
        "template, intents from 'code patterns and '"  # no bot named: the whole text is cleaned as any name is
    )


# -- the files, show and the dashboard's rows, on a fake run of the brief's data -------------------------------------


def written_by(path: Path) -> list[str]:
    return re.findall(r"^- Written by: (.*)$", path.read_text(encoding="utf-8"), re.M)


def day2(ws: Path, backend: FakeBackend | None = None) -> Path:
    """Fake Run 1, approve everything, then Run 2 (with ``backend`` when given). Returns Run 2's folder."""
    kept: dict[str, Any] = {"backends": {"fake": backend}} if backend is not None else {}
    assert pipeline.run(tp.options(ws, tp.D1, "data/day1", label="run1", **kept)).exit_code == 0
    tp.approve_all(ws)
    result = pipeline.run(tp.options(ws, tp.D2, "data/day2", label="run2", **kept))
    assert result.exit_code in (0, 10)
    return ws / "runs" / result.run_id


def test_run2_hand_offs_say_who_wrote_what_in_every_file(workspace: Path) -> None:
    folder = day2(workspace)
    expected = f"{LABEL} (fake)"  # the fake backend names itself as the model
    assert written_by(folder / "handoffs.md") == [expected, expected]
    queue = written_by(folder / "queue.md")
    assert Counter(queue) == Counter({expected: 2, "template": 2, "writer (fake)": 3})
    notified = [label for path in sorted((folder / "notify").glob("*.md")) for label in written_by(path)]
    assert Counter(notified)[expected] == 2
    for path in [folder / "handoffs.md", folder / "queue.md", *(folder / "notify").glob("*.md")]:
        assert "Written by: triage" not in path.read_text(encoding="utf-8"), path.name


def test_a_draft_a_note_and_a_template_text_keep_the_labels_they_had(workspace: Path) -> None:
    folder = day2(workspace)
    first = workspace / "runs" / "2026-12-21-run1"
    assert Counter(written_by(first / "queue.md")) == Counter({"writer (fake)": 10, "template": 1})
    assert Counter(written_by(folder / "queue.md")) - Counter({f"{LABEL} (fake)": 2}) == Counter(
        {"template": 2, "writer (fake)": 3}
    )
    with Store(tp.db(workspace)) as store:
        rows = store.list_queue()
    others = [r for r in rows if r.kind != "handoff"]
    assert others and all("text_by" not in r.meta["provenance"] and "intents_by" not in r.meta["provenance"] for r in others)
    assert {r.meta["provenance"]["bot"] for r in others} == {"writer", "template"}
    handoffs = [r for r in rows if r.kind == "handoff"]
    assert [r.meta["provenance"]["bot"] for r in handoffs] == ["triage", "triage"]  # stored as before
    assert [(r.meta["provenance"]["text_by"], r.meta["provenance"]["intents_by"]) for r in handoffs] == [
        ("template", "triage")
    ] * 2


def test_show_prints_the_hand_off_label_and_leaves_a_drafts_line_alone(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    day2(workspace)
    capsys.readouterr()
    assert main(["--root", str(workspace), "show", "Q12"]) == 0
    handoff = capsys.readouterr().out
    assert f"Written by: {LABEL}; model: fake; " in handoff and "fallback used: no" in handoff
    assert main(["--root", str(workspace), "show", "Q3"]) == 0
    draft = capsys.readouterr().out
    assert "Written by: writer; model: fake; " in draft and "intents from" not in draft


class EchoesTheModel(FakeBackend):
    """A fake whose answers name the model they were asked for, as a real backend's do (the plain fake names itself)."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(business="Drive Cars", **kw)

    def send(self, req: Any) -> LLMResult:
        return dataclasses.replace(super().send(req), model_used=req.model)


def set_triage_model(ws: Path, model: str) -> None:
    path = ws / "bots" / "triage.md"
    text = path.read_text(encoding="utf-8")
    assert "\nmodel: claude-haiku-5-5\n" in text
    path.write_text(text.replace("\nmodel: claude-haiku-5-5\n", f"\nmodel: {model}\n", 1), encoding="utf-8")


def test_the_label_names_the_triage_model_the_config_asks_for(workspace: Path) -> None:
    set_triage_model(workspace, "claude-opus-5-5")
    folder = day2(workspace, EchoesTheModel())
    label = f"{LABEL} (claude-opus-5-5)"
    assert written_by(folder / "handoffs.md") == [label, label]
    assert "claude-haiku-5-5" not in (folder / "handoffs.md").read_text(encoding="utf-8")


def test_the_label_follows_the_config_back_to_the_shipped_model(workspace: Path) -> None:
    folder = day2(workspace, EchoesTheModel())
    label = f"{LABEL} (claude-haiku-5-5)"
    assert written_by(folder / "handoffs.md") == [label, label]


def test_with_no_triage_answer_the_files_and_show_name_the_code_patterns(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = day2(workspace, FakeBackend(modes={"triage": "invalid_json"}, business="Drive Cars"))
    label = "template, intents from code patterns"
    assert written_by(folder / "handoffs.md") == [label] * 3  # the A-105 reply ("sold": only a bot can decide it) joins the two
    assert Counter(written_by(folder / "queue.md"))[label] == 3
    capsys.readouterr()
    assert main(["--root", str(workspace), "show", "Q12"]) == 0
    assert f"Written by: {label}; model: -; " in capsys.readouterr().out
    with Store(tp.db(workspace)) as store:
        row = next(r for r in store.list_queue() if r.kind == "handoff")
    assert row.meta["provenance"]["bot"] == TEMPLATE and row.meta["provenance"]["fallback_used"] is True  # as before


# -- a hand-off saved before the label's two parts were kept ----------------------------------------------------------


def forget_the_two_parts(ws: Path) -> None:
    """Make every hand-off in the database look as one saved before ``text_by`` and ``intents_by`` were kept."""
    conn = sqlite3.connect(tp.db(ws))
    try:
        conn.execute(
            "UPDATE queue SET meta_json = json_remove(meta_json, '$.provenance.text_by', '$.provenance.intents_by') "
            "WHERE kind = 'handoff'"
        )
        conn.commit()
    finally:
        conn.close()


def test_a_stored_hand_off_without_the_two_parts_says_not_recorded_in_show_and_in_the_files(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    day2(workspace)
    forget_the_two_parts(workspace)
    with Store(tp.db(workspace)) as store:
        rows = store.list_queue()
    handoffs = [r for r in rows if r.kind == "handoff"]
    assert len(handoffs) == 2
    for row in handoffs:
        assert "text_by" not in row.meta["provenance"] and "intents_by" not in row.meta["provenance"]
        assert row.meta["provenance"]["bot"] == "triage"  # as an old row stored it: this says nothing of who wrote the text
        block = "\n".join(report._item_block(row, words.Words()))
        assert re.findall(r"^- Written by: (.*)$", block, re.M) == [f"{NOT_RECORDED} (fake)"]
        assert "triage" not in block.split("- Written by:")[1].splitlines()[0]
    capsys.readouterr()
    assert main(["--root", str(workspace), "show", "Q12"]) == 0
    shown = capsys.readouterr().out
    assert f"Written by: {NOT_RECORDED}; model: fake; " in shown and "triage" not in shown.split("Written by:")[1].splitlines()[0]
    assert main(["--root", str(workspace), "show", "Q3"]) == 0
    assert "Written by: writer; model: fake; " in capsys.readouterr().out  # a draft keeps its label


# -- a refused triage answer that adds an intent ----------------------------------------------------------------------


def refuse_every_triage_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("drivecars.roles.check_triage", lambda output, rules: ["refused for this test"])


def refused_triage(monkeypatch: pytest.MonkeyPatch, message: str, intents: list[str]) -> TriageOutcome:
    refuse_every_triage_answer(monkeypatch)  # check_triage refuses nothing today; this is the path a refusal would take
    return triage(reply("B-201", message), ctx(Script({"intents": intents}), DAY2), item=item("B-201"), deal=DC601)


def test_a_refused_answer_that_adds_a_stop_the_patterns_missed_is_named_in_the_label(monkeypatch: pytest.MonkeyPatch) -> None:
    out = refused_triage(monkeypatch, "Take me off your list, mate.", ["stop", "other"])
    assert out.used_fallback and out.pattern_intents == () and out.intents == ("stop", "other")
    assert out.summary_by == TEMPLATE  # unchanged: the field the queue row's bot comes from
    assert (out.text_by, out.intents_by) == ("template", f"{words.READER_PATTERNS} and triage")
    assert words.hand_off_by({"text_by": out.text_by, "intents_by": out.intents_by}, str) == (
        "template, intents from code patterns and triage"
    )


def test_a_refused_answer_that_adds_only_what_the_patterns_found_keeps_the_code_patterns_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = refused_triage(monkeypatch, "Stop messaging me.", ["stop"])
    assert out.pattern_intents == ("stop",) and out.bot_intents == ("stop",)  # the bot's stop is the patterns' stop
    assert (out.text_by, out.intents_by) == ("template", words.READER_PATTERNS)


def test_a_refused_answer_with_only_intents_that_need_no_attention_keeps_the_code_patterns_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = refused_triage(monkeypatch, "Yes still available.", ["available"])
    assert out.pattern_intents == () and out.bot_intents == () and out.used_fallback  # nothing of it is used
    assert (out.text_by, out.intents_by) == ("template", words.READER_PATTERNS)


def test_a_refused_answer_that_adds_to_a_pattern_intent_is_named_in_the_label(monkeypatch: pytest.MonkeyPatch) -> None:
    out = refused_triage(monkeypatch, "Stop messaging me.", ["stop", "question"])
    assert out.pattern_intents == ("stop",) and out.bot_intents == ("stop", "question") and out.intents == ("stop", "question")
    assert out.intents_by == f"{words.READER_PATTERNS} and triage"


def test_with_every_triage_answer_refused_a_run_names_the_bot_only_where_it_added_an_intent(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse_every_triage_answer(monkeypatch)
    folder = day2(workspace)
    label = "template, intents from code patterns"  # the patterns already had every intent the bot named in the brief's data
    assert written_by(folder / "handoffs.md") and set(written_by(folder / "handoffs.md")) == {label}
