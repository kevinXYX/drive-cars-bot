"""The tone of a seller enquiry, checked in code.

The Skill's tone rules (SKILL.md, "Tone") ask the writer to open by saying who we are, to sign off as the deal's
salesman (the admin's sign-off for a deal with no salesman), to make no offers, counter-offers or promises. Until now
nothing in code held a draft to them: V2's probe found six drafts that passed every check (no opening, a wrong
signer, another business's name, a deposit offer, "would you take a bit less", "will definitely buy"). Each is now a
problem of its own, and the same checks run again when a person approves the draft (``validators.draft_problems``).

What each check reads comes from the pack, never from code (config/pack.yaml, ``enquiry_tone``): the business is the
pack's ``title``, the signer is the deal's salesman through ``routing.owner_signer`` and ``admin_signer``, the lead-ins
that say who is writing are ``enquiry_tone.introductions``, and each wording check is a named group with its own reason.
Every real writer draft we have passes (``real_drafts.json``: the recorded runs and the 25 Dec capture). A word on its
own (buy, less, come down, transfer, deposit, pay, hold) never fails a draft, only a phrase that offers, haggles or
promises: the sentences the checks are tried against, both ways, are in ``tone_phrases.json``.

The names are the brief's fictional ones.
"""

from __future__ import annotations

import dataclasses
import json
import re
import re._constants as sre_constants  # the regex parser's own tree, to read each pattern's quantifiers (Python 3.12+)
import re._parser as sre_parser
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import _timing
from drivecars.config import ConfigError, load_config
from drivecars.models import Item, Request
from drivecars.rules import Policy
from drivecars.validators import (
    DraftFacts,
    _other_business_rx,
    _tone_facts,
    _tone_problems,
    check_text,
    draft_problems,
    enquiry_facts,
)
from test_rules import B204, DC601, DC602, DC605, DC607, day1_items, edit, policy

POLICY = policy()
RULES = POLICY.rules
REPO_ROOT = Path(__file__).resolve().parents[2]
PACK = "config/pack.yaml"
ITEMS: dict[str, Item] = {i.id: i for i in (*day1_items(), B204)}
CUSTOMERS = {"DC-601": "Amelia R.", "DC-602": "Ben S.", "DC-605": "Ella W.", "DC-607": "Grace H."}
DEALS: dict[str, Request] = {
    d.id: dataclasses.replace(d, customer=CUSTOMERS[d.id]) for d in (DC601, DC602, DC605, DC607)
}

OPENING = "does not name the business in its opening (Drive Cars)"
OTHER = "names a business other than Drive Cars as its own"
JACK = "does not end with its sign-off (Jack, Drive Cars)"
ADMIN = "does not end with its sign-off (The Drive Cars team)"
DEPOSIT = "offers a deposit or a payment, which an enquiry never does"
HAGGLE = "haggles over the price, which an enquiry never does"
PROMISE = "promises to buy, which an enquiry never does"
WORDING = (DEPOSIT, HAGGLE, PROMISE)
TONE = (OPENING, OTHER, JACK, ADMIN, *WORDING)


def facts(listing: str = "A-102", deal: Request = DEALS["DC-601"], **kw: Any) -> DraftFacts:
    return enquiry_facts(ITEMS[listing], deal, POLICY, **kw)


def problems(text: str, listing: str = "A-102", deal: Request = DEALS["DC-601"], **kw: Any) -> list[str]:
    return check_text(text, "seller_enquiry", RULES, facts(listing, deal, **kw))


def tone(found: list[str]) -> list[str]:
    """The tone problems among them (the other checks have their own tests)."""
    return [p for p in found if p in TONE]


# V2's probe (SP\verify\v2\v2_signer_probe.py): a good draft for A-102 on Jack's deal, and the texts it changed.
GOOD = (
    "Hi, this is Jack from Drive Cars. We're a car-buying service with a client interested in your 2019 Toyota RAV4 "
    "Cruiser Hybrid (listing A-102, rego 456DEF). Is it still available? Could you also tell me about its condition "
    "and service history? Thanks, Jack, Drive Cars"
)
SIGN = " Thanks, Jack, Drive Cars"
BASE = GOOD.removesuffix(SIGN)
NO_INTRO = (
    "Is your 2019 Toyota RAV4 Cruiser Hybrid (listing A-102, rego 456DEF) still available? Could you tell me about "
    "its condition and service history?"
)


# -- V2's six drafts: each fails, with its own reason -------------------------------------------------------------


def test_the_good_draft_passes_every_check() -> None:
    assert problems(GOOD) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(NO_INTRO, [OPENING, JACK], id="no opening and no sign-off"),
        pytest.param(GOOD.replace("Jack", "Caleb"), [JACK], id="signed by another salesman"),
        pytest.param(GOOD.replace("Drive Cars", "Coast Motors"), [OPENING, OTHER], id="another business as us"),
        pytest.param(BASE + " We're happy to pay a deposit today to hold it." + SIGN, [DEPOSIT], id="a deposit offer"),
        pytest.param(BASE + " Would you take a bit less for a quick sale?" + SIGN, [HAGGLE], id="a bit less"),
        pytest.param(BASE + " Our client will definitely buy it this week." + SIGN, [PROMISE], id="will definitely buy"),
    ],
)
def test_each_draft_v2_found_fails_with_its_own_reason(text: str, expected: list[str]) -> None:
    assert sorted(tone(problems(text))) == sorted(expected)


def test_each_of_the_six_reasons_is_its_own_line() -> None:
    found = problems(NO_INTRO) + problems(GOOD.replace("Drive Cars", "Coast Motors")) + problems(GOOD.replace("Jack", "Caleb"))
    assert {OPENING, OTHER, JACK} <= set(found)
    assert len({OPENING, OTHER, JACK, DEPOSIT, HAGGLE, PROMISE}) == 6


def test_a_dollar_counter_offer_and_per_week_are_still_caught_by_the_existing_checks() -> None:
    offer = problems(BASE + " Would you take $35,000?" + SIGN)
    assert any("price other than the listing's own price" in p for p in offer), offer
    weekly = problems(BASE + " Finance from $120 per week." + SIGN)
    assert any("weekly_repayments" in p for p in weekly) and any("price other than" in p for p in weekly), weekly


def test_a_problem_never_repeats_the_drafts_own_words() -> None:
    found = problems(BASE + " Would you take a bit less for a quick sale, Coast Motors?" + SIGN.replace("Jack", "Zed"))
    assert tone(found) and not any("quick sale" in p or "Zed" in p for p in found)


# -- the deal's salesman, or the admin for a deal with no salesman --------------------------------------------------

A105 = (
    "Hi, this is the Drive Cars team. We're a car-buying service with a client interested in your 2021 Kia Sportage SX "
    "(listing A-105, rego 654MNO). Is it still available? Could you also tell us about its condition and service "
    "history? Thanks, The Drive Cars team"
)


def test_a_deal_with_no_salesman_is_signed_by_the_admin() -> None:
    assert problems(A105, "A-105", DEALS["DC-605"]) == []


def test_a_salesmans_signature_on_a_deal_with_no_salesman_fails() -> None:
    text = A105.replace("The Drive Cars team", "Jack, Drive Cars")
    assert tone(problems(text, "A-105", DEALS["DC-605"])) == [ADMIN]


def test_the_admins_signature_on_a_deal_with_a_salesman_fails() -> None:
    text = GOOD.replace("Jack, Drive Cars", "The Drive Cars team")
    assert tone(problems(text)) == [JACK]


def test_each_salesman_signs_his_own_deal() -> None:
    caleb = GOOD.replace("Jack", "Caleb").replace("A-102", "A-103").replace("2019 Toyota RAV4 Cruiser Hybrid", "2021 Ford Ranger XLT 4x4")
    caleb = caleb.replace("456DEF", "789GHI")
    assert problems(caleb, "A-103", DEALS["DC-602"]) == []
    assert tone(problems(caleb, "A-103", DEALS["DC-601"])) == [JACK]  # Jack's deal: Caleb may not sign it


# The closing is the last sentence before any P.S. (a one-word sentence after the sign-off, "Regards", goes with the one
# before it). On a deal with a salesman it must name him: his first name, alone or with a surname, an initial, a role, the
# business or a branch. On a deal with none it must be the admin's sign-off or a close variant, and name no person.
SALESMAN_SIGNS = [
    "Thanks, Jack, Drive Cars.",
    "Thanks, jack, drive cars",
    "Thanks, Jack, Drive Cars!\n",
    "Thanks,\nJack\nDrive Cars",
    "Jack, Drive Cars",
    "Thanks, Jack",
    "Thanks, Jack Smith",
    "Thanks, Jack R.",
    "Thanks, Jack R., Drive Cars",
    "Thanks, Jack Smith, Drive Cars",
    "Thanks, Jack from Drive Cars",
    "Kind regards, Jack (Drive Cars)",
    "Thanks,\nJack\nSales consultant, Drive Cars",
    "Thanks,\n\nJack\n\nSales Consultant\nDrive Cars Brisbane",
    "Thanks, Jack, Drive Cars Brisbane",
    "Thanks, Jack and the team at Drive Cars",
    "Thanks, Jack, Drive Cars. Regards",
    "Thanks, Jack, Drive Cars\nP.S. Weekends suit us too.",
    "Thanks, Jack, Drive Cars\n\nPS: weekends suit us too.",
    "Thanks, Jack, Drive Cars. P.S. Weekends suit us too.",
    "Thanks, Jack, Drive Cars. P.P.S. Call any time.",
]
NOT_THE_SALESMAN = [
    "Thanks, Drive Cars",
    "Thanks, the team at Drive Cars",
    "Thanks, The Drive Cars team",
    "Thanks, Caleb, Drive Cars",
    "Thanks, Caleb from Drive Cars",
    "Thanks, Jackson, Drive Cars",
    "Thanks, Drive Cars Brisbane",
    "Thanks, Caleb, Drive Cars\nP.S. Jack says hello.",
    "Thanks",
]
ADMIN_SIGNS = [
    "Thanks, The Drive Cars team",
    "Thanks, the team at Drive Cars",
    "Thanks, Drive Cars team",
    "Thanks, Drive Cars",
    "Kind Regards, The Drive Cars team",
    "Thanks,\nThe Drive Cars team",
    "Thanks, The Drive Cars Brisbane team",
    "Thanks, The Drive Cars team\nP.S. Weekends suit us too.",
]
NOT_THE_ADMIN = [
    "Thanks, Jack, Drive Cars",
    "Thanks, Jack from Drive Cars",
    "Thanks, Jack from the team at Drive Cars",
    "Thanks, Jack and the team at Drive Cars",
    "Thanks Jack from Drive Cars",
    "Thanks, Jack Smith",
    "Thanks, Jack",
    "Thanks",
]
A105_BASE = A105.removesuffix(" Thanks, The Drive Cars team")


@pytest.mark.parametrize("ending", SALESMAN_SIGNS)
def test_a_sign_off_that_names_the_salesman_passes(ending: str) -> None:
    assert problems(BASE + " " + ending) == []


@pytest.mark.parametrize("ending", NOT_THE_SALESMAN)
def test_a_closing_that_does_not_name_the_salesman_fails(ending: str) -> None:
    assert tone(problems(BASE + " " + ending)) == [JACK]


@pytest.mark.parametrize("ending", ADMIN_SIGNS)
def test_the_admins_sign_off_or_a_close_variant_passes_on_a_deal_with_no_salesman(ending: str) -> None:
    assert problems(A105_BASE + " " + ending, "A-105", DEALS["DC-605"]) == []


@pytest.mark.parametrize("ending", NOT_THE_ADMIN)
def test_a_salesmans_name_in_the_closing_fails_on_a_deal_with_no_salesman(ending: str) -> None:
    assert tone(problems(A105_BASE + " " + ending, "A-105", DEALS["DC-605"])) == [ADMIN]


def test_the_name_must_be_in_the_closing_not_in_the_opening() -> None:
    short = "Hi, this is Jack from Drive Cars. Is the 2019 Toyota RAV4 Cruiser Hybrid (listing A-102, rego 456DEF) still available?"
    assert tone(problems(short + " Thanks", "A-102")) == [JACK]  # "Jack" is in the opening only
    assert tone(problems(short + " Thanks, Jack", "A-102")) == []


def test_a_name_in_the_post_script_is_not_a_sign_off() -> None:
    assert tone(problems(BASE + " Thanks, Drive Cars\nP.S. Jack here, call me.")) == [JACK]


def test_a_co_signer_beside_the_salesman_is_not_told_from_a_name_the_check_does_not_know() -> None:
    """The check knows the deal's salesman only: a second person named beside him passes (a decision, see the README)."""
    assert tone(problems(BASE + " Thanks, Jack and Caleb, Drive Cars")) == []


def test_a_deal_the_check_does_not_know_has_no_signer_to_check() -> None:
    nobody = enquiry_facts(ITEMS["A-102"], None, POLICY)
    assert nobody.signer == "" and check_text(GOOD.replace("Jack, Drive Cars", "Zed"), "seller_enquiry", RULES, nobody) == []


# -- the opening ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        GOOD.replace("Hi, this is Jack from Drive Cars.", "Hi, I'm Jack with Drive Cars, a car-buying service."),
        GOOD.replace("Hi, this is Jack from Drive Cars.", "G'day, Drive Cars here, asking for a client."),
        GOOD.replace("Hi, this is Jack from Drive Cars.", "HI, THIS IS JACK FROM DRIVE CARS."),
        GOOD.replace("Hi, this is Jack from Drive Cars.", "Hello.  This is Jack at  Drive   Cars."),
    ],
)
def test_the_opening_may_name_the_business_in_its_own_words(text: str) -> None:
    assert tone(problems(text)) == []


@pytest.mark.parametrize(
    "opening",
    [
        "Hi, this is Jack from Driveway Cars.",
        "Hi, this is Jack, from a car-buying service.",
        "Hi, this is Jack from Drive Carsonville.",
        "Hi there.",
    ],
)
def test_an_opening_that_does_not_name_the_business_fails(opening: str) -> None:
    assert OPENING in problems(GOOD.replace("Hi, this is Jack from Drive Cars.", opening))


def test_the_business_must_be_named_in_the_opening_not_later() -> None:
    late = "Hi, we have a question about your car, and we would like to hear about it soon. " * 3
    text = GOOD.replace("Hi, this is Jack from Drive Cars. ", late + "We are Drive Cars. ")
    assert OPENING in problems(text)


# -- another business as us -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "intro",
    [
        "Hi, this is Jack from Coast Motors.",
        "Hi, this is Jack at Coast Motors, a car-buying service.",
        "Hi, Jack here from Coast Motors.",
        "Hi, it's Jack with Coast Motors. We're the Drive Cars team.",
    ],
)
def test_naming_another_business_as_ours_is_its_own_problem(intro: str) -> None:
    assert OTHER in problems(GOOD.replace("Hi, this is Jack from Drive Cars.", intro))


def test_the_admin_intro_naming_another_business_is_caught_without_a_salesman() -> None:
    text = A105.replace("this is the Drive Cars team", "this is the Coast Motors team")
    assert OTHER in problems(text, "A-105", DEALS["DC-605"])


@pytest.mark.parametrize(
    "text",
    [
        GOOD.replace("Hi, this is Jack from Drive Cars.", "Hi, this is Jack from Drive Cars, a car-buying service in Brisbane."),
        GOOD.replace("this is Jack from Drive Cars.", "this is Jack from the Drive Cars team."),
        GOOD.replace("Hi, this is Jack from Drive Cars.", "Hi, I'm writing from Brisbane with a question. We are Drive Cars."),
        GOOD.replace("We're a car-buying service", "We're a car-buying service at a good time for you"),
    ],
)
def test_a_phrase_that_is_not_the_salesman_naming_a_business_is_not_one(text: str) -> None:
    assert OTHER not in problems(text)


# Anyone, not only the deal's salesman, may be said to write from another business: "from" and capitalised words that
# end in one of the pack's business words (enquiry_tone.business_words: Motors, Cars, Auto ...) in the opening or the
# closing, when the name is not ours.
INTRO = "Hi, this is Jack from Drive Cars."


@pytest.mark.parametrize(
    "intro",
    [
        "Hi, I'm from Smith Motors.",
        "Hi, this is Sam from Coast Motors.",
        "Hi, this is Sam from Coast Motors, working with Drive Cars on behalf of a client.",
        "Hello from Smith Auto.",
        "Hi, Sam from Harbour Car Sales here.",
        "Hi, this is Sam from Bayside Dealership.",
        "Hi, this is Sam from Sunny Autos.",
        "Hi, this is Sam from Premier Automotive.",
        "HI, THIS IS SAM FROM COAST MOTORS.",
        "Hi, this is Sam from Smith motors.",
    ],
)
def test_another_business_named_with_from_in_the_opening_fails(intro: str) -> None:
    assert OTHER in problems(GOOD.replace(INTRO, intro))


def test_another_business_named_in_the_closing_fails() -> None:
    assert OTHER in problems(GOOD.replace("Thanks, Jack, Drive Cars", "Thanks, Sam from Coast Motors"))
    assert OTHER in problems(GOOD.replace("Thanks, Jack, Drive Cars", "Thanks, Jack from Coast Motors"))


def test_a_post_script_is_neither_opening_nor_closing() -> None:
    assert OTHER not in problems(GOOD + "\nP.S. I was told about you by Sam from Coast Motors.")


@pytest.mark.parametrize(
    "intro",
    [
        "Hi, this is Jack from Drive Cars Brisbane.",
        "Hi, this is Jack from Drive Cars, based near Toowoomba.",
        "Hi, this is Jack from Drive Cars. I saw your ad on Carsales.",
        "Hi, this is Jack from the Drive Cars team.",
        "Hi, this is Jack from DRIVE CARS.",
        "Hi, this is Jack from Drive Cars, writing from Toowoomba.",
        "Hi, this is Jack from Drive Cars. I found it from Brisbane.",
    ],
)
def test_our_own_business_with_a_branch_and_a_place_name_pass(intro: str) -> None:
    assert OTHER not in problems(GOOD.replace(INTRO, intro))


def test_a_business_word_in_the_middle_of_the_text_is_not_read() -> None:
    """Only the opening and the closing say who is writing: a car's history may name a dealer in between."""
    middle = BASE + " Was it first bought from Smith Motors? Is the logbook up to date?" + SIGN
    assert OTHER not in problems(middle)


def test_the_business_words_are_the_packs_own() -> None:
    assert _other_business_rx(("Realty",)).search("Hi, this is Sam from Coast Realty.")
    assert not _other_business_rx(("Realty",)).search("Hi, this is Sam from Coast Motors.")
    assert {"Motors", "Cars", "Auto"} <= set(POLICY.pack.enquiry_tone.business_words)
    assert RENTAL.pack.enquiry_tone.business_words and "Motors" not in RENTAL.pack.enquiry_tone.business_words


def test_the_rehearsal_pack_names_its_own_other_businesses() -> None:
    found = check_text(
        f"Hi, this is Sam from Coastline Realty, working with {RENTAL.pack.title}. Thanks", "seller_enquiry", RENTAL.rules, RENTAL_TONE
    )
    assert f"names a business other than {RENTAL.pack.title} as its own" in found


# -- the wording groups: a reason each --------------------------------------------------------------------------------


# A word on its own (buy, purchase, less, come down, transfer, deposit, pay, hold) never fails a draft: only a phrase where
# we make an offer or a counter-offer, offer the seller a deposit or a payment, haggle, or promise to buy. The sentences
# are in tone_phrases.json (the same file the pack's patterns are tried against); a borderline phrase is a decision below.
# "Could you hold it for us?" asks the seller to wait, so it passes; "did you drop the price?" asks about the past, while
# "could you drop the price?" asks the seller for a cut; "we're happy to pay for it" (a mechanic) names no figure, time,
# cash or deposit.
PHRASES = json.loads(Path(__file__).with_name("tone_phrases.json").read_text(encoding="utf-8"))
DRIVE_REASONS = {"deposit_or_payment": DEPOSIT, "haggling": HAGGLE, "promise_to_buy": PROMISE}


def phrase_cases(section: dict[str, Any]) -> list[Any]:
    return [pytest.param(group, text, id=text) for group, texts in section["bad"].items() for text in texts]


@pytest.mark.parametrize(("group", "extra"), phrase_cases(PHRASES["drive_cars"]))
def test_each_offer_haggle_or_promise_fails_with_its_own_reason(group: str, extra: str) -> None:
    assert tone(problems(BASE + " " + extra + SIGN)) == [DRIVE_REASONS[group]]


@pytest.mark.parametrize("extra", PHRASES["drive_cars"]["good"])
def test_an_ordinary_sentence_trips_no_wording_group(extra: str) -> None:
    assert tone(problems(BASE + " " + extra + SIGN)) == []


@pytest.mark.parametrize(
    "extra",
    [
        "I'm asking on behalf of a client.",
        "Could you also tell me whether the logbook is up to date?",
        "How many owners has it had?",
        "Is it a manual or an automatic?",
        "Where can the car be seen?",
        "Will it be available this week?",
        "What shape is the paint in?",
        "We would like to hear from you soon.",
    ],
)
def test_ordinary_questions_trip_no_wording_group(extra: str) -> None:
    assert not set(problems(BASE + " " + extra + SIGN)) & set(WORDING)


# Borderline phrases, each a decision (a false refusal costs more than a miss: the writer's prompt and the person who
# approves are the main guard, so a phrase that only talks about interest, a seller's own terms or a past event passes).
BORDERLINE_PASSES = [
    pytest.param("Our client is keen to buy a car like this one.", id="keen to buy: interest, not a promise"),
    pytest.param("My client is ready to buy a hybrid like this.", id="ready to buy: readiness, not a promise"),
    pytest.param("Our client is interested in buying it if the history checks out.", id="interested in buying it"),
    pytest.param("Is a deposit needed to hold it?", id="asks about the seller's own deposit terms"),
    pytest.param("What payment methods do you accept?", id="asks how the seller takes payment"),
    pytest.param("Is the price firm?", id="firm: no flexible, negotiable or room"),
    pytest.param("Has the price come down recently?", id="asks about a past drop in the price"),
    pytest.param("We would buy it if the history is clean.", id="would buy: a condition, not a promise"),
    pytest.param("We want to buy it today.", id="want to buy: intent, not a promise"),
    pytest.param("Should I consider it sold if I hear nothing?", id="consider it sold, asked as a question"),
    pytest.param("Could you take 40 photos of the underside?", id="a number after take that is a count"),
    pytest.param("Could we meet at 45 Smith Street?", id="a number that is an address"),
    pytest.param("How about 25?", id="a bare number under 32 may be a day or an hour, so it is not read as a price"),
]
BORDERLINE_FAILS = [
    pytest.param("Can we pay cash?", DEPOSIT, id="asks to pay cash: offers it"),
    pytest.param("We are ready to pay today.", DEPOSIT, id="ready to pay: offers it"),
    pytest.param("What is the least you would accept?", HAGGLE, id="the least you would accept: asks for a lower price"),
    pytest.param("My client is sure to buy it.", PROMISE, id="sure to buy: a promise"),
]


@pytest.mark.parametrize("extra", BORDERLINE_PASSES)
def test_a_borderline_phrase_that_only_shows_interest_passes(extra: str) -> None:
    assert tone(problems(BASE + " " + extra + SIGN)) == []


@pytest.mark.parametrize(("extra", "reason"), BORDERLINE_FAILS)
def test_a_borderline_phrase_that_offers_or_promises_fails(extra: str, reason: str) -> None:
    assert tone(problems(BASE + " " + extra + SIGN)) == [reason]


@pytest.mark.parametrize(
    ("extra", "reasons"),
    [
        pytest.param("If you bring the price down we'll take it.", [HAGGLE, PROMISE], id="a price cut asked of the seller, and a promise"),
        pytest.param("Happy to pay $30,000.", [DEPOSIT, HAGGLE], id="a payment that names a figure, which is also a figure offer"),
    ],
)
def test_a_sentence_with_two_kinds_of_wording_fails_with_both_reasons(extra: str, reasons: list[str]) -> None:
    assert sorted(tone(problems(BASE + " " + extra + SIGN))) == sorted(reasons)


# "Bring it down to" or "take it down to" is a trip ("to the Gold Coast", "to the mechanic"), so the price-cut wording does
# not read "to" after "down"; a price brought down to or by a figure still fails, each through a check of its own.
FIGURE = "names a price other than the listing's own price"


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        pytest.param("Could you bring it down to $35,000?", FIGURE, id="down to a $ figure: the figure check"),
        pytest.param("could you come down to 35k?", HAGGLE, id="come down to a k figure: the come-down-to wording"),
        pytest.param("Can you knock it down a bit?", HAGGLE, id="knock it down a bit: the price-cut wording"),
        pytest.param("Could you take it down by $1,000?", HAGGLE, id="take it down by a figure: the price-cut wording"),
    ],
)
def test_a_price_brought_down_to_or_by_a_figure_still_fails(extra: str, reason: str) -> None:
    found = problems(BASE + " " + extra + SIGN)
    assert any(p.startswith(reason) for p in found), found


def test_the_curly_apostrophe_is_read_as_the_straight_one() -> None:
    curly = chr(0x2019)
    assert tone(problems(BASE + f" We{curly}ll buy it if the history is good." + SIGN)) == [PROMISE]
    assert tone(problems(BASE + f" I{curly}d like to put down a deposit." + SIGN)) == [DEPOSIT]
    assert tone(problems(BASE + f" What{curly}s the least you{curly}d take?" + SIGN)) == [HAGGLE]


RENTAL = Policy.from_loaded(load_config(REPO_ROOT / "packs" / "rehearsal"))  # the second pack: another business, its own words
RENTAL_TONE = DraftFacts(**_tone_facts(None, RENTAL))


def rehearsal_found(text: str) -> list[str]:
    """The wording reasons the rehearsal pack's own checks find in ``text`` (an enquiry that names its business)."""
    found = check_text(f"Hi, this is {RENTAL.pack.title}, asking about a place. {text}", "seller_enquiry", RENTAL.rules, RENTAL_TONE)
    return [reason for reason in (c.reason for c in RENTAL.pack.enquiry_tone.wording.values()) if reason in found]


def rehearsal_cases() -> list[Any]:
    reasons = {group: check.reason for group, check in RENTAL.pack.enquiry_tone.wording.items()}
    return [pytest.param(reasons[group], text, id=text) for group, texts in PHRASES["rehearsal"]["bad"].items() for text in texts]


@pytest.mark.parametrize(("reason", "text"), rehearsal_cases())
def test_the_rehearsal_pack_refuses_its_own_offers_haggling_and_promises(reason: str, text: str) -> None:
    assert rehearsal_found(text) == [reason]


@pytest.mark.parametrize("text", PHRASES["rehearsal"]["good"])
def test_the_rehearsal_pack_lets_its_ordinary_sentences_through(text: str) -> None:
    assert rehearsal_found(text) == []


@pytest.mark.parametrize(
    ("text", "groups"),
    [
        pytest.param("If you bring the rent down we'll take it.", ["haggling", "promise_to_rent"], id="a rent cut asked for, and a promise"),
        pytest.param("Happy to pay $600.", ["deposit_or_payment", "haggling"], id="a payment that names a figure"),
    ],
)
def test_the_rehearsal_pack_gives_both_reasons_for_two_kinds_of_wording(text: str, groups: list[str]) -> None:
    assert sorted(rehearsal_found(text)) == sorted(RENTAL.pack.enquiry_tone.wording[group].reason for group in groups)


def test_a_group_added_in_the_pack_config_is_enforced_with_no_code(workspace: Path) -> None:
    edit(workspace, PACK, "    promise_to_buy:", "    no_finance_talk:\n      reason: talks about finance, which an enquiry never does\n      patterns: ['\\bfinance owing\\b']\n    promise_to_buy:")
    changed = Policy.from_loaded(load_config(workspace))
    found = check_text(
        BASE + " Is there finance owing on it?" + SIGN, "seller_enquiry", changed.rules, enquiry_facts(ITEMS["A-102"], DEALS["DC-601"], changed)
    )
    assert "talks about finance, which an enquiry never does" in found


# -- every real writer draft passes ------------------------------------------------------------------------------------

REAL = json.loads((Path(__file__).with_name("real_drafts.json")).read_text(encoding="utf-8"))
REAL_ASKS_TOWBAR = {"run2 Q16"}  # the writer was told to ask about the towbar (the deal's stated need, B-204's listing)


def real_facts(entry: dict[str, Any]) -> DraftFacts:
    listing, deal = entry["listing"], DEALS[entry["deal"]]
    foreign = [value for other in ITEMS.values() if other.id != listing for value in (other.id, other.unit_key) if value]
    owner = (deal.owner or "").split()[:1]
    needs = ("towbar",) if entry["id"] in REAL_ASKS_TOWBAR else ()
    return enquiry_facts(ITEMS[listing], deal, POLICY, allowed=tuple(owner), foreign=foreign, needs=needs)


@pytest.mark.parametrize("entry", REAL["enquiries"], ids=[e["id"] for e in REAL["enquiries"]])
def test_every_real_seller_enquiry_passes_every_check(entry: dict[str, Any]) -> None:
    assert draft_problems("seller_enquiry", entry["text"], RULES, real_facts(entry)) == []


@pytest.mark.parametrize("entry", REAL["notes"], ids=[e["id"] for e in REAL["notes"]])
def test_every_real_note_summary_passes_its_checks(entry: dict[str, Any]) -> None:
    assert check_text(entry["text"], "note_summary", RULES) == []


def test_the_real_drafts_are_the_ones_the_brief_names() -> None:
    assert len(REAL["enquiries"]) == 7 and len(REAL["notes"]) == 7  # 13 handback writer drafts and the capture's note
    assert sum(e["id"].startswith("run") for e in (*REAL["enquiries"], *REAL["notes"])) == 13
    assert all(text.isascii() for text in (e["text"] for e in (*REAL["enquiries"], *REAL["notes"])))


# -- the sign-off is the one the writer is given -----------------------------------------------------------------------


def test_the_signer_the_check_expects_is_the_one_the_writer_is_given() -> None:
    from drivecars.roles import _signer_and_intro
    from drivecars.validators import signer_for

    for deal in DEALS.values():
        _owner, _intro, given = _signer_and_intro(deal.owner, POLICY)
        assert signer_for(deal.owner, POLICY) == given, deal.id
    assert signer_for("Jack Smith", POLICY) == "Jack, Drive Cars" and signer_for(None, POLICY) == "The Drive Cars team"
    assert signer_for("  ", POLICY) == "The Drive Cars team"


def test_a_hostile_owner_name_is_read_as_the_writer_is_given_it() -> None:
    """The signer the check expects is the writer's signer for any value a CRM may hold in the owner column."""
    from drivecars.roles import _signer_and_intro
    from drivecars.validators import first_name, signer_for

    bidi, zero_width = chr(0x202E), chr(0x200B)  # a right-to-left override and a zero-width space
    for owner in (f"Jack{bidi} Smith", "  jack\tsmith  ", "J" * 200 + " Smith", "\x00\x01", zero_width, "O'Brien Smith", "Zoe\nCars"):
        assert signer_for(owner, POLICY) == _signer_and_intro(owner, POLICY)[2], repr(owner)
    assert first_name("J" * 200) == "J" * 60 and first_name(None) == "" and first_name(" \t ") == ""


def test_the_facts_approve_rebuilds_follow_the_salesman_the_deal_has_now() -> None:
    """approve reads the deal as the store holds it today: a deal handed to another salesman after the draft was
    written needs that salesman's sign-off, and a deal the store no longer has is not checked for one."""
    from drivecars.validators import facts_from_kept, kept_facts

    kept = kept_facts(facts("A-102"), RULES, shown=lambda ref: ref)
    for deal, signer in ((DEALS["DC-601"], "Jack, Drive Cars"), (DEALS["DC-602"], "Caleb, Drive Cars"), (DEALS["DC-605"], "The Drive Cars team")):
        rebuilt = facts_from_kept(kept, deal, POLICY)
        assert (rebuilt.business, rebuilt.signer) == ("Drive Cars", signer)
        found = check_text(GOOD, "seller_enquiry", RULES, rebuilt)  # Jack signed it
        assert [p for p in found if "sign-off" in p] == ([] if signer == "Jack, Drive Cars" else [f"does not end with its sign-off ({signer})"])
    gone = facts_from_kept(kept, None, POLICY)
    assert gone.signer == "" and gone.business == "Drive Cars" and tone(check_text(GOOD, "seller_enquiry", RULES, gone)) == []


def test_the_facts_carry_the_business_the_signer_and_the_salesman() -> None:
    got = facts("A-102")
    assert (got.business, got.signer, got.owner) == ("Drive Cars", "Jack, Drive Cars", "Jack")
    admin = facts("A-105", DEALS["DC-605"])
    assert (admin.business, admin.signer, admin.owner) == ("Drive Cars", "The Drive Cars team", "")


# -- the pack's config is checked at load ---------------------------------------------------------------------------------


def load_error(root: Path) -> ConfigError:
    with pytest.raises(ConfigError) as info:
        load_config(root)
    return info.value


def test_the_shipped_packs_enquiry_tone_loads_clean(workspace: Path) -> None:
    loaded = load_config(workspace)
    assert loaded.warnings == []
    tone_config = loaded.pack.enquiry_tone
    assert {"deposit_or_payment", "haggling", "promise_to_buy"} <= set(tone_config.wording)
    assert all(check.reason and check.patterns for check in tone_config.wording.values())


def test_a_pack_with_no_enquiry_tone_is_refused(workspace: Path) -> None:
    edit(workspace, PACK, "enquiry_tone:", "enquiry_toen:")
    lines = load_error(workspace).lines
    assert "config/pack.yaml: enquiry_tone: is required" in lines


def test_the_opening_and_the_business_words_are_in_the_pack_config(workspace: Path) -> None:
    tone_config = load_config(workspace).pack.enquiry_tone
    assert tone_config.opening_chars == 200
    assert {"Motors", "Cars", "Auto", "Autos", "Automotive", "Car Sales", "Dealership"} <= set(tone_config.business_words)


def test_the_opening_window_is_the_packs_to_set(workspace: Path) -> None:
    """A text that names the business 56 characters in: a window of 40 does not hold it, a window of 80 does."""
    late = GOOD.replace("Hi, this is Jack from Drive Cars.", "Hello there, I hope you are well today. This is Jack from Drive Cars.")

    def found_with(chars: int, old: int) -> list[str]:
        edit(workspace, PACK, f"opening_chars: {old}", f"opening_chars: {chars}")
        changed = Policy.from_loaded(load_config(workspace))
        return check_text(late, "seller_enquiry", changed.rules, enquiry_facts(ITEMS["A-102"], DEALS["DC-601"], changed))

    assert OPENING in found_with(40, 200)
    assert OPENING not in found_with(80, 40)


def test_a_window_the_skills_own_intro_does_not_fit_in_is_refused_at_load(workspace: Path) -> None:
    edit(workspace, PACK, "opening_chars: 200", "opening_chars: 20")
    lines = load_error(workspace).lines
    assert any(line.startswith("skills/drive-cars/SKILL.md: templates.seller_enquiry: ") and OPENING in line for line in lines), lines


@pytest.mark.parametrize(
    ("old", "new", "key"),
    [
        ("opening_chars: 200", "opening_chars: 0", "enquiry_tone.opening_chars"),
        ("opening_chars: 200", "opening_chars: -5", "enquiry_tone.opening_chars"),
        ("opening_chars: 200", "opening_chars: 401", "enquiry_tone.opening_chars"),
        ("opening_chars: 200", "opening_chars: 2.5", "enquiry_tone.opening_chars"),
        ("opening_chars: 200", "opening_chars: many", "enquiry_tone.opening_chars"),
        ("opening_chars: 200", "opening_chars: ''", "enquiry_tone.opening_chars"),
        ("opening_chars: 200", "opening_cars: 200", "enquiry_tone.opening_chars"),
        ("business_words: [", "business_wordz: [", "enquiry_tone.business_words"),
        ("business_words: [Motors,", "business_words: [Motors, '',", "enquiry_tone.business_words[1]"),
        ("business_words: [Motors,", "business_words: [Motors, 'Car\\nSales',", "enquiry_tone.business_words[1]"),
        ("business_words: [Motors,", "business_words: [Motors, '(?:Motors)',", "enquiry_tone.business_words[1]"),
        ("business_words: [Motors,", "business_words: [Motors, 'One Two Three Four Five',", "enquiry_tone.business_words[1]"),
    ],
)
def test_a_bad_opening_or_business_word_is_a_load_error_naming_its_key(workspace: Path, old: str, new: str, key: str) -> None:
    edit(workspace, PACK, old, new)
    assert any(line.startswith(f"config/pack.yaml: {key}") for line in load_error(workspace).lines), load_error(workspace).lines


def test_an_empty_list_of_business_words_is_refused(workspace: Path) -> None:
    text = (workspace / PACK).read_text(encoding="utf-8")
    start = text.index("business_words: [")
    end = text.index("]", start) + 1
    (workspace / PACK).write_text(text[:start] + "business_words: []" + text[end:], encoding="utf-8")
    assert any(line.startswith("config/pack.yaml: enquiry_tone.business_words") for line in load_error(workspace).lines)


@pytest.mark.parametrize(
    ("old", "new", "start"),
    [
        ("'\\bnegoti(?:able|ate|ates|ated|ating|ation|ations)\\b'", "'\\bnegoti(able'", "config/pack.yaml: enquiry_tone.wording.haggling.patterns[9]: invalid regex"),
        ("'\\bpayment (?:can|could|will|would) be (?:made|sent|arranged|done)\\b'", "'.*'", "config/pack.yaml: enquiry_tone.wording.deposit_or_payment.patterns[6]: regex '.*' matches every text"),
        ("'\\bthis is the (?P<business>", "'\\bthis is the (", "config/pack.yaml: enquiry_tone.introductions[1]: regex '"),
    ],
)
def test_a_broken_pattern_is_a_load_error_naming_its_key(workspace: Path, old: str, new: str, start: str) -> None:
    edit(workspace, PACK, old, new)
    assert any(line.startswith(start) for line in load_error(workspace).lines), load_error(workspace).lines


def test_an_introduction_with_no_business_group_is_refused(workspace: Path) -> None:
    edit(workspace, PACK, "(?P<business>(?-i:[A-Z0-9])[^.!?,;:()]{0,38}?)", "((?-i:[A-Z0-9])[^.!?,;:()]{0,38}?)")
    lines = load_error(workspace).lines
    assert any(line.startswith("config/pack.yaml: enquiry_tone.introductions[1]: ") and "(?P<business>" in line for line in lines), lines


def test_a_wording_group_with_no_patterns_or_a_bad_name_is_refused(workspace: Path) -> None:
    edit(workspace, PACK, "    promise_to_buy:", "    'no talk':\n      reason: x\n      patterns: ['x']\n    promise_to_buy:")
    assert any(line.startswith("config/pack.yaml: enquiry_tone.wording.no talk") for line in load_error(workspace).lines)


def test_a_reason_that_is_not_one_plain_line_is_refused(workspace: Path) -> None:
    edit(workspace, PACK, "reason: promises to buy, which an enquiry never does", "reason: \"promises\\nto buy\"")
    assert any("enquiry_tone.wording.promise_to_buy.reason" in line for line in load_error(workspace).lines)


def test_an_intro_that_does_not_name_the_business_stops_the_load_at_the_template(workspace: Path, ) -> None:
    skill = workspace / "skills" / "drive-cars" / "SKILL.md"
    text = skill.read_text(encoding="utf-8")
    assert 'intro_owner: "Hi, this is {owner} from Drive Cars."' in text
    skill.write_text(text.replace('intro_owner: "Hi, this is {owner} from Drive Cars."', 'intro_owner: "Hi, this is {owner}."'), encoding="utf-8")
    lines = load_error(workspace).lines
    assert any(line.startswith("skills/drive-cars/SKILL.md: templates.seller_enquiry: ") and OPENING in line for line in lines), lines


@pytest.mark.parametrize("root", [REPO_ROOT, REPO_ROOT / "packs" / "rehearsal"], ids=["drive-cars", "rehearsal"])
def test_the_text_bots_test_review_gives_the_review_bot_passes_the_draft_checks(root: Path) -> None:
    """The sample enquiry the reviewer is shown names the pack's business in its opening and is signed as the deal's
    salesman, and passes every draft check (it is the pack's own template for the sample deal and listing)."""
    from drivecars.bots import _review_sample, _sample_world

    world = _sample_world(load_config(root))
    text = _review_sample(world)
    title = world.policy.pack.title
    first = world.deal.owner.split()[0]
    assert title in text[:80] and text.endswith(f"Thanks, {first}, {title}"), text
    assert check_text(text, "seller_enquiry", world.policy.rules, enquiry_facts(world.item, world.deal, world.policy)) == []


# -- hostile text -------------------------------------------------------------------------------------------------------


def tone_flood_cases() -> dict[str, Callable[[], Any]]:
    """Every pattern of the pack's tone checks over 100,000-character floods of each character class and keyword it
    touches (scanned whole, so a pattern that backtracks shows)."""
    n = 100_000
    config = policy().pack.enquiry_tone
    patterns = {f"introductions[{i}]": p.replace("{owner}", "Jack") for i, p in enumerate(config.introductions)}
    patterns |= {f"{g}[{i}]": p for g, c in config.wording.items() for i, p in enumerate(c.patterns)}
    floods = {
        "letters": "a" * n,
        "spaces": " " * n,
        "full stops": "." * n,
        "commas": "," * n,
        "keywords": ("this is jack from the team pay today deposit will buy take less best price come down " * n)[:n],
        "lead-ins": ("this is the " * n)[:n],
        "owner lead-ins": ("jack from " * n)[:n],
        "one keyword, then a long run": "pay " + "x" * n,
        "keyword and gap": ("pay " + "x" * 39 + " ") * (n // 45),
        "keyword and gap, no end": ("will " + "y" * 19 + " ") * (n // 25),
        "no sentence end": "take " + "a " * (n // 2),
        "lead-in, then spaces": "this is the" + " " * n,
        "owner lead-in, then spaces": "jack" + " " * n,
        "lead-in, then one long name": "this is the " + "A" * n,
        "owner lead-in, then one long name": "jack from " + "A" * n,
        "lead-ins with long names": ("this is the " + "Aa " * 20) * (n // 72),
        "subjects and modals": ("we can also just then now " * n)[:n],
        "subject pronouns": ("i we " * n)[:n],
        "price and modals": ("price could be able to " * n)[:n],
        "come down runs": ("could you possibly come down " * n)[:n],
        "will and adverbs": ("will definitely also then just " * n)[:n],
        "take runs": ("take a bit " * n)[:n],
        "do better runs": ("do any a bit better " * n)[:n],
        "hold and gap": ("hold " + "x " * 12) * (n // 30),
        "from and names": ("from Aa Bb Cc Dd Ee " * n)[:n],
        "from, then one long name": "from " + "A" * n,
        "from, then many names": "from " + "Aa " * (n // 3),
        "capitalised words": "Aa " * (n // 3),
        "figure runs": ("pay 35 " * n)[:n],
        "figures after a keyword": ("offer do take $ 3,5 1k 40 " * n)[:n],
        "keyword, then a long figure": "pay " + "1" * n,
        "keyword, then a long money figure": "pay $" + "1,2" * (n // 3),
        "keyword fillers": ("offer you just only maybe say " * n)[:n],
        "how about runs": ("how about what about " * n)[:n],
        "figures and endings": ("take 40 for it cash if " * n)[:n],
        "consider and put": ("consider it put us down for hold it for " * n)[:n],
        "should we consider": ("should we do I can " * n)[:n],
        "deposit fillers and figures": ("we can pay down a small $1,000 " * n)[:n],
        "happy-to fillers": ("happy to also just then pay a " * n)[:n],
        "hold, then a long word": ("hold it for a " + "w" * 30 + " ") * (n // 45),
        "happy to pay runs": ("happy to pay you for it " * n)[:n],
        "price-cut requests": ("could you please if you bring the drop it " * n)[:n],
        "come down fillers": ("would you possibly maybe even just please be able to " * n)[:n],
        "do better fillers": ("do a bit a little a touch a lot " * n)[:n],
        "flexible fillers": ("price is at all still a bit maybe " * n)[:n],
        "discount fillers": ("give us me a an any some the small " * n)[:n],
        "bring it down runs": ("could you bring it down to by " * n)[:n],
        "come down to, then a long figure": "come down to " + "1," * (n // 2),
        "knock, then a long figure": "knock $" + "1," * (n // 2),
        "take, then long figures and for": ("take $" + "1" * 40 + " for ") * (n // 46),
        "do it for, then a long figure": "do it for " + "1." * (n // 2),
        "keyword, then long digit runs": ("pay " + "9" * 20 + " ") * (n // 25),
    }
    cases: dict[str, Callable[[], Any]] = {}
    compiled_patterns = {key: re.compile(pattern, re.IGNORECASE) for key, pattern in patterns.items()}
    compiled_patterns["business words"] = _other_business_rx(tuple(config.business_words))
    for key, compiled in compiled_patterns.items():
        for name, text in floods.items():
            cases[f"{key}: {name}"] = lambda c=compiled, t=text: sum(1 for _ in c.finditer(t))
    # The code around the patterns (the closing, the sign-off, the names) on the same floods, whole: a sign-off check
    # that is not linear shows here (check_text never gives it more than a draft's 700 characters).
    for who, tone_facts in (("salesman", facts("A-102")), ("admin", facts("A-105", DEALS["DC-605"]))):
        for name, text in {**floods, "sentences": "a. " * (n // 3), "post scripts": "P.S. " * (n // 5), "salesman": "Jack " * (n // 5)}.items():
            cases[f"tone check, {who}: {name}"] = lambda t=text, f=tone_facts: _tone_problems(t, f)
    return cases


def test_every_tone_pattern_scans_a_100k_flood_in_under_7_s() -> None:
    # The slowest flood takes about 0.27 s of processor time (as the P6 review timed it); the limit keeps about 25x that
    # for a busy or slow machine.
    _timing.assert_fast(Path(__file__).stem, "tone_flood_cases", limit=7.0)


_REPEATS = {sre_constants.MAX_REPEAT, sre_constants.MIN_REPEAT, sre_constants.POSSESSIVE_REPEAT}
_ONE_CHARACTER = {sre_constants.IN, sre_constants.LITERAL, sre_constants.NOT_LITERAL, sre_constants.ANY, sre_constants.CATEGORY}


def _parts(op: Any, av: Any) -> list[Any]:
    """The parts of a parsed node that hold more nodes (a group, the branches of an alternation, a lookaround)."""
    if op == sre_constants.SUBPATTERN:
        return [av[3]]
    if op == sre_constants.BRANCH:
        return list(av[1])
    if op in (sre_constants.ASSERT, sre_constants.ASSERT_NOT):
        return [av[1]]
    if op == sre_constants.ATOMIC_GROUP:
        return [av]
    if op == sre_constants.GROUPREF_EXISTS:
        return [part for part in av[1:] if part is not None]
    return []


def quantifier_faults(nodes: Any, outer: int = 0) -> list[str]:
    """What breaks the quantifier rule in a parsed pattern (``outer``: the most the enclosing repeats may match, 0 for
    none): any unbounded quantifier (*, + or {n,}), over a group or a single character; any quantifier inside a repeat
    that may match more than once; inside an optional group, anything but one character, class or literal."""
    faults: list[str] = []
    for op, av in nodes:
        if op in _REPEATS:
            _low, high, body = av
            one = len(body) == 1 and body[0][0] in _ONE_CHARACTER
            unbounded = high == sre_constants.MAXREPEAT
            shown = str(list(body))[:60]
            if unbounded:
                faults.append(f"an unbounded quantifier: {shown}")
            if outer > 1:
                faults.append(f"a quantifier inside a repeat: {shown}")
            elif outer == 1 and (unbounded or not one):
                faults.append(f"a group or an unbounded quantifier inside an optional group: {shown}")
            faults += quantifier_faults(body, max(outer, high))
        else:
            for part in _parts(op, av):
                faults += quantifier_faults(part, outer)
    return faults


def test_the_quantifier_rule_finds_what_it_is_for() -> None:
    assert quantifier_faults(sre_parser.parse(r"(?:(?:a|b) )*c")) and quantifier_faults(sre_parser.parse(r"(?: \d[\d,]*){0,5}"))
    assert quantifier_faults(sre_parser.parse(r"(?:\w+ ){0,2}x")) and quantifier_faults(sre_parser.parse(r"(?:\w+ )?x"))
    assert all(quantifier_faults(sre_parser.parse(p)) for p in (r"x[\d,.]*", r"x\d{3,}", r"x\w+", r"x\s*?y", r"x\d++"))
    assert quantifier_faults(sre_parser.parse(r"(?:(?:a|b) ){0,4}c[^.]{0,25}(?: \$?\d[\d,.]{0,9}k?)?(?:x|y)\d{3,12}(?!\d)")) == []


@pytest.mark.parametrize("root", [REPO_ROOT, REPO_ROOT / "packs" / "rehearsal"], ids=["drive-cars", "rehearsal"])
def test_no_tone_pattern_nests_a_quantifier_or_repeats_a_group_without_a_bound(root: Path) -> None:
    """Hostile text: every quantifier has a bound (a repeat over a word list or a group at most {0,5}, a run of one
    character class at most a few dozen), and nothing inside a repeat has a quantifier of its own, so no pattern can
    backtrack over the same words in more than one way."""
    config = load_config(root).pack.enquiry_tone
    patterns = {f"introductions[{i}]": p.replace("{owner}", "Jack") for i, p in enumerate(config.introductions)}
    patterns |= {f"{g}[{i}]": p for g, c in config.wording.items() for i, p in enumerate(c.patterns)}
    faults = {key: found for key, pattern in patterns.items() if (found := quantifier_faults(sre_parser.parse(pattern, re.IGNORECASE)))}
    assert faults == {}, sorted(faults)
