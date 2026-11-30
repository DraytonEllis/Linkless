#!/usr/bin/env python3
"""
Build game data for the Wikipedia link-guessing game.

For each popular article, produces {"t": title, "links": {linked_title: clicks}} where
  clicks > 0  -> count from the Wikimedia Clickstream (link-type rows only)
  clicks == 0 -> the link exists on the page but had < 10 clicks (below the Clickstream threshold)
Links that are not on the page at all are simply absent, so the game can reject them.

Usage:
  python build_data.py clickstream-enwiki-2026-10.tsv.gz \
      --user-agent "LinklessGame/0.1 (you@example.com)" --out data --limit 50
  (Test with a small --limit first, then rerun with a bigger one. Reruns resume.)

Requires Python 3.9+, standard library only. Needs internet for the Wikipedia API.
"""
import argparse, collections, gzip, hashlib, json, re, sys, time, urllib.error, urllib.parse, urllib.request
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
    """All main-namespace links on the page, with redirects resolved to final titles."""
    links, params = set(), dict(action="query", generator="links", titles=title,
                                gplnamespace=0, gpllimit="max", redirects=1)
    while True:
        d = api(ua, **params)
        for p in d.get("query", {}).get("pages", []):
            if not p.get("missing"):
                links.add(p["title"])
        if "continue" in d:
            params.update(d["continue"])
        else:
            break
    links.discard(title)
    return links


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("clickstream")
    ap.add_argument("--user-agent", required=True, help='e.g. "LinklessGame/0.1 (you@example.com)"')
    ap.add_argument("--out", default="data")
    ap.add_argument("--limit", type=int, default=50, help="number of finished pages to produce")
    ap.add_argument("--candidates", type=int, default=6000, help="top pages to consider")
    ap.add_argument("--min-links", type=int, default=25, help="min links on the page")
    ap.add_argument("--min-clicked", type=int, default=15, help="min links with >= 10 clicks")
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

    index = []
    for t in cands:
        if len(index) >= a.limit:
            break
        title = t.replace("_", " ")
        if title in bad:
            continue
        pid = hashlib.sha1(title.encode()).hexdigest()[:10]
        f = out / "pages" / (pid + ".json")
        if f.exists():  # resume support
            links = json.load(open(f, encoding="utf-8"))["links"]
        else:
            on_page = page_links(a.user_agent, title)
            links = {l: counts[t].get(l, 0) for l in on_page}
            if len(links) < a.min_links or sum(1 for v in links.values() if v > 0) < a.min_clicked:
                print("  skip %s (%d links)" % (title, len(links)))
                continue
            json.dump({"t": title, "links": links}, open(f, "w", encoding="utf-8"), ensure_ascii=False)
        index.append({"id": pid, "t": title, "pop": totals[t], "links": len(links),
                      "hidden": sum(1 for v in links.values() if v == 0)})
        print("  ok %s (%d links, %d under 10 clicks) [%d/%d]" % (title, len(links), index[-1]["hidden"], len(index), a.limit))

    index.sort(key=lambda x: -x["pop"])
    for i, e in enumerate(index):  # top third by popularity = easy
        e["tier"] = "easy" if i < len(index) / 3 else "hard"
    json.dump(index, open(out / "index.json", "w", encoding="utf-8"), ensure_ascii=False)
    print("Done: %d pages written to %s" % (len(index), out))


if __name__ == "__main__":
    main()
