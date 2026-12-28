"""Dropzone extras shared by the app (mangowinds.py) and tools/dz_enrich.py: the Burble manifest board list and
matcher, and the DZ website list. Only the standard library, so the tool runs without the app's dependencies."""
import json
import os
import re
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
BURBLE_FILE = os.environ.get("BURBLE_FILE", os.path.join(HERE, "burble_dropzones.json"))
WEBSITES_FILE = os.environ.get("WEBSITES_FILE", os.path.join(HERE, "dz_websites.json"))
DZ_LIST_FILE = os.path.join(HERE, "Dropzone list.txt")
BURBLE_URL = "https://dzm.burblesoft.com/jumper_manifest_public?dz_id={}"
URL_RE = re.compile(r"^https?://[^\s\"'<>]+$")

# burble_dropzones.json: fourway.org's list of every Burble DZ (name + dz_id). A DZ of ours gets a Burble Manifest
# button when burble_match_in() finds exactly one entry for it. Matching is strict on purpose: location can't be used
# (the list has no locations; Burble's "Skydive Orange" is in Virginia, not Jumptown's Orange, MA) and loose fuzzy
# scores pair look-alikes ("Skydive Deland" ~ "Skydive Zeeland" 0.9). "overrides" in the file pins the rest.
_BURBLE_GENERIC = {"skydive", "skydiving", "skydivers", "parachute", "parachuting", "parachutisme", "the", "center", "centre",
                   "club", "dz", "inc", "llc", "ltd", "of", "at"}


def parse_dz_line(line):
    """Parse a single dropzone line. Returns (name, lat, lon, icao) or None."""
    line = line.strip()
    if ":" not in line:
        return None
    name, rest = line.split(":", 1)
    parts = [p.strip() for p in rest.split(",")]
    try:
        lat = float(parts[0])
        lon = float(parts[1])
        icao = parts[2].strip() if len(parts) > 2 else None
        return (name.strip(), lat, lon, icao)
    except (ValueError, IndexError):
        return None


def _burble_norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower().replace("&", " and ")
    words = re.sub(r"[^a-z0-9]+", " ", s).split()
    while words and words[-1] in ("inc", "llc", "ltd"):
        words.pop()
    return words


def load_burble(path=BURBLE_FILE, quiet=False):
    """([(normalized name, distinctive words, dz_id)], {our DZ name: dz_id or None})."""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        entries = [(e["name"], int(e["dz_id"])) for e in d.get("dropzones", []) if e.get("name") and str(e.get("dz_id", "")).isdigit()]
        overrides = {k: (int(v) if v is not None else None) for k, v in (d.get("overrides") or {}).items()}
        if not quiet:
            print(f"Burble: {len(entries)} dropzones (list {d.get('version')}), {len(overrides)} overrides")
        return [(" ".join(_burble_norm(n)), frozenset(w for w in _burble_norm(n) if w not in _BURBLE_GENERIC), i) for n, i in entries], overrides
    except Exception as e:
        print(f"Burble list not loaded: {e}")
        return [], {}


def burble_match_in(dz_name, burble, overrides):
    """Burble dz_id for one of our DZ names ('Skydive City (Zephyrhills, FL)'), or None."""
    if dz_name in overrides:
        return overrides[dz_name]
    base, _, rest = dz_name.partition(" (")
    city = rest.split(",")[0] if rest else ""
    full = " ".join(_burble_norm(base))
    with_city = " ".join(_burble_norm(base + " " + city)) if city else None
    core = frozenset(w for w in _burble_norm(base) if w not in _BURBLE_GENERIC)
    for test in (lambda n, c: n == full,                        # same name
                 lambda n, c: with_city is not None and n == with_city,   # "Skydive City Zephyrhills"
                 lambda n, c: bool(core) and c == core):        # same distinctive words ("Skydive Toronto Inc")
        hits = {i for n, c, i in burble if test(n, c)}
        if len(hits) == 1:
            return hits.pop()
        if len(hits) > 1:
            return None   # ambiguous: no button rather than the wrong board
    return None


def load_dz_websites(path=WEBSITES_FILE, keep_none=False):
    """{our DZ name: home page URL} from dz_websites.json; only http(s) URLs are kept (keep_none: also the
    names marked null = checked, no website)."""
    try:
        with open(path, encoding="utf-8") as f:
            raw = (json.load(f) or {}).get("websites") or {}
    except Exception as e:
        print(f"DZ websites: not loaded ({e})")
        return {}
    return {k: v for k, v in raw.items() if (isinstance(v, str) and URL_RE.match(v)) or (keep_none and v is None)}
