#!/usr/bin/env python3
"""
serp_competition.py — organic competition check for a shortlist of keywords.

Takes the top keywords from a keyword_orchestrator.py run (or keywords given as
arguments), pulls the live Google top 10 for each through Apify, and judges how hard
the page-one results are to displace.

What it measures
  For each organic result: who it is (AUTHORITY / OPTIMIZED / UNTARGETED / DIRECTORY /
  SOCIAL) and where it ranks. serp_difficulty (0-100) is the position-weighted strength
  of page one:
    AUTHORITY   government, university or a known national publisher/brand     1.00
    OPTIMIZED   ordinary site whose title contains every word of the keyword   0.60
    UNTARGETED  ordinary site that is not targeting the keyword in its title   0.35
    DIRECTORY   business listing / review directory                            0.25
    SOCIAL      social profile, forum thread or other user-generated page      0.10
  EASY < 35, MODERATE 35-60, HARD > 60.
  final_score = opportunity_score discounted by up to 60% for difficulty.

What it does not measure
  Backlinks or domain authority. This is a reading of who occupies page one, not a
  link-based KD figure; do not present it as one.

Usage
  python serp_competition.py --input output/nj_verified.csv --top 20 --country us --lang en --own-domain njaccountstax.com
  python serp_competition.py "opticien douala" "eye clinic douala" --country cm --lang fr
  python serp_competition.py --input-json output/nj_serp_raw.json --input output/nj_verified.csv   # re-score, no fetch

Cost: one Google results page per keyword, $0.0045 each on the Apify free plan (20 keywords = $0.09).
Apify token: APIFY_TOKEN environment variable or the .env file next to this script.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import unicodedata
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

from keyword_orchestrator import ApifyClient, load_dotenv, read_lines, singular

APIFY_ACTOR = "apify/google-search-scraper"
COST_PER_KEYWORD_USD = 0.0045
APIFY_MIN_RUN_CAP_USD = 0.50     # Apify rejects a per-run spend cap below this

STRENGTH = {"AUTHORITY": 1.0, "OPTIMIZED": 0.6, "UNTARGETED": 0.35, "DIRECTORY": 0.25, "SOCIAL": 0.1}
POSITION_WEIGHTS = [3, 3, 3, 2, 2, 1, 1, 1, 1, 1]   # the top three carry half the page
EASY_BELOW, HARD_ABOVE = 35, 60
MIN_RESULTS = 3                  # fewer organic results than this is not enough to judge
DIFFICULTY_DISCOUNT = 0.6        # a difficulty of 100 removes this share of the opportunity score

AUTHORITY_SUFFIXES = (".gov", ".edu", ".mil", ".int")
AUTHORITY_LABELS = {"gov", "gouv", "edu", "ac", "mil"}       # irs.gov, impots.gouv.fr, ox.ac.uk, gov.uk
AUTHORITY_DOMAINS = {
    "wikipedia.org", "forbes.com", "nerdwallet.com", "investopedia.com", "bankrate.com",
    "intuit.com", "hrblock.com", "adp.com", "gusto.com", "xero.com", "paychex.com",
    "legalzoom.com", "shopify.com", "hubspot.com", "indeed.com", "fidelity.com",
    "nytimes.com", "wsj.com", "cnbc.com", "businessinsider.com", "usnews.com", "bbc.com",
    "bbc.co.uk", "theguardian.com", "lemonde.fr", "amazon.com", "apple.com", "microsoft.com",
    "google.com", "mayoclinic.org", "clevelandclinic.org", "webmd.com", "healthline.com",
    "nih.gov", "who.int", "aao.org", "allaboutvision.com", "doctolib.fr", "ameli.fr",
}
SOCIAL_DOMAINS = {
    "reddit.com", "quora.com", "facebook.com", "instagram.com", "tiktok.com", "youtube.com",
    "linkedin.com", "pinterest.com", "medium.com", "x.com", "twitter.com", "wa.me",
    "whatsapp.com", "t.me", "stackexchange.com", "blogspot.com", "wordpress.com", "threads.net",
}
DIRECTORY_DOMAINS = {
    "yelp.com", "yellowpages.com", "pagesjaunes.fr", "goafricaonline.com", "thumbtack.com",
    "bark.com", "angi.com", "bbb.org", "tripadvisor.com", "mapquest.com", "foursquare.com",
    "cylex.com", "kompass.com", "europages.com", "clutch.co", "upcity.com", "expertise.com",
    "trustpilot.com", "glassdoor.com", "homestars.com", "houzz.com", "africabizinfo.com",
}
DIRECTORY_PREFIXES = ("businesslist.",)   # businesslist.co.cm, businesslist.com.ng ...
SECOND_LEVEL_LABELS = {"co", "com", "org", "net", "gov", "gouv", "ac", "edu"}
STOPWORDS = {"a", "an", "the", "to", "for", "of", "in", "on", "and", "or", "is", "do", "does",
             "de", "des", "du", "la", "le", "les", "un", "une", "et", "en", "au", "aux", "à"}


# --------------------------------------------------------------------------- #
# Classify one result
# --------------------------------------------------------------------------- #
def fold(text: str) -> str:
    """Lowercase, strip accents and punctuation: 'Dépistage' -> 'depistage'."""
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", text)).strip()


def registrable_domain(url: str) -> str:
    """'https://fr.businesslist.co.cm/x' -> 'businesslist.co.cm'."""
    host = (urlparse(url if "//" in url else f"//{url}").hostname or "").lower()
    labels = host.split(".")
    keep = 3 if len(labels) >= 3 and labels[-2] in SECOND_LEVEL_LABELS and len(labels[-1]) == 2 else 2
    return ".".join(labels[-keep:])


def classify_domain(domain: str, extra_authorities: set[str]) -> str:
    """AUTHORITY, SOCIAL, DIRECTORY or '' for an ordinary site."""
    if (domain in AUTHORITY_DOMAINS or domain in extra_authorities or domain.endswith(AUTHORITY_SUFFIXES)
            or AUTHORITY_LABELS & set(domain.split(".")[:-1])):
        return "AUTHORITY"
    if domain in SOCIAL_DOMAINS:
        return "SOCIAL"
    if domain in DIRECTORY_DOMAINS or domain.startswith(DIRECTORY_PREFIXES):
        return "DIRECTORY"
    return ""


def title_targets(keyword: str, title: str) -> bool:
    """Every meaningful word of the keyword appears in the result's title."""
    wanted = {singular(t) for t in fold(keyword).split() if t not in STOPWORDS}
    return bool(wanted) and wanted <= {singular(t) for t in fold(title).split()}


def classify_result(keyword: str, result: dict, extra_authorities: set[str]) -> tuple[str, str]:
    domain = registrable_domain(result.get("url") or "")
    kind = classify_domain(domain, extra_authorities)
    if not kind:
        kind = "OPTIMIZED" if title_targets(keyword, result.get("title") or "") else "UNTARGETED"
    return kind, domain


# --------------------------------------------------------------------------- #
# Score one results page
# --------------------------------------------------------------------------- #
def assess(keyword: str, page: dict | None, own_domain: str, extra_authorities: set[str]) -> dict:
    row = {"keyword": keyword, "serp_difficulty": None, "serp_level": "NO_DATA", "organic_results": 0,
           "authority_results": 0, "optimized_results": 0, "weak_results": 0, "own_position": None,
           "ai_overview": "", "top_domains": "", "people_also_ask": ""}
    if page is None:
        return row
    results = sorted((r for r in page.get("organicResults") or [] if r.get("url")),
                     key=lambda r: r.get("position") or 99)[:len(POSITION_WEIGHTS)]
    row["organic_results"] = len(results)
    row["ai_overview"] = "yes" if page.get("aiOverview") else "no"
    row["people_also_ask"] = " | ".join(q.get("question", "") for q in page.get("peopleAlsoAsk") or []
                                        if q.get("question"))
    if len(results) < MIN_RESULTS:
        return row

    weighted = total = 0.0
    domains = []
    for weight, result in zip(POSITION_WEIGHTS, results):
        kind, domain = classify_result(keyword, result, extra_authorities)
        domains.append(domain)
        weighted += weight * STRENGTH[kind]
        total += weight
        row["authority_results"] += kind == "AUTHORITY"
        row["optimized_results"] += kind == "OPTIMIZED"
        row["weak_results"] += kind in ("DIRECTORY", "SOCIAL")
        if own_domain and domain == own_domain and row["own_position"] is None:
            row["own_position"] = result.get("position")

    difficulty = round(100 * weighted / total, 1)
    row["serp_difficulty"] = difficulty
    row["serp_level"] = "EASY" if difficulty < EASY_BELOW else "HARD" if difficulty > HARD_ABOVE else "MODERATE"
    row["top_domains"] = ", ".join(domains[:3])
    return row


def final_score(opportunity, difficulty) -> float | None:
    if opportunity in (None, "") or difficulty is None:
        return None
    return round(float(opportunity) * (1 - DIFFICULTY_DISCOUNT * difficulty / 100), 1)


# --------------------------------------------------------------------------- #
# Fetch
# --------------------------------------------------------------------------- #
def fetch_serps(keywords: list[str], args) -> list[dict]:
    token = os.environ.get("APIFY_TOKEN")
    if not token:
        raise RuntimeError("no Apify token (set APIFY_TOKEN in the environment or .env)")
    if ApifyClient is None:
        raise RuntimeError("'apify-client' is not installed (pip install apify-client)")

    run_input = {"queries": "\n".join(keywords), "maxPagesPerQuery": 1}
    if args.country:
        run_input["countryCode"] = args.country.lower()
    if args.lang:
        run_input["languageCode"] = args.lang.lower()

    client = ApifyClient(token)
    run = client.actor(APIFY_ACTOR).call(
        run_input=run_input,
        max_total_charge_usd=Decimal(str(max(args.max_cost, APIFY_MIN_RUN_CAP_USD))),
        run_timeout=timedelta(seconds=args.timeout),
        logger=None,
    )
    status = getattr(run, "status", None)
    status = getattr(status, "value", status)
    if status != "SUCCEEDED":
        raise RuntimeError(f"actor run ended with status {status}")
    pages = client.dataset(run.default_dataset_id).list_items(clean=True).items
    if not pages:
        raise RuntimeError("actor run returned no result pages")
    return pages


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
CARRIED = ["opportunity_score", "opportunity_flags", "search_volume_or_interest",
           "competition_index", "search_intent", "data_source"]
LEVEL_RANK = {"EASY": 0, "MODERATE": 1, "HARD": 2, "NO_DATA": 3}


def load_shortlist(path: Path, top: int) -> list[dict]:
    """First `top` rows of a *_verified.csv, which the orchestrator has already ranked."""
    with path.open(newline="", encoding="utf-8-sig") as f:
        return [row for row in csv.DictReader(f) if row.get("keyword")][:top]


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Check who ranks on Google page one for a keyword shortlist.")
    p.add_argument("keywords", nargs="*", help="Keywords to check (quote multi-word keywords).")
    p.add_argument("--input", type=Path, help="A <prefix>_verified.csv from keyword_orchestrator.py.")
    p.add_argument("--top", type=int, default=20, help="How many rows of --input to check (default 20).")
    p.add_argument("--input-json", type=Path, help="Skip fetching; re-score a saved <prefix>_serp_raw.json.")
    p.add_argument("--country", default="", help="Google country, e.g. us, cm, ca (default: Google's choice).")
    p.add_argument("--lang", default="", help="Interface language, e.g. en, fr.")
    p.add_argument("--own-domain", default="", help="Your site, e.g. njaccountstax.com, to flag keywords it already ranks for.")
    p.add_argument("--authority-file", type=Path, help="Extra domains to treat as AUTHORITY, one per line.")
    p.add_argument("--max-cost", type=float, default=0.50, help="Refuse to start if the estimate exceeds this, in USD (default 0.50).")
    p.add_argument("--timeout", type=int, default=600, help="Actor run timeout seconds (default 600).")
    p.add_argument("--out-dir", type=Path, help="Output folder (default: next to --input, else ./output).")
    p.add_argument("--prefix", default=None, help="Output filename prefix (default: taken from --input).")
    return p.parse_args(argv)


def main(argv=None) -> int:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    args = parse_args(argv)

    shortlist = load_shortlist(args.input, args.top) if args.input else []
    shortlist += [{"keyword": k.strip().lower()} for k in args.keywords if k.strip()]
    shortlist = list({row["keyword"]: row for row in shortlist}.values())
    if not shortlist:
        print("ERROR: give keywords as arguments or a verified CSV via --input.", file=sys.stderr)
        return 2
    keywords = [row["keyword"] for row in shortlist]

    out_dir = args.out_dir or (args.input.parent if args.input else Path(__file__).resolve().parent / "output")
    prefix = args.prefix or (re.sub(r"_verified$", "", args.input.stem) if args.input else "keywords")
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.input_json:
        pages = json.loads(args.input_json.read_text(encoding="utf-8"))
        print(f"Loaded {len(pages)} result pages from {args.input_json}")
    else:
        estimate = len(keywords) * COST_PER_KEYWORD_USD
        print(f"Checking Google page one for {len(keywords)} keyword(s) via Apify ({APIFY_ACTOR}), "
              f"estimated cost ${estimate:.2f}")
        if estimate > args.max_cost:
            print(f"ERROR: estimate exceeds --max-cost ${args.max_cost:.2f}; lower --top or raise --max-cost.",
                  file=sys.stderr)
            return 1
        try:
            pages = fetch_serps(keywords, args)
        except Exception as exc:
            print(f"ERROR: fetch failed: {exc}", file=sys.stderr)
            return 1
        raw_path = out_dir / f"{prefix}_serp_raw.json"
        raw_path.write_text(json.dumps(pages, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        print(f"Raw results saved: {raw_path}")

    by_term = {fold((p.get("searchQuery") or {}).get("term")): p for p in pages}
    own_domain = registrable_domain(args.own_domain) if args.own_domain else ""
    extra = {registrable_domain(d) for d in read_lines(args.authority_file)} if args.authority_file else set()

    rows = []
    for source in shortlist:
        row = assess(source["keyword"], by_term.get(fold(source["keyword"])), own_domain, extra)
        row.update({c: source.get(c, "") for c in CARRIED})
        row["final_score"] = final_score(row["opportunity_score"], row["serp_difficulty"])
        rows.append(row)
    # Best final score first; keywords without an opportunity score fall back to easiest first.
    rows.sort(key=lambda r: (r["final_score"] is None, -(r["final_score"] or 0),
                             LEVEL_RANK[r["serp_level"]], r["serp_difficulty"] or 0, r["keyword"]))

    cols = ["rank", "keyword", "final_score", "serp_level", "serp_difficulty", "opportunity_score",
            "opportunity_flags", "search_volume_or_interest", "competition_index", "search_intent",
            "organic_results", "authority_results", "optimized_results", "weak_results",
            "own_position", "ai_overview", "top_domains", "people_also_ask", "data_source"]
    out_path = out_dir / f"{prefix}_serp.csv"
    with out_path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for i, row in enumerate(rows, 1):
            w.writerow({"rank": i, **{c: "" if row[c] is None else row[c] for c in cols if c != "rank"}})

    print("\n=== Organic competition ===")
    for i, r in enumerate(rows, 1):
        score = "n/a" if r["final_score"] is None else r["final_score"]
        own = f", you rank #{r['own_position']}" if r["own_position"] else ""
        print(f"  {i:>2}. {r['keyword']:<48} {r['serp_level']:<9} difficulty {r['serp_difficulty']}"
              f"  final {score}{own}")
    print(f"\nFile written: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
