"""Command line for Plaud Sorter.

    python -m plaud_sorter --config config.toml                 sort new recordings
    python -m plaud_sorter --config config.toml --dry-run       list what would be sent, no API calls
    python -m plaud_sorter --config config.toml --apply-review  file the ones you approved by hand
    python -m plaud_sorter --config config.toml --show-books    show which folder each book code uses
    python -m plaud_sorter --config config.toml --usage         show this month's spend
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .budget import Budget
from .sorter import PROGRAM, Settings, apply_review, resolve_books, run
from .util import RunLock, load_books, load_toml, setup_logging


def main(argv: list[str] | None = None, client=None) -> int:
    ap = argparse.ArgumentParser(prog=PROGRAM, description="Copy Plaud recordings into book folders with Claude.")
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--dry-run", action="store_true", help="list recordings and estimated cost; call no API")
    ap.add_argument("--apply-review", action="store_true", help="file the rows you approved in review_queue.csv")
    ap.add_argument("--retry-failed", action="store_true", help="try again on recordings that failed")
    ap.add_argument("--show-books", action="store_true", help="print each book code and the folder it files to")
    ap.add_argument("--json", action="store_true", help="with --show-books or --usage, print machine-readable JSON for scripts and AI agents")
    ap.add_argument("--usage", action="store_true", help="print this month's spend and exit")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--version", action="version", version=f"{PROGRAM} {__version__}")
    args = ap.parse_args(argv)

    cfg_path = Path(args.config).resolve()
    try:
        s = Settings(load_toml(cfg_path), cfg_path.parent)
    except RuntimeError as e:
        print(e, file=sys.stderr or sys.stdout)
        return 2
    log = setup_logging(s.state / "plaud-sorter.log", args.verbose)
    books = load_books(s.books_file)

    if args.usage:
        import datetime as _dt
        b = Budget(s.state / "usage.jsonl", s.monthly_cap, s.run_cap)
        if not args.json:
            print(json.dumps({"month_spent_usd": round(b.month_spent(), 4),
                              "monthly_cap_usd": s.monthly_cap}, indent=2))
            return 0
        month = _dt.date.today().strftime("%Y-%m")
        rows = [r for r in b.records() if str(r.get("time", "")).startswith(month)]
        by_prog: dict[str, list[dict]] = {}
        for r in rows:
            by_prog.setdefault(r.get("program", "?"), []).append(r)
        payload = {"month": month, "calls": len(rows),
                   "total_usd": round(sum(float(r.get("cost_usd", 0) or 0) for r in rows), 6),
                   "monthly_cap_usd": s.monthly_cap,
                   "by_program": {p: {"calls": len(rs),
                                      "usd": round(sum(float(x.get("cost_usd", 0) or 0) for x in rs), 6),
                                      "input_tokens": sum(int(x.get("input_tokens", 0) or 0) for x in rs),
                                      "output_tokens": sum(int(x.get("output_tokens", 0) or 0) for x in rs)}
                                  for p, rs in sorted(by_prog.items())}}
        print(json.dumps(payload, indent=2))
        return 0
    if args.show_books:
        resolved = resolve_books(s, books)
        if args.json:
            print(json.dumps({"books": [{"code": b["code"], "title": b.get("title", ""),
                                          "folder": b.get("folder", "")} for b in resolved]}, indent=2))
        else:
            for b in resolved:
                print(f"{b['code']:12} {b['folder'] or '(no folder: recordings go to review)'}")
        return 0

    try:
        with RunLock(s.state / "run.lock"):
            if args.apply_review:
                counts = apply_review(s, books)
            else:
                if client is None and not args.dry_run:
                    from .ai import make_client
                    client = make_client()
                log.info("run started%s (model %s, caps $%.2f per run / $%.2f per month)",
                         " in dry-run mode" if args.dry_run else "", s.model, s.run_cap, s.monthly_cap)
                counts = run(s, books, client=client, dry_run=args.dry_run, retry_failed=args.retry_failed)
    except RuntimeError as e:
        log.warning(str(e))
        return 2
    except Exception as e:  # missing or wrong API key, or anything unexpected
        from .ai import is_fatal
        if is_fatal(e):
            log.error("Claude API problem that would affect every file, so the run stopped: %s. Check BACKGROUND_ANTHROPIC_API_KEY and your credit balance.", e)
            return 3
        log.exception("run stopped by an unexpected error")
        return 1
    log.info("run finished: %s", json.dumps(counts))
    print(json.dumps(counts, indent=2))
    return 0
