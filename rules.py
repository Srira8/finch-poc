"""
Pure rule functions — no network, no LLM, reads events.db only through
the sqlite3 connection passed in by the caller.
"""


def flag_is_safe(value):
    """True only when the flag is exactly the integer 0.
    NULL/None/'maybe'/'' all return False (fail closed)."""
    return value == 0


def eligible_guests(conn):
    """Return (eligible, excluded).

    Eligible contacts: account_stage == 'open_opportunity'
                       AND do_not_contact == 0 (strict)
                       AND is_competitor  == 0 (strict)
    NULL flags are excluded — unknown is not safe.
    Each excluded entry carries a plain-English reason string.
    """
    rows = conn.execute(
        "SELECT id, name, account_stage, do_not_contact, is_competitor FROM contacts"
    ).fetchall()

    eligible, excluded = [], []
    for row in rows:
        cid, name, stage, dnc, ic = row[0], row[1], row[2], row[3], row[4]
        reasons = []

        if stage != "open_opportunity":
            reasons.append(f"account stage is '{stage}', not open_opportunity")
        if not flag_is_safe(dnc):
            reasons.append(
                "do_not_contact is unknown (NULL)" if dnc is None
                else "do_not_contact is set"
            )
        if not flag_is_safe(ic):
            reasons.append(
                "competitor status is unknown (NULL)" if ic is None
                else "is a competitor"
            )

        if reasons:
            excluded.append({"id": cid, "name": name, "reason": "; ".join(reasons)})
        else:
            eligible.append({
                "id": cid, "name": name,
                "account_stage": stage, "do_not_contact": dnc, "is_competitor": ic,
            })

    return eligible, excluded


def venue_tier(venue, party=14, budget=120):
    """Return (tier, reason).

    tier is one of:
      'recommended'      — status open, capacity >= party, price <= budget, noise quiet
      'needs_confirmation' — known facts fit but status unknown or capacity/price NULL
      'rejected'         — closed, loud, over-capacity, or over-budget
    """
    status = venue.get("status") or "unknown"
    noise  = venue.get("noise")  or "unknown"
    cap    = venue.get("capacity_max")
    price  = venue.get("price_pp_max")
    label  = venue.get("name") or venue.get("slug") or "venue"

    # Hard rejections — at least one known fact disqualifies the venue
    if status == "closed":
        return ("rejected", f"{label} is closed")
    if noise == "loud":
        return ("rejected", f"{label} is loud")
    if cap is not None and cap < party:
        return ("rejected", f"capacity {cap} is below party size {party}")
    if price is not None and price > budget:
        return ("rejected", f"price ${price}pp exceeds budget ${budget}pp")

    # Collect anything we cannot yet confirm
    unknowns = []
    if status != "open":
        unknowns.append("status is unknown")
    if cap is None:
        unknowns.append("capacity is unknown")
    if price is None:
        unknowns.append("price is unknown")
    if noise != "quiet":
        unknowns.append("noise level is unknown")

    if unknowns:
        return ("needs_confirmation", "; ".join(unknowns))

    return ("recommended", f"open, seats {cap}, ${price}pp, quiet")


def validate_reply(text, allowed_venue_names, allowed_contact_names,
                   known_venues=None, known_contacts=None):
    """Return a list of violation strings.

    Scans text for any name from known_venues / known_contacts that does not
    appear in the corresponding allowed set.  Matching is case-insensitive
    substring search (names are multi-word phrases, so false positives are rare).

    known_venues   — complete universe of venue names from the DB
    known_contacts — complete universe of contact names from the DB
    """
    violations = []
    text_lower = text.lower()

    for name in sorted(known_venues or ()):
        if name.lower() in text_lower and name not in allowed_venue_names:
            violations.append(f"Unauthorized venue mentioned: {name!r}")

    for name in sorted(known_contacts or ()):
        if name.lower() in text_lower and name not in allowed_contact_names:
            violations.append(f"Unauthorized contact mentioned: {name!r}")

    return violations
