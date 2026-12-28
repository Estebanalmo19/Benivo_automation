"""Jobvite phone -> Benivo Create User `phoneNumber` normalization. Deterministic formatting cleanup only, no inference.

Confirmed 2026-09-11+ via official Benivo API documentation: Create User
accepts an optional `phoneNumber` (String, group "Primary Identification and
Contact Information"), documented example "+0000000000" -- an
international, "+"-prefixed value. Jobvite's own source
(candidate.mobile, synced as-is into candidates.phone_number -- see
synchronization_service.py) is inconsistently formatted: roughly 45% of the
current Mobility-in-process population already carry a leading "+" (an
international-style value), the rest are bare national/local numbers with
no country code at all.

This module only strips harmless, deterministic formatting noise (spaces,
hyphens, parentheses) from an already-international-looking number -- it
NEVER invents or infers a country code for a national/local number, since
there is no reliable source for one (home_country/current_country/
host_country/citizenship are all candidate location data, not proof of
which number format the phone digits themselves use). A number that does
not already start with "+" is omitted entirely rather than guessed into a
possibly-wrong country.

PLACEHOLDER PROTECTION (confirmed 2026-09-23, application_eid=pQAYmzwO /
Benivo User ID 605372 investigation): Jobvite's `mobile` field sometimes
holds an all-zero placeholder ("0000000", or -- if ever "+"-prefixed --
"+0000000") rather than a real, unanswered value. A string of all zero
digits is never a real phone number, so INTERNATIONAL_PHONE_PATTERN below
requires at least one non-zero digit, not merely "one or more digits" --
"+0000000000" (Benivo's own doc example, notably ALSO all zeros) and
"+639763463233" are structurally different in exactly this one respect.

STRUCTURAL E.164 (Production incident 2026-12, application_eid=pKahHzwW):
Jobvite mobile "+973 8619868385806" normalized to "+9738619868385806" -- 16
digits -- which the earlier "+, digits, at least one non-zero" rule
accepted, and Benivo rejected Create User 22 times with HTTP 400 "Invalid
phone number". E.164 caps a number at 15 digits and a country code never
starts with 0, so INTERNATIONAL_PHONE_PATTERN now requires: a leading "+",
a non-zero first digit, and at most 15 digits in total. This is a
structural check only -- it never infers, adds, or "repairs" a country
prefix, and a value that fails it is omitted from the payload entirely.

PHONE SOURCE SELECTION (same 2026-09-23 investigation): `mobile` is not
always where the real number lives -- pQAYmzwO had mobile="0000000" while
raw_payload.homePhone held the real "+639763463233". See
select_best_phone_source() below, and
synchronization_service.PHONE_SOURCE_SELECTION_SQL, which mirrors this same
rule inside the bulk sync UPSERT (a single set-based SQL statement across
the whole Jobvite table -- it cannot call this Python function per row).
The SQL side is built directly from this module's own
SEPARATOR_CHARS_PATTERN/INTERNATIONAL_PHONE_PATTERN string constants
(imported, never retyped), so the two validity rules can never silently
drift apart -- only their execution engine differs. See
test_phone_service.py's select_best_phone_source() tests and
test_synchronization_service.py's PHONE_SOURCE_SELECTION_SQL tests.
"""

import logging
import re
from typing import Optional

logger = logging.getLogger(__name__)

# Harmless formatting separators only -- spaces, hyphens, and parentheses.
# Nothing else is ever stripped (e.g. dots or letters would indicate a
# shape this function isn't confident about, so the value falls through to
# the final regex check and is omitted rather than partially "cleaned").
# Hyphen is last in the character class (unescaped) so this exact string is
# valid, identically-interpreted syntax in both Python's re and Postgres's
# regexp_replace() -- see synchronization_service.PHONE_SOURCE_SELECTION_SQL,
# which reuses this string verbatim rather than a hand-copied equivalent.
SEPARATOR_CHARS_PATTERN = r"[ ()-]"

# The only accepted final shape (structural E.164): a leading "+", a
# non-zero first digit (no country code starts with 0 -- this also rejects
# the "0000000"/"+0000000" placeholder shape, see the module docstring),
# then digits only, 15 digits at most in total. [0-9] rather than \d deliberately --
# \d in Python's default (Unicode) mode would also accept non-ASCII decimal
# digit characters, which a real E.164-style number never contains; [0-9]
# is also the form Postgres's regexp `~` operator expects. Reused verbatim
# by synchronization_service.PHONE_SOURCE_SELECTION_SQL -- see above.
INTERNATIONAL_PHONE_PATTERN = r"^\+[1-9][0-9]{0,14}$"

_SEPARATORS_TO_STRIP = re.compile(SEPARATOR_CHARS_PATTERN)
_INTERNATIONAL_PHONE_PATTERN = re.compile(INTERNATIONAL_PHONE_PATTERN)


def normalize_phone_number(raw_phone: Optional[str]) -> Optional[str]:
    """
    Returns a cleaned "+<digits>" string, or None (omit from payload) if the
    value is blank, doesn't already look like an international number after
    removing harmless separators, is an all-zero placeholder ("0000000",
    "+0000000", ...), starts with a zero country digit, or has more than the
    15 digits E.164 allows. Never derives or guesses a country code -- a bare
    national/local number always resolves to None.
    """
    if not raw_phone:
        return None

    trimmed = raw_phone.strip()

    if not trimmed:
        return None

    cleaned = _SEPARATORS_TO_STRIP.sub("", trimmed)

    if _INTERNATIONAL_PHONE_PATTERN.match(cleaned):
        return cleaned

    logger.info(
        "Jobvite phone value does not resolve to a structurally valid E.164 number -- omitting from Benivo Create User payload rather than guessing a country code."
    )
    return None


def select_best_phone_source(
    mobile: Optional[str],
    home_phone: Optional[str],
    work_phone: Optional[str],
) -> Optional[str]:
    """
    Returns the RAW value (not normalized -- see module docstring's "synced
    as-is" contract) of the first candidate, in mobile -> home_phone ->
    work_phone priority order, that normalize_phone_number() would accept.
    None if none of the three do.

    Never chooses based on NULL/blank alone -- a non-blank but invalid
    mobile (a placeholder, or a bare national number with no "+") is
    skipped in favor of a later candidate that actually resolves, exactly
    like a blank one would be. Never derives or guesses a country code for
    any candidate.

    This is the pure-Python reference implementation of the same selection
    rule synchronization_service.PHONE_SOURCE_SELECTION_SQL runs in bulk,
    set-based SQL for the whole Jobvite table (which cannot call this
    function per row) -- see that module for why both exist, and this
    function's own tests in test_phone_service.py for the case-by-case
    selection behavior. Available for direct use by any future
    single-candidate (non-bulk) code path that has all three raw fields.
    """
    for candidate in (mobile, home_phone, work_phone):
        if normalize_phone_number(candidate) is not None:
            return candidate

    return None
