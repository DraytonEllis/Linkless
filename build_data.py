#!/usr/bin/env python3
"""
Build game data for the Wikipedia link-guessing game.

For each popular article, produces {"t": title, "links": {linked_title: clicks}, "alias": {redirect: title}} where
  clicks > 0  -> count from the Wikimedia Clickstream (link-type rows only)
  clicks == 0 -> the link exists on the page but had < 10 clicks (below the Clickstream threshold)
  alias       -> redirect names the page links through (e.g. "USA" -> "United States"), accepted as guesses
Links that are not on the page at all are simply absent, so the game can reject them.

It also writes data/evergreen.json: "skeleton keys", links such as film-review sites that sit on many pages
and are almost never clicked, so they would score as rare answers everywhere. The game refuses them.

Usage:
  python build_data.py clickstream-enwiki-2026-10.tsv.gz \
      --user-agent "LinklessGame/0.1 (you@example.com)" --out data --limit 50
  (Test with a small --limit first, then rerun with a bigger one. Reruns resume.)

Requires Python 3.9+, standard library only. Needs internet for the Wikipedia API.
"""
import argparse, collections, gzip, hashlib, json, math, re, sys, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

API = "https://en.wikipedia.org/w/api.php"
DELAY = 0.15  # seconds between API calls; be polite
SKIP_PREFIXES = ("List_of_", "Lists_of_", "Index_of_", "Outline_of_", "Timeline_of_",
                 "Glossary_of_", "Deaths_in_")
MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
DATEY = re.compile(r"^(\d{1,4}(_BC)?s?|(?:%s)(_\d{1,2})?|\d{1,2}_(?:%s)|\d{4}_in_.+|.+_in_\d{4})$" % (MONTHS, MONTHS))


def api(ua, **params):
    params.update(format="json", formatversion="2", maxlag="5")
    url = API + "?" + urllib.parse.urlencode(params)
    for attempt in range(8):
        wait = min(5 * 2 ** attempt, 120)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ua})
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.load(r)
            if data.get("error", {}).get("code") == "maxlag":
                time.sleep(5)
                continue
            time.sleep(DELAY)
            return data
        except urllib.error.HTTPError as e:
            if e.code in (429, 503):  # throttled: honor Retry-After if given
                ra = e.headers.get("Retry-After", "")
                wait = int(ra) if ra.isdigit() else wait
            print("  API retry (%s), waiting %ds" % (e, wait), file=sys.stderr)
            time.sleep(wait)
        except Exception as e:
            print("  API retry (%s)" % e, file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError("API failed repeatedly: " + url[:120])


def read_rows(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) == 4 and parts[2] == "link":
                yield parts[0], parts[1], int(parts[3])


def pick_candidates(path, n, min_clicked, allow):
    print("Pass 1: ranking pages by total outgoing link clicks...")
    totals, nlinks = collections.Counter(), collections.Counter()
    for prev, _, c in read_rows(path):
        totals[prev] += c
        nlinks[prev] += 1
    cands = []
    for t, tot in totals.most_common():
        if len(cands) >= n:
            break
        if nlinks[t] < min_clicked or t == "Main_Page" or ":" in t:
            continue
        if t.startswith(SKIP_PREFIXES) or DATEY.match(t):
            continue
        if allow and t.replace("_", " ") not in allow:
            continue
        cands.append(t)
    return cands, totals


def collect_counts(path, cands):
    print("Pass 2: collecting click counts for %d candidate pages..." % len(cands))
    want = set(cands)
    counts = {t: {} for t in cands}
    for prev, curr, c in read_rows(path):
        if prev in want:
            counts[prev][curr.replace("_", " ")] = c
    return counts


def disambiguation_pages(ua, titles):
    bad = set()
    for i in range(0, len(titles), 50):
        batch = [t.replace("_", " ") for t in titles[i:i + 50]]
        d = api(ua, action="query", prop="pageprops", ppprop="disambiguation", titles="|".join(batch))
        for p in d.get("query", {}).get("pages", []):
            if "pageprops" in p:
                bad.add(p["title"])
    return bad


def page_links(ua, title):
    """Main-namespace links on the page, redirects resolved to final titles.
    Returns (links, aliases) where aliases maps a redirect name the page links through to its final title."""
    links, redirs, params = set(), {}, dict(action="query", generator="links", titles=title,
                                            gplnamespace=0, gpllimit="max", redirects=1)
    while True:
        d = api(ua, **params)
        q = d.get("query", {})
        for p in q.get("pages", []):
            if not p.get("missing"):
                links.add(p["title"])
        for rd in q.get("redirects", []):
            redirs[rd["from"]] = rd["to"]
        if "continue" in d:
            params.update(d["continue"])
        else:
            break
    links.discard(title)
    aliases = {f: t for f, t in redirs.items()
               if t in links and f not in links and f != t and f.lower() != t.lower()}
    return links, aliases


def find_evergreen(pages, min_share, rare_share):
    """Skeleton keys: links on many pages that are under 10 clicks on most of them."""
    min_pages = max(5, math.ceil(min_share * len(pages)))
    seen, rare = collections.Counter(), collections.Counter()
    for links in pages.values():
        for l, v in links.items():
            seen[l] += 1
            if v == 0:
                rare[l] += 1
    flagged = [l for l, c in seen.items() if c >= min_pages and rare[l] / c >= rare_share]
    flagged.sort(key=lambda l: -seen[l])
    return flagged, seen, rare, min_pages


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("clickstream")
    ap.add_argument("--user-agent", required=True, help='e.g. "LinklessGame/0.1 (you@example.com)"')
    ap.add_argument("--out", default="data")
    ap.add_argument("--limit", type=int, default=50, help="number of finished pages to produce")
    ap.add_argument("--candidates", type=int, default=6000, help="top pages to consider")
    ap.add_argument("--min-links", type=int, default=25, help="min links on the page")
    ap.add_argument("--min-clicked", type=int, default=15, help="min links with >= 10 clicks")
    ap.add_argument("--evergreen-min-share", type=float, default=0.01,
                    help="a link must be on at least this share of pages (min 5) to count as a skeleton key")
    ap.add_argument("--evergreen-rare-share", type=float, default=0.6,
                    help="...and be under 10 clicks on at least this share of the pages it is on")
    ap.add_argument("--allow-list", help="optional text file of titles, one per line (e.g. Vital Articles)")
    a = ap.parse_args()
    if not re.search(r"@|https?://", a.user_agent):
        sys.exit("User-Agent needs a contact email or URL, e.g. 'LinklessGame/0.1 (https://github.com/you/linkless)'. "
                 "Wikipedia throttles anonymous-looking clients.")

    allow = None
    if a.allow_list:
        allow = {l.strip().replace("_", " ") for l in open(a.allow_list, encoding="utf-8") if l.strip()}

    out = Path(a.out)
    (out / "pages").mkdir(parents=True, exist_ok=True)

    cands, totals = pick_candidates(a.clickstream, a.candidates, a.min_clicked, allow)
    counts = collect_counts(a.clickstream, cands)

    print("Checking for disambiguation pages...")
    bad = disambiguation_pages(a.user_agent, cands)

    built, pages = [], {}
    for t in cands:
        if len(built) >= a.limit:
            break
        title = t.replace("_", " ")
        if title in bad:
            continue
        pid = hashlib.sha1(title.encode()).hexdigest()[:10]
        f = out / "pages" / (pid + ".json")
        if f.exists():  # resume support
            links = json.load(open(f, encoding="utf-8"))["links"]
        else:
            on_page, aliases = page_links(a.user_agent, title)
            links = {l: counts[t].get(l, 0) for l in on_page}
            if len(links) < a.min_links or sum(1 for v in links.values() if v > 0) < a.min_clicked:
                print("  skip %s (%d links)" % (title, len(links)))
                continue
            json.dump({"t": title, "links": links, "alias": aliases},
                      open(f, "w", encoding="utf-8"), ensure_ascii=False)
        built.append({"id": pid, "t": title, "pop": totals[t], "links": links})
        pages[title] = links
        print("  ok %s (%d links) [%d/%d]" % (title, len(links), len(built), a.limit))

    ever, seen, rare, min_pages = find_evergreen(pages, a.evergreen_min_share, a.evergreen_rare_share)
    evset = set(ever)
    print("Skeleton keys (on %d+ pages, under 10 clicks on most): %d" % (min_pages, len(ever)))
    for l in ever[:40]:
        print("  %s: on %d pages, under 10 clicks on %d" % (l, seen[l], rare[l]))
    json.dump(ever, open(out / "evergreen.json", "w", encoding="utf-8"), ensure_ascii=False)

    index = []
    for b in built:  # judge each page without its skeleton keys, since the game removes them
        kept = {l: v for l, v in b["links"].items() if l not in evset}
        clicked = sum(1 for v in kept.values() if v > 0)
        if len(kept) < a.min_links or clicked < a.min_clicked:
            print("  drop %s (too few links once skeleton keys are removed)" % b["t"])
            continue
        index.append({"id": b["id"], "t": b["t"], "pop": b["pop"], "links": len(kept), "hidden": len(kept) - clicked})

    index.sort(key=lambda x: -x["pop"])
    for i, e in enumerate(index):  # top third by popularity = easy
        e["tier"] = "easy" if i < len(index) / 3 else "hard"
    json.dump(index, open(out / "index.json", "w", encoding="utf-8"), ensure_ascii=False)
    print("Done: %d pages written to %s" % (len(index), out))


if __name__ == "__main__":
    main()
