import pytest

from app.services import office_resolution_service as office_resolution

# Benivo UAT refdata officeNames/ids fetched live 2026-12-10 that the
# Mobility 2026-12 Workplace list can route to today, plus the legacy
# "Live Casino"/"Global" offices still present there (which must never be
# picked up for a new workplace just because the country matches).
UAT_OFFICES = [
    {"id": "9746cf53-b8f6-401d-a19c-b3d4b0043c25", "officeName": "Gibraltar (ARRISE)"},
    {"id": "e7bf16af-31d5-490e-b42c-e937a46a9ed8", "officeName": "Isle of Man (ARRISE)"},
    {"id": "df91af38-8c98-494a-bede-b49092f1550c", "officeName": "Poland (ARRISE)"},
    {"id": "207a1742-7005-4692-b59f-981dd4745ee9", "officeName": "UAE, RAK (ARRISE)"},
    {"id": "68da6b8b-1e07-4742-9333-a882e284c3fb", "officeName": "Serbia (Live Casino)"},
    {"id": "53ebc1b4-3be2-4b95-a193-d3067fe932f0", "officeName": "Serbia (Global)"},
    {"id": "ca081aff-d1f3-407a-afdd-adb836563d31", "officeName": "UAE (Live Casino)"},
    {"id": "1f607452-4bf2-4783-a3b5-40a923aced07", "officeName": "UAE (Global)"},
    {"id": "b1863484-fea7-4c71-8261-e38a30f35f34", "officeName": "Gibraltar (Head office)"},
]

# Every supplied workplace that has a WORKPLACE_RULES entry, as real Jobvite
# (site, company, job location) combinations -> expected officeName.
UNAMBIGUOUS_MAPPINGS = [
    ("Malta", "ARRISE", "Malta, Sliema", "Malta (ARRISE)"),
    ("Bulgaria Live Casino", "ARRISE", "Bulgaria, Sofia", "Bulgaria (ARRISE)"),
    ("Bulgaria", "ARRISE", "Bulgaria, Sofia", "Bulgaria (ARRISE)"),
    ("Latvia", "ARRISE", "Latvia, Riga", "Latvia (ARRISE)"),
    ("Serbia Live Casino", "ARRISE Live", "Serbia, Belgrade", "Serbia (ARRISE Live)"),
    ("Serbia Live Casino", "ARRISE", "Serbia, Belgrade", "Serbia (ARRISE)"),
    ("Serbia", "ARRISE", "Serbia, Belgrade", "Serbia (ARRISE)"),
    ("Romania Live Casino", "ARRISE Live", "Romania, Bucharest", "Romania (ARRISE Live)"),
    ("Romania", "ARRISE", "Romania, Bucharest", "Romania (ARRISE)"),
    ("Romania Live Casino", "ARRISE", "Romania, Iasi", "Romania (ARRISE)"),
    ("UAE", "ARRISE", "United Arab Emirates, Dubai", "UAE, Dubai (ARRISE)"),
    ("RAK Live Casino", "ARRISE Live", "United Arab Emirates, Ras Al-Khaimah", "UAE, RAK (ARRISE Live)"),
    ("UAE", "ARRISE Live", "United Arab Emirates, Ras Al-Khaimah", "UAE, RAK (ARRISE Live)"),
    ("RAK Live Casino", "ARRISE", "United Arab Emirates, Ras Al-Khaimah", "UAE, RAK (ARRISE)"),
    ("UAE (RAK)", "ARRISE", "United Arab Emirates, Ras Al-Khaimah", "UAE, RAK (ARRISE)"),
    ("Canada Live Casino", "ARRISE Live", "Canada, Toronto", "Canada (ARRISE Live)"),
    ("Colombia Live Casino", "ARRISE Live", "Colombia, Bogota", "Colombia (ARRISE Live)"),
    ("India", "ARRISE", "India, Noida", "India, Noida (ARRISE)"),
    ("India", "ARRISE Live", "India, Pune", "India, Pune (ARRISE Live)"),
    ("Isle of Man", "ARRISE", "Isle of Man, Douglas", "Isle of Man (ARRISE)"),
    ("Poland", "ARRISE", "Poland, Wroclaw", "Poland (ARRISE)"),
]


def _candidate(workplace, company, location):
    return {"workplace": workplace, "job_company": company, "location": location}


# --- 9. every unambiguous supplied Workplace ---------------------------------

@pytest.mark.parametrize("site, company, location, expected", UNAMBIGUOUS_MAPPINGS)
def test_every_unambiguous_workplace_mapping(site, company, location, expected):
    assert office_resolution.resolve_office_name(site, company, location) == expected


def test_rules_cover_every_supplied_workplace_except_ambiguous_gibraltar():
    supplied = {
        "Malta (ARRISE)", "Bulgaria (ARRISE)", "Latvia (ARRISE)", "Serbia (ARRISE Live)", "Serbia (ARRISE)",
        "Gibraltar (Head Office)", "Romania (ARRISE Live)", "Romania (ARRISE)", "UAE, Dubai (ARRISE)",
        "UAE, RAK (ARRISE Live)", "Canada (ARRISE Live)", "Colombia (ARRISE Live)", "India, Noida (ARRISE)",
        "India, Pune (ARRISE Live)", "Gibraltar (ARRISE)", "Isle of Man (ARRISE)", "Poland (ARRISE)", "UAE, RAK (ARRISE)",
    }
    routed = {rule.office_name for rule in office_resolution.WORKPLACE_RULES}

    assert routed == supplied - {"Gibraltar (Head Office)", "Gibraltar (ARRISE)"}
    assert {expected for *_, expected in UNAMBIGUOUS_MAPPINGS} == routed


def test_rule_table_has_no_overlapping_rules():
    # No (company, country, city, site) can satisfy two rules.
    keys = set()
    for rule in office_resolution.WORKPLACE_RULES:
        for site in rule.sites:
            key = (rule.company, rule.country, rule.city, site)
            assert key not in keys, key
            keys.add(key)

    for a in office_resolution.WORKPLACE_RULES:
        for b in office_resolution.WORKPLACE_RULES:
            if a is not b and (a.company, a.country) == (b.company, b.country) and a.sites & b.sites:
                assert a.city and b.city and a.city != b.city, (a, b)


@pytest.mark.parametrize("site, company, location", [
    ("Gibraltar ARRISE", "ARRISE", "Gibraltar, Gibraltar"),
    ("Gibraltar ARRISE", "ARRISE Live", "Gibraltar, Gibraltar"),
    ("Gibraltar – Elm", "ARRISE", "Gibraltar, Gibraltar"),
])
def test_gibraltar_is_never_guessed(site, company, location):
    # Head Office vs ARRISE is not distinguishable from Jobvite data.
    assert office_resolution.resolve_office_name(site, company, location) is None


# --- 10. ARRISE and ARRISE Live resolved separately --------------------------

@pytest.mark.parametrize("site, location, arrise, arrise_live", [
    ("Serbia Live Casino", "Serbia, Belgrade", "Serbia (ARRISE)", "Serbia (ARRISE Live)"),
    ("Romania Live Casino", "Romania, Bucharest", "Romania (ARRISE)", "Romania (ARRISE Live)"),
    ("RAK Live Casino", "United Arab Emirates, Ras Al-Khaimah", "UAE, RAK (ARRISE)", "UAE, RAK (ARRISE Live)"),
])
def test_arrise_and_arrise_live_resolve_separately(site, location, arrise, arrise_live):
    assert office_resolution.resolve_office_name(site, "ARRISE", location) == arrise
    assert office_resolution.resolve_office_name(site, "ARRISE Live", location) == arrise_live


# --- 11. UAE Dubai vs RAK ----------------------------------------------------

def test_uae_dubai_and_rak_resolve_separately():
    assert office_resolution.resolve_office_name("UAE", "ARRISE", "United Arab Emirates, Dubai") == "UAE, Dubai (ARRISE)"
    assert office_resolution.resolve_office_name("UAE", "ARRISE", "United Arab Emirates, Ras Al-Khaimah") == "UAE, RAK (ARRISE)"


def test_rak_site_with_dubai_location_is_unresolved():
    # Real contradiction in Jobvite (site says RAK, location says Dubai).
    assert office_resolution.resolve_office_name("RAK Live Casino", "ARRISE", "United Arab Emirates, Dubai") is None


def test_uae_dubai_arrise_live_has_no_workplace():
    assert office_resolution.resolve_office_name("UAE", "ARRISE Live", "United Arab Emirates, Dubai") is None


# --- 12. India Noida vs Pune -------------------------------------------------

def test_india_noida_and_pune_resolve_separately():
    assert office_resolution.resolve_office_name("India", "ARRISE", "India, Noida") == "India, Noida (ARRISE)"
    assert office_resolution.resolve_office_name("India", "ARRISE Live", "India, Pune") == "India, Pune (ARRISE Live)"


def test_india_city_company_cross_combinations_are_unresolved():
    # Real data has "India, Pune" requisitions under company ARRISE.
    assert office_resolution.resolve_office_name("India", "ARRISE", "India, Pune") is None
    assert office_resolution.resolve_office_name("India", "ARRISE Live", "India, Noida") is None


# --- 13. missing company -----------------------------------------------------

@pytest.mark.parametrize("company", [None, "", "   "])
def test_missing_company_is_unresolved(company):
    assert office_resolution.resolve_office_name("Serbia Live Casino", company, "Serbia, Belgrade") is None


def test_missing_site_or_location_is_unresolved():
    assert office_resolution.resolve_office_name(None, "ARRISE", "Serbia, Belgrade") is None
    assert office_resolution.resolve_office_name("Serbia", "ARRISE", None) is None
    assert office_resolution.resolve_office_name("Serbia", "ARRISE", "") is None


# --- 14. unsupported company/location combinations ----------------------------

@pytest.mark.parametrize("site, company, location", [
    ("Canada Live Casino", "ARRISE", "Canada, Toronto"),
    ("Colombia Live Casino", "ARRISE", "Colombia, Bogota"),
    ("Bulgaria Live Casino", "ARRISE Live", "Bulgaria, Sofia"),
    ("Malta", "ARRISE Live", "Malta, Sliema"),
    ("Brazil Live Casino", "ARRISE", "Brazil, Sao Paulo"),
    ("Gibraltar ARRISE", "Pragmatic Play", "Gibraltar, Gibraltar"),
    ("Global Consultant", "ARRISE", "Malta, Sliema"),
    ("Bulgaria Live Casino", "ARRISE", "Romania, Bucharest"),
    ("Cressida", "ARRISE", "Isle of Man, Douglas"),
])
def test_unsupported_combinations_are_unresolved(site, company, location):
    assert office_resolution.resolve_office_name(site, company, location) is None


def test_unsupported_combination_resolve_office_returns_none():
    assert office_resolution.resolve_office(_candidate("Canada Live Casino", "ARRISE", "Canada, Toronto"), {"offices": UAT_OFFICES}) is None


# --- 15. missing Benivo office id ---------------------------------------------

def test_mapped_workplace_missing_from_refdata_returns_none():
    # "Serbia (ARRISE Live)" is not in UAT refdata; the legacy
    # "Serbia (Live Casino)" office (same country) must never be used instead.
    candidate = _candidate("Serbia Live Casino", "ARRISE Live", "Serbia, Belgrade")
    assert office_resolution.resolve_office(candidate, {"offices": UAT_OFFICES}) is None


def test_refdata_office_without_id_returns_none():
    candidate = _candidate("Poland", "ARRISE", "Poland, Wroclaw")
    assert office_resolution.resolve_office(candidate, {"offices": [{"id": None, "officeName": "Poland (ARRISE)"}]}) is None
    assert office_resolution.resolve_office(candidate, {"offices": [{"officeName": "Poland (ARRISE)"}]}) is None


def test_resolve_office_returns_none_when_refdata_is_none():
    assert office_resolution.resolve_office(_candidate("Poland", "ARRISE", "Poland, Wroclaw"), None) is None


@pytest.mark.parametrize("site, company, location, expected_name, expected_id, expected_host_country", [
    ("RAK Live Casino", "ARRISE", "United Arab Emirates, Ras Al-Khaimah", "UAE, RAK (ARRISE)", "207a1742-7005-4692-b59f-981dd4745ee9", "UAE"),
    ("Poland", "ARRISE", "Poland, remote", "Poland (ARRISE)", "df91af38-8c98-494a-bede-b49092f1550c", "Poland"),
    ("Isle of Man", "ARRISE", "Isle of Man, Douglas", "Isle of Man (ARRISE)", "e7bf16af-31d5-490e-b42c-e937a46a9ed8", "Isle of Man"),
])
def test_resolve_office_retrieves_real_uat_id(site, company, location, expected_name, expected_id, expected_host_country):
    office = office_resolution.resolve_office(_candidate(site, company, location), {"offices": UAT_OFFICES})

    assert office == {"officeId": expected_id, "officeName": expected_name, "hostCountry": expected_host_country}


def test_resolve_office_uses_whatever_uuid_the_current_refdata_provides():
    candidate = _candidate("Colombia Live Casino", "ARRISE Live", "Colombia, Bogota")

    uat = office_resolution.resolve_office(candidate, {"offices": [{"id": "uat-uuid", "officeName": "Colombia (ARRISE Live)"}]})
    prod = office_resolution.resolve_office(candidate, {"offices": [{"id": "prod-uuid", "officeName": "Colombia (ARRISE Live)"}]})

    assert uat["officeId"] == "uat-uuid"
    assert prod["officeId"] == "prod-uuid"


def test_available_office_names_only_includes_offices_with_ids():
    refdata = {"offices": [{"id": "a", "officeName": "Poland (ARRISE)"}, {"id": "", "officeName": "X"}, {"officeName": "Y"}, "junk"]}
    assert office_resolution.available_office_names(refdata) == {"Poland (ARRISE)"}
    assert office_resolution.available_office_names(None) is None
    assert office_resolution.available_office_names({"offices": None}) is None


# --- 16. case-insensitive matching and whitespace normalization --------------

@pytest.mark.parametrize("site, company, location", [
    ("rak live casino", "arrise live", "united arab emirates, ras al-khaimah"),
    ("  RAK   Live   Casino ", "  ARRISE   LIVE ", "  United  Arab Emirates ,  Ras  Al-Khaimah  "),
    ("Rak Live Casino", "Arrise Live", "UNITED ARAB EMIRATES,RAS AL-KHAIMAH"),
])
def test_matching_is_case_insensitive_and_whitespace_normalized(site, company, location):
    assert office_resolution.resolve_office_name(site, company, location) == "UAE, RAK (ARRISE Live)"


# --- 18. no fallback to another company's workplace (exact company match) ----

@pytest.mark.parametrize("company", ["ARRISE Live Ltd", "ARRISELive", "Live", "ARRISE-Live", "Pragmatic Play"])
def test_company_requires_exact_normalized_match(company):
    assert office_resolution.resolve_office_name("Serbia Live Casino", company, "Serbia, Belgrade") is None


def test_arrise_live_only_location_never_falls_back_to_arrise_workplace():
    # Canada/Colombia only have ARRISE Live workplaces; Malta/Bulgaria only
    # ARRISE ones -- the other company never borrows them.
    assert office_resolution.resolve_office_name("Canada Live Casino", "ARRISE", "Canada, Toronto") is None
    assert office_resolution.resolve_office_name("Bulgaria Live Casino", "ARRISE Live", "Bulgaria, Sofia") is None


def test_resolve_office_never_infers_from_legacy_host_fields():
    candidate = {
        "workplace": "Poland",
        "job_company": "ARRISE",
        "location": "Poland, Wroclaw",
        "host_country": "Serbia",
        "host_city": "Belgrade",
        "home_country": "United States",
    }

    office = office_resolution.resolve_office(candidate, {"offices": UAT_OFFICES})

    assert office["officeName"] == "Poland (ARRISE)"
    assert office["hostCountry"] == "Poland"


# --- parse_job_location / resolve_host_country --------------------------------

@pytest.mark.parametrize("location, expected", [
    ("United Arab Emirates, Ras Al-Khaimah", ("United Arab Emirates", "Ras Al-Khaimah")),
    ("Poland, remote", ("Poland", "remote")),
    ("Serbia", ("Serbia", None)),
    ("  ", (None, None)),
    (None, (None, None)),
])
def test_parse_job_location(location, expected):
    assert office_resolution.parse_job_location(location) == expected


def test_every_routed_office_has_a_host_country():
    for rule in office_resolution.WORKPLACE_RULES:
        assert office_resolution.resolve_host_country(rule.office_name) is not None, rule.office_name


def test_resolve_host_country_returns_none_for_unmapped_or_none():
    assert office_resolution.resolve_host_country("Nonexistent Office (Global)") is None
    assert office_resolution.resolve_host_country(None) is None
