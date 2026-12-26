"""The fields a run needs and the listings that lack them (``rules.needed_fields``, ``rules.not_given``).

A field is needed when a check of the rules block fails a listing that has no value for it. The list is worked out by
asking the engine's own check code, so it follows a rule change (a check dropped, an ``if_missing`` changed) with no
list of fields kept anywhere else, and the count is what ``check`` finds for the same listings.
"""

from __future__ import annotations

import dataclasses
from datetime import date

from drivecars.models import Item
from drivecars.rules import NeededField, Policy, check, needed_fields, not_given
from test_rules import D1, DC601, DC602, DC607, day1_items, listing, policy, units, with_check, with_rules


def by_rule(pol: Policy | None = None) -> dict[tuple[str, str], NeededField]:
    return {(n.rule, n.field): n for n in needed_fields(pol or policy())}


# -- which fields -------------------------------------------------------------------------------------------------------


def test_the_needed_fields_are_the_ones_a_check_fails_a_listing_without() -> None:
    needed = by_rule()
    assert set(needed) == {
        ("make_model", "make"),
        ("make_model", "model"),
        ("variant", "variant"),
        ("year", "year"),
        ("km", "km"),
        ("stale", "listed"),
    }


def test_a_check_with_no_request_value_or_a_required_one_applies_to_every_deal() -> None:
    needed = by_rule()
    assert needed[("stale", "listed")] == NeededField("stale", "listed", (), True)  # max_days is the check's own
    assert needed[("make_model", "make")] == NeededField("make_model", "make", ("make",), True)  # make is required
    assert needed[("make_model", "model")].every_deal


def test_a_check_whose_limit_is_an_optional_request_value_applies_to_the_deals_that_set_it() -> None:
    needed = by_rule()
    assert needed[("km", "km")] == NeededField("km", "km", ("max_km",), False)
    assert needed[("year", "year")] == NeededField("year", "year", ("year_min", "year_max"), False)


def test_a_check_that_keeps_a_listing_with_no_value_needs_nothing() -> None:
    # budget keeps an unpriced listing (price_not_listed); seller_type and state allow all; sold looks at a status
    assert not {name for (rule, name) in by_rule() if rule in ("budget", "seller_type", "state", "sold")}


def test_an_if_missing_pass_takes_the_field_off_the_list() -> None:
    assert ("km", "km") not in by_rule(with_check(policy(), "km", if_missing="pass"))
    assert ("stale", "listed") not in by_rule(with_check(policy(), "stale", if_missing="pass"))


def test_a_dropped_check_takes_its_field_off_the_list() -> None:
    kept = [c for c in policy().rules.checks if c.id != "stale"]
    assert ("stale", "listed") not in by_rule(with_rules(policy(), checks=kept))


def test_a_rule_change_that_makes_a_check_fail_a_missing_value_puts_the_field_on_the_list() -> None:
    assert ("state", "state") not in by_rule()
    only_qld = with_check(policy(), "state", allowed=["QLD"])
    assert by_rule(only_qld)[("state", "state")] == NeededField("state", "state", (), True)
    assert ("state", "state") not in by_rule(with_check(policy(), "state", allowed=["QLD"], if_missing="pass"))
    assert ("seller_type", "seller_type") in by_rule(with_check(policy(), "seller_type", excluded=["private"]))
    strict_price = with_check(policy(), "budget", if_missing="fail")
    assert by_rule(strict_price)[("budget", "price")] == NeededField("budget", "price", ("budget",), True)


# -- how many listings ----------------------------------------------------------------------------------------------------


def mazda(id_: str, *, year: int | None = 2020, km: int | None = 50000, listed: date | None = D1, make: str | None = "Mazda") -> Item:
    return listing(id_, "E", year=year, make=make, model="CX-5", variant="GT", km=km, price=25000, listed=listed,
                   rego=id_.replace("-", "") + "XYZ")  # fmt: skip


def test_not_given_counts_the_listings_that_have_no_value_for_each_field() -> None:
    items = [mazda("E-1"), mazda("E-2", listed=None), mazda("E-3", km=None), mazda("E-4", listed=None, km=None, year=None)]
    needed = needed_fields(policy())
    counts, every = not_given(items, needed, policy())
    named = {(n.rule, n.field): k for n, k in zip(needed, counts, strict=True)}
    assert named == {("make_model", "make"): 0, ("make_model", "model"): 0, ("variant", "variant"): 0, ("year", "year"): 1,
                     ("km", "km"): 2, ("stale", "listed"): 2}  # fmt: skip
    assert every == 2  # E-2 and E-4: no listed date, which every deal needs; the km and year ones need a deal that sets it


def test_a_listing_with_no_make_is_counted_under_the_make_and_model_check() -> None:
    items = [mazda("E-1"), mazda("E-2", make=None)]
    needed = needed_fields(policy())
    counts, every = not_given(items, needed, policy())
    assert {(n.rule, n.field): k for n, k in zip(needed, counts, strict=True)}[("make_model", "make")] == 1
    assert every == 1


def test_the_count_is_what_a_run_skips_for_a_field_not_given() -> None:
    items = [mazda("E-1"), mazda("E-2", listed=None), mazda("E-3", km=None), mazda("E-4", listed=None, km=None, year=None)]
    needed = needed_fields(policy())
    counts, every = not_given(items, needed, policy())
    for need, found in zip(needed, counts, strict=True):
        if need.field == "make":  # a make that is not given is a different make/model, reported alone
            continue
        skipped = 0
        for one in items:
            result = check(DC607, units([one])[0], D1, policy())  # DC-607 sets max_km and year_min, as every deal here does
            skipped += any(r.rule_id == need.rule and "not given" in r.text for r in result.reasons)
        assert found == skipped, (need, found, skipped)
    run = [check(DC607, units([one])[0], D1, policy()) for one in items]
    assert sum(1 for r in run if any(x.rule_id == "stale" for x in r.reasons)) == every == 2


def test_a_deal_that_leaves_the_optional_value_out_does_not_skip_for_it() -> None:
    no_km = mazda("E-3", km=None)
    no_limit = dataclasses.replace(DC607, criteria={k: v for k, v in DC607.criteria.items() if k != "max_km"})
    assert check(no_limit, units([no_km])[0], D1, policy()).ok  # the km check looks only when a deal sets max_km
    assert not check(DC607, units([no_km])[0], D1, policy()).ok
    needed = needed_fields(policy())
    counts, every = not_given([no_km], needed, policy())
    assert (every, sum(counts)) == (0, 1)  # counted for the deals that set it, and never as an every-deal skip


# -- a check that looks in several fields (variant: the variant or the title) -----------------------------------------------


def ranger(id_: str, *, variant: str | None = None, title: str | None = None) -> Item:
    return listing(id_, "E", year=2021, make="Ford", model="Ranger", variant=variant, km=50000, price=40000, listed=D1,
                   rego=id_.replace("-", "") + "XYZ", title=title)  # fmt: skip


def variant_counts(items: list[Item], pol: Policy | None = None) -> tuple[int, int]:
    """(how many of the items a run cannot use for the variant check, how many for every deal)."""
    pol = pol or policy()
    needed = needed_fields(pol)
    counts, every = not_given(items, needed, pol)
    return {(n.rule, n.field): k for n, k in zip(needed, counts, strict=True)}[("variant", "variant")], every


def test_the_variant_check_needs_a_value_in_the_variant_or_the_title_and_only_for_a_deal_that_sets_it() -> None:
    need = by_rule()[("variant", "variant")]
    assert need == NeededField("variant", "variant", ("variant_keywords",), False, ("title",))
    assert ("variant", "title") not in by_rule()  # one need naming both fields, not two


def test_a_listing_with_no_variant_and_no_title_is_counted_one_with_either_is_not() -> None:
    items = [ranger("E-1", variant="XLT 4x4"), ranger("E-2"), ranger("E-3", title="2021 Ford Ranger XLT 4x4"),
             ranger("E-4", title="  ")]  # fmt: skip
    assert variant_counts(items) == (2, 0)  # E-2 and E-4 (a blank title is no title); a deal must set the keywords: never every deal


def test_the_variant_count_is_what_a_run_skips_for_a_variant_not_given() -> None:
    wrong = ranger("E-5", title="2021 Ford Ranger Wildtrak")  # a title with other words: skipped, but not for a field not given
    items = [ranger("E-2"), ranger("E-3", title="2021 Ford Ranger XLT 4x4"), wrong]
    assert variant_counts(items) == (1, 0)
    for one in items:
        result = check(DC602, units([one])[0], D1, policy())
        failed = {r.rule_id for r in result.reasons}
        assert ("variant" in failed) == (one.id in ("E-2", "E-5")), one.id
    no_keywords = dataclasses.replace(DC602, criteria={k: v for k, v in DC602.criteria.items() if k != "variant_keywords"})
    assert check(no_keywords, units([items[0]])[0], D1, policy()).ok  # a deal that sets no variant keywords uses the row


def test_a_variant_every_deal_must_set_is_counted_for_every_deal() -> None:
    criteria = policy().rules.criteria.model_copy(update={"required": [*policy().rules.criteria.required, "variant_keywords"]})
    pol = with_rules(policy(), criteria=criteria)
    assert by_rule(pol)[("variant", "variant")].every_deal
    assert variant_counts([ranger("E-2"), ranger("E-3", variant="XLT 4x4")], pol) == (1, 1)


def test_a_variant_check_that_reads_one_field_needs_that_field_alone() -> None:
    pol = with_check(policy(), "variant", item=["variant"])
    assert by_rule(pol)[("variant", "variant")] == NeededField("variant", "variant", ("variant_keywords",), False, ())
    assert variant_counts([ranger("E-2", title="2021 Ford Ranger XLT 4x4"), ranger("E-3", variant="XLT 4x4")], pol) == (1, 0)


def test_the_brief_listings_lack_nothing_a_run_needs() -> None:
    needed = needed_fields(policy())
    counts, every = not_given(day1_items(), needed, policy())
    assert (counts, every) == ((0,) * len(needed), 0)
    assert check(DC601, units([day1_items()[0]])[0], D1, policy()).ok
