#!/usr/bin/env python3
"""
keyword_pool.py — one running keyword pool per client.

Every keyword_orchestrator.py / serp_competition.py run is merged into a single
pool.csv in the client's keyword-finder folder, so a keyword is researched once and
its status (new -> planned -> used, or rejected) survives later runs.

Commands
  add        Merge a run into the pool. New keywords enter as 'new'; known keywords get
             their metrics refreshed and keep their status and note.
  list       Show the best keywords of one status (default: new), best score first.
  mark       Set the status of one or more keywords, with an optional note (e.g. the post URL).
  sync-used  Mark as 'used' every primary keyword listed in a used-keywords markdown table.
  stats      Count keywords by status.

Usage (from the client's keyword-finder folder)
  python keyword_pool.py add --input output/nj_verified.csv --serp output/nj_serp.csv
  python keyword_pool.py list --top 15
  python keyword_pool.py mark "how to switch accountants" --status used --note /blog/how-to-switch-accountants
  python keyword_pool.py sync-used --used-md "../Keywords for accountant/used-keywords.md"

The pool file defaults to ./pool.csv; override with --pool.
"""

from __future__ import annotations

import argparse
import csv
import sys
from datetime import date
from pathlib import Path

from keyword_orchestrator import dedupe_key, normalize_text

STATUSES = ["new", "planned", "used", "rejected"]
METRICS = ["data_source", "search_volume_or_interest", "competition_index", "search_intent",
           "opportunity_score", "opportunity_flags"]
SERP_METRICS = ["serp_level", "serp_difficulty", "final_score", "own_position"]
COLUMNS = ["keyword", "status", "first_seen", "last_seen", "runs"] + METRICS + SERP_METRICS + ["note"]


def read_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        return [row for row in csv.DictReader(f) if row.get("keyword")]


def load_pool(path: Path) -> dict[str, dict]:
    """Pool rows keyed so word-order and plural variants of a keyword share one entry."""
    return {dedupe_key(row["keyword"]): row for row in read_csv(path)} if path.is_file() else {}


def save_pool(path: Path, pool: dict[str, dict]) -> None:
    rows = sorted(pool.values(), key=lambda r: (STATUSES.index(r["status"]), -score(r), r["keyword"]))
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows({c: row.get(c, "") for c in COLUMNS} for row in rows)


def score(row: dict) -> float:
    """final_score once the keyword has had a competition check, else its opportunity score."""
    for column in ("final_score", "opportunity_score"):
        try:
            return float(row.get(column) or "")
        except ValueError:
            continue
    return 0.0


def entry(pool: dict[str, dict], keyword: str, today: str) -> tuple[dict, bool]:
    key = dedupe_key(keyword)
    if key in pool:
        return pool[key], False
    pool[key] = {"keyword": keyword, "status": "new", "first_seen": today, "runs": "0"}
    return pool[key], True


def cmd_add(args, pool: dict[str, dict]) -> str:
    today = date.today().isoformat()
    added = refreshed = 0
    for source in read_csv(args.input):
        row, is_new = entry(pool, normalize_text(source["keyword"]), today)
        added += is_new
        refreshed += not is_new
        row.update({c: source.get(c, "") for c in METRICS})
        row["last_seen"] = today
        row["runs"] = str(int(row.get("runs") or 0) + 1)
    checked = 0
    for source in read_csv(args.serp) if args.serp else []:
        row, _ = entry(pool, normalize_text(source["keyword"]), today)
        row.setdefault("last_seen", today)
        row.update({c: source.get(c, "") for c in SERP_METRICS})
        checked += 1
    return f"{added} new, {refreshed} refreshed, {checked} with a competition check"


def cmd_list(args, pool: dict[str, dict]) -> str:
    rows = sorted((r for r in pool.values() if r["status"] == args.status), key=lambda r: -score(r))
    for i, r in enumerate(rows[:args.top], 1):
        level = f"{r.get('serp_level')} {r.get('serp_difficulty')}" if r.get("serp_level") else "not checked"
        print(f"  {i:>2}. {r['keyword']:<50} score {score(r):>5}  "
              f"vol {r.get('search_volume_or_interest') or '-':>7}  {level:<14} {r.get('note') or ''}")
    return f"{len(rows)} keyword(s) with status '{args.status}'"


def cmd_mark(args, pool: dict[str, dict]) -> str:
    today = date.today().isoformat()
    for keyword in args.keywords:
        row, is_new = entry(pool, normalize_text(keyword), today)
        row["status"] = args.status
        row.setdefault("last_seen", today)
        if args.note:
            row["note"] = args.note
        print(f"  {row['keyword']}: {args.status}" + (" (added to the pool)" if is_new else ""))
    return f"{len(args.keywords)} keyword(s) marked '{args.status}'"


def cmd_sync_used(args, pool: dict[str, dict]) -> str:
    """Rows of a '| date | primary keyword | post URL | cluster |' markdown table."""
    today = date.today().isoformat()
    marked = 0
    for line in args.used_md.read_text(encoding="utf-8").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 3 or not cells[0][:4].isdigit():
            continue
        row, _ = entry(pool, normalize_text(cells[1]), cells[0])
        row.setdefault("last_seen", today)
        if row["status"] != "used":
            row["status"], row["note"] = "used", cells[2]
            marked += 1
    return f"{marked} keyword(s) marked 'used' from {args.used_md.name}"


def cmd_stats(args, pool: dict[str, dict]) -> str:
    return ", ".join(f"{s}: {sum(r['status'] == s for r in pool.values())}" for s in STATUSES)


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Maintain one running keyword pool per client.")
    p.add_argument("--pool", type=Path, default=Path("pool.csv"), help="Pool file (default ./pool.csv).")
    sub = p.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add", help="Merge a keyword run into the pool.")
    add.add_argument("--input", type=Path, required=True, help="A <prefix>_verified.csv.")
    add.add_argument("--serp", type=Path, help="The matching <prefix>_serp.csv, if one was run.")

    lst = sub.add_parser("list", help="Show the best keywords of one status.")
    lst.add_argument("--status", choices=STATUSES, default="new")
    lst.add_argument("--top", type=int, default=20)

    mark = sub.add_parser("mark", help="Set the status of keywords.")
    mark.add_argument("keywords", nargs="+")
    mark.add_argument("--status", choices=STATUSES, required=True)
    mark.add_argument("--note", default="", help="E.g. the URL of the post that used the keyword.")

    sync = sub.add_parser("sync-used", help="Mark keywords from a used-keywords markdown table as used.")
    sync.add_argument("--used-md", type=Path, required=True)

    sub.add_parser("stats", help="Count keywords by status.")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    pool = load_pool(args.pool)
    result = {"add": cmd_add, "list": cmd_list, "mark": cmd_mark,
              "sync-used": cmd_sync_used, "stats": cmd_stats}[args.command](args, pool)
    if args.command not in ("list", "stats"):
        save_pool(args.pool, pool)
    print(f"{args.pool}: {result}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
