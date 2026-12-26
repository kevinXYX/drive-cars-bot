"""The pack's currency (pack.yaml ``currency``) and the WARN for money cells the reader could not read.

A price is read when its markers belong to the pack's currency (``config.CURRENCIES``). Another currency's marker is
no price, and so are digits that are no amount; the reader counts both, per file, column and kind, and sources check,
doctor and run print one WARN line for each. A cell with no digit at all (POA, Make an offer) stays a silent "price
not listed". Exit codes do not change.
"""

from __future__ import annotations

import csv
import dataclasses
import io
import json
from collections.abc import Callable
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import _timing
from drivecars import config as cfg
from drivecars import parse
from drivecars.cli import main
from drivecars.config import ConfigError, load_config
from drivecars.models import ParseError, ReadSettings

RunCli = Callable[..., tuple[int, str, str]]
REPO_ROOT = Path(__file__).resolve().parents[2]
PACK = "config/pack.yaml"
SOURCES = "config/sources.yaml"
TZ_LINE = 'timezone: "+10:00"'
BRISBANE = timezone(timedelta(hours=10))
DAY1 = "data/day1"
RUN1 = ("run", "--date", "2026-12-21", "--inbox", DAY1, "--label", "run1", "--backend", "fake")


def edit(root: Path, rel: str, old: str, new: str) -> None:
    """Replace the first occurrence of ``old`` in a workspace file; fail loudly if it is not there."""
    path = root / rel
    text = path.read_text(encoding="utf-8")
    assert old in text, f"{old!r} not found in {rel}"
    path.write_bytes(text.replace(old, new, 1).encode("utf-8"))


def set_currency(root: Path, code: str) -> None:
    edit(root, PACK, TZ_LINE, f"{TZ_LINE}\ncurrency: {code}")


def set_cells(root: Path, file: str, column: str, cells: dict[str, str]) -> None:
    """Rewrite one column of a day-1 CSV: row id (the first column) -> the new cell."""
    path = root / DAY1 / file
    rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8"))))
    at = rows[0].index(column)
    for row in rows[1:]:
        if row[0] in cells:
            row[at] = cells.pop(row[0])
    assert not cells, f"no rows {sorted(cells)} in {file}"
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows(rows)
    path.write_bytes(out.getvalue().encode("utf-8"))


def money_warnings(out: str) -> list[str]:
    return [line.strip() for line in out.splitlines() if line.strip().startswith("WARN:") and "read as no price" in line]


# -- reading a price in the pack's currency ----------------------------------------------------------------------


@pytest.mark.parametrize("text", ["$12,000", "AUD 12,000", "A$12,000", "AU$12,000", "12,000 AUD", "aud 12,000", "12000"])
def test_aud_is_the_default_and_its_own_markers_read(text: str) -> None:
    assert parse.read_price(text) == 12000
    assert parse.price_reading(text) == (12000, None)
    assert parse.price_reading(text, None, "AUD") == (12000, None)
    assert parse.parse_price(text) == 12000


@pytest.mark.parametrize(
    "text",
    ["NZ$12,750", "12,000 NZD", "€9,000", "US$9,000", "C$9,000", "CA$9,000", "£9,000", "¥9,000",
     "EUR 9,000", "GBP 9,000", "JPY 900,000", "nzd 12,000", "nz$12,750", "20,000 euros", "12,000NZD", "AUD$ 9,000 NZD"],
)  # fmt: skip
def test_another_currency_is_no_price_and_is_counted_as_foreign(text: str) -> None:
    assert parse.price_reading(text) == (None, parse.FOREIGN)
    assert parse.read_price(text) is None


@pytest.mark.parametrize("text", ["POA", "Call", "Make an offer", "call for price", "€ POA", "NZD", "", "   ", None, True])
def test_a_cell_with_no_digit_is_a_silent_price_not_listed(text: Any) -> None:
    assert parse.price_reading(text) == (None, None)


@pytest.mark.parametrize("text", ["12,0O0", "$37,990ONO", "Was $40,000 now $37,990", "0", "$0", 0, "1999 or best offer"])
def test_digits_that_are_no_amount_are_counted_as_unreadable(text: Any) -> None:
    assert parse.price_reading(text) == (None, parse.UNREADABLE)


@pytest.mark.parametrize("text", ["NZ$12,750", "$12,750", "12,750 NZD", "NZD 12,750", "12750"])
def test_an_nzd_pack_reads_its_own_dollars(text: str) -> None:
    assert parse.price_reading(text, None, "NZD") == (12750, None)


@pytest.mark.parametrize("text", ["AUD 12,000", "US$9,000", "A$12,000", "£9,000"])
def test_an_nzd_pack_counts_other_currencies_as_foreign(text: str) -> None:
    assert parse.price_reading(text, None, "NZD") == (None, parse.FOREIGN)


def test_a_gbp_pack_reads_pounds_and_a_dollar_is_foreign() -> None:
    assert parse.price_reading("£9,000", None, "GBP") == (9000, None)
    assert parse.price_reading("GBP 9,000", None, "GBP") == (9000, None)
    assert parse.price_reading("£2019", None, "GBP") == (2019, None)  # a sign makes a year-shaped amount a price, as $ does
    assert parse.price_reading("$9,000", None, "GBP") == (None, parse.FOREIGN)
    assert parse.price_reading("NZ$9,000", None, "GBP") == (None, parse.FOREIGN)


def test_a_code_counts_only_as_a_whole_word() -> None:
    assert parse.price_reading("Audi A4 $30,000", None, "NZD") == (30000, None)  # Audi is not AUD
    assert parse.price_reading("Cadillac $50,000") == (50000, None)  # nor Cadillac CAD
    assert parse.price_reading("Europe import $20,000") == (20000, None)


def test_every_marker_of_the_table_reads_as_its_currency_and_no_other() -> None:
    for code, markers in cfg.CURRENCIES.items():
        for marker in markers:
            text = f"{marker}12,345" if not marker.isalpha() else f"{marker} 12,345"
            for pack in cfg.CURRENCIES:
                expected = (12345, None) if marker in cfg.CURRENCIES[pack] else (None, parse.FOREIGN)
                assert parse.price_reading(text, None, pack) == expected, (code, marker, pack)


def test_the_currency_table() -> None:
    assert cfg.DEFAULT_CURRENCY == "AUD"
    # every currency the old fixed foreign list knew, and the home currency it assumed
    assert {"AUD", "NZD", "USD", "CAD", "GBP", "EUR", "JPY"} <= set(cfg.CURRENCIES)
    for code, markers in cfg.CURRENCIES.items():
        assert code in markers, code
        assert all(marker == marker.upper() and marker.strip() == marker and marker for marker in markers), code
    assert [code for code, markers in cfg.CURRENCIES.items() if "$" in markers] == ["AUD", "NZD", "USD", "CAD"]


def test_parse_value_and_a_fixed_or_regex_money_value_take_the_currency() -> None:
    assert parse.parse_value("money", "NZ$12,750", tz=BRISBANE, currency="NZD") == 12750
    assert parse.parse_value("money", "NZ$12,750", tz=BRISBANE) is None  # AUD by default
    assert parse.parse_regex("ask NZ$12,750", r"ask (?P<p>\S+)", "money", tz=BRISBANE, currency="NZD") == 12750


def test_a_currency_the_table_does_not_know_is_a_programming_error() -> None:
    with pytest.raises(ParseError):
        parse.price_reading("$12,000", None, "XYZ")


# -- the pack setting --------------------------------------------------------------------------------------------


def test_both_shipped_packs_name_no_currency_and_read_aud(workspace: Path) -> None:
    for root in (workspace, REPO_ROOT / "packs" / "rehearsal"):
        assert "currency" not in (root / PACK).read_text(encoding="utf-8")
        assert load_config(root).pack.currency == "AUD"


def test_a_pack_may_name_its_currency(workspace: Path) -> None:
    set_currency(workspace, "NZD")
    loaded = load_config(workspace)
    assert loaded.pack.currency == "NZD"
    assert ReadSettings.from_loaded(loaded).pack.currency == "NZD"


def test_a_code_not_in_the_table_is_a_config_error_naming_the_file_and_the_key(workspace: Path, run_cli: RunCli) -> None:
    set_currency(workspace, "XYZ")
    with pytest.raises(ConfigError) as info:
        load_config(workspace)
    assert (
        "config/pack.yaml: currency: must be one of the currency codes AUD, NZD, USD, CAD, GBP, EUR, JPY, in upper case"
        in info.value.lines
    )
    code, out, _err = run_cli("doctor")
    assert code == 3
    assert "config/pack.yaml" in out and "currency: must be one of the currency codes" in out


@pytest.mark.parametrize(("written", "fixed"), [("aud", "AUD"), ("Nzd", "NZD"), ('" GBP"', "GBP")])
def test_a_code_in_lower_case_is_refused_with_the_accepted_form(workspace: Path, written: str, fixed: str) -> None:
    set_currency(workspace, written)
    with pytest.raises(ConfigError) as info:
        load_config(workspace)
    assert any(line.startswith(f"config/pack.yaml: currency: write the code in upper case, as {fixed}") for line in info.value.lines)


@pytest.mark.parametrize("written", ["5", "null", "[AUD]", "AUD$"])
def test_a_currency_that_is_not_a_code_is_refused(workspace: Path, written: str) -> None:
    set_currency(workspace, written)
    with pytest.raises(ConfigError) as info:
        load_config(workspace)
    assert any(line.startswith("config/pack.yaml: currency: must be one of the currency codes") for line in info.value.lines)


def test_the_pack_schema_lists_the_currency_codes_and_the_default() -> None:
    schema = cfg.Pack.model_json_schema()
    assert schema["properties"]["currency"]["enum"] == list(cfg.CURRENCIES)
    assert schema["properties"]["currency"]["default"] == "AUD"
    assert "currency" not in schema["required"]


# -- the reader counts, and every command prints the same WARN ---------------------------------------------------

FOREIGN_C = "WARN: source_c_classifieds.csv, price: 3 prices not in AUD, first at row 2 ('US$9,000'); read as no price."
UNREADABLE_B = "WARN: source_b_private.csv, price_aud: 1 price that could not be read, first at row 2 (12,0O0); read as no price."


def _odd_prices(root: Path) -> None:
    set_cells(root, "source_c_classifieds.csv", "price", {"C-301": "US$9,000", "C-302": "12,000 NZD", "C-303": "€9,000"})
    set_cells(root, "source_b_private.csv", "price_aud", {"B-201": "12,0O0"})
    set_cells(root, "source_a_dealer.csv", "price", {"A-101": "POA"})


def _exit_codes(root: Path, capsys: pytest.CaptureFixture[str]) -> list[tuple[int, str]]:
    found = []
    for argv in (("sources", "check", "--inbox", DAY1), ("doctor", "--inbox", DAY1, "--backend", "fake"), RUN1):
        code = main(["--root", str(root), *argv])
        out, err = capsys.readouterr()
        found.append((code, out + err))
    return found


def test_sources_check_doctor_and_run_print_the_same_warn_and_keep_their_exit_codes(
    workspace: Path, tmp_path_factory: pytest.TempPathFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    from _inputs import copy_inputs  # tests/ is on the path under pytest, not in the timing child that imports this module

    plain = copy_inputs(tmp_path_factory.mktemp("plain"), ("config", "skills", "bots", "data"))
    before = _exit_codes(plain, capsys)
    assert not any(money_warnings(out) for _code, out in before)  # the shipped data has no price it cannot read
    _odd_prices(workspace)
    after = _exit_codes(workspace, capsys)
    for (code, out), (old_code, _old) in zip(after, before, strict=True):
        assert code == old_code  # a WARN line never changes an exit code
        assert money_warnings(out) == [UNREADABLE_B, FOREIGN_C]  # one line per file, column and kind; POA says nothing
        assert "source_a_dealer.csv" not in "".join(money_warnings(out))


def test_the_reader_counts_per_file_column_and_kind(workspace: Path) -> None:
    from drivecars.sources import UnreadMoney, read_listing_source, read_source

    set_cells(workspace, "source_c_classifieds.csv", "price", {"C-301": "US$9,000", "C-302": "12,0O0", "C-303": "NZ$1"})
    loaded = load_config(workspace)
    settings = ReadSettings.from_loaded(loaded)
    source = loaded.sources.listing_sources["source_c"]
    path = workspace / DAY1 / source.file
    found = read_listing_source(path, source, loaded.sources.catalog, settings)
    assert found.unread_money == [
        UnreadMoney("source_c_classifieds.csv", "price", parse.FOREIGN, 2, 2, "US$9,000", "AUD"),
        UnreadMoney("source_c_classifieds.csv", "price", parse.UNREADABLE, 1, 3, "12,0O0", "AUD"),
    ]
    items, errors = read_source(path, source, loaded.sources.catalog, settings)  # the old reader gives the same items
    assert [item.to_dict() for item in items] == [item.to_dict() for item in found.items] and errors == found.errors
    assert all("price" not in item.fields for item in items)


def test_cells_with_no_digit_stay_silent(workspace: Path, run_cli: RunCli) -> None:
    set_cells(workspace, "source_c_classifieds.csv", "price", {"C-301": "POA", "C-302": "Call", "C-303": "€ POA"})
    code, out, _err = run_cli("sources", "check", "--inbox", DAY1)
    assert code == 0
    assert money_warnings(out) == []


def test_an_nzd_pack_reads_nz_dollars_and_warns_on_another_currency(workspace: Path, run_cli: RunCli) -> None:
    set_currency(workspace, "NZD")
    set_cells(workspace, "source_c_classifieds.csv", "price", {"C-301": "NZ$12,750", "C-302": "12,750 NZD", "C-303": "AUD 12,000"})
    code, out, _err = run_cli("sources", "check", "--inbox", DAY1)
    assert code == 0
    assert money_warnings(out) == [
        "WARN: source_c_classifieds.csv, price: 1 price not in NZD, first at row 4 (AUD 12,000); read as no price."
    ]  # the other sources' $ prices are NZ dollars now, and read
    items, _ = parse_items(workspace, "source_c")
    assert [item.fields.get("price") for item in items] == [12750, 12750, None]


def test_a_budget_is_money_in_the_pack_currency_too(workspace: Path) -> None:
    from drivecars.inputs import read_events

    set_cells(workspace, "crm_events.csv", "budget", {"EV-01": "NZ$38,000"})

    def read() -> tuple[list[Any], list[Any]]:
        loaded = load_config(workspace)
        return read_events(workspace / DAY1 / loaded.sources.events.file, loaded.sources.events, ReadSettings.from_loaded(loaded))

    events, errors = read()  # AUD: another currency's budget cannot be read, and the row is quarantined as before
    assert "EV-01" not in [event.event_id for event in events]
    assert any("budget" in error.reason and "NZ$38,000" in error.reason for error in errors)
    set_currency(workspace, "NZD")
    events, errors = read()
    assert next(event for event in events if event.event_id == "EV-01").criteria["budget"] == 38000
    assert not errors


def parse_items(root: Path, key: str) -> tuple[list[Any], Any]:
    from drivecars.sources import read_source

    loaded = load_config(root)
    source = loaded.sources.listing_sources[key]
    return read_source(root / DAY1 / source.file, source, loaded.sources.catalog, ReadSettings.from_loaded(loaded))


def test_a_gbp_pack_counts_every_dollar_price_of_a_file(workspace: Path, run_cli: RunCli) -> None:
    set_currency(workspace, "GBP")
    with (workspace / DAY1 / "source_a_dealer.csv").open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    dollars = [(n, row["price"]) for n, row in enumerate(rows, start=2) if "$" in row["price"]]
    assert dollars
    code, out, _err = run_cli("doctor", "--inbox", DAY1, "--backend", "fake")
    assert code == 0
    noun = "price" if len(dollars) == 1 else "prices"
    first_line, first_value = dollars[0]
    assert (
        f"WARN: source_a_dealer.csv, price: {len(dollars)} {noun} not in GBP, first at row {first_line} "
        f"({first_value!r}); read as no price."
    ) in money_warnings(out)


def test_the_v2_repro_a_nz_price_in_a_jsonl_source_of_an_aud_pack_gives_the_warn(workspace: Path, run_cli: RunCli) -> None:
    """The probe's M-31 ("NZ$12,750" in an AUD pack's marketplace.jsonl) read as no price and nothing said so."""
    edit(workspace, SOURCES, "file: source_c_classifieds.csv\n    code: C\n    format: csv",
         "file: marketplace.jsonl\n    code: C\n    format: jsonl")  # fmt: skip
    with (workspace / DAY1 / "source_c_classifieds.csv").open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    rows[0] |= {"listing": "M-31", "price": "NZ$12,750"}
    lines = "".join(json.dumps(row) + "\n" for row in rows)
    (workspace / DAY1 / "marketplace.jsonl").write_bytes(lines.encode("utf-8"))
    expected = "WARN: marketplace.jsonl, price: 1 price not in AUD, first at row 1 ('NZ$12,750'); read as no price."
    for argv in (("sources", "check", "--inbox", DAY1), ("doctor", "--inbox", DAY1, "--backend", "fake")):
        code, out, _err = run_cli(*argv)
        assert code == 0
        assert money_warnings(out) == [expected]


def test_a_value_in_the_warn_goes_through_show_value(workspace: Path, run_cli: RunCli) -> None:
    set_cells(workspace, "source_c_classifieds.csv", "price", {"C-301": "US$9,000\x1b[2J\nWARN: forged"})
    _code, out, _err = run_cli("sources", "check", "--inbox", DAY1)
    [line] = money_warnings(out)
    assert line.startswith("WARN: source_c_classifieds.csv, price: 1 price not in AUD, first at row 2 ('US$9,000")
    assert "\x1b" not in out and not any(row.strip().startswith("WARN: forged") for row in out.splitlines())


# -- a minus sign at the start of a price cell -------------------------------------------------------------------

NEGATIVE = ["-$500", "$-500", "-500", "- $500", "$ -500", "−500", " -$500", "AUD -500", "A$-500", "-$10,000", "-$37,990 ONO"]


@pytest.mark.parametrize("text", NEGATIVE)
def test_a_minus_sign_at_the_start_of_a_price_cell_is_unreadable(text: str) -> None:
    assert parse.parse_price(text) is None
    assert parse.read_price(text) is None
    assert parse.price_reading(text) == (None, parse.UNREADABLE)  # counted in the "could not be read" WARN


@pytest.mark.parametrize(("text", "code"), [("-£9,000", "GBP"), ("£-9,000", "GBP"), ("NZ$-12,750", "NZD"), ("-12,750 NZD", "NZD")])
def test_a_minus_sign_is_unreadable_in_every_currency(text: str, code: str) -> None:
    assert parse.price_reading(text, None, code) == (None, parse.UNREADABLE)


def test_a_minus_sign_and_another_currency_is_still_counted_as_foreign() -> None:
    assert parse.price_reading("-NZ$500") == (None, parse.FOREIGN)  # the first reason is kept, as before


@pytest.mark.parametrize("text", ["-", "--", "-POA", "- Call", "-−"])
def test_a_minus_sign_with_no_digit_stays_a_silent_price_not_listed(text: str) -> None:
    assert parse.price_reading(text) == (None, None)


@pytest.mark.parametrize("number", [-500, -500.0, -0.5])
def test_a_negative_number_cell_is_unreadable_as_before(number: float) -> None:
    assert parse.price_reading(number) == (None, parse.UNREADABLE)


def test_a_minus_sign_is_not_undone_by_reading_the_cell_again_without_its_vehicle() -> None:
    catalog = load_config(REPO_ROOT).sources.catalog
    for text in ("-$500 Mazda 3", "-$24,990 Mazda 3", "$-24,990 Peugeot 208", "-24990 Mazda 3"):
        assert parse.price_reading(text, catalog) == (None, parse.UNREADABLE), text
    assert parse.price_reading("Mazda 3 - $24,990", catalog) == (24990, None)  # a dash between words is a separator


@pytest.mark.parametrize(
    ("text", "price"),
    [("$500", 500), ("500", 500), ("Ranger - $20,000", 20000), ("Price: $20,000 - firm", 20000), ("$ 500", 500)],
)
def test_a_price_without_a_leading_minus_still_reads(text: str, price: int) -> None:
    assert parse.price_reading(text) == (price, None)
    assert parse.parse_price(text) == price


@pytest.mark.parametrize("text", ["- $12,000 final", "-- can do $12,000", "− $12,000", " - $12,000 cash", "-$12,000", "- I'd take $12,000"])
def test_a_dash_before_the_amount_is_punctuation_only_in_a_conversation(text: str) -> None:
    assert parse.parse_price(text) is None  # a cell: a minus sign, as above
    assert parse.price_reading(text) == (None, parse.UNREADABLE)  # and a cell reader never takes the keyword
    assert parse.parse_price(text, conversation=True) == 12000  # a message: the dash is punctuation, read as before the minus rule


@pytest.mark.parametrize("text", ["$11,500 - $12,000", "NZ$12,000", "$37,990ONO", "$0", "POA", ""])
def test_a_conversation_is_read_with_every_other_rule_of_a_price(text: str) -> None:
    assert parse.parse_price(text, conversation=True) is None


@pytest.mark.parametrize("budget", ["-$38,000", "$-38,000", "-38,000"])
def test_a_negative_budget_is_quarantined_as_a_cell(workspace: Path, budget: str) -> None:
    from drivecars.inputs import read_events

    set_cells(workspace, "crm_events.csv", "budget", {"EV-01": budget})
    loaded = load_config(workspace)
    events, errors = read_events(workspace / DAY1 / loaded.sources.events.file, loaded.sources.events, ReadSettings.from_loaded(loaded))
    assert "EV-01" not in [event.event_id for event in events]
    assert any("budget" in error.reason and budget in error.reason for error in errors)


@pytest.mark.parametrize(
    "text", ["$10,000-$12,000", "$10,000 - $12,000", "10,000-12,000", "$10,000 to $12,000", "$10,000–$12,000", "-$10,000-$12,000"]
)
def test_a_range_is_two_amounts_and_no_price_as_before(text: str) -> None:
    assert parse.parse_price(text) is None
    assert parse.price_reading(text) == (None, parse.UNREADABLE)


def test_a_negative_price_in_a_file_is_counted_in_the_could_not_be_read_warn(workspace: Path, run_cli: RunCli) -> None:
    set_cells(workspace, "source_c_classifieds.csv", "price", {"C-301": "-$500", "C-302": "$-500", "C-303": "-500"})
    for argv in (("sources", "check", "--inbox", DAY1), ("doctor", "--inbox", DAY1, "--backend", "fake")):
        code, out, _err = run_cli(*argv)
        assert code == 0  # a WARN line never changes an exit code
        assert money_warnings(out) == [
            "WARN: source_c_classifieds.csv, price: 3 prices that could not be read, first at row 2 ('-$500'); read as no price."
        ]
    items, errors = parse_items(workspace, "source_c")
    assert not errors and all("price" not in item.fields for item in items)  # no price, the rows are kept


def test_a_positive_price_in_the_same_file_reads_and_says_nothing(workspace: Path, run_cli: RunCli) -> None:
    set_cells(workspace, "source_c_classifieds.csv", "price", {"C-301": "$500", "C-302": "-$500"})
    _code, out, _err = run_cli("sources", "check", "--inbox", DAY1)
    assert money_warnings(out) == [
        "WARN: source_c_classifieds.csv, price: 1 price that could not be read, first at row 3 ('-$500'); read as no price."
    ]
    items, _ = parse_items(workspace, "source_c")
    assert [item.fields.get("price") for item in items] == [500, None, None]  # C-303 says "Make an offer"


# -- the changes file: a new listing's price is counted like a source file's -------------------------------------

DAY2 = "data/day2"
CHANGES_PRICE = r"""price: '(?<![A-Za-z])\$\s?(?P<price>(?:\d{1,3}(?:[ ,]\d{3}(?!\d))+|\d+)(?:\.\d+)?(?:,\d+)?\w*)'"""
CHANGES_ANY_MARKER = r"""price: '(?P<price>(?:[A-Za-z]{1,3})?\$\s?\d(?:[\d,]*\d)?\w*)'"""
NEW_LISTING = '"B-{n}: 2022 Ford Ranger XLT 4x4 45,000km, {price}, Gold Coast, rego 888K{n}, posted 2026-12-22",new listing'


def add_new_listings(root: Path, *prices: str) -> None:
    """The prices as new listings B-205, B-206 ... at the end of the day-2 changes file."""
    path = root / DAY2 / "listing_changes.csv"
    text = path.read_text(encoding="utf-8")
    rows = "".join("B," + NEW_LISTING.format(n=205 + n, price=price) + "\n" for n, price in enumerate(prices))
    path.write_bytes((text + ("" if text.endswith("\n") else "\n") + rows).encode("utf-8"))


def test_a_new_listing_with_an_unreadable_price_gives_the_same_warn_as_a_source_file(workspace: Path, run_cli: RunCli) -> None:
    add_new_listings(workspace, "$37,990ONO", "$12,0O0", "$0")
    for argv in (("sources", "check", "--inbox", DAY2), ("doctor", "--inbox", DAY2, "--backend", "fake")):
        code, out, _err = run_cli(*argv)
        assert code == 0
        assert money_warnings(out) == [
            "WARN: listing_changes.csv, price: 3 prices that could not be read, first at row 4 (37,990ONO); read as no price."
        ], argv


def test_a_new_listing_in_another_currency_is_counted_as_foreign(workspace: Path, run_cli: RunCli) -> None:
    edit(workspace, SOURCES, CHANGES_PRICE, CHANGES_ANY_MARKER)
    add_new_listings(workspace, "NZ$12,750", "US$9,000", "$38,000", "$37,990ONO")
    code, out, _err = run_cli("sources", "check", "--inbox", DAY2)
    assert code == 0
    assert money_warnings(out) == [
        "WARN: listing_changes.csv, price: 2 prices not in AUD, first at row 4 ('NZ$12,750'); read as no price.",
        "WARN: listing_changes.csv, price: 1 price that could not be read, first at row 7 ('$37,990ONO'); read as no price.",
    ]
    run_code, run_out, _err = run_cli("run", "--date", "2026-12-22", "--inbox", DAY2, "--label", "d2", "--backend", "fake")
    assert money_warnings(run_out) == money_warnings(out)  # the run prints what sources check printed
    assert run_code in (0, 10)


def test_a_new_listing_with_a_good_price_says_nothing_and_keeps_its_price(workspace: Path, run_cli: RunCli) -> None:
    add_new_listings(workspace, "$38,000")
    code, out, _err = run_cli("sources", "check", "--inbox", DAY2)
    assert code == 0 and money_warnings(out) == []
    from drivecars.inputs import read_changes

    loaded = load_config(workspace)
    changes, errors = read_changes(workspace / DAY2 / "listing_changes.csv", loaded.sources, ReadSettings.from_loaded(loaded))
    assert not errors
    added = next(change for change in changes if change.item is not None and change.item.id == "B-205")
    assert added.item is not None and added.item.fields["price"] == 38000


def test_the_changes_reader_gives_the_same_changes_with_and_without_the_count(workspace: Path) -> None:
    from drivecars.inputs import read_changes, read_changes_counted
    from drivecars.sources import UnreadMoney

    add_new_listings(workspace, "$37,990ONO", "$38,000")
    loaded = load_config(workspace)
    settings = ReadSettings.from_loaded(loaded)
    path = workspace / DAY2 / "listing_changes.csv"
    found = read_changes_counted(path, loaded.sources, settings)
    changes, errors = read_changes(path, loaded.sources, settings)
    assert [c.item.to_dict() if c.item else None for c in found.changes] == [c.item.to_dict() if c.item else None for c in changes]
    assert found.errors == errors
    assert found.unread_money == [UnreadMoney("listing_changes.csv", "price", parse.UNREADABLE, 1, 4, "37,990ONO", "AUD")]


def test_parse_change_listing_keeps_the_kind_of_a_price_it_could_not_read() -> None:
    loaded = load_config(REPO_ROOT)
    settings = ReadSettings.from_loaded(loaded)
    source = loaded.sources.listing_sources["source_b"]
    patterns = loaded.sources.changes.new_listing_patterns
    text = "B-204: 2022 Ford Ranger XLT 4x4 45,000km, $44,990ONO, Gold Coast, rego 888KLM, posted 2026-12-22"
    listing = parse.read_change_listing(source, text, loaded.sources.catalog, patterns, settings)
    assert listing.unread == (("price", parse.UNREADABLE, "44,990ONO"),) and "price" not in listing.item.fields
    assert parse.parse_change_listing(source, text, loaded.sources.catalog, patterns, settings) == listing.item  # same item
    clean = parse.read_change_listing(source, text.replace("ONO", ""), loaded.sources.catalog, patterns, settings)
    assert clean.unread == () and clean.item.fields["price"] == 44990


def read_new_listing(price_text: str) -> parse.ChangeListing:
    """The shipped patterns reading a new listing with ``price_text`` where its price stands."""
    loaded = load_config(REPO_ROOT)
    source = loaded.sources.listing_sources["source_b"]
    text = f"B-204: 2022 Ford Ranger XLT 4x4 45,000km, {price_text}, Gold Coast, rego 888KLM, posted 2026-12-22"
    return parse.read_change_listing(source, text, loaded.sources.catalog, loaded.sources.changes.new_listing_patterns, ReadSettings.from_loaded(loaded))


@pytest.mark.parametrize(
    ("price_text", "shown"),
    [
        ("-$44,990", "-$44,990"), ("−$44,990", "−$44,990"), ("Asking -$44,990", "-$44,990"), ("-$ 44,990", "-$ 44,990"),
        ("(-$44,990)", "-$44,990"), ("Price:-$44,990", "-$44,990"), ("Ranger −$44,990", "−$44,990"),
    ],
)  # fmt: skip
def test_a_minus_sign_stuck_to_a_new_listings_price_makes_it_no_price(price_text: str, shown: str) -> None:
    listing = read_new_listing(price_text)
    assert listing.unread == (("price", parse.UNREADABLE, shown),)  # counted, and shown with its minus sign
    assert "price" not in listing.item.fields
    assert any(note.startswith("price: ") and "could not be read as money" in note for note in listing.item.parse_notes)
    assert listing.item.fields["year"] == 2022  # the rest of the listing is kept


def test_a_minus_sign_before_a_price_that_was_unreadable_anyway_keeps_the_first_reason() -> None:
    listing = read_new_listing("-$44,990ONO")
    assert listing.unread == (("price", parse.UNREADABLE, "44,990ONO"),) and "price" not in listing.item.fields


@pytest.mark.parametrize(
    ("price_text", "price"),
    [
        ("$44,990", 44990), ("2019 Corolla - $44,990", 44990), ("Asking - $44,990", 44990), ("- $44,990", 44990), ("$ 44,990", 44990),
        ("$44,990 -", 44990), ("Ranger-$44,990", 44990), ("2019-$44,990", 44990), ("Ranger−$44,990", 44990), ("4x4-$ 44,990", 44990),
    ],
)  # fmt: skip
def test_a_dash_that_is_not_stuck_to_a_new_listings_price_leaves_it_read(price_text: str, price: int) -> None:
    listing = read_new_listing(price_text)
    assert listing.unread == () and listing.item.fields["price"] == price


def test_a_hyphen_joined_to_a_word_or_number_is_punctuation_not_a_minus_sign_in_a_new_listing() -> None:
    for price_text in ("Ranger-$44,990", "2019-$44,990"):
        listing = read_new_listing(price_text)
        assert listing.unread == () and listing.item.fields["price"] == 44990 and not any(
            "could not be read as money" in note for note in listing.item.parse_notes
        ), price_text


def test_a_minus_sign_between_the_marker_and_the_digits_of_a_new_listing_finds_no_price_as_before() -> None:
    listing = read_new_listing("$-44,990")  # the pattern captures nothing after the $: no price found, nothing counted
    assert listing.unread == () and "price" not in listing.item.fields
    assert "price: no price found in the text" in listing.item.parse_notes


def test_a_new_listing_with_a_minus_sign_before_its_price_gives_the_could_not_be_read_warn(workspace: Path, run_cli: RunCli) -> None:
    add_new_listings(workspace, "-$44,990", "$38,000", "2019 Corolla - $12,000", "$37,990ONO", "−$9,000")
    for argv in (("sources", "check", "--inbox", DAY2), ("doctor", "--inbox", DAY2, "--backend", "fake")):
        code, out, _err = run_cli(*argv)
        assert code == 0
        assert money_warnings(out) == [
            "WARN: listing_changes.csv, price: 3 prices that could not be read, first at row 4 ('-$44,990'); read as no price."
        ], argv
    from drivecars.inputs import read_changes

    loaded = load_config(workspace)
    changes, errors = read_changes(workspace / DAY2 / "listing_changes.csv", loaded.sources, ReadSettings.from_loaded(loaded))
    assert not errors
    prices = {c.item.id: c.item.fields.get("price") for c in changes if c.item is not None and c.item.id >= "B-205"}
    assert prices == {"B-205": None, "B-206": 38000, "B-207": 12000, "B-208": None, "B-209": None}


# -- a regex money mapping: the minus sign before the capture is seen like a new listing's -----------------------

AFTER_MARKER = r"\$(?P<price>[\d,]+)"  # the capture starts after the marker
HOLDS_MARKER = r"(?P<price>\$[\d,]+)"  # the capture holds the marker
ANY_MARKER_THEN_AMOUNT = r"(?P<price>[A-Za-z]{0,3}\$[\d,]+\w*)"


def read_regex_price(raw: str, pattern: str, *, currency: str | None = None) -> parse.MappedRead:
    loaded = load_config(REPO_ROOT)
    settings = ReadSettings.from_loaded(loaded)
    if currency is not None:
        settings = ReadSettings.from_loaded(dataclasses.replace(loaded, pack=loaded.pack.model_copy(update={"currency": currency})))
    return parse.read_mapped("price", raw, settings, loaded.sources.catalog, parse="regex", pattern=pattern, type_="money")


@pytest.mark.parametrize("pattern", [AFTER_MARKER, HOLDS_MARKER])
@pytest.mark.parametrize("raw", ["-$44,990", "Asking -$44,990", "(-$44,990)", "Price:-$44,990", "−$44,990"])
def test_a_minus_sign_before_a_regex_price_makes_the_cell_no_price(raw: str, pattern: str) -> None:
    read = read_regex_price(raw, pattern)
    assert read.fields == {} and read.unread == parse.UNREADABLE  # counted in the "could not be read" WARN, like "-$44,990" as a cell
    assert len(read.notes) == 1 and "price" in read.notes[0] and "44,990" in read.notes[0]


@pytest.mark.parametrize("pattern", [AFTER_MARKER, HOLDS_MARKER])
@pytest.mark.parametrize("raw", ["$44,990", "2019 Corolla - $44,990", "Ranger-$44,990", "2019-$44,990", "- $44,990", "Asking - $44,990", "$44,990 -"])
def test_a_dash_that_is_not_stuck_to_a_regex_price_leaves_it_read(raw: str, pattern: str) -> None:
    read = read_regex_price(raw, pattern)
    assert read.fields == {"price": 44990} and read.unread is None and read.notes == []


def test_a_foreign_marker_in_a_regex_price_keeps_its_reason_before_a_minus_sign() -> None:
    assert read_regex_price("-NZ$44,990", ANY_MARKER_THEN_AMOUNT).unread == parse.FOREIGN  # as "-NZ$44,990" is in a cell
    assert read_regex_price("-NZ$44,990", ANY_MARKER_THEN_AMOUNT, currency="NZD").unread == parse.UNREADABLE  # NZ dollars: the minus
    assert read_regex_price("-$44,990ONO", ANY_MARKER_THEN_AMOUNT).unread == parse.UNREADABLE  # unreadable anyway: the same kind
    assert parse.price_reading("-NZ$44,990") == (None, parse.FOREIGN)


@pytest.mark.parametrize(("raw", "price"), [("Asking -$44,990", 44990), ("Ranger-$44,990", 44990), ("$44,990", 44990), ("-$44,990", None)])
def test_a_plain_money_cell_is_read_as_before_the_regex_check(raw: str, price: int | None) -> None:
    loaded = load_config(REPO_ROOT)
    read = parse.read_mapped("price", raw, ReadSettings.from_loaded(loaded), loaded.sources.catalog, parse="money")
    assert read.fields == ({} if price is None else {"price": price})
    assert read.unread == (parse.UNREADABLE if price is None else None)  # a minus sign after the start of a cell is read as before


def test_parse_regex_gives_no_price_for_a_minus_sign_before_the_capture() -> None:
    for raw, price in (("-$44,990", None), ("Asking -$44,990", None), ("$44,990", 44990), ("Ranger-$44,990", 44990)):
        assert parse.parse_regex(raw, AFTER_MARKER, "money", tz=BRISBANE) == price, raw
    assert parse.parse_regex("-12", r"(?P<n>\d+)", "int", tz=BRISBANE) == 12  # only money has a sign to read


REGEX_PRICE = r"{column: price,   parse: regex, pattern: '\$(?P<price>[\d,]+)', type: money}"


def test_a_regex_price_cell_with_a_minus_sign_gives_the_could_not_be_read_warn(workspace: Path, run_cli: RunCli) -> None:
    edit(workspace, SOURCES, "{column: price,   parse: money}", REGEX_PRICE)
    set_cells(workspace, "source_c_classifieds.csv", "price", {"C-301": "-$500", "C-302": "Asking -$500", "C-303": "$500"})
    for argv in (("sources", "check", "--inbox", DAY1), ("doctor", "--inbox", DAY1, "--backend", "fake")):
        code, out, _err = run_cli(*argv)
        assert code == 0
        assert money_warnings(out) == [
            "WARN: source_c_classifieds.csv, price: 2 prices that could not be read, first at row 2 ('-$500'); read as no price."
        ], argv
    items, errors = parse_items(workspace, "source_c")
    assert not errors and [item.fields.get("price") for item in items] == [None, None, 500]


# -- hostile cells: the marker search and the reader stay linear -------------------------------------------------

_FLOOD = 100_000


def _floods() -> dict[str, str]:
    """100k-character floods of every character the marker search touches, each marker repeated, and a valid prefix
    followed by a long run and junk."""
    markers = sorted({marker for written in cfg.CURRENCIES.values() for marker in written})
    chars = sorted({c for marker in markers for c in marker} | {c.lower() for marker in markers for c in marker} | set("0123456789 ,.k-"))
    floods = {f"{c!r} flood": c * _FLOOD for c in chars}
    for marker in markers:
        floods[f"{marker!r} repeated"] = (marker * (_FLOOD // len(marker) + 1))[:_FLOOD]
        floods[f"{marker!r} 1, repeated"] = ((marker + "1 ") * (_FLOOD // (len(marker) + 2) + 1))[:_FLOOD]
    floods |= {
        "a number, spaces, junk": "1" + " " * _FLOOD + "x",
        "a sign and a number, spaces, junk": "$1" + " " * _FLOOD + "x",
        "a prefix, spaces, a sign": "NZ" + " " * _FLOOD + "$1",
        "letters, then a glued sign": "A" * _FLOOD + "$1",
        "a code, letters": "AUD" + "D" * _FLOOD,
        "words and amounts": "Audi $1 " * (_FLOOD // 8),
        "spaces, junk": " " * _FLOOD + "x",  # the leading-minus check: one run of white space, owned once
        "a sign, spaces, junk": "$" + " " * _FLOOD + "x",
        "a code, spaces, junk": "AUD" + " " * _FLOOD + "x",
        "a code, spaces, a minus": "NZ$" + " " * _FLOOD + "-1",
        "minus signs": "-" * _FLOOD + "1",
    }
    return floods


def currency_flood_cases() -> dict[str, Callable[[], Any]]:
    """Each flood read as a price in three currencies (a dollar one, another dollar one, and pounds), with the catalog."""
    catalog = load_config(REPO_ROOT).sources.catalog
    return {
        f"{name}, {code}": (lambda text=text, code=code: parse.price_reading(text, catalog, code))  # noqa: B008  # binds this pass's values
        for name, text in _floods().items()
        for code in ("AUD", "NZD", "GBP")
    }


def test_hostile_money_cells_stay_fast_in_every_currency() -> None:
    _timing.assert_fast(Path(__file__).stem, "currency_flood_cases")


def new_listing_flood_cases() -> dict[str, Callable[[], Any]]:
    """A new listing with a run of each character the minus-sign check looks at before its price, as long as the search
    window allows (the price still stands inside it), and then a price."""
    loaded = load_config(REPO_ROOT)
    source = loaded.sources.listing_sources["source_b"]
    settings = ReadSettings.from_loaded(loaded)

    def read(text: str) -> parse.ChangeListing:
        return parse.read_change_listing(source, text, loaded.sources.catalog, loaded.sources.changes.new_listing_patterns, settings)

    cases: dict[str, Callable[[], Any]] = {}
    run = parse.MAX_SEARCH_CHARS - 200
    for char in sorted({"-", "−", " ", "$", "A", "Z", "1", ",", "."} | {c for m in cfg.CURRENCIES["NZD"] for c in m}):
        for tail in ("-$44,990", "$44,990", "-", "- $ 44,990"):
            text = f"B-204: 2022 Ford Ranger XLT 4x4 45,000km, {char * run}{tail}, Gold Coast, rego 888KLM"
            cases[f"{ascii(char)} flood, then {tail!r}"] = lambda text=text: read(text)  # noqa: B008  # binds this pass's text
    return cases


def test_a_minus_sign_far_into_a_long_new_listing_is_still_seen() -> None:
    listing = read_new_listing(" " * (parse.MAX_SEARCH_CHARS - 200) + "-$44,990")
    assert listing.unread == (("price", parse.UNREADABLE, "-$44,990"),)


def test_hostile_new_listings_stay_fast_before_the_price() -> None:
    _timing.assert_fast(Path(__file__).stem, "new_listing_flood_cases")


def regex_price_flood_cases() -> dict[str, Callable[[], Any]]:
    """A regex money mapping reading a run of each character the minus-sign check looks at before the price (as long as
    the search window allows, so the price still stands inside it, and 100k long for the whitespace and sign ones)."""
    loaded = load_config(REPO_ROOT)
    settings = ReadSettings.from_loaded(loaded)
    catalog = loaded.sources.catalog
    cases: dict[str, Callable[[], Any]] = {}
    inside = parse.MAX_SEARCH_CHARS - 200
    for pattern in (AFTER_MARKER, HOLDS_MARKER):
        for char in sorted({"-", "−", " ", "$", "A", "Z", "1", ",", "."} | {c for m in cfg.CURRENCIES["NZD"] for c in m}):
            for run in (inside, _FLOOD) if char in "- $−" else (inside,):
                for tail in ("-$44,990", "$44,990", "-", "- $ 44,990"):
                    raw = char * run + tail
                    name = f"{pattern} {ascii(char)} x {run}, then {tail!r}"
                    cases[name] = lambda raw=raw, pattern=pattern: parse.read_mapped(  # noqa: B008  # binds this pass's values
                        "price", raw, settings, catalog, parse="regex", pattern=pattern, type_="money"
                    )
    return cases


def test_hostile_regex_money_cells_stay_fast_before_the_price() -> None:
    _timing.assert_fast(Path(__file__).stem, "regex_price_flood_cases")
