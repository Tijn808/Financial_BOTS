"""
Full award detail from USASpending's per-award endpoint.

The search endpoint returns roughly a dozen fields per award. The detail
endpoint returns about 125, and several of them say things the search results
cannot:

  number_of_offers_received   How many companies actually bid. SIGA's $626M
                              smallpox contract drew exactly one offer — that is
                              a competitive moat, and it is invisible in search.
  type_of_contract_pricing    Firm-fixed-price carries margin certainty;
                              cost-plus does not.
  base_and_all_options        The full ceiling including unexercised options,
  base_exercised_options      versus what has actually been exercised.
  place_of_performance        Where the work happens, which is often nowhere
                              near the recipient's headquarters.
  parent_recipient_name       The corporate parent, which resolves subsidiary
                              awards that the recipient name alone cannot.

One HTTP GET per award, made only for awards that already cleared the score
gate, so a handful per cycle at most. Every failure returns an empty dict:
detail is enrichment, and an alert must never fail to post because of it.
"""

import requests

_URL = "https://api.usaspending.gov/api/v2/awards/{}/"
_TIMEOUT = 25

# Codes USASpending uses for competition extent. Anything other than full and
# open competition means the government had limited or no choice of supplier.
_LIMITED_COMPETITION = {"B", "C", "D", "E", "F", "G"}


def _dig(d: dict, *path, default=None):
    cur = d
    for k in path:
        if not isinstance(cur, dict) or k not in cur:
            return default
        cur = cur[k]
    return cur if cur not in ("", []) else default


def fetch(generated_internal_id: str | None) -> dict:
    """Fetch and flatten the award detail. Empty dict on any failure."""
    if not generated_internal_id:
        return {}
    try:
        r = requests.get(_URL.format(generated_internal_id), timeout=_TIMEOUT)
        if r.status_code != 200:
            return {}
        j = r.json()
    except Exception:
        return {}

    c = j.get("latest_transaction_contract_data") or {}

    return {
        "date_signed":        j.get("date_signed"),
        "type_description":   j.get("type_description"),
        "total_obligation":   j.get("total_obligation"),
        "total_outlay":       j.get("total_outlay"),
        "base_exercised":     j.get("base_exercised_options"),
        "base_and_options":   j.get("base_and_all_options"),
        "subaward_count":     j.get("subaward_count"),

        # Competition — the part search cannot show at all.
        "offers_received":    c.get("number_of_offers_received"),
        "extent_competed":    c.get("extent_competed"),
        "extent_competed_desc": c.get("extent_competed_description"),
        "set_aside":          c.get("type_set_aside_description"),
        "pricing":            c.get("type_of_contract_pricing_description"),
        "solicitation_proc":  c.get("solicitation_procedures_description"),
        "major_program":      c.get("major_program"),
        "multi_year":         c.get("multi_year_contract_description"),

        "pop_start":          _dig(j, "period_of_performance", "start_date"),
        "pop_end":            _dig(j, "period_of_performance", "end_date"),
        "pop_potential_end":  _dig(j, "period_of_performance", "potential_end_date"),
        "last_modified":      _dig(j, "period_of_performance", "last_modified_date"),

        "recipient_name":     _dig(j, "recipient", "recipient_name"),
        "parent_name":        _dig(j, "recipient", "parent_recipient_name"),
        "uei":                _dig(j, "recipient", "recipient_uei"),
        "recipient_state":    _dig(j, "recipient", "location", "state_code"),
        "recipient_city":     _dig(j, "recipient", "location", "city_name"),

        "pop_city":           _dig(j, "place_of_performance", "city_name"),
        "pop_state":          _dig(j, "place_of_performance", "state_code"),
        "pop_country":        _dig(j, "place_of_performance", "country_name"),

        "awarding_office":    _dig(j, "awarding_agency", "office_agency_name"),
        "funding_office":     _dig(j, "funding_agency", "office_agency_name"),
        "awarding_sub":       _dig(j, "awarding_agency", "subtier_agency", "name"),
        "funding_sub":        _dig(j, "funding_agency", "subtier_agency", "name"),

        "psc_top":            _dig(j, "psc_hierarchy", "toptier_code", "description"),
        "psc_mid":            _dig(j, "psc_hierarchy", "midtier_code", "description"),
        "psc_base":           _dig(j, "psc_hierarchy", "base_code", "description"),
        "naics_top":          _dig(j, "naics_hierarchy", "toptier_code", "description"),
        "naics_base":         _dig(j, "naics_hierarchy", "base_code", "description"),
    }


def is_sole_source(detail: dict) -> bool:
    """
    Was the recipient effectively the only viable supplier?

    Either the competition extent says so outright, or the contract was
    advertised and drew a single bid. The second case matters: an award can be
    recorded as "full and open competition" and still receive exactly one offer,
    which tells you the same thing about the company's position.
    """
    if (detail.get("extent_competed") or "") in _LIMITED_COMPETITION:
        return True
    offers = detail.get("offers_received")
    try:
        return offers is not None and int(offers) <= 1
    except (TypeError, ValueError):
        return False


def unexercised_ratio(detail: dict) -> float | None:
    """Share of the ceiling not yet exercised, or None if unknown."""
    total = detail.get("base_and_options")
    used  = detail.get("base_exercised")
    try:
        if total and used is not None and float(total) > 0:
            return max(0.0, 1.0 - (float(used) / float(total)))
    except (TypeError, ValueError):
        pass
    return None
