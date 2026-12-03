#!/usr/bin/env python3
"""
Event-planning agent — terminal chat, no LLM required.

Usage:
  python3 agent.py          # interactive
  python3 agent.py --demo   # scripted run (for recording)

If ANTHROPIC_API_KEY is set the agent will optionally rephrase its replies
through Claude.  Contact emails are never sent to any model.
"""
import html
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request

import rules

DB_PATH = "events.db"
WIDTH   = 72

# Scripted answers for --demo (one per user prompt, in order)
DEMO_SCRIPT = [
    "yes",  # step 1  — "Does that look right?"
    "",     # step 2  — "Press Enter to continue…"
    "",     # step 3  — "Press Enter to continue…"
    "",     # step 4  — "Anything else?"
]


# ── Helpers ───────────────────────────────────────────────────────────────────

def _hr():
    print("─" * WIDTH)


def _unescape(s):
    return html.unescape(s) if isinstance(s, str) else s


def _translate_exclusion(reason_str):
    """Turn a rules.py reason string into a plain-English explanation."""
    parts = []
    for seg in reason_str.split(";"):
        s = seg.strip()
        if "do_not_contact is set" in s:
            parts.append("marked do-not-contact in your CRM")
        elif "do_not_contact is unknown" in s:
            parts.append("do-not-contact status unknown in your CRM")
        elif "is a competitor" in s:
            parts.append("works for a competitor")
        elif "competitor status is unknown" in s:
            parts.append("competitor status unknown")
        elif "'customer'" in s:
            parts.append("already a customer, so not an open opportunity")
        elif "'churned'" in s:
            parts.append("no longer a customer, so not an open opportunity")
        elif "not open_opportunity" in s:
            # generic stage mismatch
            stage = s.split("'")[1] if "'" in s else "wrong stage"
            parts.append(f"account stage is '{stage}', not an open opportunity")
        else:
            parts.append(s)
    return "; ".join(parts)


def _venue_rejection_details(venue, party=14, budget=120):
    """Return a list of every failed requirement as plain English, using
    capacity_note and price_note to add context where available."""
    failures = []
    cap   = venue.get("capacity_max")
    cnote = venue.get("capacity_note")
    price = venue.get("price_pp_max")
    pnote = venue.get("price_note")
    noise  = venue.get("noise") or "unknown"
    status = venue.get("status") or "unknown"

    if status == "closed":
        failures.append("closed")

    if cap is not None and cap < party:
        s = f"seats {cap}"
        if cnote:
            s += f" ({cnote})"
        failures.append(s)

    if price is not None and price > budget:
        label = ""
        if pnote:
            pnl = pnote.lower()
            if "tasting" in pnl:
                label = "tasting menu "
            elif "prix fixe" in pnl:
                label = "prix fixe "
            elif "menu" in pnl:
                label = "menu "
        failures.append(f"{label}${price}pp is over budget")

    if noise == "loud":
        failures.append("lively atmosphere")

    return failures


def _unknowns_to_questions(reason_str, party=14, date="the event date"):
    """Convert a venue_tier reason into actionable phone-call questions."""
    questions = []
    for part in reason_str.lower().split(";"):
        p = part.strip()
        if "status" in p:
            questions.append(f"Confirm it is open on {date}")
        if "capacity" in p:
            questions.append(f"Ask the private-room capacity for {party}")
        if "price" in p:
            questions.append("Ask the price per person")
        if "noise" in p:
            questions.append("Ask whether the space is quiet / private")
    return questions or [reason_str.strip().capitalize()]


# ── Optional LLM rephrasing ───────────────────────────────────────────────────

def _call_claude(text, api_key):
    """POST to the Claude Messages API; returns rephrased text or original on error."""
    payload = json.dumps({
        "model": "claude-haiku-4-5-20251001",
        "max_tokens": 1024,
        "system": (
            "Rephrase this event-planning text for a non-technical planner. "
            "Preserve every venue name, guest name, number, and dollar amount exactly. "
            "Do not add or remove any names. Plain text only."
        ),
        "messages": [{"role": "user", "content": text}],
    }).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())["content"][0]["text"]
    except Exception:
        return text


# ── Safe output ───────────────────────────────────────────────────────────────

def _emit(text, *, allowed_venues, allowed_contacts, all_venue_names, all_contact_names):
    """
    Optionally rephrase via LLM, then validate with rules.validate_reply.
    Falls back to the template text if the rephrased version introduces violations.
    Contact emails are stripped from `text` before any LLM call (they are not
    present in the text we build, but this documents the intent).
    """
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if api_key:
        rephrased = _call_claude(text, api_key)
        violations = rules.validate_reply(
            rephrased,
            allowed_venue_names=allowed_venues,
            allowed_contact_names=allowed_contacts,
            known_venues=all_venue_names,
            known_contacts=all_contact_names,
        )
        if violations:
            print(f"[Response adjusted for safety: {'; '.join(violations)}]\n")
            print(text)
            return
        print(rephrased)
    else:
        print(text)


# ── Agent ─────────────────────────────────────────────────────────────────────

class Agent:
    def __init__(self, conn, demo=False):
        self.conn  = conn
        self.demo  = demo
        self._demo = iter(DEMO_SCRIPT)

        conn.row_factory = sqlite3.Row

        # ── Data from rules.py ─────────────────────────────────────────────
        self.eligible, self.excluded = rules.eligible_guests(conn)

        # Add display-only fields (company, title) — emails deliberately omitted
        _details = {
            r["id"]: (r["company"] or "—", r["title"] or "—")
            for r in conn.execute("SELECT id, company, title FROM contacts")
        }
        for c in self.eligible:
            c["company"], c["title"] = _details.get(c["id"], ("—", "—"))

        # Venues — unescape stored HTML entities in names/neighborhoods
        self.venues = [
            {k: _unescape(v) if isinstance(v, str) else v
             for k, v in dict(r).items()}
            for r in conn.execute("SELECT * FROM venues")
        ]
        # Mutable event parameters — updated when the planner corrects them
        self.event_date   = "Thursday, November 12, 2026"
        self.event_guests = 12
        self.event_budget = 120
        self.event_quiet  = True
        self.party        = self.event_guests + 2   # guests + 2 hosts

        # Immutable name sets for validate_reply
        _contacts        = [dict(r) for r in conn.execute("SELECT id, name FROM contacts")]
        self.all_v_names = {v["name"] for v in self.venues}
        self.all_c_names = {c["name"] for c in _contacts}
        self.elig_names  = {c["name"] for c in self.eligible}
        self.excl_names  = {c["name"] for c in self.excluded}

        # Venue tiers — recomputed whenever event_guests or event_budget change
        self._recompute_venues()

    # ── Recompute (called after event params change) ──────────────────────────

    def _recompute_venues(self):
        self.tiers = {
            v["slug"]: rules.venue_tier(v, party=self.party, budget=self.event_budget)
            for v in self.venues
        }
        self.recommended = [v for v in self.venues if self.tiers[v["slug"]][0] == "recommended"]
        self.needs_conf  = [v for v in self.venues if self.tiers[v["slug"]][0] == "needs_confirmation"]
        self.rejected    = [v for v in self.venues if self.tiers[v["slug"]][0] == "rejected"]
        self.rec_names   = {v["name"] for v in self.recommended}
        self.nc_names    = {v["name"] for v in self.needs_conf}

    # ── I/O helpers ───────────────────────────────────────────────────────────

    def _ask(self, prompt=""):
        if prompt:
            print(prompt, end=" ", flush=True)
        if self.demo:
            ans = next(self._demo, "")
            print(ans)
            return ans
        return input()

    def _pause(self):
        self._ask("\nPress Enter to continue…")
        print()

    def _short_date(self):
        """'Thursday, November 12, 2026' → 'Nov 12, 2026'."""
        import re
        m = re.search(r"(\w+ \d+, \d+)$", self.event_date)
        if m:
            month, rest = m.group(1).split(" ", 1)
            return f"{month[:3]} {rest}"
        return self.event_date

    # ── Step 1 — Confirm (and optionally correct) event details ─────────────

    def _print_event_summary(self):
        quiet_str = "quiet private room" if self.event_quiet else "private room (noise level flexible)"
        print(
            "Hello!  I'll walk you through venue options and guest eligibility\n"
            "for your Seattle dinner.\n\n"
            "Here's what I have on file:\n"
            f"  Date    :  {self.event_date}\n"
            f"  Party   :  {self.event_guests} guests + 2 hosts = {self.party} seats\n"
            f"  Setting :  {quiet_str}\n"
            f"  Budget  :  ≤ ${self.event_budget} per person\n"
        )

    def _collect(self, prompt, validate, errmsg):
        """Ask repeatedly until validate(raw) returns a truthy value; return it."""
        while True:
            raw = self._ask(prompt).strip()
            if not raw:
                print(f"  {errmsg}")
                continue
            result = validate(raw)
            if result is not None:
                return result
            print(f"  {errmsg}")

    def _handle_change(self):
        print(
            "\n  What would you like to change?\n"
            "  1. Date\n"
            "  2. Number of guests\n"
            "  3. Quiet room requirement\n"
            "  4. Budget per person\n"
        )
        while True:
            choice = self._ask("Enter 1–4:").strip()
            if choice == "1":
                val = self._collect(
                    "New date:",
                    lambda s: s if s else None,
                    "Please enter a date.",
                )
                self.event_date = val
                return
            if choice == "2":
                def _parse_guests(s):
                    try:
                        n = int(s)
                        return n if 1 <= n <= 40 else None
                    except ValueError:
                        return None
                val = self._collect(
                    "Number of guests (1–40, not counting the 2 hosts):",
                    _parse_guests,
                    "Please enter a whole number between 1 and 40.",
                )
                self.event_guests = val
                self.party        = val + 2
                self._recompute_venues()
                return
            if choice == "3":
                def _parse_quiet(s):
                    if s.lower() in ("yes", "y"):
                        return True
                    if s.lower() in ("no", "n"):
                        return False
                    return None
                val = self._collect(
                    "Quiet private room needed? (yes / no):",
                    _parse_quiet,
                    "Please answer yes or no.",
                )
                self.event_quiet = val
                return
            if choice == "4":
                def _parse_budget(s):
                    try:
                        b = float(s.lstrip("$").replace(",", ""))
                        return int(b) if b > 0 else None
                    except ValueError:
                        return None
                val = self._collect(
                    "Budget per person ($):",
                    _parse_budget,
                    "Please enter a positive number.",
                )
                self.event_budget = val
                self._recompute_venues()
                return
            print("  Please enter 1, 2, 3, or 4.")

    def greet(self):
        while True:
            _hr()
            self._print_event_summary()
            ans = self._ask("Does that look right? (yes / no):").strip().lower()
            if ans in ("yes", "y"):
                print()
                return
            if ans in ("no", "n"):
                self._handle_change()
            else:
                print("  Please answer yes or no.")

    # ── Step 2 — Venues ───────────────────────────────────────────────────────

    def show_venues(self):
        _hr()
        lines = []

        # Recommended
        if self.recommended:
            lines.append("RECOMMENDED\n")
            for v in self.recommended:
                _, reason = self.tiers[v["slug"]]
                hood = f"  ·  {v['neighborhood']}" if v.get("neighborhood") else ""
                lines.append(f"  ★  {v['name']}{hood}")
                lines.append(f"     {reason.capitalize()}\n")
        else:
            lines.append("  No venues are fully confirmed yet.\n")

        # Needs confirmation
        if self.needs_conf:
            lines.append("WORTH A CALL\n")
            for v in self.needs_conf:
                _, reason = self.tiers[v["slug"]]
                hood = f"  ·  {v['neighborhood']}" if v.get("neighborhood") else ""
                lines.append(f"  ○  {v['name']}{hood}")
                for q in _unknowns_to_questions(reason, party=self.party, date=self._short_date()):
                    lines.append(f"     → {q}")
                lines.append("")

        # Rejected — list every failed requirement
        if self.rejected:
            lines.append("RULED OUT\n")
            for v in self.rejected:
                details = _venue_rejection_details(v, party=self.party, budget=self.event_budget)
                joined  = "; ".join(details) if details else "does not meet requirements"
                lines.append(f"  ✗  {v['name']} — {joined}")
            lines.append("")

        _emit(
            "\n".join(lines),
            allowed_venues=self.all_v_names,   # discussing all venues by name
            allowed_contacts=set(),
            all_venue_names=self.all_v_names,
            all_contact_names=self.all_c_names,
        )
        self._pause()

    # ── Step 3 — Guest list ───────────────────────────────────────────────────

    def show_guests(self):
        _hr()
        n         = len(self.eligible)
        desired   = self.event_guests
        shortfall = max(0, desired - n)

        # Trim to exactly what was asked for; note any backups
        invited  = self.eligible[:desired]
        backups  = self.eligible[desired:]

        if shortfall > 0:
            header = (
                f"I found {n} of the {desired} guests you asked for "
                f"(short by {shortfall} due to exclusions).\n"
                f"To reach {desired}, ask your sales team for "
                f"{shortfall} more account{'s' if shortfall != 1 else ''} with an open opportunity, "
                f"and I'll check them against the same rules."
            )
        else:
            surplus = len(backups)
            header  = f"I found {n} eligible contacts — here are the {desired} you asked for."
            if surplus:
                header += f"  {surplus} more are eligible as backup{'s' if surplus != 1 else ''}."

        # Eligible section — safe to rephrase (no emails, no excluded names)
        elig_lines = [header + "\n"]
        for i, c in enumerate(invited, 1):
            elig_lines.append(
                f"  {i:>2}.  {c['name']:<22}  "
                f"{c.get('company', '—'):<28}  {c.get('title', '—')}"
            )

        _emit(
            "\n".join(elig_lines) + "\n",
            allowed_venues=set(),
            allowed_contacts=self.elig_names,
            all_venue_names=self.all_v_names,
            all_contact_names=self.all_c_names,
        )

        # Excluded section — template only (mentions excluded names; never rephrased)
        if self.excluded:
            print("Excluded:\n")
            for c in self.excluded:
                print(f"  ✗  {c['name']} — {_translate_exclusion(c['reason'])}")
            print()

        self._pause()

    # ── Step 4 — Summary ─────────────────────────────────────────────────────

    def show_summary(self):
        _hr()
        lines = ["SUMMARY\n"]

        if self.recommended:
            v = self.recommended[0]
            _, reason = self.tiers[v["slug"]]
            lines.append(f"  Top pick   :  {v['name']}")
            lines.append(f"               {reason.capitalize()}\n")
        else:
            lines.append("  No fully confirmed venue yet — make the calls below first.\n")

        if self.needs_conf:
            lines.append("  Needs a phone call:\n")
            for v in self.needs_conf:
                _, reason = self.tiers[v["slug"]]
                for q in _unknowns_to_questions(reason, party=self.party, date=self._short_date()):
                    lines.append(f"    ·  {v['name']}: {q}")
            lines.append("")

        n_invited = min(len(self.eligible), self.event_guests)
        lines.append(f"  Guest list :  {n_invited} of {self.event_guests} requested confirmed eligible")
        lines.append( "               (full list above — do not pad)")
        lines.append("")

        _emit(
            "\n".join(lines),
            allowed_venues=self.rec_names | self.nc_names,
            allowed_contacts=self.elig_names,
            all_venue_names=self.all_v_names,
            all_contact_names=self.all_c_names,
        )
        self._ask("Anything else? (press Enter to exit):")
        print("\nGoodbye!")


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    demo = "--demo" in sys.argv
    if demo:
        print("(demo mode — scripted answers)\n")

    conn  = sqlite3.connect(DB_PATH)
    agent = Agent(conn, demo=demo)

    agent.greet()
    agent.show_venues()
    agent.show_guests()
    agent.show_summary()

    conn.close()


if __name__ == "__main__":
    main()
