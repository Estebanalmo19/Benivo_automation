from app.services.phone_service import normalize_phone_number, select_best_phone_source


def test_normalize_phone_number_valid_plus_digits_included():
    assert normalize_phone_number("+447700900123") == "+447700900123"


def test_normalize_phone_number_spaces_removed_safely():
    assert normalize_phone_number("+44 7700 900123") == "+447700900123"


def test_normalize_phone_number_hyphens_removed_safely():
    assert normalize_phone_number("+40-721-123-456") == "+40721123456"


def test_normalize_phone_number_parentheses_removed_safely():
    assert normalize_phone_number("+(353) 87 123 4567") == "+353871234567"


def test_normalize_phone_number_local_national_without_plus_is_omitted():
    # No reliable source for a country code -- never guessed.
    assert normalize_phone_number("0721123456") is None
    assert normalize_phone_number("771234567") is None
    assert normalize_phone_number("123456") is None


def test_normalize_phone_number_blank_or_none_is_omitted():
    assert normalize_phone_number(None) is None
    assert normalize_phone_number("") is None
    assert normalize_phone_number("   ") is None


def test_normalize_phone_number_malformed_international_is_omitted():
    # Contains a character this module never strips (a letter, or a "+"
    # not at the very start) -- falls through to omission rather than a
    # partial/guessed cleanup.
    assert normalize_phone_number("+44 abc 900123") is None
    assert normalize_phone_number("44+7700900123") is None
    assert normalize_phone_number("++447700900123") is None


def test_normalize_phone_number_never_invents_country_code():
    # Explicitly forbidden sources for a country code -- normalize_phone_number()
    # takes only the raw phone string, so it structurally cannot consult any
    # of these even if they were somehow passed in.
    import inspect

    signature = inspect.signature(normalize_phone_number)
    assert list(signature.parameters) == ["raw_phone"]


# ---------------------------------------------------------------------------
# Placeholder protection (confirmed 2026-09-23, application_eid=pQAYmzwO /
# Benivo User ID 605372 investigation): an all-zero digit string is never a
# real phone number -- must be rejected the same as any other invalid shape,
# not accepted just because it happens to already carry a leading "+".
# ---------------------------------------------------------------------------

def test_normalize_phone_number_plus_prefixed_all_zeros_is_omitted():
    assert normalize_phone_number("+0000000") is None
    assert normalize_phone_number("+00000000000") is None
    assert normalize_phone_number("+0") is None


def test_normalize_phone_number_benivo_doc_example_placeholder_is_omitted():
    # Benivo's own documented Create User example value, "+0000000000", is
    # itself an all-zero placeholder shape -- illustrative of the field's
    # expected format, not a real number to ever actually send.
    assert normalize_phone_number("+0000000000") is None


def test_normalize_phone_number_mixed_zero_and_nonzero_digits_still_valid():
    # Only an ALL-zero digit string is a placeholder -- a real number that
    # happens to contain zero digits (very common) must still be accepted.
    assert normalize_phone_number("+639763463233") == "+639763463233"
    assert normalize_phone_number("+10000000001") == "+10000000001"


# ---------------------------------------------------------------------------
# select_best_phone_source() -- mobile -> homePhone -> workPhone priority,
# each candidate validated with the exact same rule as
# normalize_phone_number() (confirmed 2026-09-23, same investigation).
# ---------------------------------------------------------------------------

def test_select_best_phone_source_valid_mobile_wins_over_valid_home_phone():
    result = select_best_phone_source("+447700900123", "+639763463233", None)
    assert result == "+447700900123"


def test_select_best_phone_source_placeholder_mobile_falls_back_to_home_phone():
    # The exact pQAYmzwO shape: mobile is an all-zero placeholder, the real
    # number lives in homePhone.
    result = select_best_phone_source("0000000", "+639763463233", None)
    assert result == "+639763463233"


def test_select_best_phone_source_blank_mobile_falls_back_to_home_phone():
    result = select_best_phone_source("", "+639763463233", None)
    assert result == "+639763463233"
    assert select_best_phone_source(None, "+639763463233", None) == "+639763463233"


def test_select_best_phone_source_bare_national_mobile_falls_back_to_home_phone():
    # mobile cannot be safely normalized (no "+", no reliable country code
    # to guess) -- must not be chosen just because it is non-blank.
    result = select_best_phone_source("0721123456", "+639763463233", None)
    assert result == "+639763463233"


def test_select_best_phone_source_falls_back_to_work_phone_when_both_others_invalid():
    result = select_best_phone_source("0000000", "0721123456", "+353871234567")
    assert result == "+353871234567"


def test_select_best_phone_source_none_when_all_three_invalid():
    assert select_best_phone_source("0000000", "0721123456", "") is None
    assert select_best_phone_source(None, None, None) is None


def test_select_best_phone_source_returns_raw_unnormalized_value():
    # Stored "synced as-is" -- normalize_phone_number() remains the one
    # place that actually cleans separators, at posting time.
    result = select_best_phone_source(None, "+44 7700 900123", None)
    assert result == "+44 7700 900123"


def test_select_best_phone_source_never_invents_country_code():
    import inspect

    signature = inspect.signature(select_best_phone_source)
    assert list(signature.parameters) == ["mobile", "home_phone", "work_phone"]


# --- Structural E.164 (Production incident 2026-12, application_eid=pKahHzwW) ---
# Jobvite mobile "+973 <13 digits>" normalized to a 16-digit value that
# Benivo rejected with HTTP 400 "Invalid phone number". All numbers below are
# synthetic, built in the same SHAPE (Bahrain +973 prefix + 13 digits).
YANG_SHAPE_SYNTHETIC_MOBILE = "+973 1234567890123"  # 16 digits after "+"


def test_normalize_phone_number_rejects_16_digit_number_in_incident_shape():
    assert normalize_phone_number(YANG_SHAPE_SYNTHETIC_MOBILE) is None
    assert normalize_phone_number("+9731234567890123") is None


def test_normalize_phone_number_accepts_exactly_15_digits():
    assert normalize_phone_number("+973123456789012") == "+973123456789012"
    assert normalize_phone_number("+97312345678") == "+97312345678"


def test_normalize_phone_number_rejects_zero_first_digit_even_with_nonzero_digits():
    # Previously accepted (any non-zero digit anywhere); no country code starts with 0.
    assert normalize_phone_number("+0447700900123") is None
    assert normalize_phone_number("+00447700900123") is None


def test_normalize_phone_number_never_adds_or_repairs_prefix_for_overlong_number():
    # Not truncated, not re-prefixed, not split -- omitted entirely.
    assert normalize_phone_number("+1 2345678901234567") is None


def test_select_best_phone_source_skips_overlong_mobile_for_valid_home_phone():
    result = select_best_phone_source(YANG_SHAPE_SYNTHETIC_MOBILE, "+97312345678", None)
    assert result == "+97312345678"


def test_select_best_phone_source_overlong_mobile_falls_through_to_work_phone():
    result = select_best_phone_source(YANG_SHAPE_SYNTHETIC_MOBILE, "", "+447700900123")
    assert result == "+447700900123"


def test_select_best_phone_source_overlong_mobile_with_no_alternative_is_none():
    assert select_best_phone_source(YANG_SHAPE_SYNTHETIC_MOBILE, None, None) is None
