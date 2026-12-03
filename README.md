Run: bash run_all.sh   (mock server must be running), then: python3 agent.py

# Section A: Written analysis

Two ingestion scripts pull both sources into a local SQLite file, events.db. The CRM script follows next_cursor across all 3 pages and retries failures with backoff, honoring Retry-After. It loads into a staging table and swaps only after every page succeeds, so a failed pull never leaves partial data. It dedupes by id and email (17 rows became 15 contacts). The venue script reads the visible text of each page, whether it uses a list, a table or prose, and extracts capacity, price, noise and status. It merged Harbor & Pine's two listings by normalized name and neighborhood (SLU = South Lake Union).

Rules are enforced in code (rules.py), not by a model: no do-not-contact, no competitors, guests must have an open opportunity, and a venue must be confirmed open, seat the party, cost $120 or less and be quiet. Unknown flags, statuses and capacities fail closed. The agent uses fixed templates, and validate_reply blocks any reply naming a venue or contact the rules did not allow.

When data falls short, the agent says so: only 10 of 12 guests are eligible, who was excluded and why, and to ask sales for two more accounts. Only Harbor & Pine is confirmed open, so Lumen and Saltwater appear as "worth a call" with the exact question to ask.

Contact data stays in local SQLite and is never sent to a model; emails are never printed. Cut: LLM phrasing, a UI, date-specific availability.

# Section B1: Builder handoff (for Maya)

Run: bash run_all.sh (with the mock server running). It loads the data and runs 13 checks. It should end with "13/13 checks passed". Then python3 agent.py shows the conversation (add --demo for a scripted run).

Safe to change: the wording and layout in agent.py. Date, guest count, quiet room and budget can be changed inside the chat; the defaults live at the top of agent.py.

Do not change without an engineer: rules.py, flag handling and status parsing in the ingest files, and what checks.py expects. Never edit a check to make it pass.

If a check fails, your change could let the agent invite someone it must not (do-not-contact, a competitor, a non-opportunity) or recommend a venue that is closed, too small, too loud or too expensive. Undo the change and ask an engineer. After any change, run bash run_all.sh again.

# Section B2: Plausible but wrong results

A coding assistant could write a venue parser that reads "when we open the adjoining lounge" as the venue's status being open. Harbor & Pine is the only venue with a real Status field. The wrong output would show a second venue as "open" and could recommend a venue nobody confirmed. A similar risk is Juniper Hall's capacity: it seats 12, or 16 with the lounge, and a parser could take 16.

I would catch this by reading the parsed venue table against the raw pages: only Harbor & Pine may be open, Juniper must be 12, and Saltwater must be blank. The checks also confirm that closed, small, loud or unconfirmed venues are never "recommended". For the agent, validate_reply rejects any reply naming a venue or contact outside the allowed set.

# Section C: AI usage log

1. CRM ingest. I asked the AI for a stdlib-only ingest with pagination, retries and a staging swap. Its first draft turned unknown do_not_contact/is_competitor values into False, kept only do_not_contact when merging duplicates, and crashed on a row with no id. I sent it back with a fix list: fail closed to unknown, OR both flags together, quarantine bad rows. I kept the structure and rewrote those behaviors.

2. Venue parser. The AI's parser matched the word "open" anywhere on the page, so Juniper Hall's "when we open the adjoining lounge" became status open, and the Harbor & Pine merge did not fire (merged=0). I found both by running it and reading the table. I had status come only from a Status field and fixed name normalization until merged=1.

3. AI summaries. Twice the AI said all fixes were in place. Running the code showed some were still missing (the neighborhood read, Juniper's price). I treated each summary as a claim and checked the real output before accepting.

4. Agent edge cases. I tested a non-default input (7 guests) and found the agent said "10 of the 7 guests you asked for" and had hardcoded 14s in the text. I had the AI show only the requested number, mention backups, use the live party size, and added checks that party=20 and budget=90 reject Harbor & Pine.
