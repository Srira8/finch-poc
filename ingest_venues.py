import html
import html.parser
import re
import sqlite3
import sys
import urllib.error
import urllib.request
from urllib.parse import urljoin

BASE_URL = "http://localhost:8787"
LISTING_URL = f"{BASE_URL}/venues?city=seattle"
DB_PATH = "events.db"
REQUEST_TIMEOUT = 30

NEIGHBORHOOD_ALIASES = {"slu": "south lake union"}


def warn(slug, field, msg):
    print(f"  WARN [{slug}] {field}: {msg}", file=sys.stderr)


def fetch(url):
    try:
        with urllib.request.urlopen(url, timeout=REQUEST_TIMEOUT) as resp:
            raw = resp.read()
        return raw.decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"Fetch failed {url}: {e}") from e


# ── HTML parsers ──────────────────────────────────────────────────────────────

class SlugLinkParser(html.parser.HTMLParser):
    _SLUG_RE = re.compile(r"^/venues/([^/?#]+)$")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.slugs = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            href = dict(attrs).get("href", "")
            m = self._SLUG_RE.match(href)
            if m:
                self.slugs.append(m.group(1))


class MainContentParser(html.parser.HTMLParser):
    _BLOCK = frozenset({
        "p", "div", "h1", "h2", "h3", "h4", "h5", "h6",
        "li", "dt", "dd", "tr", "th", "td", "br", "hr",
        "section", "article", "header", "footer", "main", "nav",
    })
    _SKIP = frozenset({"script", "style", "noscript"})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._in_main = False
        self._skip = 0
        self._parts = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in self._SKIP:
            self._skip += 1
            return
        if t == "main":
            self._in_main = True
        if self._in_main and self._skip == 0 and t in self._BLOCK:
            self._parts.append("\n")

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in self._SKIP:
            self._skip = max(0, self._skip - 1)
            return
        if t == "main":
            self._in_main = False
            return
        if self._in_main and self._skip == 0 and t in self._BLOCK:
            self._parts.append("\n")

    def handle_data(self, data):
        if self._in_main and self._skip == 0:
            self._parts.append(data)

    def get_text(self):
        lines = []
        for line in "".join(self._parts).split("\n"):
            s = re.sub(r"[ \t]+", " ", line).strip()
            if s:
                lines.append(s)
        return "\n".join(lines)


def extract_h1(html_str):
    m = re.search(r"<h1[^>]*>(.*?)</h1>", html_str, re.IGNORECASE | re.DOTALL)
    if m:
        return re.sub(r"<[^>]+>", "", m.group(1)).strip() or None
    return None


def extract_hood_tag(html_str):
    """Read <p class="hood"> (or any element with class containing 'hood') directly."""
    m = re.search(
        r'<[^>]+\bclass=["\'][^"\']*\bhood\b[^"\']*["\'][^>]*>(.*?)</\w+>',
        html_str, re.IGNORECASE | re.DOTALL,
    )
    if m:
        raw = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        return normalize_neighborhood(raw) if raw else None
    return None


# ── Field lookup helpers ──────────────────────────────────────────────────────

def find_field(text, *keys):
    """Find 'Key: value' (same-line) or 'Key\\nValue' (dl/table) in extracted text."""
    for key in keys:
        pat = re.escape(key)
        m = re.search(rf"(?:^|\n){pat}\s*[:\-]\s*(.+?)(?:\n|$)", text, re.IGNORECASE)
        if m:
            return m.group(1).strip()
        m = re.search(rf"(?:^|\n){pat}\s*\n([^\n]+)", text, re.IGNORECASE)
        if m:
            return m.group(1).strip()
    return None


def normalize_neighborhood(raw):
    if not raw:
        return None
    n = raw.strip().lower()
    return NEIGHBORHOOD_ALIASES.get(n, n)


def normalize_name(name):
    if not name:
        return ""
    name = html.unescape(name)
    name = name.replace("&", " and ")
    name = re.sub(r"[^a-z0-9\s]", "", name.lower())
    return re.sub(r"\s+", " ", name).strip()


# ── Field parsers ─────────────────────────────────────────────────────────────

def parse_capacity(text, slug):
    """Returns (capacity_min, capacity_max, capacity_note)."""
    t = text.strip().lower()

    if re.search(r"\bcall\s+us\b", t):
        return None, None, None

    # Conditional: "N, or M when <condition>"
    m = re.search(r"(\d+)[,;]\s+or\s+(\d+)\s+when\b([^.]*)", t)
    if m:
        note = f"{m.group(2).strip()} when {m.group(3).strip()}".strip()
        return None, int(m.group(1)), note or None

    # Range with en-dash or hyphen: "10–12" / "10-12"
    m = re.search(r"(\d+)\s*[–\-]\s*(\d+)", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        return min(a, b), max(a, b), None

    # Keyword + number
    m = re.search(
        r"(?:seats?\s+|holds?\s+|fits?\s+|accommodates?\s+|room\s+(?:for\s+)?|up\s+to\s+)(\d+)"
        r"|(\d+)\s+(?:guests?|people|persons?|seats?)",
        t,
    )
    if m:
        return None, int(m.group(1) or m.group(2)), None

    # Single bare number as last resort
    nums = re.findall(r"\b(\d+)\b", t)
    if len(nums) == 1:
        return None, int(nums[0]), None
    if nums:
        warn(slug, "capacity", f"ambiguous numbers in {text!r}")
    else:
        warn(slug, "capacity", f"unparseable: {text!r}")
    return None, None, None


_PRICE_RE = re.compile(
    r"\$(\d+(?:\.\d+)?)\s*(?:per\s+(?:person|guest)|/pp\b|pp\b|prix\s+fixe\b"
    r"|tasting(?:\s+menu)?\b|(?<!\w)menu\b)",
    re.IGNORECASE,
)


def parse_price(text, slug):
    """Returns (price_pp_max, price_note). 'from $X' is never a price. Always keeps full note."""
    prices = []
    for m in _PRICE_RE.finditer(text):
        pre = text[max(0, m.start() - 15): m.start()].lower()
        if "from" not in pre:
            prices.append(float(m.group(1)))

    # Bare $N fallback: no per-person suffix needed; still exclude "from $X"
    if not prices:
        for m in re.finditer(r"\$(\d+(?:\.\d+)?)", text):
            pre = text[max(0, m.start() - 15): m.start()].lower()
            if "from" not in pre:
                prices.append(float(m.group(1)))

    if not prices:
        return None, text.strip() or None
    return int(max(prices)), text.strip() or None


_PRICE_LINE_RE = re.compile(
    r"(?:per\s+(?:person|guest)|/pp\b|\bpp\b|prix\s+fixe|tasting|(?<!\w)menu\b|price|pricing)",
    re.IGNORECASE,
)


def parse_noise(text):
    t = text.lower()
    if re.search(r"\b(quiet|hushed|intimate)\b", t):
        return "quiet"
    if re.search(r"\b(loud|lively|buzzy)\b|live\s+music", t):
        return "loud"
    return "unknown"


def parse_status(text):
    """Only look at the Status dt/dd or table row. Missing field → 'unknown'."""
    status_raw = find_field(text, "status")
    if not status_raw:
        return "unknown"
    t = status_raw.lower()
    if re.search(r"\b(temporarily\s+closed|closed)\b", t):
        return "closed"
    if re.search(r"\bopen\b", t):
        return "open"
    return "unknown"


# ── Venue page ────────────────────────────────────────────────────────────────

def parse_venue(slug, html_str):
    mcp = MainContentParser()
    mcp.feed(html_str)
    text = mcp.get_text()
    if not text:
        text = re.sub(r"[ \t]+", " ", re.sub(r"<[^>]+>", " ", html_str)).strip()
        warn(slug, "raw_text", "no <main> element; fell back to full page text")

    # Name: prefer <h1>, fall back to first text line
    name = extract_h1(html_str)
    if not name:
        name = text.split("\n")[0] if text else None
    if not name:
        warn(slug, "name", "not found")

    # Neighborhood: <p class="hood"> first, then structured field
    neighborhood = extract_hood_tag(html_str)
    if not neighborhood:
        raw_hood = find_field(text, "neighborhood", "neighbourhood", "location", "area", "district")
        if raw_hood:
            raw_hood = re.split(r"[,.\n]", raw_hood)[0].strip()
        neighborhood = normalize_neighborhood(raw_hood)
    if not neighborhood:
        warn(slug, "neighborhood", "not found")

    # Capacity
    cap_raw = find_field(text, "capacity", "group size", "seats", "private dining", "private room")
    capacity_min = capacity_max = capacity_note = None
    if cap_raw:
        capacity_min, capacity_max, capacity_note = parse_capacity(cap_raw, slug)
    if capacity_max is None:
        m = re.search(
            r"(?:seats?\s+|holds?\s+|fits?\s+|accommodates?\s+|room\s+(?:for\s+)?|up\s+to\s+)\d+"
            r"|\d+\s+(?:guests?|people|persons?|seats?)",
            text, re.IGNORECASE,
        )
        if m:
            # Pass the whole sentence so conditional patterns ("N, or M when ...") are captured
            sent_start = text.rfind("\n", 0, m.start())
            sent_start = sent_start + 1 if sent_start != -1 else 0
            sent_end_nl = text.find("\n", m.end())
            sent_end = sent_end_nl if sent_end_nl != -1 else len(text)
            sentence = text[sent_start:sent_end].strip()
            capacity_min, capacity_max, capacity_note = parse_capacity(sentence, slug)
        if capacity_max is None and not cap_raw:
            warn(slug, "capacity", "not found in page")

    # Price
    price_raw = find_field(text, "price", "pricing", "cost", "per person", "per guest", "prix fixe")
    price_pp_max = price_note = None
    if price_raw:
        price_pp_max, price_note = parse_price(price_raw, slug)
    if price_pp_max is None:
        for line in text.split("\n"):
            if re.search(r"\$\d+", line) and _PRICE_LINE_RE.search(line):
                pp, pn = parse_price(line.strip(), slug)
                if pp is not None:
                    price_pp_max, price_note = pp, pn
                    break
        if price_pp_max is None and not price_raw:
            warn(slug, "price", "not found in page")

    return {
        "slug": slug,
        "name": name,
        "neighborhood": neighborhood,
        "capacity_min": capacity_min,
        "capacity_max": capacity_max,
        "capacity_note": capacity_note,
        "price_pp_max": price_pp_max,
        "price_note": price_note,
        "noise": parse_noise(text),
        "status": parse_status(text),
        "raw_text": text,
    }


# ── Dedup / merge ─────────────────────────────────────────────────────────────

def merge_venues(a, b):
    out = dict(a)
    for key in ("name", "neighborhood", "capacity_min", "capacity_max", "price_pp_max"):
        if out.get(key) is None and b.get(key) is not None:
            out[key] = b[key]
    for key in ("capacity_note", "price_note"):
        av, bv = out.get(key), b.get(key)
        if av is None:
            out[key] = bv
        elif bv and len(bv) > len(av):
            out[key] = bv
    # Status: closed wins over everything
    if a.get("status") == "closed" or b.get("status") == "closed":
        out["status"] = "closed"
    elif a.get("status") == "unknown" and b.get("status") != "unknown":
        out["status"] = b["status"]
    # Noise: conflict between two known values → unknown
    an, bn = a.get("noise", "unknown"), b.get("noise", "unknown")
    if an == bn:
        out["noise"] = an
    elif an == "unknown":
        out["noise"] = bn
    elif bn == "unknown":
        out["noise"] = an
    else:
        out["noise"] = "unknown"
    out["raw_text"] = "\n---\n".join(filter(None, [out.get("raw_text"), b.get("raw_text")]))
    return out


def venue_key(v):
    return (normalize_name(v.get("name") or ""), normalize_neighborhood(v.get("neighborhood") or "") or "")


def dedupe_venues(venues):
    """Dedupe by (name, neighborhood). No-neighborhood entries merge into named-neighborhood
    entries when normalized names match. Prints each merge."""
    by_key = {}
    dupes = 0

    for v in venues:
        k = venue_key(v)
        if k in by_key:
            print(f"  MERGE [{v['slug']}] into [{by_key[k]['slug']}] (same name+neighborhood: {k[0]!r}, {k[1]!r})")
            by_key[k] = merge_venues(by_key[k], v)
            dupes += 1
        else:
            by_key[k] = v

    # Second pass: merge (name, "") into (name, hood) when names match
    by_name = {}
    for k in list(by_key):
        by_name.setdefault(k[0], []).append(k)

    for norm_name, keys in by_name.items():
        empty_keys = [k for k in keys if k[1] == ""]
        named_keys = [k for k in keys if k[1] != ""]
        if empty_keys and named_keys:
            target_key = named_keys[0]
            for ek in empty_keys:
                ev = by_key.pop(ek)
                print(f"  MERGE [{ev['slug']}] (no neighborhood) into [{by_key[target_key]['slug']}] ({target_key[1]!r})")
                by_key[target_key] = merge_venues(by_key[target_key], ev)
                dupes += 1

    return list(by_key.values()), dupes


# ── Main ──────────────────────────────────────────────────────────────────────

def ingest():
    print(f"Fetching listing: {LISTING_URL}")
    listing_html = fetch(LISTING_URL)

    lp = SlugLinkParser()
    lp.feed(listing_html)
    slugs = list(dict.fromkeys(lp.slugs))

    if not slugs:
        print("No /venues/<slug> links found.")
        return

    print(f"Found {len(slugs)} venue links.")
    venues = []
    for slug in slugs:
        url = urljoin(BASE_URL, f"/venues/{slug}")
        print(f"  {url}")
        venues.append(parse_venue(slug, fetch(url)))  # fetch raises → aborts before any DB write

    final, dupes = dedupe_venues(venues)

    con = sqlite3.connect(DB_PATH)
    try:
        with con:
            con.execute("DROP TABLE IF EXISTS venues_staging")
            con.execute("""
                CREATE TABLE venues_staging (
                    slug          TEXT PRIMARY KEY,
                    name          TEXT,
                    neighborhood  TEXT,
                    capacity_min  INTEGER,
                    capacity_max  INTEGER,
                    capacity_note TEXT,
                    price_pp_max  INTEGER,
                    price_note    TEXT,
                    noise   TEXT CHECK(noise   IN ('quiet','loud','unknown')),
                    status  TEXT CHECK(status  IN ('open','closed','unknown')),
                    raw_text TEXT
                )
            """)
            con.executemany(
                """INSERT INTO venues_staging
                   (slug, name, neighborhood, capacity_min, capacity_max, capacity_note,
                    price_pp_max, price_note, noise, status, raw_text)
                   VALUES (:slug, :name, :neighborhood, :capacity_min, :capacity_max,
                           :capacity_note, :price_pp_max, :price_note, :noise, :status, :raw_text)""",
                final,
            )
            con.execute("DROP TABLE IF EXISTS venues")
            con.execute("ALTER TABLE venues_staging RENAME TO venues")
    finally:
        con.close()

    print(f"\nSummary: fetched={len(slugs)}, merged={dupes}, rows_written={len(final)}")


if __name__ == "__main__":
    ingest()
