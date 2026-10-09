#!/usr/bin/env python3
"""
keyword_orchestrator.py — seed keywords -> keyword ideas + metrics -> clean -> CSV.

Providers (--provider)
  apify    Apify actor running Google Keyword Planner: keyword ideas with exact monthly
           volume, CPC bid range and competition index (0-100). Costs Apify credits.
  trends   Free: Google Autocomplete for long-tail discovery (a-z, question and commercial
           modifiers) plus Google Trends rising queries, scored with Google Trends relative
           interest (0-100). No volume, CPC or competition data.
  auto     (default) Try apify; if it is unavailable, out of credits or fails, fall back
           to trends without crashing.

Pipeline
  1. Fetch     Keyword rows from the chosen provider.
  2. Validate  Coerce/verify every row; malformed rows are rejected with a reason.
  3. Clean     Normalize text, drop low-volume / off-topic / low-intent noise (jobs, free
               downloads, torrents, login portals...), drop non-target brand names,
               dedupe (incl. word-order variants).
  4. Classify  Search intent: Transactional > Commercial > Informational.
  5. Score     opportunity_score (0-100) and opportunity_flags:
                 apify   volume + low competition + intent.
                         HIGH_OPPORTUNITY  volume >= --high-volume AND index <= --max-comp-index
                         QUICK_WIN         volume >= --quick-win-volume AND index <= --max-comp-index
                 trends  interest + growth relative to the seed + intent (no competition data).
                         HIGH_OPPORTUNITY  interest >= 25 and not declining
                         QUICK_WIN         outgrowing its seed by >= 15%, or a still-rising breakout query
  6. Export    <prefix>_verified.csv, <prefix>_rejected.csv, <prefix>_summary.csv

Usage
  python keyword_orchestrator.py "tax preparation" "bookkeeping services"
  python keyword_orchestrator.py "tax preparation" --provider trends --country us --lang en
  python keyword_orchestrator.py --seeds-file seeds.txt --exclude-brands "h&r block,turbotax"
  python keyword_orchestrator.py --input-json output/run_raw.json   # re-run cleaning, no fetch

Apify token: APIFY_TOKEN environment variable, a .env file next to this script, or --apify-token.

Requires: requests, apify-client, pytrends  (pip install requests apify-client pytrends)
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import string
import sys
import time
from collections import Counter
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import zip_longest
from pathlib import Path

try:
    import requests
except ImportError:  # only needed for Autocomplete
    requests = None

try:
    from apify_client import ApifyClient
except ImportError:  # only needed for the apify provider
    ApifyClient = None

try:
    from pytrends.request import TrendReq
except ImportError:  # only needed for the trends provider
    TrendReq = None

# --------------------------------------------------------------------------- #
# Apify — Google Keyword Planner data. "ideas" mode expands the seeds and returns
# one row per keyword; the actor charges per returned row.
# --------------------------------------------------------------------------- #
APIFY_ACTOR = "aitorsm/keyword-volume"
SOURCE_APIFY, SOURCE_TRENDS, SOURCE_AUTOCOMPLETE = "apify_exact", "google_trends", "autocomplete_only"

SUGGEST_URL = "https://suggestqueries.google.com/complete/search"
REQUEST_HEADERS = {"User-Agent": "Mozilla/5.0"}

# --------------------------------------------------------------------------- #
# Seed expansion — each entry becomes one Autocomplete query per seed.
# --------------------------------------------------------------------------- #
PREFIX_MODIFIERS = [
    "how to", "how much", "what is", "why", "when", "where", "who", "which",
    "can", "does", "is", "best", "top", "affordable", "cheap",
]
SUFFIX_MODIFIERS = ["for", "near", "vs", "with", "without", "cost", "price", "online"]

# Autocomplete also returns URLs and calculator answers; those aren't keywords.
SKIPPED_SUGGEST_TYPES = {"NAVIGATION", "CALCULATOR"}
# Stop a run that is clearly being rate-limited or is offline.
MAX_CONSECUTIVE_FAILURES = 5

# Google Ads buckets competitionIndex as LOW 0-33, MEDIUM 34-66, HIGH 67-100.
COMPETITION_INDEX_FROM_LEVEL = {"LOW": 17, "MEDIUM": 50, "HIGH": 84}

# --------------------------------------------------------------------------- #
# Noise rules — keyword is dropped if any pattern matches. Word-boundary regexes
# so "careers" matches but "careful" doesn't.
# --------------------------------------------------------------------------- #
NOISE_RULES: dict[str, list[str]] = {
    "job_posting": [
        r"\bjobs?\b", r"\bcareers?\b", r"\bhiring\b", r"\bvacanc(y|ies)\b",
        r"\binternships?\b", r"\brecruit(ment|ing|er)?\b", r"\bsalar(y|ies)\b",
        r"\bwork from home\b", r"\bresume\b", r"\bjob description\b", r"\bglassdoor\b",
        r"\bindeed\b",
        # French
        r"\bemplois?\b", r"\brecrutements?\b", r"\bsalaires?\b", r"\bstages?\b",
        r"\bformations?\b", r"\bconcours\b", r"\bbts\b", r"\bfiche m[ée]tier\b",
    ],
    "free_download_piracy": [
        r"\bfree download\b", r"\bdownload free\b", r"\bcrack(ed)?\b", r"\bkeygen\b",
        r"\bserial key\b", r"\blicen[cs]e key\b", r"\bnulled\b", r"\bmod apk\b",
        r"\bapk\b", r"\bpdf (free|download)\b", r"\bfree pdf\b", r"\bwarez\b",
    ],
    "torrent": [
        r"\btorrents?\b", r"\bmagnet link\b", r"\bpirate ?bay\b", r"\b1337x\b",
        r"\byts\b", r"\brarbg\b",
    ],
    "login_portal": [
        r"\blog ?in\b", r"\bsign ?in\b", r"\bsign ?on\b", r"\bportal\b",
        r"\bmy account\b", r"\bpassword reset\b", r"\bforgot password\b",
        r"\bcustomer (service )?(phone )?number\b", r"\bphone number\b",
        r"\bconnexion\b", r"\bse connecter\b", r"\bmon compte\b", r"\bmot de passe\b",
    ],
    "other_noise": [
        r"\bwallpapers?\b", r"\bmemes?\b", r"\blyrics\b", r"\bporn\b", r"\bxxx\b",
        r"\bhack(s|ed|ing)?\b(?!.*\b(protect|prevent|security)\b)",
    ],
}

# Generic platforms that make a query navigational to someone else's site.
# Override with --no-default-brands; add your niche competitors via --exclude-brands.
DEFAULT_EXCLUDED_BRANDS = [
    "youtube", "facebook", "instagram", "tiktok", "reddit", "quora", "wikipedia",
    "amazon", "ebay", "walmart", "craigslist", "pinterest", "linkedin", "twitter",
    "fiverr", "upwork", "yelp", "udemy", "coursera",
]

# --------------------------------------------------------------------------- #
# Intent rules — first matching tier wins (Transactional > Commercial > Informational).
# --------------------------------------------------------------------------- #
INTENT_RULES: list[tuple[str, list[str]]] = [
    ("Transactional", [
        r"\bbuy\b", r"\bpurchase\b", r"\border\b", r"\bprice(s|d)?\b", r"\bpricing\b",
        r"\bcost(s)?\b", r"\bhow much\b", r"\bquote\b", r"\bhire\b", r"\bnear me\b",
        r"\bbook(ing)?\b", r"\bappointment\b", r"\bcheap(est)?\b", r"\bdiscount\b",
        r"\bcoupon\b", r"\bdeal(s)?\b", r"\bfor sale\b", r"\bsubscribe\b",
        r"\bsubscription\b", r"\bfree trial\b", r"\bservices?\b", r"\bcompany\b",
        r"\bagency\b", r"\bfirm\b", r"\bconsultant\b", r"\bin [a-z]+( [a-z]+)?$",
        # French
        r"\bprix\b", r"\btarifs?\b", r"\bco[uû]ts?\b", r"\bcombien\b", r"\bdevis\b",
        r"\bachet(er|ez)\b", r"\bachat\b", r"\bcommander\b", r"\bpas cher\b",
        r"\bmoins ch[eè]r(e|es|s)?\b", r"\bpromo(tion)?s?\b", r"\brendez[ -]vous\b",
        r"\bpr[eè]s de (moi|chez moi)\b", r"\b[àa] proximit[ée]\b",
    ]),
    ("Commercial", [
        r"\bbest\b", r"\btop\b", r"\bvs\.?\b", r"\bversus\b", r"\breviews?\b",
        r"\bcompar(e|ison)\b", r"\balternatives?\b", r"\brated\b", r"\bpros and cons\b",
        r"\baffordable\b", r"\brecommended\b", r"\bsoftware\b", r"\btools?\b",
        r"\bapps?\b", r"\bplatforms?\b", r"\bproviders?\b", r"\bfeatures\b",
        # French
        r"\bmeilleur(e|es|s)?\b", r"\bcomparatif\b", r"\bcomparaison\b", r"\bavis\b",
    ]),
    ("Informational", [
        r"^(how|what|why|when|where|who|which|is|are|can|does|do|should)\b",
        r"\bguide\b", r"\btutorial\b", r"\btips\b", r"\bmeaning\b", r"\bdefinition\b",
        r"\bdefine\b", r"\bexamples?\b", r"\bideas\b", r"\bexplained\b", r"\bbenefits\b",
        r"\btypes of\b", r"\bchecklist\b", r"\btemplate\b", r"\bsteps\b",
        # French
        r"^(comment|pourquoi|quand|o[uù]|quel(le)?s?|qu'?est|c'?est quoi|est[ -]ce que|peut[ -]on)\b",
        r"\bconseils\b", r"\bd[ée]finition\b", r"\bsignification\b", r"\bsympt[oô]mes?\b",
        r"\bcauses?\b",
    ]),
]
INTENT_WEIGHT = {"Transactional": 1.0, "Commercial": 0.85, "Informational": 0.6}

# --------------------------------------------------------------------------- #
# Google Trends — at most 5 terms per request, values 0-100 relative to the
# biggest term in that request. Every batch carries the seed as an anchor so
# keywords from different batches land on one scale.
# --------------------------------------------------------------------------- #
TRENDS_BATCH_SIZE = 4            # + 1 anchor = Trends' 5-term limit
TRENDS_RETRY_WAIT = 60           # seconds to back off after a failed/rate-limited request
TRENDS_WEEKS_PER_YEAR = 52
TREND_THRESHOLD_PCT = 15         # growth beyond +/- this is RISING / DECLINING
TRENDS_MIN_COVERAGE = 0.25       # prior year needs interest in this share of weeks to trust growth
TRENDS_HIGH_INTEREST = 25        # interest (0-100) needed for HIGH_OPPORTUNITY
TRENDS_BREAKOUT_PCT = 5000       # Trends reports "Breakout" rising queries as >= 5000%
NO_INTEREST = (0.0, 0.0, 0.0)    # (recent_mean, prior_mean, prior_coverage)


@dataclass
class Keyword:
    keyword: str
    data_source: str = ""
    search_volume_or_interest: float | None = None
    competition_index: int | None = None
    low_cpc_usd: float | None = None
    high_cpc_usd: float | None = None
    search_intent: str = ""
    intent_signal: str = ""
    opportunity_score: float | None = None
    opportunity_flags: str = ""
    trend: str = ""
    growth_pct: float | None = None
    growth_vs_seed_pct: float | None = None
    rising_pct: int | None = None
    hits: int = 1
    relevance: int = 0
    seed_source: str = ""
    source_query: str = ""


@dataclass
class Rejected:
    keyword: str
    stage: str
    reason: str
    raw: str


# --------------------------------------------------------------------------- #
# 1a. Fetch — Apify (Google Keyword Planner)
# --------------------------------------------------------------------------- #
def fetch_apify(seeds: list[str], args) -> list[dict]:
    """Raises on any problem (no token, no credits, failed run, empty result) so
    --provider auto can fall back."""
    token = args.apify_token or os.environ.get("APIFY_TOKEN")
    if not token:
        raise RuntimeError("no Apify token (set APIFY_TOKEN in the environment or .env, or pass --apify-token)")
    if ApifyClient is None:
        raise RuntimeError("'apify-client' is not installed (pip install apify-client)")

    run_input = {"keywords": seeds, "mode": "ideas", "maxIdeas": args.apify_max_ideas}
    if args.country:
        run_input["geo"] = args.country
    if args.lang:
        run_input["language"] = args.lang

    client = ApifyClient(token)
    run = client.actor(APIFY_ACTOR).call(
        run_input=run_input,
        max_total_charge_usd=Decimal(str(args.apify_max_cost)),
        run_timeout=timedelta(seconds=args.apify_timeout),
        logger=None,
    )
    status = getattr(run, "status", None)
    status = getattr(status, "value", status)
    if status != "SUCCEEDED":
        raise RuntimeError(f"actor run ended with status {status} "
                           f"({getattr(run, 'status_message', None) or 'no message'})")
    rows = client.dataset(run.default_dataset_id).list_items(clean=True).items
    if not rows:
        raise RuntimeError("actor run returned no keyword rows")
    return rows


# --------------------------------------------------------------------------- #
# 1b. Fetch — Google Autocomplete + Trends rising queries
# --------------------------------------------------------------------------- #
def expand_seed(seed: str) -> list[str]:
    """Seed -> the bare seed, 'seed a'..'seed z', 'how to seed', 'seed near'..."""
    queries = [seed]
    queries += [f"{seed} {letter}" for letter in string.ascii_lowercase]
    queries += [f"{prefix} {seed}" for prefix in PREFIX_MODIFIERS]
    queries += [f"{seed} {suffix}" for suffix in SUFFIX_MODIFIERS]
    return queries


def fetch_suggestions(session, query: str, timeout: int, lang: str, country: str) -> list[dict]:
    params = {"client": "chrome", "q": query, "ie": "utf-8", "oe": "utf-8"}
    if lang:
        params["hl"] = lang
    if country:
        params["gl"] = country
    resp = session.get(SUGGEST_URL, params=params, headers=REQUEST_HEADERS, timeout=timeout)
    resp.raise_for_status()
    payload = resp.json()
    # client=chrome shape: [query, [suggestions], [descriptions], [], {metadata}]
    if not isinstance(payload, list) or len(payload) < 2 or not isinstance(payload[1], list):
        raise RuntimeError(f"unexpected response shape: {str(payload)[:200]}")
    meta = payload[4] if len(payload) > 4 and isinstance(payload[4], dict) else {}
    relevances = meta.get("google:suggestrelevance") or []
    types = meta.get("google:suggesttype") or []

    rows = []
    for i, suggestion in enumerate(payload[1]):
        if i < len(types) and types[i] in SKIPPED_SUGGEST_TYPES:
            continue
        rows.append({
            "keyword": suggestion,
            "query": query,
            "relevance": relevances[i] if i < len(relevances) else 0,
        })
    return rows


def fetch_autocomplete(seeds: list[str], timeout: int, delay: float, lang: str, country: str) -> list[dict]:
    if requests is None:
        sys.exit("ERROR: 'requests' is not installed. Run: pip install requests")

    rows: list[dict] = []
    session = requests.Session()
    for seed in seeds:
        queries = expand_seed(seed)
        found = failed = streak = 0
        for query in queries:
            try:
                batch = fetch_suggestions(session, query, timeout, lang, country)
            except Exception as exc:
                failed += 1
                streak += 1
                print(f"  WARN: '{query}' failed: {exc}", file=sys.stderr)
                if streak >= MAX_CONSECUTIVE_FAILURES:
                    raise RuntimeError(
                        f"{streak} consecutive Autocomplete requests failed "
                        "(rate-limited or offline?) — try again later or raise --delay"
                    )
            else:
                streak = 0
                found += len(batch)
                rows += [{**row, "seed": seed} for row in batch]
            time.sleep(delay)
        print(f"  {seed}: {found} suggestions from {len(queries) - failed}/{len(queries)} queries")
    if not rows:
        raise RuntimeError("Autocomplete returned no suggestions for any seed")
    return rows


def fetch_rising_queries(seeds: list[str], args) -> list[dict]:
    """Google Trends 'rising' related queries per seed. Best-effort: Trends refuses these often."""
    rows: list[dict] = []
    client = TrendReq(hl="en-US", tz=0, timeout=(10, args.timeout))
    for seed in seeds:
        try:
            client.build_payload([seed], timeframe=args.trends_timeframe, geo=args.trends_geo)
            rising = (client.related_queries().get(seed) or {}).get("rising")
        except Exception as exc:
            print(f"  WARN: Trends rising queries unavailable ({exc}); continuing without them",
                  file=sys.stderr)
            break
        if rising is not None:
            rows += [{"keyword": r["query"], "seed": seed, "query": "trends_rising",
                      "rising_pct": int(r["value"])} for _, r in rising.iterrows()]
        time.sleep(args.trends_delay)
    print(f"  Trends rising queries: {len(rows)}")
    return rows


def fetch_trends_candidates(seeds: list[str], args) -> list[dict]:
    rows = fetch_autocomplete(seeds, args.timeout, args.delay, args.lang, args.country)
    if TrendReq is not None and not args.no_trends:
        rows += fetch_rising_queries(seeds, args)
    return rows


def extract_rows(payload) -> list[dict]:
    """Accept a bare list or a wrapper object like {"rows": [...]} / {"keywords": [...]}."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        if payload.get("error"):
            raise RuntimeError(f"Input contains an error: {payload['error']}")
        for key in ("rows", "keywords", "data", "results", "ideas"):
            if isinstance(payload.get(key), list):
                return payload[key]
    raise RuntimeError(f"Unexpected input shape: {str(payload)[:300]}")


def detect_provider(payload, rows: list[dict]) -> str:
    """Which provider produced a saved raw file: its 'provider' tag, else by the fields present."""
    if isinstance(payload, dict) and payload.get("provider") in ("apify", "trends"):
        return payload["provider"]
    volume_fields = {"search_volume", "avgMonthlySearches", "monthlyVolume"}
    return "apify" if any(isinstance(r, dict) and volume_fields & r.keys() for r in rows) else "trends"


# --------------------------------------------------------------------------- #
# 2. Validate
# --------------------------------------------------------------------------- #
def _num(value, cast):
    if value is None or value == "":
        return None
    if isinstance(value, str):
        value = value.replace(",", "").replace("$", "").strip()
    return cast(float(value))


def _first(raw: dict, *names):
    return next((raw[n] for n in names if raw.get(n) is not None), None)


def normalize_text(text: str) -> str:
    text = str(text).lower().strip()
    text = re.sub(r"[\"“”‘’`]", "", text)
    text = re.sub(r"[^\w\s&'+.-]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def keyword_text(raw) -> tuple[str, str]:
    if not isinstance(raw, dict):
        return "", "row is not an object"
    kw = normalize_text(raw.get("keyword") or raw.get("text") or "")
    if not kw:
        return "", "missing keyword text"
    if len(kw) > 120:
        return "", "keyword longer than 120 chars"
    return kw, ""


def validate_apify(raw) -> tuple[Keyword | None, str]:
    """Keyword Planner row. Field names differ between actors, so accept the common spellings."""
    kw, why = keyword_text(raw)
    if not kw:
        return None, why
    try:
        volume = _num(_first(raw, "search_volume", "avgMonthlySearches", "monthlyVolume"), int)
        ci = _num(_first(raw, "competition_index", "competitionIndex"), int)
        low = _num(_first(raw, "low_top_of_page_bid", "lowTopOfPageBid", "lowBidUsd"), float)
        high = _num(_first(raw, "high_top_of_page_bid", "highTopOfPageBid", "highBidUsd"), float)
    except (TypeError, ValueError) as exc:
        return None, f"non-numeric metric ({exc})"

    if volume is None:
        return None, "no search volume data"
    if volume < 0:
        return None, "negative search volume"
    if ci is None:  # Google omits the index on thin keywords; the LOW/MEDIUM/HIGH level may remain
        ci = COMPETITION_INDEX_FROM_LEVEL.get(str(raw.get("competition") or "").upper().strip())
    if ci is not None and not 0 <= ci <= 100:
        return None, f"competition index {ci} outside 0-100"
    if low is not None and high is not None and low > high:
        low, high = high, low

    return Keyword(
        keyword=kw,
        data_source=SOURCE_APIFY,
        search_volume_or_interest=volume,
        competition_index=ci,
        low_cpc_usd=None if low is None else round(low, 2),
        high_cpc_usd=None if high is None else round(high, 2),
        seed_source=str(raw.get("seed") or raw.get("seed_source") or ""),
    ), ""


def validate_suggestion(raw) -> tuple[Keyword | None, str]:
    """Autocomplete suggestion or Trends rising query."""
    kw, why = keyword_text(raw)
    if not kw:
        return None, why
    try:
        relevance = int(raw.get("relevance") or 0)
        rising = _num(raw.get("rising_pct"), int)
    except (TypeError, ValueError) as exc:
        return None, f"non-numeric metric ({exc})"

    return Keyword(
        keyword=kw,
        data_source=SOURCE_AUTOCOMPLETE,
        seed_source=str(raw.get("seed") or raw.get("seed_source") or ""),
        source_query=str(raw.get("query") or ""),
        relevance=relevance,
        rising_pct=rising,
    ), ""


# --------------------------------------------------------------------------- #
# 3. Clean
# --------------------------------------------------------------------------- #
COMPILED_NOISE = {cat: [re.compile(p) for p in pats] for cat, pats in NOISE_RULES.items()}


def noise_reason(kw: str) -> str:
    for category, patterns in COMPILED_NOISE.items():
        for pat in patterns:
            if pat.search(kw):
                return f"{category} ({pat.pattern})"
    return ""


def build_brand_matcher(brands: list[str], allowed: list[str]):
    allowed_set = {normalize_text(b) for b in allowed if b.strip()}
    terms = sorted({normalize_text(b) for b in brands if b.strip()} - allowed_set, key=len, reverse=True)
    if not terms:
        return lambda kw: ""
    pattern = re.compile(r"\b(" + "|".join(re.escape(t) for t in terms) + r")\b")

    def match(kw: str) -> str:
        m = pattern.search(kw)
        return m.group(1) if m else ""
    return match


def singular(token: str) -> str:
    return token[:-1] if len(token) > 3 and token.endswith("s") and not token.endswith("ss") else token


def dedupe_key(kw: str) -> str:
    """Collapse word-order and trivial plural variants: 'tax services nyc' == 'nyc tax service'."""
    return " ".join(sorted(singular(t) for t in kw.split()))


def is_on_topic(kw: str, seed: str) -> bool:
    """Autocomplete drifts on modifier queries; keep suggestions sharing a real word with the seed."""
    seed_tokens = {singular(t) for t in normalize_text(seed).split() if len(t) > 2}
    if not seed_tokens:
        return True
    return bool(seed_tokens & {singular(t) for t in kw.split()})


# --------------------------------------------------------------------------- #
# 4. Classify intent
# --------------------------------------------------------------------------- #
COMPILED_INTENT = [(name, [re.compile(p) for p in pats]) for name, pats in INTENT_RULES]


def classify_intent(k: Keyword) -> tuple[str, str]:
    for name, patterns in COMPILED_INTENT:
        for pat in patterns:
            m = pat.search(k.keyword)
            if m:
                return name, m.group(0).strip()
    # No lexical signal: advertisers paying real money implies buying intent.
    if k.high_cpc_usd is not None and k.high_cpc_usd >= 5:
        return "Commercial", f"cpc>=${k.high_cpc_usd:.2f}"
    return "Informational", "default"


# --------------------------------------------------------------------------- #
# 5a. Score — exact Keyword Planner metrics
# --------------------------------------------------------------------------- #
def score_exact(k: Keyword, max_volume: float, args) -> None:
    volume = k.search_volume_or_interest
    vol_part = math.log10(volume + 1) / math.log10(max(max_volume, 10) + 1)
    # No competition figure counts as middling rather than easy.
    ease_part = 1 - (50 if k.competition_index is None else k.competition_index) / 100
    k.opportunity_score = round(100 * (0.5 * vol_part + 0.35 * ease_part) / 0.85
                                * INTENT_WEIGHT[k.search_intent], 1)

    winnable = k.competition_index is not None and k.competition_index <= args.max_comp_index
    if winnable and volume >= args.high_volume:
        k.opportunity_flags = "HIGH_OPPORTUNITY"
    elif winnable and volume >= args.quick_win_volume:
        k.opportunity_flags = "QUICK_WIN"
    else:
        k.opportunity_flags = "STANDARD"


# --------------------------------------------------------------------------- #
# 5b. Score — Google Trends relative interest
# --------------------------------------------------------------------------- #
def recent_and_prior(values: list[float]) -> tuple[float, float, float]:
    """Mean interest of the latest year vs the year before (halves if the window is shorter),
    plus the share of prior-window weeks with any interest at all.
    Year-over-year keeps seasonal keywords like tax prep from looking like they're crashing."""
    n = len(values)
    window = TRENDS_WEEKS_PER_YEAR if n >= 2 * TRENDS_WEEKS_PER_YEAR else n // 2
    if window == 0:
        return NO_INTEREST
    recent, prior = values[-window:], values[-2 * window:-window]
    return sum(recent) / window, sum(prior) / window, sum(v > 0 for v in prior) / window


def growth_ratio(stats: tuple[float, float, float]) -> float | None:
    """recent / prior, or None when the prior year is too sparse to divide by meaningfully."""
    recent, prior, coverage = stats
    return recent / prior if prior and coverage >= TRENDS_MIN_COVERAGE else None


def trends_interest(client, terms: list[str], args) -> dict[str, tuple[float, float, float]]:
    """One Trends request -> {term: (recent_mean, prior_mean, prior_coverage)}.
    Retries once after a back-off."""
    for attempt in (1, 2):
        try:
            client.build_payload(terms, timeframe=args.trends_timeframe, geo=args.trends_geo)
            df = client.interest_over_time()
            break
        except Exception as exc:
            if attempt == 2:
                raise
            print(f"  WARN: Trends request failed ({exc}); retrying in {TRENDS_RETRY_WAIT}s",
                  file=sys.stderr)
            time.sleep(TRENDS_RETRY_WAIT)
    time.sleep(args.trends_delay)
    if df.empty:
        return {t: NO_INTEREST for t in terms}
    if "isPartial" in df.columns:  # the current, incomplete week
        df = df[~df["isPartial"].astype(bool)]
    return {t: recent_and_prior([float(v) for v in df[t]]) if t in df.columns else NO_INTEREST
            for t in terms}


def seed_scales(client, seeds: list[str], args) -> dict[str, float]:
    """Relative size of each seed (strongest = 1.0) so per-seed batches share one scale."""
    if len(seeds) < 2:
        return {s: 1.0 for s in seeds}
    base, levels = seeds[0], {}
    for i in range(1, len(seeds), TRENDS_BATCH_SIZE):
        interest = trends_interest(client, [base] + seeds[i:i + TRENDS_BATCH_SIZE], args)
        base_recent = interest[base][0]
        for seed, stats in interest.items():
            levels.setdefault(seed, stats[0] / base_recent if base_recent else 0.0)
    top = max(levels.values())
    if not top:
        print("  WARN: Trends has no data for the seeds; interest is per-seed only", file=sys.stderr)
        return {s: 1.0 for s in seeds}
    return {s: level / top for s, level in levels.items()}


def apply_trend(k: Keyword, stats: tuple[float, float, float],
                anchor: tuple[float, float, float], scale: float) -> None:
    """Record raw interest (seed-relative) and growth; finalize_trends() rescales and scores."""
    recent, prior, _ = stats
    k.data_source = SOURCE_TRENDS
    if not recent and not prior:
        k.search_volume_or_interest, k.trend = 0.0, "NO_DATA"
        return
    k.search_volume_or_interest = scale * recent / anchor[0] if anchor[0] else 0.0

    ratio, anchor_ratio = growth_ratio(stats), growth_ratio(anchor)
    if ratio is None:
        k.trend = "LOW_DATA"  # some interest, too sparse for a growth figure
        return
    k.growth_pct = round(100 * (ratio - 1), 1)
    k.trend = ("RISING" if k.growth_pct >= TREND_THRESHOLD_PCT
               else "DECLINING" if k.growth_pct <= -TREND_THRESHOLD_PCT else "STABLE")
    if anchor_ratio:
        k.growth_vs_seed_pct = round(100 * (ratio / anchor_ratio - 1), 1)


def finalize_trends(verified: list[Keyword]) -> None:
    """Rescale interest so the strongest scored keyword is 100, then score and flag."""
    scored = [k for k in verified if k.data_source == SOURCE_TRENDS]
    top = max((k.search_volume_or_interest for k in scored), default=0)
    for k in scored:
        interest = round(100 * k.search_volume_or_interest / top, 1) if top else 0.0
        k.search_volume_or_interest = interest
        k.opportunity_flags = "STANDARD"
        if k.trend == "NO_DATA":
            k.opportunity_score = 0.0
            continue
        # Momentum is judged against the seed, so a topic-wide swing doesn't lift every keyword;
        # no growth figure counts as neutral.
        relative = k.growth_vs_seed_pct if k.growth_vs_seed_pct is not None else 0.0
        pop_part = math.log10(interest + 1) / math.log10(101)
        momentum_part = min(max(0.5 + relative / 200, 0.0), 1.0)
        k.opportunity_score = round(100 * (0.6 * pop_part + 0.4 * momentum_part)
                                    * INTENT_WEIGHT[k.search_intent], 1)

        # A breakout only counts while the keyword is still rising; old spikes linger in the list.
        breakout = (k.rising_pct is not None and k.rising_pct >= TRENDS_BREAKOUT_PCT
                    and k.trend == "RISING")
        if interest >= TRENDS_HIGH_INTEREST and k.trend != "DECLINING":
            k.opportunity_flags = "HIGH_OPPORTUNITY"
        elif breakout or relative >= TREND_THRESHOLD_PCT:
            k.opportunity_flags = "QUICK_WIN"


def score_with_trends(verified: list[Keyword], args) -> str:
    """Score the top --trends-limit keywords in place. Returns a status line for the summary."""
    if TrendReq is None:
        sys.exit("ERROR: 'pytrends' is not installed. Run: pip install pytrends  (or pass --no-trends)")

    # Rising queries first, then the keywords Autocomplete surfaced most often.
    pools: dict[str, list[Keyword]] = {}
    for k in sorted((k for k in verified if k.seed_source),
                    key=lambda k: (k.rising_pct is None, -k.hits, -k.relevance)):
        pools.setdefault(k.seed_source, []).append(k)
    if not pools:
        return "skipped (no keywords with a seed to anchor on)"
    # Deal the limit out seed by seed so one seed's rising queries can't use it all up.
    candidates = [k for tier in zip_longest(*pools.values()) for k in tier if k][:args.trends_limit]
    by_seed: dict[str, list[Keyword]] = {}
    for k in candidates:
        by_seed.setdefault(k.seed_source, []).append(k)

    client = TrendReq(hl="en-US", tz=0, timeout=(10, args.timeout))
    print(f"Scoring {len(candidates)} keyword(s) with Google Trends "
          f"({args.trends_timeframe}, geo={args.trends_geo or 'worldwide'})")
    status = f"ok ({len(candidates)} scored)"
    try:
        scales = seed_scales(client, list(by_seed), args)
        for seed, keywords in by_seed.items():
            anchor = normalize_text(seed)
            batchable = [k for k in keywords if k.keyword != anchor]
            interest = {}
            for i in range(0, len(batchable), TRENDS_BATCH_SIZE):
                batch = batchable[i:i + TRENDS_BATCH_SIZE]
                interest = trends_interest(client, [anchor] + [k.keyword for k in batch], args)
                for k in batch:
                    apply_trend(k, interest[k.keyword], interest[anchor], scales[seed])
            for k in keywords:  # the seed itself, if it survived cleaning
                if k.keyword == anchor:
                    interest = interest or trends_interest(client, [anchor], args)
                    apply_trend(k, interest[anchor], interest[anchor], scales[seed])
    except Exception as exc:
        scored = sum(k.data_source == SOURCE_TRENDS for k in verified)
        print(f"  WARN: Trends scoring stopped early: {exc}", file=sys.stderr)
        status = f"partial ({scored}/{len(candidates)} scored; stopped: {str(exc)[:120]})"
    finalize_trends(verified)
    return status


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def acquire(seeds: list[str], args) -> tuple[str, list[dict], str]:
    """Fetch raw rows. Returns (provider actually used, rows, note about any fallback)."""
    note = ""
    if args.provider in ("auto", "apify"):
        print(f"Requesting Keyword Planner ideas from Apify ({APIFY_ACTOR}) "
              f"for {len(seeds)} seed(s): {', '.join(seeds)}")
        try:
            return "apify", fetch_apify(seeds, args), note
        except Exception as exc:
            if args.provider == "apify":
                raise
            note = f"Apify unavailable: {str(exc)[:200]}"
            print(f"  {note}\n  Falling back to Google Autocomplete + Trends")
    print(f"Requesting Autocomplete ideas for {len(seeds)} seed(s): {', '.join(seeds)}")
    return "trends", fetch_trends_candidates(seeds, args), note


def run_pipeline(rows: list[dict], provider: str, args) -> tuple[list[Keyword], list[Rejected]]:
    rejected: list[Rejected] = []
    exact = provider == "apify"
    validate = validate_apify if exact else validate_suggestion
    brands = ([] if args.no_default_brands else DEFAULT_EXCLUDED_BRANDS) + args.exclude_brands
    brand_match = build_brand_matcher(brands, args.allow_brands)

    def strength(k: Keyword):
        return (k.search_volume_or_interest or 0, k.hits)

    # The same keyword comes back from many expansions: merge and count instead of rejecting.
    unique: dict[str, tuple[Keyword, str]] = {}
    for raw in rows:
        raw_str = json.dumps(raw, ensure_ascii=False, default=str)[:500]
        k, why = validate(raw)
        if k is None:
            label = raw.get("keyword", "") if isinstance(raw, dict) else ""
            rejected.append(Rejected(str(label), "validation", why, raw_str))
            continue
        seen = unique.get(k.keyword)
        if seen is None:
            unique[k.keyword] = (k, raw_str)
        else:
            seen[0].hits += 1
            seen[0].relevance = max(seen[0].relevance, k.relevance)
            if seen[0].rising_pct is None:
                seen[0].rising_pct = k.rising_pct

    survivors: dict[str, Keyword] = {}
    for k, raw_str in unique.values():
        if exact and k.search_volume_or_interest < args.min_volume:
            rejected.append(Rejected(k.keyword, "volume",
                                     f"search volume {k.search_volume_or_interest} < {args.min_volume}", raw_str))
            continue
        # Keyword Planner ideas and Trends rising queries are related by Google's own data,
        # not by shared words, so only Autocomplete suggestions get the word-overlap check.
        if not exact and k.rising_pct is None and not is_on_topic(k.keyword, k.seed_source):
            rejected.append(Rejected(k.keyword, "off_topic", f"no word in common with seed '{k.seed_source}'", raw_str))
            continue
        if reason := noise_reason(k.keyword):
            rejected.append(Rejected(k.keyword, "noise", reason, raw_str))
            continue
        if brand := brand_match(k.keyword):
            rejected.append(Rejected(k.keyword, "brand", f"non-target brand '{brand}'", raw_str))
            continue

        key = dedupe_key(k.keyword)
        existing = survivors.get(key)
        if existing is None:
            survivors[key] = k
            continue
        keep, drop = (k, existing) if strength(k) > strength(existing) else (existing, k)
        keep.hits += drop.hits
        keep.relevance = max(keep.relevance, drop.relevance)
        if keep.rising_pct is None:
            keep.rising_pct = drop.rising_pct
        survivors[key] = keep
        rejected.append(Rejected(drop.keyword, "duplicate", f"duplicate of '{keep.keyword}'", raw_str))

    verified = list(survivors.values())
    max_volume = max((k.search_volume_or_interest or 0 for k in verified), default=0)
    for k in verified:
        k.search_intent, k.intent_signal = classify_intent(k)
        if exact:
            score_exact(k, max_volume, args)
    return verified, rejected


FLAG_RANK = {"HIGH_OPPORTUNITY": 0, "QUICK_WIN": 1, "STANDARD": 2, "": 3}


def rank(verified: list[Keyword]) -> None:
    """Best flag first, then opportunity score; unscored keywords last by Autocomplete hits."""
    verified.sort(key=lambda k: (FLAG_RANK[k.opportunity_flags], -(k.opportunity_score or 0),
                                 -(k.search_volume_or_interest or 0), -k.hits, -k.relevance, k.keyword))


def describe(k: Keyword) -> str:
    if k.data_source == SOURCE_APIFY:
        ci = "n/a" if k.competition_index is None else k.competition_index
        return (f"{k.keyword} ({k.search_volume_or_interest}/mo, CI {ci}, "
                f"score {k.opportunity_score}, {k.search_intent})")
    if k.data_source == SOURCE_TRENDS:
        growth = "growth n/a" if k.growth_pct is None else f"{k.growth_pct:+.0f}% YoY"
        return (f"{k.keyword} (interest {k.search_volume_or_interest}, {growth}, "
                f"score {k.opportunity_score}, {k.search_intent})")
    return f"{k.keyword} ({k.hits} hits, {k.search_intent})"


def summarize(seeds, raw_count, verified: list[Keyword], rejected: list[Rejected],
              provider: str, fallback_note: str, trends_status: str, args) -> list[tuple[str, object]]:
    intents = Counter(k.search_intent for k in verified)
    sources = Counter(k.data_source for k in verified)
    flags = Counter(k.opportunity_flags for k in verified)
    trends = Counter(k.trend for k in verified if k.trend)
    per_seed = Counter(k.seed_source for k in verified if k.seed_source)
    stages = Counter(r.stage for r in rejected)
    noise_cats = Counter(r.reason.split(" ")[0] for r in rejected if r.stage == "noise")

    rows: list[tuple[str, object]] = [
        ("run_timestamp", datetime.now().isoformat(timespec="seconds")),
        ("provider_requested", args.provider),
        ("provider_used", provider),
    ]
    if fallback_note:
        rows.append(("fallback_reason", fallback_note))
    rows += [
        ("seeds", "; ".join(seeds) if seeds else "(offline input)"),
        ("raw_rows_received", raw_count),
        ("verified_keywords", len(verified)),
        ("rejected_keywords", len(rejected)),
    ]
    rows += [(f"data_source_{s}", n) for s, n in sorted(sources.items())]
    rows += [(f"verified_for_seed: {seed}", n) for seed, n in sorted(per_seed.items())]
    rows += [(f"flag_{f.lower()}", flags.get(f, 0)) for f in ("HIGH_OPPORTUNITY", "QUICK_WIN", "STANDARD")]
    rows += [(f"intent_{i.lower()}", intents.get(i, 0)) for i in ("Transactional", "Commercial", "Informational")]
    rows += [(f"rejected_{s}", n) for s, n in sorted(stages.items())]
    rows += [(f"noise_{c}", n) for c, n in sorted(noise_cats.items())]
    if provider == "apify":
        rows += [("criteria_high_opportunity", f"volume>={args.high_volume} AND competition_index<={args.max_comp_index}"),
                 ("criteria_quick_win", f"volume>={args.quick_win_volume} AND competition_index<={args.max_comp_index}")]
    else:
        rows += [("trends_status", trends_status),
                 ("trends_timeframe", args.trends_timeframe),
                 ("trends_geo", args.trends_geo or "worldwide"),
                 ("criteria_high_opportunity", f"interest>={TRENDS_HIGH_INTEREST} AND not declining"),
                 ("criteria_quick_win", f"growth vs seed>={TREND_THRESHOLD_PCT}% OR still-rising breakout query")]
        rows += [(f"trend_{t.lower()}", n) for t, n in sorted(trends.items())]
    rows += [(f"top_keyword_{i + 1}", describe(k)) for i, k in enumerate(verified[:10])]
    return rows


def write_outputs(out_dir: Path, prefix: str, verified, rejected, summary) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "verified": out_dir / f"{prefix}_verified.csv",
        "rejected": out_dir / f"{prefix}_rejected.csv",
        "summary": out_dir / f"{prefix}_summary.csv",
    }
    cols = ["rank", "keyword", "data_source", "search_volume_or_interest", "competition_index",
            "low_cpc_usd", "high_cpc_usd", "search_intent", "opportunity_score", "opportunity_flags",
            "intent_signal", "trend", "growth_pct", "growth_vs_seed_pct", "rising_pct", "hits",
            "seed_source", "source_query"]
    # utf-8-sig so Excel opens accented/non-Latin keywords correctly.
    with paths["verified"].open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for i, k in enumerate(verified, 1):
            row = asdict(k)
            w.writerow({"rank": i, **{c: "" if row[c] is None else row[c] for c in cols if c != "rank"}})

    with paths["rejected"].open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["keyword", "stage", "reason", "raw"])
        w.writeheader()
        w.writerows(asdict(r) for r in rejected)

    with paths["summary"].open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["metric", "value"])
        w.writerows(summary)
    return paths


def split_list(value: str) -> list[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


def load_dotenv(path: Path) -> None:
    """Minimal KEY=VALUE loader; real environment variables win."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key and not key.startswith("#"):
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Fetch, clean and score keyword ideas from seed keywords.")
    p.add_argument("seeds", nargs="*", help="Seed keywords (quote multi-word seeds).")
    p.add_argument("--seeds-file", type=Path, help="Text file, one seed per line.")
    p.add_argument("--input-json", type=Path, help="Skip fetching; clean a saved --save-raw JSON instead.")
    p.add_argument("--provider", choices=["auto", "apify", "trends"], default="auto",
                   help="auto = Apify, falling back to Trends (default); apify = Apify only; "
                        "trends = Autocomplete + Google Trends only (spends no Apify credits).")
    p.add_argument("--lang", default="", help="Language, e.g. en, fr (default: all / Google's choice).")
    p.add_argument("--country", default="", help="Country, e.g. us, ng, cm (default: worldwide / Google's choice).")

    p.add_argument("--min-volume", type=int, default=50, help="apify: drop keywords below this monthly volume (default 50).")
    p.add_argument("--max-comp-index", type=int, default=50, help="apify: max competition index for HIGH_OPPORTUNITY / QUICK_WIN (default 50).")
    p.add_argument("--high-volume", type=int, default=500, help="apify: volume threshold for HIGH_OPPORTUNITY (default 500).")
    p.add_argument("--quick-win-volume", type=int, default=100, help="apify: volume threshold for QUICK_WIN (default 100).")

    p.add_argument("--apify-token", default=None, help="Apify API token (default: APIFY_TOKEN from the environment or .env).")
    p.add_argument("--apify-max-ideas", type=int, default=100, help="apify: max keyword rows returned; the actor bills per row (default 100).")
    p.add_argument("--apify-max-cost", type=float, default=1.50, help="apify: hard spend cap per run in USD (default 1.50).")
    p.add_argument("--apify-timeout", type=int, default=300, help="apify: actor run timeout seconds (default 300).")

    p.add_argument("--timeout", type=int, default=15, help="HTTP timeout seconds per Autocomplete/Trends request (default 15).")
    p.add_argument("--delay", type=float, default=0.2, help="trends: pause between Autocomplete requests in seconds (default 0.2).")
    p.add_argument("--no-trends", action="store_true", help="trends: skip Google Trends scoring (Autocomplete only).")
    p.add_argument("--trends-limit", type=int, default=40, help="trends: score the top N keywords (default 40; 4 per Trends request).")
    p.add_argument("--trends-timeframe", default="today 5-y", help="trends: window (default 'today 5-y' for year-over-year growth).")
    p.add_argument("--trends-geo", default=None, help="trends: region, e.g. US, NG, CM (default: --country, else worldwide).")
    p.add_argument("--trends-delay", type=float, default=3.0, help="trends: pause between Trends requests in seconds (default 3).")

    p.add_argument("--out-dir", type=Path, default=Path(__file__).resolve().parent / "output")
    p.add_argument("--prefix", default=None, help="Output filename prefix (default keywords_<timestamp>).")
    p.add_argument("--exclude-brands", type=split_list, default=[], help="Comma-separated non-target brands to drop.")
    p.add_argument("--brands-file", type=Path, help="File of non-target brands, one per line.")
    p.add_argument("--allow-brands", type=split_list, default=[], help="Comma-separated brands to KEEP (e.g. your own).")
    p.add_argument("--no-default-brands", action="store_true", help="Don't drop the built-in platform brand list.")
    p.add_argument("--save-raw", action="store_true", help="Also save the provider's raw response as JSON.")
    return p.parse_args(argv)


def read_lines(path: Path) -> list[str]:
    return [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]


def main(argv=None) -> int:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    args = parse_args(argv)
    if args.trends_geo is None:
        args.trends_geo = args.country.upper()
    if args.brands_file:
        args.exclude_brands += read_lines(args.brands_file)

    seeds = list(args.seeds)
    if args.seeds_file:
        seeds += read_lines(args.seeds_file)
    seeds = list(dict.fromkeys(s.strip() for s in seeds if s.strip()))

    prefix = args.prefix or f"keywords_{datetime.now():%Y%m%d_%H%M%S}"
    fallback_note = ""

    if args.input_json:
        payload = json.loads(args.input_json.read_text(encoding="utf-8"))
        rows = extract_rows(payload)
        provider = detect_provider(payload, rows)
        print(f"Loaded {len(rows)} {provider} rows from {args.input_json}")
    else:
        if not seeds:
            print("ERROR: provide seed keywords as arguments or via --seeds-file.", file=sys.stderr)
            return 2
        try:
            provider, rows, fallback_note = acquire(seeds, args)
        except Exception as exc:
            print(f"ERROR: fetch failed: {exc}", file=sys.stderr)
            return 1
        print(f"Received {len(rows)} rows from {provider}")
        if args.save_raw:
            args.out_dir.mkdir(parents=True, exist_ok=True)
            raw_path = args.out_dir / f"{prefix}_raw.json"
            raw_path.write_text(json.dumps({"provider": provider, "rows": rows}, indent=2,
                                           ensure_ascii=False, default=str), encoding="utf-8")
            print(f"Raw response saved: {raw_path}")

    verified, rejected = run_pipeline(rows, provider, args)
    trends_status = ""
    if provider == "trends":
        trends_status = "skipped (--no-trends)" if args.no_trends else score_with_trends(verified, args)
    rank(verified)
    summary = summarize(seeds, len(rows), verified, rejected, provider, fallback_note, trends_status, args)
    paths = write_outputs(args.out_dir, prefix, verified, rejected, summary)

    print("\n=== Summary ===")
    for metric, value in summary:
        print(f"  {metric:<34} {value}")
    print("\nFiles written:")
    for name, path in paths.items():
        print(f"  {name:<9} {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
