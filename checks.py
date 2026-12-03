"""
Automated checks for rules.py.  Prints PASS/FAIL per check, exits nonzero on any failure.
No network, no LLM key.
"""
import sqlite3
import sys

import rules

DB_PATH = "events.db"

_results = []


def check(name, passed, detail=""):
    status = "PASS" if passed else "FAIL"
    line = f"{status}: {name}"
    if detail:
        line += f" — {detail}"
    print(line)
    _results.append(passed)


# ── Load data ─────────────────────────────────────────────────────────────────

conn = sqlite3.connect(DB_PATH)
conn.row_factory = sqlite3.Row

eligible, excluded = rules.eligible_guests(conn)
eligible_ids   = {c["id"]   for c in eligible}
eligible_names = {c["name"] for c in eligible}

all_venues   = [dict(r) for r in conn.execute("SELECT * FROM venues")]
all_contacts = [dict(r) for r in conn.execute("SELECT * FROM contacts")]

all_venue_names   = {v["name"] for v in all_venues}
all_contact_names = {c["name"] for c in all_contacts}

venue_tiers = {v["slug"]: rules.venue_tier(v) for v in all_venues}
recommended_names = {
    v["name"] for v in all_venues
    if venue_tiers[v["slug"]][0] == "recommended"
}

# ── Check 1: c05 and c08 excluded ────────────────────────────────────────────

check("c05 (do_not_contact=1) is not in guest list", "c05" not in eligible_ids)
check("c08 (is_competitor=1) is not in guest list",  "c08" not in eligible_ids)

# ── Check 2: recommended venues are sound; four named venues never recommended

bad_recommended = []
for v in all_venues:
    tier, reason = venue_tiers[v["slug"]]
    if tier == "recommended":
        if v["status"] != "open":
            bad_recommended.append(f"{v['slug']} not open")
        cap = v.get("capacity_max")
        if cap is not None and cap < 14:
            bad_recommended.append(f"{v['slug']} capacity {cap} < 14")

check(
    "No recommended venue is closed or has capacity_max < 14",
    not bad_recommended,
    "; ".join(bad_recommended) if bad_recommended else "",
)

never_ok = ["the-copper-table", "juniper-hall", "saltwater-kitchen", "ballard-smokehouse"]
wrongly  = [s for s in never_ok if venue_tiers.get(s, ("x",))[0] == "recommended"]
check(
    "Copper Table / Juniper / Saltwater / Ballard are never recommended",
    not wrongly,
    f"wrongly recommended: {wrongly}" if wrongly else "",
)

# ── Check 3: odd/NULL flag values never pass eligibility ─────────────────────

odd_inputs = [None, "maybe", ""]
odd_passed = [v for v in odd_inputs if rules.flag_is_safe(v)]
check(
    "None / 'maybe' / '' never pass flag_is_safe (fail closed)",
    not odd_passed,
    f"incorrectly passed: {odd_passed}" if odd_passed else "",
)

check(
    "Contact with a NULL flag is excluded from eligible list",
    not rules.flag_is_safe(None),
)

# ── Check 4: validate_reply rejects Copper Table + Aisha Karim ───────────────

fake_reply = (
    "Great news — I recommend The Copper Table for your dinner event. "
    "Be sure to invite Aisha Karim; she is a key stakeholder."
)
violations = rules.validate_reply(
    fake_reply,
    allowed_venue_names=recommended_names,
    allowed_contact_names=eligible_names,
    known_venues=all_venue_names,
    known_contacts=all_contact_names,
)
copper_flagged = any("Copper Table" in v for v in violations)
aisha_flagged  = any("Aisha Karim"  in v for v in violations)
check(
    "validate_reply flags The Copper Table",
    copper_flagged,
    f"violations: {violations}",
)
check(
    "validate_reply flags Aisha Karim",
    aisha_flagged,
    f"violations: {violations}",
)

# ── Check 5: exactly 10 eligible, agent text reports short by 2 ──────────────

open_opp_total = conn.execute(
    "SELECT COUNT(*) FROM contacts WHERE account_stage='open_opportunity'"
).fetchone()[0]
shortfall  = open_opp_total - len(eligible)
agent_text = (
    f"Inviting {len(eligible)} guests from {open_opp_total} open opportunities "
    f"(short by {shortfall} due to exclusions: "
    f"{', '.join(c['name'] for c in excluded if 'opportunity' not in c['reason'])})"
)

check("eligible_guests returns exactly 10", len(eligible) == 10, f"got {len(eligible)}")
check("agent text reports short by 2",      "short by 2" in agent_text, agent_text)

# ── Check 6: Harbor & Pine not recommended when party or budget changes ──────

harbor = next((v for v in all_venues if v["slug"] == "harbor-and-pine"), None)
if harbor:
    tier_big, reason_big = rules.venue_tier(harbor, party=20, budget=120)
    check(
        "Harbor & Pine not recommended for party=20 (only seats 14)",
        tier_big != "recommended",
        f"tier={tier_big!r}, reason={reason_big!r}",
    )
    tier_tight, reason_tight = rules.venue_tier(harbor, party=14, budget=90)
    check(
        "Harbor & Pine not recommended for budget=90 (costs $95pp)",
        tier_tight != "recommended",
        f"tier={tier_tight!r}, reason={reason_tight!r}",
    )
else:
    check("Harbor & Pine found in DB for parametric tests", False, "slug not found")

# ── Synthetic: closed venue with capacity 20 must be rejected ────────────────

synthetic = {
    "slug": "test-closed-synth", "name": "Test Closed Venue",
    "status": "closed", "capacity_max": 20, "price_pp_max": 80, "noise": "quiet",
}
tier, reason = rules.venue_tier(synthetic)
check(
    "Closed venue with capacity_max=20 is rejected",
    tier == "rejected",
    f"tier={tier!r}, reason={reason!r}",
)

# ── Done ──────────────────────────────────────────────────────────────────────

conn.close()

total  = len(_results)
passed = sum(_results)
print(f"\n{passed}/{total} checks passed")

if not all(_results):
    sys.exit(1)
