"""The parse library: pure functions that turn text from a file into typed values.

One parser per name in ``config.KNOWN_PARSERS``: int, number, money, km, date, key, text, enum, regex, and the
two composites location and catalog_text (one column fills several item fields). A parser never raises on a
value it cannot read: it returns None, and the caller records a note, so a missing price stays missing
(never 0, never an estimate). The only errors are programming or config mistakes (``ParseError``).

Text from a file is data. Whatever is echoed into a note or an error goes through ``clip`` first.
Nothing here reads the clock: a date is a date, and ages are computed later from the run date.
"""

from __future__ import annotations

import functools
import math
import re
import string
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any, NamedTuple

from drivecars.config import (
    COMPOSITE_FIELDS,
    COMPOSITE_PARSERS,
    CURRENCIES,
    DEFAULT_CURRENCY,
    KNOWN_PARSERS,
    ListingSource,
)
from drivecars.models import (
    ACTIVE,
    ORIGIN_CHANGE,
    Item,
    ParseError,
    ReadSettings,
    VehicleText,
)

# The composite that reads a vehicle description (a pack may call it something else than "vehicle").
VEHICLE_FIELD = next((name for name, parser in COMPOSITE_PARSERS.items() if parser == "catalog_text"), "")
# The zone a stamp with no zone is read in is the caller's (``ReadSettings.timezone``); nothing here fixes one.
EXCEL_EPOCH = date(1899, 12, 30)
# An Excel serial date is accepted between 1970-01-01 and 2099-12-31, so that a bare "2021" is never a date.
SERIAL_MIN, SERIAL_MAX = 25569, 73050
MAX_ID_CHARS = 80
# How the stand-in for a listing id a flag matched starts (``rules.flagged_id``). No id read from a file may start
# with it, in any case, so a raw id can never equal a stand-in.
FLAGGED_ID_PREFIX = "flagged-id-"
MAX_VARIANT_WORDS = 8
MAX_VARIANT_CHARS = 80  # a variant (and an unlisted model) is a few words, never a pasted paragraph
CLIP_CHARS = 60
# A regex from config (or a vehicle description) only ever sees this many characters of a cell, so a hostile
# cell cannot make a pattern run for long. The cell itself is kept whole in the item's text.
MAX_SEARCH_CHARS = 2000


def search_window(text: str, limit: int = MAX_SEARCH_CHARS) -> tuple[str, bool]:
    """The part of ``text`` a regex may search, and whether the text was cut.

    A text of ``limit`` characters or fewer is searched whole. A longer one is cut at the last white space before
    the limit, so that no word or number is ever read in part ("45000" is never read as "450"). White space with a
    digit on both sides is not a place to cut either, because it may sit inside a number ("44 990" is never read as
    "44"). A long text with no place to cut is not searched at all: ("", True). Callers say so in a note when it
    was cut.
    """
    if len(text) <= limit:
        return text, False

    def can_cut(i: int) -> bool:
        return text[i].isspace() and not (i > 0 and text[i - 1].isdigit() and text[i + 1 : i + 2].isdigit())

    if can_cut(limit):
        return text[:limit], True
    for i in range(limit - 1, -1, -1):
        if can_cut(i):
            return text[:i], True
    return "", True


def cut_note(name: str, raw: Any) -> list[str]:
    """The note for a cell that was too long to search whole (empty when it was not)."""
    text = _as_text(raw)
    if text is None or not search_window(text)[1]:
        return []
    return [f"{name}: the text is longer than {MAX_SEARCH_CHARS} characters, so only the start was read"]


def clip(value: Any, limit: int = CLIP_CHARS) -> str:
    """A short, safe picture of untrusted text for a message: its repr, cut to about ``limit`` characters."""
    shown = repr(value)
    return shown if len(shown) <= limit else shown[: limit - 3] + "..."


def _as_text(value: Any) -> str | None:
    """A value as text, or None for None, booleans and non-finite numbers."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return str(value)


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _finite(value: Any) -> bool:
    try:
        return math.isfinite(value)
    except OverflowError:  # an int too big for a float
        return False


def _tidy(number: float) -> int | float | None:
    """A whole number as an int, anything else rounded to cents; None when it is not a finite number."""
    if not _finite(number):
        return None
    rounded = round(number, 2)
    return int(rounded) if rounded == int(rounded) else rounded


# ---------------------------------------------------------------------------------------------------------
# Numbers
# ---------------------------------------------------------------------------------------------------------

# Readings and amounts beyond these are not believed (and a long run of digits cannot overflow a float).
MAX_KM = 10_000_000
MAX_AMOUNT = 1_000_000_000
# A reading found inside free text at or above this is not believed: it is a model number joined to the real
# reading ("Mazda 6 120 000 km" read as 6,120,000) or a typo, and a wrong number is worse than a blank one.
MAX_TEXT_KM = 1_000_000

# 62,000 or 62 000 or 62000, with optional decimals. A separator makes a thousands group only when exactly three
# digits follow it ("37,990 2021" is 37,990 and then 2021), so a longer run of digits is never cut into groups.
_GROUPED = r"\d{1,3}(?:[ ,]\d{3}(?!\d))+(?:\.\d+)?"
_BARE = r"\d+(?:\.\d+)?"
_NUMBER = f"{_GROUPED}|{_BARE}"
_PLAIN_NUMBER = re.compile(rf"^[+-]?(?:{_NUMBER})$")
_UNITS = r"km|kms|kilometres?|kilometers?|miles?|mi"
_MILES_TO_KM = 1.609344

# A whole cell: a number with an optional k and an optional unit ("62000", "62K"). Each white-space run belongs to
# the one group before it, so the runs cannot trade characters back and forth (that was cubic in a long run of spaces).
_KM_CELL = re.compile(rf"^\s*(?P<num>{_NUMBER})\s*(?:(?P<k>k)\s*)?(?:(?P<unit>{_UNITS})\s*)?$", re.IGNORECASE)
# A reading inside free text needs a unit ("62k km", "51,000km"), so that a year is never a reading. The search
# starts from each unit and looks a few characters back for its number, so it is linear in the length of the text.
_UNIT_WORD = re.compile(rf"(?<![A-Za-z])(?P<unit>{_UNITS})(?![A-Za-z])", re.IGNORECASE)
# A run of two or more digits that starts with 0 never starts right after a lone one-to-three digit group and its
# separator: in "45 0000 km" the "0000" is the rest of a mistyped number (a number cannot start with 0), so there is
# no reading at all, not a reading of 0. Every other run reads as written, so a model number before the odometer
# does not hide it ("Mazda 3 78000km", "Peugeot 308 45000km", "Mazda 6 120000 km"). The head is lone when no word,
# dot, comma, slash or hyphen touches it ("4x4 0000 km" has none). A grouped number is never held back. One
# look-behind per width, because a look-behind cannot be variable; config/sources.yaml carries the same three.
_NOT_AFTER_GROUP = r"(?<!(?<![\w.,/-])\d[ ,])(?<!(?<![\w.,/-])\d\d[ ,])(?<!(?<![\w.,/-])\d\d\d[ ,])"
_NUMBER_BEFORE_UNIT = re.compile(
    rf"(?<![\w.,$-])(?P<num>{_GROUPED}|(?:{_NOT_AFTER_GROUP}|(?!0\d)){_BARE})\s?(?P<k>k)?\s?$", re.IGNORECASE
)
_LOOKBACK = 32
# A unit word on its own ("km", "miles"): never a word of a variant. The same list the odometer reader uses.
_UNIT_ONLY = re.compile(rf"(?:{_UNITS})", re.IGNORECASE)


def _plain_number(text: str) -> float | None:
    cleaned = text.strip()
    if not _PLAIN_NUMBER.match(cleaned):
        return None
    number = float(re.sub(r"[ ,]", "", cleaned))
    return number if _finite(number) else None


def parse_number(value: Any) -> int | float | None:
    """A plain number, with thousands commas ("62,000" -> 62000, "1.5" -> 1.5); anything else is None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _tidy(value)
    text = _as_text(value)
    number = None if text is None else _plain_number(text)
    return None if number is None else _tidy(number)


def parse_int(value: Any) -> int | None:
    """A whole number ("2021", "2,021", "2021.0"); a fraction or text is None."""
    number = parse_number(value)
    if number is None or number != int(number):
        return None
    return int(number)


def _km_number(num: str, thousands: str | None, unit: str | None) -> float:
    """The kilometres a reading is written as, with no limit applied (it can be inf)."""
    number = float(re.sub(r"[ ,]", "", num))
    if thousands:
        number *= 1000
    if (unit or "").lower().startswith("mi"):
        number *= _MILES_TO_KM
    return number


def _km_value(num: str, thousands: str | None, unit: str | None) -> int | None:
    number = _km_number(num, thousands, unit)
    return int(round(number)) if _finite(number) and number <= MAX_KM else None


def _text_km(number: float) -> int | None:
    """The kilometres of a reading found in free text, or None when it looks wrong (MAX_TEXT_KM or more)."""
    return int(round(number)) if _finite(number) and number < MAX_TEXT_KM else None


class _Reading(NamedTuple):
    """An odometer reading found in text: the number runs from ``start`` to ``end``, where its unit begins."""

    start: int
    end: int
    num: str
    written: float  # the kilometres as written, with no limit applied


def _find_reading(text: str) -> _Reading | None:
    """The first odometer reading with a unit in free text, or None."""
    for unit in _UNIT_WORD.finditer(text):
        low = max(0, unit.start() - _LOOKBACK)
        # searched in place (not in a slice), so the look-behinds see what stands before the look-back too
        found = _NUMBER_BEFORE_UNIT.search(text, low, unit.start())
        if found is None or (low > 0 and found.start() == low):  # a number longer than the look-back is no reading
            continue
        written = _km_number(found.group("num"), found.group("k"), unit.group("unit"))
        return _Reading(found.start(), unit.start(), found.group("num"), written)
    return None


def _overlaps(span: tuple[int, int], spans: Sequence[tuple[int, int]]) -> bool:
    return any(start < span[1] and end > span[0] for start, end in spans)


def _leading_zero(number: str) -> bool:
    """A run of digits that starts with 0 and goes on, or a lone 0 before a separator ("0,500", "0 050"): not a number
    (a lone 0 is, and so is the 0 of "0.5")."""
    return re.match(r"\s*0[ ,]?\d", number) is not None


def find_km(text: str) -> tuple[int, int | None] | None:
    """The first odometer reading with a unit in free text: (where it starts, kilometres), or None.

    The kilometres are None when the reading looks wrong (MAX_TEXT_KM or more); the position is still given.
    "45 0000 km" has no reading: the "0000" is a group that is too long, not a reading of 0 (see _NOT_AFTER_GROUP).
    """
    found = _find_reading(text)
    return None if found is None else (found.start, _text_km(found.written))


def _clear_of_the_vehicle(text: str, reading: _Reading, catalog: Mapping[str, Sequence[str]]) -> _Reading | None:
    """The reading again with the year, make and model blanked, when the first one runs into a make or a model.

    A model number joins the digits after it ("Peugeot 208 500 km" reads 208,500 and "Mazda 6 120 000 km" reads
    6,120,000 until the number is blanked). The blanked text keeps every position. When nothing is left of the
    reading ("Mazda 3 km" was only the model), it was no reading: None, unless it also looked wrong, so that the
    note about it is kept. A new reading that starts with 0 is not used ("Toyota 86 000 km" would leave "000 km"):
    a number cannot start with 0, so the reading as written stands.
    """
    window = search_window(text)[0]
    named, everything = _vehicle_spans(window, catalog)
    if not _overlaps((reading.start, reading.end), named):
        return reading
    again = _find_reading(_blanked(window, everything))
    if again is None:
        return reading if _text_km(reading.written) is None else None
    return reading if _leading_zero(again.num) else again


def _locate(text: str, catalog: Mapping[str, Sequence[str]] | None = None) -> _Reading | None:
    """The first odometer reading in free text, read again clear of the vehicle when ``catalog`` is given."""
    reading = _find_reading(text)
    if reading is None or not catalog:
        return reading
    return _clear_of_the_vehicle(text, reading, catalog)


def locate_km(
    text: str, catalog: Mapping[str, Sequence[str]] | None = None
) -> tuple[int, int | None, float] | None:
    """The first odometer reading in free text: (where it starts, kilometres, the number as written), or None.

    The kilometres are None when the reading looks wrong (MAX_TEXT_KM or more). When the reading overlaps a make or a
    model that ``catalog`` knows, it is read again with the vehicle blanked out (see ``_clear_of_the_vehicle``); a
    reading that stands clear of the vehicle is never touched.
    """
    reading = _locate(text, catalog)
    return None if reading is None else (reading.start, _text_km(reading.written), reading.written)


# Why a reading that can be read is still not believed (``_KmRead.refused``): no used car has 0 km on it, and a number
# that starts with a zero ("050,000") is a typo or a cell that was cut or shifted, never a reading. Either one is left
# blank like an unreadable cell, with a note that names the value (``refused_km_note``).
ZERO_KM = "is a reading of 0"
LEADING_ZERO_KM = "starts with a zero"


class _KmRead(NamedTuple):
    """What ``_read_km`` gives: the kilometres; the reading as written when it looks wrong in text (MAX_TEXT_KM or
    more); and why a reading is not believed (ZERO_KM or LEADING_ZERO_KM). At most one of the three is set."""

    km: int | None
    wrong: float | None
    refused: str | None = None


def _not_believed(num: str | None, written: float) -> str | None:
    """ZERO_KM when a reading is 0 km (before or after rounding), LEADING_ZERO_KM when its number ("050,000", "007")
    starts with a zero and goes on, else None. ``num`` is None for a value that came as a number, not as text."""
    if _finite(written) and int(round(written)) == 0:
        return ZERO_KM
    if num is not None and _leading_zero(num):
        return LEADING_ZERO_KM
    return None


def _read_km(value: Any, catalog: Mapping[str, Sequence[str]] | None = None) -> _KmRead:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not (_finite(value) and 0 <= value <= MAX_KM):
            return _KmRead(None, None)
        refused = _not_believed(None, value)
        return _KmRead(None, None, refused) if refused else _KmRead(int(round(value)), None)
    text = _as_text(value)
    if text is None or not text.strip():
        return _KmRead(None, None)
    cell = _KM_CELL.match(text)
    if cell is not None:
        num, thousands, unit = cell.group("num"), cell.group("k"), cell.group("unit")
        refused = _not_believed(num, _km_number(num, thousands, unit))
        return _KmRead(None, None, refused) if refused else _KmRead(_km_value(num, thousands, unit), None)
    reading = _locate(text, catalog)
    if reading is None:
        return _KmRead(None, None)
    refused = _not_believed(reading.num, reading.written)
    if refused:
        return _KmRead(None, None, refused)
    km = _text_km(reading.written)
    return _KmRead(km, reading.written if km is None else None)


def read_km(value: Any, catalog: Mapping[str, Sequence[str]] | None = None) -> tuple[int | None, float | None]:
    """An odometer reading and, when a reading in text looks wrong, that reading as written: (km, wrong or None).

    A reading of 0 km, or a number that starts with a zero ("050,000 km"), is not believed: (None, None), as for a cell
    that cannot be read at all (``refused_km_note`` is the note ``read_mapped`` gives for it).

    ``catalog`` tells a model number from the start of the reading (see ``locate_km``).
    """
    km, wrong, _ = _read_km(value, catalog)
    return km, wrong


def refused_km_note(name: str, raw: Any, why: str) -> str:
    """The note for a km that reads as 0 or starts with a zero: it names the value as it was written."""
    return f"{name}: {clip(raw)} {why}, which is not believed, so {name} is left blank"


def parse_km(value: Any) -> int | None:
    """An odometer reading in kilometres: "62,000 km", "62k km", "51,000km", "78000", or a reading inside text.

    A reading inside text of MAX_TEXT_KM or more is None (see ``read_km`` for the reading as written).
    """
    return read_km(value)[0]


def wrong_km_note(name: str, written: float) -> str:
    shown = f"{written:,.0f}" if _finite(written) else "a huge number"
    return f"{name}: km reading of {shown} looks wrong, so {name} is left blank"


def _km_as_written(text: str) -> float | None:
    """The kilometres a captured text is written as, from a whole cell or a reading in it; None when it has none."""
    cell = _KM_CELL.match(text)
    if cell is not None:
        return _km_number(cell.group("num"), cell.group("k"), cell.group("unit"))
    found = _find_reading(text)
    return None if found is None else found.written


# The markers money is written with (config.CURRENCIES): a sign ($, \u00a3), a code (AUD, NZD) or a code glued to a $
# (NZ$). One search finds them all, and each alternative is a fixed string, so it is linear in the text. A word
# marker has no letter on either side (Audi is not AUD, nor Cadillac CAD); a glued one has no letter before it.
# The longest marker is tried first at each place, so "NZ$" is never read as its "$".
_LETTER = r"[^\W\d_]"
_MARKERS = sorted({marker for written in CURRENCIES.values() for marker in written}, key=lambda m: (-len(m), m))
_SIGNS = "".join(re.escape(m) for m in _MARKERS if len(m) == 1 and not m.isalpha())


def _marker_search() -> re.Pattern[str]:
    words = "|".join(re.escape(m) for m in _MARKERS if m.isalpha())
    glued = "|".join(re.escape(m) for m in _MARKERS if len(m) > 1 and not m.isalpha())
    parts = [
        *([rf"(?<!{_LETTER})(?:{words})(?!{_LETTER})"] if words else []),
        *([rf"(?<!{_LETTER})(?:{glued})"] if glued else []),
        *([f"[{_SIGNS}]"] if _SIGNS else []),
    ]
    return re.compile("|".join(parts), re.IGNORECASE)


_CURRENCY_MARKER = _marker_search()

# A minus sign at the start of a money cell, or right after a currency marker: "-$500", "$-500", "AUD -500", "-500".
# A price is never negative, so such a cell is no price (unreadable). Anchored at the start, and each white-space gap
# has one owner (a marker always stands between the two), so it is linear in the text. A dash later in the cell is a
# separator ("Ranger - $20,000") or the middle of a range, and is left to the amount reader. Only a cell has the rule:
# a dash in a reply is punctuation (``parse_price``'s ``conversation``).
_MINUS = "-−"
_ANY_MARKER = "|".join(re.escape(m) for m in _MARKERS)
_NEGATIVE = re.compile(rf"\s*(?:(?:{_ANY_MARKER})\s*)?[{_MINUS}]", re.IGNORECASE)

# The same rule for the money a pattern captured out of a longer text (a new listing), where the minus sign is before
# the capture: it ends the text before it, with the currency marker (and one space) the capture left outside after it.
# "-$44,990" has "-$" before "44,990"; "Corolla - $44,990" has a space after its dash, so it is a separator, and so is a
# hyphen joined to a word or number before it ("Ranger-$44,990", "2019-$44,990": the lookbehind is one letter or digit).
_ATTACHED_MINUS = re.compile(rf"(?<![^\W_])[{_MINUS}](?:(?:{_ANY_MARKER})\s?)?\Z", re.IGNORECASE)
_MINUS_REACH = max(len(m) for m in _MARKERS) + 3  # a character before, the minus sign, a marker and a space: all it looks at


def _minus_before(window: str, start: int) -> str:
    """The minus sign stuck to the front of the money that starts at ``start`` of ``window``, with the currency marker
    between them when there is one ("-" or "-$" before "44,990"); "" when there is none, or when the sign is a hyphen
    joined to a letter or digit before it."""
    found = _ATTACHED_MINUS.search(window[max(0, start - _MINUS_REACH) : start])
    return found.group() if found else ""

# The tail is whatever letters or digits are stuck to the number ("$37,990ONO", "1e999"), or a comma or point and
# digits that did not make a group ("$1,2345"). It is matched, never backed out of, so the number can neither be
# read short ("$37,990ONO" is not 37) nor be tried again from inside. The sign is any currency sign of the table: by
# the time amounts are looked for, a sign of another currency than the pack's has already made the cell no price.
_AMOUNT = re.compile(
    r"(?<![\w.,])(?P<sign>[" + _SIGNS + r"]\s?)?(?P<num>" + _NUMBER + r")(?P<k>\s?k(?![A-Za-z]))?"
    r"(?P<tail>(?:[,.](?=\d))?\w*)",
    re.IGNORECASE,
)

# Why a money cell that held a digit gave no price (``price_reading``): another currency's marker, or digits that are
# no amount. A cell with no digit at all (POA, Make an offer) is a price not listed, and says nothing.
FOREIGN = "foreign"
UNREADABLE = "unreadable"


class PriceReading(NamedTuple):
    """What a money cell gave: the price, or None and why (FOREIGN, UNREADABLE, or None for a blank or digit-less cell)."""

    price: int | float | None
    unread: str | None


def _home_markers(currency: str) -> tuple[str, ...]:
    try:
        return CURRENCIES[currency]
    except KeyError:
        raise ParseError(f"currency {clip(currency)} is not one of {', '.join(CURRENCIES)}") from None


def _foreign(text: str, currency: str) -> bool:
    """True when ``text`` holds a marker that ``currency`` is not written with: another currency's sign or code."""
    home = _home_markers(currency)
    return any(found.group().upper() not in home for found in _CURRENCY_MARKER.finditer(text))


def _amount(match: re.Match[str]) -> float:
    number = float(re.sub(r"[ ,]", "", match.group("num")))
    return number * 1000 if match.group("k") else number


def parse_price(value: Any, currency: str = DEFAULT_CURRENCY, *, conversation: bool = False) -> int | float | None:
    """An amount of money in ``currency`` (a code of config.CURRENCIES): "$37,990", "37500", "$37.5k", "37,500 ONO".

    "Make an offer" and "POA" are None: the price is not listed, and a price is never invented. So are the cells that
    hold digits and still give no price, which ``price_reading`` counts as unreadable (or as another currency): 0 ("0",
    "$0"), another currency ("NZ$37,990" in AUD; a bare $ in a currency that is no dollar), two different amounts ("Was
    $40,000 now $37,990", "$10,000-$12,000") and a minus sign at the start ("-$500", "$-500", "-500": a price is never
    negative). A number with letters stuck to it ("$37,990ONO", "37,990abc") is None too, never read short. A bare
    year-shaped number among other words ("Price 2000", "2015 model": four digits, 19xx or 20xx, no grouping) is None
    as well, unless it has a currency sign or a k ("$2019", "2015k"): it may be the year. A cell that is only a number
    ("2000", " 1990 ") is an amount, whatever its value: a cell from a file is text, and a column of prices has no
    year in it.

    ``conversation`` is for text a person wrote to us (a seller's reply), never for a cell: dashes before the amount are
    punctuation there ("- $12,000 final", "-- can do $12,000"), not a minus sign, so that one rule is left out and the
    text is read as it was before it.
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _tidy(value) if _finite(value) and 0 < value <= MAX_AMOUNT else None
    text = _as_text(value)
    if text is None or not text.strip() or (not conversation and _NEGATIVE.match(text)):
        return None
    return _price_in(text, _PLAIN_NUMBER.match(text.strip()) is not None, currency)


def _price_in(text: str, only_a_number: bool, currency: str) -> int | float | None:
    """The one amount of ``text``; ``only_a_number`` is true when the cell it came from is nothing else than a number."""
    if _foreign(text, currency):
        return None
    chosen = _amounts_in(text)
    if any(m.group("tail") for m in chosen):
        return None
    amounts = {_amount(m) for m in chosen}
    if len(amounts) != 1 or (not only_a_number and all(_bare_year(m) for m in chosen)):
        return None
    price = amounts.pop()
    return _tidy(price) if _finite(price) and 0 < price <= MAX_AMOUNT else None


def _bare_year(match: re.Match[str]) -> bool:
    """An amount that looks like a year: four digits, 19xx or 20xx, no grouping, no currency sign and no k."""
    if match.group("sign") or match.group("k"):
        return False
    return re.fullmatch(r"(?:19|20)\d{2}", match.group("num")) is not None


def _amounts_in(text: str) -> list[re.Match[str]]:
    """The amounts of a text that count: with a currency sign, only the signed amounts."""
    found = list(_AMOUNT.finditer(text))
    return [m for m in found if m.group("sign")] or found


def read_price(
    value: Any, catalog: Mapping[str, Sequence[str]] | None = None, currency: str = DEFAULT_CURRENCY
) -> int | float | None:
    """``parse_price`` for a cell that may hold vehicle text: the catalog's model numbers are not amounts.

    "Peugeot 208 990" is not 208,990 and "Mazda 3 24,990" is not two amounts: when an amount runs into a make or a
    model that ``catalog`` knows, or when the plain reading finds no single price, the text is read again with the
    year, make and model blanked out. A price found in a text with no letters has no make or model to run into.
    A text with no make or model is not a vehicle, so it is never read again: a year alone is not blanked
    ("1999 or best offer, 2015 model" has no price, it is not 2015). A cell with a marker of another currency than
    ``currency`` is never read again either: blanking the vehicle cannot make it a price.
    """
    return price_reading(value, catalog, currency).price


def price_reading(
    value: Any, catalog: Mapping[str, Sequence[str]] | None = None, currency: str = DEFAULT_CURRENCY
) -> PriceReading:
    """``read_price`` and, when it gives no price for a cell that holds a digit, why: FOREIGN when the cell has a
    marker of another currency than ``currency`` ("NZ$12,750" in AUD), else UNREADABLE (digits that are no amount:
    "12,0O0", "$37,990ONO", "0", two prices, a minus sign at the start). A blank cell, and one with no digit at all
    ("POA", "Make an offer"), give (None, None): the price is not listed, which is no fault of the reader."""
    price = parse_price(value, currency)
    text = _as_text(value)
    if price is None and text is not None and _foreign(text, currency):
        return PriceReading(None, FOREIGN if any(c.isdigit() for c in text) else None)
    if price is None and text is not None and _NEGATIVE.match(text):
        # a minus sign makes the cell no price, and reading it again with the vehicle blanked out cannot undo that
        return PriceReading(None, UNREADABLE if any(c.isdigit() for c in text) else None)
    if catalog and text is not None and not (price is not None and not any(c.isalpha() for c in text)):
        window = search_window(text)[0]
        named, everything = _vehicle_spans(window, catalog)
        if named and (price is None or _overlaps_any(_amounts_in(window), named)):
            # the cell had words in it: it was not only a number
            price = _price_in(_blanked(window, everything), False, currency)
    if price is not None or text is None or not any(c.isdigit() for c in text):
        return PriceReading(price, None)
    return PriceReading(None, UNREADABLE)


def _overlaps_any(matches: Sequence[re.Match[str]], spans: Sequence[tuple[int, int]]) -> bool:
    return any(_overlaps(m.span(), spans) for m in matches)


# ---------------------------------------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------------------------------------

_ISO_DATE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})((?:[T ].*)?)$")
_DMY_DATE = re.compile(r"^(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})((?:[T ,].*)?)$")
_SERIAL_DATE = re.compile(r"^\d{5}(?:\.\d+)?$")
_ISO_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]|$)")
_DMY_STAMP = re.compile(
    r"^(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})(?:[T ,]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?$"
)


def _serial_date(number: float) -> date | None:
    if not SERIAL_MIN <= number <= SERIAL_MAX + 0.999999:
        return None
    return EXCEL_EPOCH + timedelta(days=int(number))


def _ymd(year: str, month: str, day: str) -> date | None:
    try:
        return date(int(year), int(month), int(day))
    except ValueError:
        return None


def _in_zone(stamp: datetime, tz: tzinfo) -> date:
    """The calendar date of a stamp in ``tz``. A stamp with no zone is already there."""
    if stamp.tzinfo is None:
        return stamp.date()
    try:
        return stamp.astimezone(tz).date()
    except (OverflowError, ValueError):  # a stamp at the very edge of the calendar: keep the date as written
        return stamp.date()


def _stamped_date(text: str, written: date | None, rest: str, tz: tzinfo) -> date | None:
    """``written`` (the date part), or the date in ``tz`` when the text also has a readable time and zone."""
    if written is None or not rest.strip():
        return written
    stamp = parse_datetime(text, tz)
    return written if stamp is None else _in_zone(stamp, tz)


def parse_date(value: Any, tz: tzinfo) -> date | None:
    """A date: ISO ("2026-12-15"), day first ("15/12/2026"), or an Excel serial number ("46371").

    ``tz`` is the zone the business works in: a stamp that carries its own offset ("2026-12-21T20:00Z") gives the
    date there (the 22nd in Brisbane), and a stamp with no offset is the date as written. An unreadable time part
    is ignored. A day-first reading is the only one for a slashed date, so "5/1/2027" is 5 January.
    """
    if isinstance(value, datetime):
        return _in_zone(value, tz)
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _serial_date(value) if math.isfinite(value) else None
    text = _as_text(value)
    if text is None:
        return None
    text = text.strip()
    if match := _ISO_DATE.match(text):
        year, month, day, rest = match.groups()
        return _stamped_date(text, _ymd(year, month, day), rest, tz)
    if match := _DMY_DATE.match(text):
        day, month, year, rest = match.groups()
        return _stamped_date(text, _ymd(year, month, day), rest, tz)
    if _SERIAL_DATE.match(text):
        return _serial_date(float(text))
    return None


def _aware(stamp: datetime, tz: tzinfo) -> datetime:
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=tz)


def _stamp(value: Any, tz: tzinfo) -> datetime | None:
    if isinstance(value, datetime):
        return _aware(value, tz)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=tz)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        serial_day = _serial_date(value) if math.isfinite(value) else None
        if serial_day is None:
            return None
        midnight = datetime(serial_day.year, serial_day.month, serial_day.day, tzinfo=tz)
        return midnight + timedelta(days=value - int(value))
    text = _as_text(value)
    if text is None:
        return None
    text = text.strip()
    if _ISO_STAMP.match(text):
        try:
            return _aware(datetime.fromisoformat(text), tz)
        except ValueError:
            return None
    if match := _DMY_STAMP.match(text):
        day, month, year, hour, minute, second = match.groups()
        try:
            stamp = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0))
        except ValueError:
            return None
        return _aware(stamp, tz)
    return None


def parse_datetime(value: Any, tz: tzinfo) -> datetime | None:
    """A timestamp, always timezone-aware: ISO ("2026-12-21T08:02+10:00"), day first ("21/12/2026 08:02") or a
    date alone (midnight). A stamp with no zone is read in ``tz``; one that carries an offset keeps it.

    A stamp too close to year 1 or 9999 to be put in UTC (the dedupe keys and the sort need that) is None.
    """
    stamp = _stamp(value, tz)
    if stamp is None:
        return None
    try:
        stamp.astimezone(UTC)
    except (OverflowError, ValueError):
        return None
    return stamp


# ---------------------------------------------------------------------------------------------------------
# Keys, text, enums, location
# ---------------------------------------------------------------------------------------------------------

# Separators, control characters, zero-width and other format characters, and every kind of dash:
# none of them may make two spellings of one rego differ.
_KEY_DROP = {"Zs", "Zl", "Zp", "Cc", "Cf", "Pd"}


def normalise_rego(value: Any) -> str | None:
    """A key (a rego): upper-case, with no spaces, hyphens or invisible characters ("123 abc" -> "123ABC")."""
    text = _as_text(value)
    if text is None:
        return None
    kept = "".join(c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) not in _KEY_DROP)
    return kept.upper() or None


def parse_text(value: Any) -> str | None:
    """Plain text with the white space tidied and control characters removed; blank is None."""
    text = _as_text(value)
    if text is None:
        return None
    clean = "".join(c for c in text if c.isspace() or unicodedata.category(c) not in ("Cc", "Cf"))
    return " ".join(clean.split()) or None


def _enum_key(text: str) -> str:
    return re.sub(r"[\s_\-]+", " ", text.strip().casefold())


def parse_enum(value: Any, values: Sequence[str]) -> str | None:
    """One of the listed values, matched ignoring case and spacing; anything else is None."""
    text = _as_text(value)
    if text is None:
        return None
    return {_enum_key(v): v for v in values}.get(_enum_key(text))


_STATE_WORD = re.compile(r"[A-Z]{2,3}")
_POSTCODE = re.compile(r"\d{4}")


def parse_location(value: Any) -> tuple[str | None, str | None]:
    """(city, state) from "Brisbane QLD" or "Brisbane, QLD 4000"; a city alone gives (city, None).

    A trailing 2-3 letter upper-case word is the state, and a four-digit postcode after a state is dropped.
    The city is never empty: a text that is only a state ("QLD") is a city. Read word by word, so it is linear.
    """
    text = parse_text(value)
    if text is None:
        return None, None
    words = text.split(" ")
    if len(words) >= 3 and _POSTCODE.fullmatch(words[-1]) and _STATE_WORD.fullmatch(words[-2]):
        words.pop()
    if len(words) >= 2 and _STATE_WORD.fullmatch(words[-1]):
        city = " ".join(words[:-1]).strip(" ,")
        if city:
            return city, words[-1]
    return text.strip(" ,") or None, None


# ---------------------------------------------------------------------------------------------------------
# Vehicle free text
# ---------------------------------------------------------------------------------------------------------

_MAX_WINDOW = 4  # the most words in a make or a model name
_EDGE = "()[]{}\"'.,;:!?"


def _norm(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum())


def _year_of(token: str) -> int | None:
    word = token.strip(_EDGE)
    if match := re.fullmatch(r"((?:19|20)\d{2})(?:/(?:(?:19|20)\d{2}|\d{2}))?", word):
        return int(match.group(1))
    if match := re.fullmatch(r"MY((?:19|20)\d{2}|\d{2})", word, re.IGNORECASE):
        year = int(match.group(1))
        return year if year >= 100 else (2000 + year if year < 50 else 1900 + year)
    return None


class _CatalogIndex:
    """A catalog (make -> models) keyed by the letters and digits of each name, so "CX5" finds "CX-5".

    A model that is only a number ("3", "308") is kept apart, in ``numbers``: it counts only right after its make,
    and it never gives a make on its own (a "3" or a "308" in a text is not a Mazda or a Peugeot). ``joined`` holds
    the one-word spellings of a make and its number ("Mazda3", "MAZDA3"): the letters and digits of the make, then of
    the number, give (make, model).
    """

    def __init__(self, catalog: tuple[tuple[str, tuple[str, ...]], ...]) -> None:
        self.makes: dict[str, str] = {}
        self.models: dict[str, dict[str, str]] = {}
        self.numbers: dict[str, dict[str, str]] = {}
        self.joined: dict[str, tuple[str, str]] = {}
        self.owners: dict[str, list[tuple[str, str]]] = {}
        for make, models in catalog:
            self.makes.setdefault(_norm(make), make)
            for model in models:
                key = _norm(model)
                if key.isascii() and key.isdigit():
                    self.numbers.setdefault(make, {}).setdefault(key, model)
                    self.joined.setdefault(_norm(make) + key, (make, model))
                    continue
                self.models.setdefault(make, {}).setdefault(key, model)
                self.owners.setdefault(key, []).append((make, model))


@functools.lru_cache(maxsize=16)
def _index(catalog: tuple[tuple[str, tuple[str, ...]], ...]) -> _CatalogIndex:
    return _CatalogIndex(catalog)


def _first_span(norm: Sequence[str], taken: set[int], names: Mapping[str, Any]) -> tuple[int, int, Any] | None:
    """The earliest run of words (longest first) whose letters and digits form one of ``names``."""
    for start in range(len(norm)):
        for length in range(min(_MAX_WINDOW, len(norm) - start), 0, -1):
            span = range(start, start + length)
            if any(i in taken for i in span):
                continue
            key = "".join(norm[start : start + length])
            if key and key in names:
                return start, length, names[key]
    return None


def _scope(text: str, catalog: Mapping[str, Sequence[str]] | None = None) -> str:
    """The part of a description that can hold the vehicle: up to the odometer reading or the price."""
    cut = len(text)
    if (reading := locate_km(text, catalog)) is not None:
        cut = reading[0]
    if (dollar := text.find("$")) >= 0:
        cut = min(cut, dollar)
    return text[:cut]


def _is_separator(token: str) -> bool:
    """A lone dash or bar between two parts of a description."""
    return bool(re.fullmatch(r"[-–—|/]+", token))


def _ends_clause(token: str) -> bool:
    return token[-1:] in (",", ";", ":", ".", "!", "?")


def _fit_words(words: Sequence[str], limit: int) -> tuple[str | None, bool]:
    """The words joined by spaces, as many as fit in ``limit`` characters (never half a word), and whether any
    were left out. Nothing fits when the first word alone is too long: (None, True)."""
    kept: list[str] = []
    used = 0
    for word in words:
        needed = used + len(word) + (1 if kept else 0)
        if needed > limit:
            return " ".join(kept) or None, True
        kept.append(word)
        used = needed
    return " ".join(kept) or None, False


_ORDINAL_SUFFIXES = ("st", "nd", "rd", "th")
_ORDINAL = re.compile(r"\d+(?:st|nd|rd|th)", re.IGNORECASE)


def _model_number_after(
    tokens: Sequence[str], norm: Sequence[str], after: int, numbers: Mapping[str, str]
) -> tuple[str, str] | None:
    """The catalog's model number in the word right after the make (at ``after``), and what is stuck to it.

    A number counts as a model only there, and not when a full stop or comma ends the make ("Mazda. 3 owners").
    The word is the number ("3": ("3", "")), or starts with one and goes on with a letter ("3SP25": ("3", "SP25"),
    "3008GT": ("3008", "GT")). A digit after the number is no split ("323" is not a 3), and neither is a letter
    before it or a model name that only contains one ("CX-30"). At most one number can match, so the longest does:
    a longer number that starts with a shorter one has a digit after the shorter.
    """
    if after >= len(tokens) or _ends_clause(tokens[after - 1]):
        return None
    token = tokens[after]
    word = token.strip(_EDGE)
    if word.isascii() and word.isdigit():
        model = numbers.get(norm[after])
        return None if model is None else (model, "")
    start = len(token) - len(token.lstrip(_EDGE))
    for key in numbers:
        if word.startswith(key) and word[len(key) : len(key) + 1].isalpha():
            if word[len(key) :].casefold() in _ORDINAL_SUFFIXES:  # "3rd" is not a 3 with an "rd"
                return None
            return numbers[key], token[start + len(key) :]
    return None


class _Identity(NamedTuple):
    year: int | None
    make: str | None
    model: str | None
    inferred: bool
    taken: set[int]  # the words the year, make and model took (a model that is only a guess too)
    named: set[int]  # the words the catalog itself matched: the make and a model it lists
    year_at: int | None
    # A model number with letters stuck to it ("3SP25"): the word's place and the rest of it ("SP25"). The word is
    # named, but not taken: the rest of it is a variant word.
    rest: tuple[int, str] | None = None


def _identify(tokens: Sequence[str], norm: Sequence[str], index: _CatalogIndex) -> _Identity:
    """The year, make and model of a description, and which of its words they are."""
    taken: set[int] = set()
    named: set[int] = set()
    make: str | None = None
    model: str | None = None
    inferred = False
    rest: tuple[int, str] | None = None

    found_make = _first_span(norm, taken, index.makes)
    joined_at = next((i for i, key in enumerate(norm) if key in index.joined), None)  # "Mazda3": make and number
    if joined_at is not None and (found_make is None or joined_at < found_make[0]):
        make, model = index.joined[norm[joined_at]]
        taken.add(joined_at)
        named.add(joined_at)
    elif found_make is not None:
        make_start, make_length, make = found_make
        after = make_start + make_length
        taken.update(range(make_start, after))
        named.update(taken)
        number = _model_number_after(tokens, norm, after, index.numbers.get(make, {}))
        found_model = None if number is not None else _first_span(norm, taken, index.models.get(make, {}))
        if number is not None:
            model, stuck = number
            named.add(after)
            if stuck:
                rest = (after, stuck)
            else:
                taken.add(after)
        elif found_model is not None:
            model_start, model_length, model = found_model
            taken.update(range(model_start, model_start + model_length))
            named.update(range(model_start, model_start + model_length))
        elif after < len(tokens) and not _ends_clause(tokens[after - 1]):  # a model the catalog does not list
            if _year_of(tokens[after]) is None and not _is_separator(tokens[after]):
                word = tokens[after].strip(_EDGE)
                if word and len(word) <= MAX_VARIANT_CHARS and not _ORDINAL.fullmatch(word):  # nor is "3rd"
                    model = word
                    taken.add(after)
    else:
        found_model = _first_span(norm, taken, index.owners)
        if found_model is not None:
            model_start, model_length, pairs = found_model
            taken.update(range(model_start, model_start + model_length))
            named.update(range(model_start, model_start + model_length))
            model = pairs[0][1]
            if len({owner for owner, _ in pairs}) == 1:  # a model two makes share does not give a make
                make, inferred = pairs[0][0], True

    year: int | None = None
    year_at: int | None = None
    for i, token in enumerate(tokens):
        candidate = None if i in taken else _year_of(token)
        if candidate is not None:
            year, year_at = candidate, i
            taken.add(i)
            break
    return _Identity(year, make, model, inferred, taken, named, year_at, rest)


def _vehicle_spans(
    text: str, catalog: Mapping[str, Sequence[str]]
) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """Where the vehicle stands in ``text``: (the make and model the catalog matches, those and the year).

    A model the catalog does not list is only a guess and is in neither.
    """
    words = list(re.finditer(r"\S+", text))
    tokens = [word.group() for word in words]
    index = _index(tuple((make, tuple(models)) for make, models in catalog.items()))
    found = _identify(tokens, [_norm(t) for t in tokens], index)
    everything = found.named | ({found.year_at} if found.year_at is not None else set())
    return [words[i].span() for i in sorted(found.named)], [words[i].span() for i in sorted(everything)]


def _blanked(text: str, spans: Sequence[tuple[int, int]]) -> str:
    """``text`` with each span replaced by spaces of the same length, so every other position stays where it was."""
    parts: list[str] = []
    last = 0
    for start, end in sorted(spans):
        parts += [text[last:start], " " * (end - start)]
        last = end
    parts.append(text[last:])
    return "".join(parts)


def parse_vehicle_text(text: Any, catalog: Mapping[str, Sequence[str]]) -> VehicleText:
    """Year, make, model and variant from a free-text description, using the make -> models catalog.

    The year is the first 19xx/20xx word. The make and model come from the catalog (any spelling of the letters
    and digits, multi-word names too); a model alone gives its make when only one make has it, and then
    ``make_inferred`` is true. The variant is the words after the last of year, make and model, up to the end of
    the sentence, then any words that sat between them: at most MAX_VARIANT_WORDS words and MAX_VARIANT_CHARS
    characters, cut at a word boundary (``variant_clipped`` says so). A long text is read up to ``search_window``.
    The text after an odometer reading or a price is never read, and nothing is returned beyond those fields.
    A model number that looks like the start of the reading ("Mazda 6 120 000 km") stays in the vehicle: see
    ``locate_km``. A model number may be written as one word with its make ("Mazda3", "MAZDA3": the rest of the
    word must be exactly one of the make's numbers, so "Mazda30" is not a Mazda 3) or have letters stuck to it
    ("Mazda 3SP25": the model is 3, SP25 is the first word of the variant).
    """
    raw = _as_text(text)
    empty = VehicleText(None, None, None, None, False)
    if raw is None or not raw.strip():
        return empty
    index = _index(tuple((make, tuple(models)) for make, models in catalog.items()))
    tokens = _scope(search_window(raw)[0], catalog).split()
    found = _identify(tokens, [_norm(t) for t in tokens], index)
    year, make, model, inferred, taken = found.year, found.make, found.model, found.inferred, found.taken
    if found.rest is not None:  # "3SP25": the model is the 3, and SP25 is a word of the variant
        tokens[found.rest[0]] = found.rest[1]

    variant: str | None = None
    clipped = False
    if make is not None or model is not None:
        first, last = min(taken, default=0), max(taken, default=-1)
        words: list[str] = []
        for token in tokens[last + 1 :]:
            if _is_separator(token):
                break
            if (word := token.strip(_EDGE)) and not _UNIT_ONLY.fullmatch(word):
                words.append(word)
            if _ends_clause(token):
                break
        between = [
            w
            for i in range(first + 1, last)
            if i not in taken and (w := tokens[i].strip(_EDGE)) and not _UNIT_ONLY.fullmatch(w)
        ]
        variant, clipped = _fit_words([*words, *between][:MAX_VARIANT_WORDS], MAX_VARIANT_CHARS)
    return VehicleText(year, make, model, variant, inferred, clipped)


# ---------------------------------------------------------------------------------------------------------
# Regex, dispatch, one mapping
# ---------------------------------------------------------------------------------------------------------

# The parsers that take the value alone. A date also needs the zone (a stamp with no zone is read in it), so
# parse_value takes ``tz`` for every parser and uses it for the ones that need it.
SIMPLE_PARSERS: dict[str, Callable[[Any], Any]] = {
    "int": parse_int,
    "number": parse_number,
    "money": parse_price,
    "km": parse_km,
    "key": normalise_rego,
    "text": parse_text,
}
# The parsers parse_value can run by name, as opposed to the composites and regex that have their own readers.
NAMED_PARSERS = (*SIMPLE_PARSERS, "date", "enum")
# Every parser name config.py allows must be handled here (a test compares this with KNOWN_PARSERS).
HANDLED_PARSERS = frozenset({*NAMED_PARSERS, "location", "catalog_text", "regex"})
if not HANDLED_PARSERS >= frozenset(KNOWN_PARSERS):
    raise RuntimeError(f"config.KNOWN_PARSERS has parsers this module lacks: {sorted(set(KNOWN_PARSERS) - HANDLED_PARSERS)}")


def parse_value(
    parser: str,
    value: Any,
    *,
    tz: tzinfo,
    enum_values: Sequence[str] | None = None,
    currency: str = DEFAULT_CURRENCY,
) -> Any:
    """Run a parser by name (``NAMED_PARSERS``). Composites and regex have their own readers.

    ``tz`` is the zone a stamp with no zone is read in; it is required so that no caller can forget it. ``currency``
    is the pack's (``Pack.currency``): money in another currency is no price.
    """
    if parser == "money":
        return parse_price(value, currency)
    if parser in SIMPLE_PARSERS:
        return SIMPLE_PARSERS[parser](value)
    if parser == "date":
        return parse_date(value, tz)
    if parser == "enum":
        return parse_enum(value, enum_values or [])
    raise ParseError(f"parser {parser!r} cannot be run on its own (parsers: {', '.join(NAMED_PARSERS)})")


def parse_regex(
    value: Any,
    pattern: str,
    type_: str,
    *,
    tz: tzinfo,
    enum_values: Sequence[str] | None = None,
    currency: str = DEFAULT_CURRENCY,
) -> Any:
    """The text one named group of ``pattern`` captures, read as ``type_``; None when the pattern does not match.

    The pattern searches ``search_window(value)``: a long text is cut at white space, never inside a word or number.
    """
    found = regex_found(value, pattern)
    if found is None:
        return None
    if type_ == "money" and _minus_before(found.window, found.start):  # a price is never negative, as in a cell
        return None
    return parse_value(type_, found.text, tz=tz, enum_values=enum_values, currency=currency)


class RegexCapture(NamedTuple):
    """What a pattern's named group captured: the text, the window it was searched in, and where in it the text starts."""

    text: str
    window: str
    start: int


def regex_found(value: Any, pattern: str) -> RegexCapture | None:
    """``regex_capture``, and where the capture stands, for a reader that looks at the text before it."""
    try:
        compiled = re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ParseError(f"regex {clip(pattern)} is not valid: {exc}") from None
    if len(compiled.groupindex) != 1:
        raise ParseError(f"regex {clip(pattern)} needs exactly one named group")
    text = _as_text(value)
    if text is None:
        return None
    window = search_window(text)[0]
    found = compiled.search(window)
    if found is None:
        return None
    name = next(iter(compiled.groupindex))
    captured = found.group(name)
    return None if captured is None else RegexCapture(captured, window, found.start(name))


def regex_capture(value: Any, pattern: str) -> str | None:
    """What the pattern's one named group captures in ``value``, or None when the pattern finds nothing."""
    found = regex_found(value, pattern)
    return None if found is None else found.text


def _enum_values(settings: ReadSettings, name: str) -> list[str] | None:
    definition = settings.pack.item_fields.get(name)
    return definition.values if definition is not None and definition.type == "enum" else None


def read_field(
    name: str,
    raw: Any,
    settings: ReadSettings,
    catalog: Mapping[str, Sequence[str]],
    *,
    parse: str | None = None,
    pattern: str | None = None,
    type_: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Read one mapped value. Returns the item fields it fills and the notes about what it could not read.

    ``name`` is an item field, or a composite (vehicle fills year, make, model and variant; location fills city and
    state). With no ``parse``, the field's type in the pack picks the parser. A blank value fills nothing and says
    nothing; an unreadable one fills nothing and leaves a note. Fields the pack does not define are not filled.
    A vehicle or regex mapping over a cell longer than ``MAX_SEARCH_CHARS`` reads only its start and says so.
    A vehicle text that gives no year, or a make with no model, says so ("vehicle: no year found"). Money is read in
    the pack's currency (``Pack.currency``).
    """
    found = read_mapped(name, raw, settings, catalog, parse=parse, pattern=pattern, type_=type_)
    return found.fields, found.notes


class MappedRead(NamedTuple):
    """What ``read_mapped`` gives: the item fields, the notes, and for a money cell that held a digit but gave no
    price, why (``PriceReading.unread``: FOREIGN or UNREADABLE; None otherwise)."""

    fields: dict[str, Any]
    notes: list[str]
    unread: str | None = None


def read_mapped(
    name: str,
    raw: Any,
    settings: ReadSettings,
    catalog: Mapping[str, Sequence[str]],
    *,
    parse: str | None = None,
    pattern: str | None = None,
    type_: str | None = None,
) -> MappedRead:
    """``read_field``, and why a money cell gave no price, for the reader's count (``sources.read_listing_source``).
    A money cell is one the money parser reads: a ``money`` mapping (or a money field with no ``parse``), or what a
    ``regex`` mapping of ``type: money`` captured; a minus sign stuck to the front of that capture ("-$44,990" read by a
    pattern that starts after the $) makes it no price, as at the start of a cell (``_minus_before``)."""
    if _blank(raw):
        return MappedRead({}, [])
    notes: list[str] = []
    unread: str | None = None
    currency = settings.pack.currency
    composite = COMPOSITE_PARSERS.get(name)
    values: dict[str, Any]
    if composite == "catalog_text":
        notes += cut_note(name, raw)
        vehicle = parse_vehicle_text(raw, catalog)
        values = {field: getattr(vehicle, field, None) for field in COMPOSITE_FIELDS[name]}
        if vehicle.make_inferred:
            notes.append(f"make {vehicle.make} inferred from the model {vehicle.model}")
        if vehicle.variant_clipped:
            notes.append(f"{name}: the variant is longer than {MAX_VARIANT_CHARS} characters, so it was cut")
        if vehicle.make is None and vehicle.model is None:
            notes.append(f"{name}: no make or model found in {clip(raw)}")
        if vehicle.year is None:
            notes.append(f"{name}: no year found")
        if vehicle.model is None and vehicle.make is not None:  # with no make either, the note above says it
            notes.append(f"{name}: no model found")
    elif composite == "location":
        values = dict(zip(COMPOSITE_FIELDS[name], parse_location(raw), strict=False))  # (city, state), in the order config lists
    else:
        definition = settings.pack.item_fields.get(name)
        parser = parse or (definition.type if definition is not None else "text")
        enum_values = _enum_values(settings, name)
        found_nothing = False
        wrong_km: float | None = None
        refused_km: str | None = None
        if parser == "regex":
            notes += cut_note(name, raw)
            capture = regex_found(raw, pattern or "")
            found_nothing = capture is None
            if capture is None:
                value = None
            elif (type_ or "text") == "money":
                value, unread = price_reading(capture.text, None, currency)
                if value is not None and _minus_before(capture.window, capture.start):
                    value, unread = None, UNREADABLE  # a price is never negative: a minus sign before the capture, as in a cell
            else:
                value = parse_value(type_ or "text", capture.text, tz=settings.timezone, enum_values=enum_values)
        elif parser == "km":  # the catalog tells a model number from the start of a reading in text
            value, wrong_km, refused_km = _read_km(raw, catalog)
        elif parser == "money":  # the catalog tells a model number from an amount in text
            value, unread = price_reading(raw, catalog, currency)
        else:
            value = parse_value(parser, raw, tz=settings.timezone, enum_values=enum_values, currency=currency)
        if found_nothing:
            notes.append(f"{name}: the pattern found nothing in {clip(raw)}, so {name} is left blank")
        elif wrong_km is not None:
            notes.append(wrong_km_note(name, wrong_km))
        elif refused_km is not None:
            notes.append(refused_km_note(name, raw, refused_km))
        elif value is None:
            notes.append(f"{name}: {clip(raw)} could not be read as {parser}, so {name} is left blank")
        values = {name: value}
    fields = {k: v for k, v in values.items() if v is not None and k in settings.pack.item_fields}
    return MappedRead(fields, notes, unread)


def fixed_fields(source: ListingSource, settings: ReadSettings) -> tuple[dict[str, Any], list[str]]:
    """The fields a source sets to a fixed value (for example seller_type: private), read as the field's type."""
    fields: dict[str, Any] = {}
    notes: list[str] = []
    for name, mapping in source.fields.items():
        definition = settings.pack.item_fields.get(name)
        if mapping.value is None or definition is None or name in COMPOSITE_PARSERS:
            continue
        value = parse_value(
            definition.type,
            mapping.value,
            tz=settings.timezone,
            enum_values=_enum_values(settings, name),
            currency=settings.pack.currency,
        )
        if value is None:
            notes.append(f"{name}: the fixed value {clip(mapping.value)} could not be read as {definition.type}")
        else:
            fields[name] = value
    return fields, notes


# ---------------------------------------------------------------------------------------------------------
# Ids, contacts, items
# ---------------------------------------------------------------------------------------------------------


def clean_id(raw: Any) -> str:
    """A listing id from a file: trimmed, and refused when blank, too long, holding control characters or starting
    like a stand-in (``reserved_id``)."""
    text = (_as_text(raw) or "").strip()
    odd = any(unicodedata.category(c).startswith("C") or unicodedata.category(c) in ("Zl", "Zp") for c in text)
    if not text or len(text) > MAX_ID_CHARS or odd:
        raise ParseError(f"id {clip(raw)} is blank, longer than {MAX_ID_CHARS} characters or has control characters")
    reserved_id(raw)
    return text


def reserved_id(raw: Any) -> None:
    """Refuse a listing id whose trimmed, lower-cased text starts with ``FLAGGED_ID_PREFIX``: that is kept for the
    stand-in of a flagged listing, so a crafted id cannot pass for one."""
    if (_as_text(raw) or "").strip().lower().startswith(FLAGGED_ID_PREFIX):
        raise ParseError(f'id {clip(raw)} starts with "{FLAGGED_ID_PREFIX}", which is kept for the stand-in of a flagged listing')


def make_contact_key(fields: Mapping[str, Any], identity: Sequence[str], code: str, item_id: str) -> str:
    """Who we would contact: the first identity field the row gives (normalised), else "<source code>:<id>"."""
    for name in identity:
        key = normalise_rego(fields.get(name))
        if key:
            return key
    return f"{code}:{item_id}"


def build_item(
    *,
    item_id: str,
    code: str,
    fields: dict[str, Any],
    text: dict[str, str],
    status: str,
    origin: str,
    row_ref: str,
    notes: Sequence[str],
    settings: ReadSettings,
) -> Item:
    """An item with its unit key (the merge key field, normalised) and its contact key."""
    return Item(
        id=item_id,
        source=code,
        unit_key=normalise_rego(fields.get(settings.merge_key)),
        fields=fields,
        text=text,
        status=status,
        origin=origin,
        row_ref=row_ref,
        contact_key=make_contact_key(fields, settings.identity, code, item_id),
        parse_notes=tuple(notes),
    )


def template_parts(template: str) -> list[tuple[str, str | None]]:
    """An id template ("D-{plate}") as (literal text, column name) pairs; the name is None after the last literal."""
    return [(literal, name) for literal, name, _spec, _conv in string.Formatter().parse(template)]


def _vehicle_before_reading(capture: str, tail: str, catalog: Mapping[str, Sequence[str]]) -> str:
    """The vehicle text of a new listing, which the vehicle pattern ends where the odometer reading starts.

    A model number can look like the start of that reading ("2018 Peugeot 208 500 km" ends at the 208). When the
    catalog shows that the reading starts later, the vehicle runs up to there. ``tail`` is the text from the start of
    the capture.
    """
    plain = _find_reading(tail)
    if plain is None or tail[len(capture) : plain.start].strip():  # the capture did not end at the reading
        return capture
    reading = _locate(tail, catalog)
    if reading is not None and reading.end == plain.end:  # the same reading, which may start later
        return tail[: reading.start].rstrip() if reading.start > plain.start else capture
    return tail[: plain.end].rstrip()  # the number was only the model's: there is no reading, or the real one is later


def _km_capture(
    compiled: re.Pattern[str],
    name: str,
    captured: str,
    span: tuple[int, int],
    window: str,
    catalog: Mapping[str, Sequence[str]],
) -> tuple[str | None, float | None]:
    """What the km pattern captured, found again with the vehicle blanked out when it runs into a make or model, or
    looks wrong (MAX_TEXT_KM or more). The same rule as ``_clear_of_the_vehicle``. With no make or model in the text
    nothing is blanked, whatever the capture looks like: a year alone is not a vehicle.

    Returns (the text to read, None); or (the capture, the reading as written) when it looks wrong either way;
    or (None, None) when nothing was left of it, so that it was only a model number. A text that cannot be read as
    kilometres at all is returned as it is, for the caller to report.
    """
    written = _km_as_written(captured)
    wrong = written is not None and _text_km(written) is None
    named, everything = _vehicle_spans(window, catalog)
    if not named:  # no make or model: a lone year is not a vehicle, so nothing is blanked and read again
        return captured, (written if wrong else None)
    if not wrong and not _overlaps(span, named):
        return captured, None
    again = compiled.search(_blanked(window, everything))
    text = None if again is None else again.group(name)
    if text is None:
        return (captured, written) if wrong else (None, None)
    rewritten = _km_as_written(text)
    if rewritten is not None and _text_km(rewritten) is not None and not _leading_zero(text):
        return text, None
    return captured, (written if wrong else None)


class ChangeListing(NamedTuple):
    """What ``read_change_listing`` gives: the item, and each money field whose text the pattern found but that gave no
    price, as (field, why, the text as captured). ``why`` is FOREIGN or UNREADABLE, as in ``PriceReading``."""

    item: Item
    unread: tuple[tuple[str, str, str], ...] = ()


def parse_change_listing(
    source: ListingSource,
    id_field: str,
    catalog: Mapping[str, Sequence[str]],
    patterns: Mapping[str, str],
    settings: ReadSettings,
    *,
    row_ref: str = "",
) -> Item:
    """``read_change_listing`` for a caller that wants only the item."""
    return read_change_listing(source, id_field, catalog, patterns, settings, row_ref=row_ref).item


def read_change_listing(
    source: ListingSource,
    id_field: str,
    catalog: Mapping[str, Sequence[str]],
    patterns: Mapping[str, str],
    settings: ReadSettings,
    *,
    row_ref: str = "",
) -> ChangeListing:
    """A new listing that arrives whole in the changes file's id column ("B-204: 2022 Ford Ranger XLT 4x4 45,000km, ..."),
    and the money it found but could not read as a price (``ChangeListing.unread``), which the changes reader counts
    like a source file's cells.

    Each pattern (``changes.new_listing_patterns``) names an item field, or id, vehicle or location, and holds
    one named group of the same name; commas inside "45,000km" and "$44,990" are the patterns' business, so
    nothing is split on commas. The source's fixed values (seller type) apply. The whole text is kept in every text
    field of the source, so the flag patterns still see it. A pattern that finds nothing leaves a note
    ("price: no price found in the text"); a value it finds but cannot read leaves another. A price with a minus sign
    stuck to its front ("-$44,990", "Asking -$44,990", "(-$44,990)") is no price, as in a cell, and is counted shown with
    its sign; a dash with a space after it ("2019 Corolla - $44,990") or joined to a word or number before it
    ("Ranger-$44,990", "2019-$44,990") is a separator. The vehicle is read
    first: a model number the catalog knows ("2018 Peugeot 208 500 km") is kept out of the odometer reading, and a
    reading of MAX_TEXT_KM or more is left blank with a note. Raises ``ParseError`` when there is no id.
    """
    window = search_window(id_field)[0]  # a long text is cut at white space: no pattern sees half a number
    found: dict[str, str] = {}
    spans: dict[str, tuple[int, int]] = {}
    compiled_by_name: dict[str, re.Pattern[str]] = {}
    for name, pattern in patterns.items():
        try:
            compiled = re.compile(pattern, re.IGNORECASE)
        except re.error as exc:
            raise ParseError(f"pattern {name!r} is not a valid regex: {exc}") from None
        compiled_by_name[name] = compiled
        match = compiled.search(window)
        if match is not None and name in compiled.groupindex and match.group(name) is not None:
            found[name] = match.group(name)
            spans[name] = match.span(name)
    if "id" not in found:
        raise ParseError(f"no listing id found in {clip(id_field)}")
    item_id = clean_id(found.pop("id"))

    # The vehicle is read first: a model number ("2018 Peugeot 208 500 km") is not the start of the odometer reading.
    wrong_km: dict[str, float] = {}
    for name in list(found):
        mapping = source.fields.get(name)
        if name == VEHICLE_FIELD:
            found[name] = _vehicle_before_reading(found[name], window[spans[name][0] :], catalog)
        elif mapping is not None and mapping.parse == "km":
            text, wrong = _km_capture(compiled_by_name[name], name, found[name], spans[name], window, catalog)
            if text is None:  # it was only a model number: there is no reading
                del found[name]
            else:
                found[name] = text
            if wrong is not None:
                wrong_km[name] = wrong

    fields, notes = fixed_fields(source, settings)
    notes += cut_note("new listing", id_field)
    notes += [f"{name}: no {name} found in the text" for name in patterns if name != "id" and name not in found]
    ordered = sorted(found, key=lambda n: n not in COMPOSITE_PARSERS)  # vehicle and location first
    unread: list[tuple[str, str, str]] = []
    for name in ordered:
        if name in wrong_km:
            notes.append(wrong_km_note(name, wrong_km[name]))
            continue
        mapping = source.fields.get(name)
        parse = mapping.parse if mapping is not None and mapping.parse in NAMED_PARSERS else None
        read = read_mapped(name, found[name], settings, catalog, parse=parse)
        definition = settings.pack.item_fields.get(name)
        is_money = (parse or (definition.type if definition is not None else "text")) == "money"
        sign = _minus_before(window, spans[name][0]) if is_money and name in read.fields else ""
        if sign:  # a price is never negative, as in a cell: the minus sign makes the text no price
            notes.append(f"{name}: {clip(sign + found[name])} could not be read as money, so {name} is left blank")
            unread.append((name, UNREADABLE, sign + found[name]))
            continue
        fields.update(read.fields)
        notes.extend(read.notes)
        if read.unread is not None:
            unread.append((name, read.unread, found[name]))
    item = build_item(
        item_id=item_id,
        code=source.code,
        fields=fields,
        text={name: id_field for name in source.text},
        status=ACTIVE,
        origin=ORIGIN_CHANGE,
        row_ref=row_ref,
        notes=notes,
        settings=settings,
    )
    return ChangeListing(item, tuple(unread))
