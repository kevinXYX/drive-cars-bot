"""The line-template syntax and the Words a pack gives the core."""

from __future__ import annotations

from pathlib import Path

import pytest

from drivecars.config import load_config
from drivecars.words import Words, capitalized, line_names, line_problem, render_line

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_a_line_fills_each_field_and_drops_a_part_with_nothing_in_it() -> None:
    values = {"year": "2021", "make": "Toyota", "km": "", "city": "Brisbane"}
    assert render_line("{year} {make}, {km}, {city}", values) == "2021 Toyota, Brisbane"
    assert render_line("{year} {make}, {km|km not listed}", values) == "2021 Toyota, km not listed"
    assert render_line("{km}", values) == ""
    assert render_line("{year} {missing}", values) == "2021"  # an unknown name shows as empty


def test_a_line_collapses_spaces_and_keeps_its_own_text() -> None:
    assert render_line("{a} bed {b} bath in {c}", {"a": "3", "b": "", "c": "Newtown"}) == "3 bed bath in Newtown"
    assert render_line("{a}   {b}", {"a": "x", "b": "y"}) == "x y"
    assert render_line("fixed text", {}) == "fixed text"


def test_a_line_can_be_filled_by_a_function() -> None:
    assert render_line("{id}, {name}", lambda name: name.upper()) == "ID, NAME"


def test_line_names_are_listed_once_in_order() -> None:
    assert line_names("{a} {b|text}, {a}, {c}") == ["a", "b", "c"]
    assert line_names("no fields") == []


@pytest.mark.parametrize(
    ("template", "problem"),
    [
        ("{a} {b}", None),
        ("{a|text shown when empty}", None),
        ("{a} {colour}", "unknown placeholder '{colour}'; use a, b"),
        ("{a", "a brace is not part of a {name} or {name|text shown when empty}"),
        ("a} {b}", "a brace is not part of a {name} or {name|text shown when empty}"),
        ("{a:>5}", "a brace is not part of a {name} or {name|text shown when empty}"),
    ],
)
def test_a_line_template_is_checked_against_the_names_it_may_use(template: str, problem: str | None) -> None:
    assert line_problem(template, ["a", "b"]) == problem


def test_the_words_of_a_pack_are_read_from_its_vocabulary() -> None:
    cars = Words.from_pack(load_config(REPO_ROOT).pack)
    assert (cars.request, cars.requests, cars.unit, cars.units) == ("deal", "deals", "car", "cars")
    assert (cars.counterparty, cars.counterparties, cars.sold) == ("seller", "sellers", "sold")
    rental = Words.from_pack(load_config(REPO_ROOT / "packs" / "rehearsal").pack)
    assert (rental.request, rental.requests, rental.unit, rental.units) == ("request", "requests", "property", "properties")
    assert (rental.counterparty, rental.counterparties, rental.sold) == ("agent", "agents", "leased")


def test_a_count_uses_the_singular_for_one_and_the_plural_for_the_rest() -> None:
    words = Words(request="deal", requests="deals", unit="car", units="cars")
    assert [words.count(n, "request") for n in (0, 1, 3)] == ["0 deals", "1 deal", "3 deals"]
    assert words.count(1, "unit") == "1 car" and words.count(2, "counterparty") == "2 counterparties"


def test_the_neutral_defaults_name_no_business() -> None:
    words = Words()
    assert (words.request, words.unit, words.counterparty, words.sold) == ("request", "unit", "counterparty", "sold")


def test_a_comma_inside_a_placeholders_own_text_does_not_split_the_line() -> None:
    values = {"a": "3 bed", "b": "", "c": "Newtown"}
    assert render_line("{a}, {b|no parking, no garage}, {c}", values) == "3 bed, no parking, no garage, Newtown"
    assert render_line("{b|no, parking}", {"b": ""}) == "no, parking"
    assert render_line("{b|no, parking}", {"b": "2"}) == "2"
    assert render_line("{a}, {b}, {c|x, y}", {"a": "", "b": "", "c": ""}) == "x, y"  # the empty parts are still dropped
    assert render_line("{b|no, parking}, {c}", {"b": "", "c": "n"}) == "no, parking, n"
    for template in ("{a}, {b|no, parking}", "{b|no, parking}", "{a|x, y, z}, {c|1, 2}"):
        assert "{" not in render_line(template, {}) and "}" not in render_line(template, {})


def test_a_pack_label_is_the_word_a_person_reads_and_an_id_with_none_is_shown_as_it_is() -> None:
    rental = Words.from_pack(load_config(REPO_ROOT / "packs" / "rehearsal").pack)
    assert rental.label("seller_enquiry") == "agent_enquiry"
    assert rental.label("mark_sold_and_withdraw") == "mark_leased_and_withdraw"
    assert rental.label("deals_searched") == "requests_searched"
    assert rental.label("rego_conflict") == "address_conflict"
    assert rental.label("handoff") == "handoff" and rental.label("a pack's own check id") == "a pack's own check id"
    cars = Words.from_pack(load_config(REPO_ROOT).pack)
    assert cars.labels == {}  # the first pack needs none: its ids are its words
    assert [cars.label(i) for i in ("seller_enquiry", "deals_searched", "rego_conflict")] == [
        "seller_enquiry", "deals_searched", "rego_conflict",
    ]  # fmt: skip


def test_a_decision_tag_is_the_packs_word_for_a_gone_item_in_capitals() -> None:
    assert Words(sold="sold").tag() == "SOLD"
    assert Words(sold="leased").tag() == "LEASED"
    assert Words(sold="let out").tag() == "LET OUT"


def test_the_status_of_a_gone_item_is_shown_as_the_packs_word_and_an_active_one_as_it_is() -> None:
    assert Words().label("sold") == "sold" and Words().label("active") == "active"  # the first pack: identity
    assert Words(sold="leased").label("sold") == "leased" and Words(sold="leased").label("active") == "active"
    assert Words(sold="let out", labels={"seller_enquiry": "agent_enquiry"}).label("sold") == "let out"


def test_the_attention_flags_are_labelled_by_the_pack_and_shown_as_they_are_by_the_first_pack() -> None:
    from drivecars.config import ATTENTION_FLAGS

    rental = Words.from_pack(load_config(REPO_ROOT / "packs" / "rehearsal").pack)
    assert rental.label("deal_closed") == "request_closed"
    assert [rental.label(flag) for flag in ATTENTION_FLAGS if flag != "deal_closed"] == [f for f in ATTENTION_FLAGS if f != "deal_closed"]
    cars = Words.from_pack(load_config(REPO_ROOT).pack)
    assert [cars.label(flag) for flag in ATTENTION_FLAGS] == list(ATTENTION_FLAGS)


def test_a_label_is_capitalised_without_lowering_the_rest_of_the_word() -> None:
    assert capitalized("RFQ") == "RFQ" and capitalized("deal") == "Deal" and capitalized("") == ""
    assert capitalized("iPad order") == "IPad order"
    assert "RFQ".capitalize() == "Rfq"  # what str.capitalize does, and why it is not used


def test_a_count_of_one_is_singular_and_never_a_word_with_a_bracketed_s() -> None:
    words = Words(unit="property", units="properties")
    assert words.count(1, "unit") == "1 property" and words.count(3, "unit") == "3 properties"
    assert "(s)" not in words.count(3, "unit")


def test_the_first_pack_shows_every_engine_id_as_it_is_so_its_output_is_unchanged() -> None:
    """Drive Cars needs no labels: each id a person reads is the id itself and the gone-item tag is still [SOLD]."""
    from drivecars.config import label_ids

    cars = Words.from_pack(load_config(REPO_ROOT).pack)
    assert all(cars.label(name) == name for name in label_ids()) and cars.tag() == "SOLD"
    rental = Words.from_pack(load_config(REPO_ROOT / "packs" / "rehearsal").pack)
    assert rental.tag() == "LEASED" and {name for name in label_ids() if rental.label(name) != name} == set(rental.labels)
