#!/usr/bin/env python3
"""Website + Burble lookup for newly added dropzones (run by .github/workflows/new-dropzone.yml).

The only way the workflow's Claude can change anything: it records results with this script, which checks every
value, so nothing a submitter typed into the dropzone form can make it edit code or other files.

  python3 tools/dz_enrich.py pending              DZs with no dz_websites.json entry yet (JSON), with Burble hints
  python3 tools/dz_enrich.py count                how many are pending
  python3 tools/dz_enrich.py set-website NAME URL record a home page (http/https URL)
  python3 tools/dz_enrich.py set-website NAME none     checked, no website found (stops it being searched again)
  python3 tools/dz_enrich.py set-burble NAME ID   pin a Burble dz_id the name matcher missed
  python3 tools/dz_enrich.py set-burble NAME none      no Burble board (blocks a wrong automatic match)
  python3 tools/dz_enrich.py summary              what changed versus git HEAD (for the commit message)
"""
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dzinfo  # noqa: E402


def dz_names():
    out = {}
    with open(dzinfo.DZ_LIST_FILE, encoding="utf-8") as f:
        for line in f:
            p = dzinfo.parse_dz_line(line)
            if p:
                out[p[0]] = {"lat": p[1], "lon": p[2], "icao": p[3] or None}
    return out


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def burble_names():
    return {int(e["dz_id"]): e["name"] for e in read_json(dzinfo.BURBLE_FILE).get("dropzones", [])}


def pending():
    have = read_json(dzinfo.WEBSITES_FILE).get("websites") or {}
    burble, overrides = dzinfo.load_burble(quiet=True)
    names = burble_names()
    out = []
    for name, v in dz_names().items():
        if name in have:
            continue
        auto = dzinfo.burble_match_in(name, burble, overrides)
        core = set(w for w in dzinfo._burble_norm(name.partition(" (")[0]) if w not in dzinfo._BURBLE_GENERIC)
        hints = sorted({(i, names.get(i)) for n, c, i in burble if core and core & c}, key=lambda x: x[1] or "")[:15]
        out.append({"name": name, **v,
                    "burble_auto": {"dz_id": auto, "burble_name": names.get(auto)} if auto else None,
                    "burble_candidates": [{"dz_id": i, "burble_name": n} for i, n in hints]})
    return out


def need_name(name):
    if name not in dz_names():
        sys.exit(f"error: {name!r} is not in Dropzone list.txt (use the exact name from `pending`)")


def set_website(name, url):
    need_name(name)
    if url.lower() == "none":
        val = None
    else:
        if not dzinfo.URL_RE.match(url) or len(url) > 300:
            sys.exit("error: the website must be a plain http(s):// URL")
        if "google." in url.split("/")[2] and "/url" in url:
            sys.exit("error: that's a Google redirect link: record the site's own address")
        val = url
    d = read_json(dzinfo.WEBSITES_FILE)
    d.setdefault("websites", {})[name] = val
    d["websites"] = dict(sorted(d["websites"].items(), key=lambda kv: kv[0].lower()))
    write_json(dzinfo.WEBSITES_FILE, d)
    print(f"ok: {name} -> {val}")


def set_burble(name, dz_id):
    need_name(name)
    if dz_id.lower() == "none":
        val = None
    else:
        if not dz_id.isdigit() or int(dz_id) not in burble_names():
            sys.exit("error: not a dz_id from burble_dropzones.json")
        val = int(dz_id)
    d = read_json(dzinfo.BURBLE_FILE)
    d.setdefault("overrides", {})[name] = val
    write_json(dzinfo.BURBLE_FILE, d)
    print(f"ok: {name} -> Burble {val} {burble_names().get(val, '') if val else ''}")


def summary():
    lines = []
    def head(path):
        try:
            return json.loads(subprocess.run(["git", "show", f"HEAD:{os.path.basename(path)}"], cwd=dzinfo.HERE,
                                             capture_output=True, text=True, check=True).stdout)
        except Exception:
            return {}
    old_w = (head(dzinfo.WEBSITES_FILE).get("websites") or {})
    for k, v in (read_json(dzinfo.WEBSITES_FILE).get("websites") or {}).items():
        if k not in old_w or old_w[k] != v:
            lines.append(f"website: {k} -> {v or 'none found'}")
    old_o = head(dzinfo.BURBLE_FILE).get("overrides") or {}
    names = burble_names()
    for k, v in (read_json(dzinfo.BURBLE_FILE).get("overrides") or {}).items():
        if k not in old_o or old_o[k] != v:
            lines.append(f"burble: {k} -> {names.get(v, 'none') if v else 'none'}")
    burble, overrides = dzinfo.load_burble(quiet=True)
    for k in dz_names():
        if k not in old_w and k not in old_o and k not in overrides:
            i = dzinfo.burble_match_in(k, burble, overrides)
            if i:
                lines.append(f"burble (name match): {k} -> {names.get(i)}")
    print("\n".join(lines) or "no changes")


def main(argv):
    if len(argv) >= 1 and argv[0] == "pending":
        print(json.dumps(pending(), indent=1))
    elif len(argv) >= 1 and argv[0] == "count":
        print(len(pending()))
    elif len(argv) == 3 and argv[0] == "set-website":
        set_website(argv[1], argv[2])
    elif len(argv) == 3 and argv[0] == "set-burble":
        set_burble(argv[1], argv[2])
    elif len(argv) >= 1 and argv[0] == "summary":
        summary()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
