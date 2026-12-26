"""The fake writer follows the tone rules for any pack.

Every seller enquiry the fake backend writes opens by naming the pack's business and ends with the sign-off of the
deal's salesman (the admin's for a deal with no salesman), so Day 1 on the fake passes every draft check, tone
included, for the Drive Cars pack and for the rehearsal pack (a rental finder with its own name and words). Nothing is
written by a template: every enquiry is the writer's own, and approve refuses none of them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest
import test_rehearsal_pack as rehearsal
import test_three_runs as drive_cars

from drivecars.config import load_config
from drivecars.queue import ENQUIRY

if TYPE_CHECKING:
    from conftest import CliResult, PackWorkspaceFactory, Workspace, WorkspaceFactory
    from drivecars.store import QueueRow

APPROVER = "Casey Approver"  # a made-up person


@dataclass(slots=True)
class Played:
    ws: Workspace
    title: str
    run: CliResult
    exit_code: int
    queue: list[QueueRow]
    owners: dict[str, str | None]  # request id -> the salesman's name (None: no salesman)
    approve: CliResult
    queue_after: list[QueueRow]


def play(ws: Workspace, argv: tuple[str, ...], exit_code: int) -> Played:
    title = load_config(ws.root).pack.title
    run = ws.cli(*argv)
    queue = ws.queue()
    with ws.store() as store:
        owners = {r.request_id: r.owner for r in store.list_requests()}
    approve = ws.cli("approve", "--all", "--by", APPROVER)
    return Played(ws, title, run, exit_code, queue, owners, approve, ws.queue())


@pytest.fixture(scope="module")
def drive_cars_day1(workspace_factory: WorkspaceFactory) -> Played:
    return play(workspace_factory(), drive_cars.run_argv(drive_cars.RUN1, "run1"), drive_cars.RUN1["run"]["exit_code"])


@pytest.fixture(scope="module")
def rehearsal_day1(pack_workspace_factory: PackWorkspaceFactory) -> Played:
    return play(
        pack_workspace_factory("rehearsal"), rehearsal.run_argv(rehearsal.DAY1, "day1", "run1"), rehearsal.DAY1["exit_code"]
    )


@pytest.fixture(params=["drive_cars_day1", "rehearsal_day1"])
def played(request: pytest.FixtureRequest) -> Played:
    found: Played = request.getfixturevalue(request.param)
    return found


def enquiries(rows: list[QueueRow]) -> list[QueueRow]:
    return [row for row in rows if row.kind == ENQUIRY]


def sign_off(played: Played, row: QueueRow) -> str:
    """The sign-off the deal's own salesman gives (the pack's two routing templates): "Jack, Drive Cars", or the admin's
    "The Drive Cars team" for a deal with no salesman."""
    assert row.request_id is not None
    owner = played.owners[row.request_id]
    return f"{owner.split()[0]}, {played.title}" if owner else f"The {played.title} team"


def test_day1_on_the_fake_exits_as_the_outcomes_files_say_and_queues_enquiries(played: Played) -> None:
    assert played.run.code == played.exit_code, played.run.text
    assert len(enquiries(played.queue)) >= 6


def test_every_enquiry_is_the_writers_own_and_nothing_fell_back_to_a_template(played: Played) -> None:
    counts = played.ws.run_log()[0]["counts"]
    assert counts["fallbacks"] == 0 and counts["blocked"] == 0, counts
    for row in enquiries(played.queue):
        provenance = row.meta["provenance"]
        assert provenance["bot"] != "template" and provenance["fallback_used"] is False, row.item_id
        assert "fallback" not in " ".join(row.meta["flags"]), row.item_id


def test_each_enquiry_opens_by_naming_the_business(played: Played) -> None:
    for row in enquiries(played.queue):
        assert row.body.startswith(f"Hi, this is {played.title},"), (row.item_id, row.body)


def test_each_enquiry_ends_with_the_signoff_of_its_deals_salesman_or_the_admin(played: Played) -> None:
    owners = {played.owners[row.request_id or ""] for row in enquiries(played.queue)}
    assert None in owners and len(owners - {None}) >= 1, "Day 1 holds a deal with no salesman and one with a salesman"
    for row in enquiries(played.queue):
        assert row.body.endswith(f" Thanks, {sign_off(played, row)}"), (row.item_id, row.body)


def test_an_enquiry_carries_no_other_salesmans_name_or_business(played: Played) -> None:
    names = {name.split()[0] for name in played.owners.values() if name}
    for row in enquiries(played.queue):
        mine = sign_off(played, row)
        others = names - set(mine.replace(",", "").split())
        assert not any(name in row.body for name in others), (row.item_id, row.body)


def test_approve_checks_each_enquiry_again_and_refuses_none(played: Played) -> None:
    """approve runs today's draft checks, tone included, on the stored text (with the facts kept with it)."""
    assert played.approve.code == 0, played.approve.text
    assert "0 refused" in played.approve.text
    assert [row.state for row in enquiries(played.queue_after)] == ["approved"] * len(enquiries(played.queue))
