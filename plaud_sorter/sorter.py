"""Plaud Sorter: read exported Plaud transcripts and summaries, have Claude
decide which book each recording belongs to, and copy it into that book's
folder. Unsure matches wait in a review queue.

It only ever COPIES. It never moves, renames, edits or deletes a recording,
and it never overwrites a file already in a book folder.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import unicodedata
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from .ai import call_json, cost_nothing, is_fatal, worth_waiting
from .budget import Budget, CapReached, PriceUnknown, attempts, cost_of_usage, estimate_cost, price_for
from .extract import extract_text, fit_text
from .util import atomic_write_json, atomic_write_text, csv_safe, sha256_file

PROGRAM = "plaud-sorter"
NONE = "NONE"
MAX_ATTEMPTS = 3
log = logging.getLogger("app")

SYSTEM = """You sort voice recordings made by Jason Moon, an author, songwriter and veteran,
into the book projects they belong to. Each recording is a Plaud transcript or summary.
Jason often talks through a chapter, an idea, research or a memory while walking.

Pick the one book below that the recording is mainly about.
- Use "NONE" when it is not about any of these books (a meeting, a phone call, music
  business, family logistics, or a book not on the list).
- confidence: from 0 to 1, how sure you are. Use 0.9 or more only when the recording names
  the book or its chapter, or its subject plainly matches only that book. When two books fit,
  give the better one, a lower confidence, and name the other in second_choice.
- reason: one or two sentences, from what is in the recording.
- evidence: quote the exact words or timestamps in the recording that point to the book (or to "NONE").
- short_title: a few words naming what the recording is about.

Books:
{books}
"""


def _sureness(value) -> float:
    """From 0 to 1. Anything else (a word, 85, true) means not sure at all, so Jason decides."""
    try:
        n = 0.0 if isinstance(value, bool) else float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return n if 0 <= n <= 1 else 0.0


def schema(codes: list[str]) -> dict:
    enum = codes + [NONE]
    return {
        "type": "object",
        "properties": {
            "book_code": {"type": "string", "enum": enum},
            "confidence": {"type": "number"},
            "second_choice": {"type": "string", "enum": enum},
            "reason": {"type": "string"},
            "evidence": {"type": "string"},
            "short_title": {"type": "string"},
        },
        "required": ["book_code", "confidence", "second_choice", "reason", "evidence", "short_title"],
        "additionalProperties": False,
    }


def _limit(value, name: str, low: float) -> float:
    try:
        n = math.nan if isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        n = math.nan
    if not math.isfinite(n) or n < low:
        raise RuntimeError(f"config.toml: {name} must be a number, {low:g} or more, not {value!r}")
    return n


class Settings:
    def __init__(self, cfg: dict, base: Path):
        def p(v: str) -> Path:
            q = Path(os.path.expandvars(os.path.expanduser(v)))
            return q if q.is_absolute() else (base / q)

        self.p = p
        self.inbox = [p(x) for x in (cfg["inbox"] if isinstance(cfg.get("inbox"), list) else [cfg.get("inbox", "inbox")])]
        self.review = p(cfg.get("review_folder", "review"))
        self.state = p(cfg.get("state_folder", str(self.review / "_state")))
        self.books_file = p(cfg.get("books_file", "books.toml"))
        self.book_roots = [p(x) for x in cfg.get("book_roots", [])]
        self.subfolder = cfg.get("book_subfolder", "Plaud Recordings")
        self.threshold = float(cfg.get("confidence_threshold", 0.8))
        self.extensions = {e.lower() if e.startswith(".") else "." + e.lower()
                           for e in cfg.get("extensions", [".txt", ".md", ".docx", ".pdf", ".srt"])}
        ai = cfg.get("claude", {})
        self.model = ai.get("model", "claude-opus-5-5")
        self.effort = ai.get("effort", "medium")
        self.use_fallbacks = bool(ai.get("use_fallbacks", True))
        self.max_chars = int(_limit(ai.get("max_chars_per_file", 200_000), "max_chars_per_file", 1000))
        lim = cfg.get("limits", {})
        self.monthly_cap = _limit(lim.get("monthly_cap_usd", 50.0), "monthly_cap_usd", 0)
        self.run_cap = _limit(lim.get("per_run_cap_usd", 10.0), "per_run_cap_usd", 0)
        self.max_files = int(_limit(lim.get("max_files_per_run", 0), "max_files_per_run", 0))


def _norm(s: str) -> str:
    return re.sub(r"[\W_]+", " ", unicodedata.normalize("NFC", s.lower())).strip()


def resolve_books(s: Settings, books: list[dict]) -> list[dict]:
    """Give each book a folder. A folder written in books.toml wins. Otherwise
    look in book_roots for the one subfolder named with the book's code or title.
    When several fit, none is chosen, so nothing is filed to the wrong book."""
    subdirs = []
    for root in s.book_roots:
        if root.exists():
            subdirs += [d for d in root.iterdir() if d.is_dir()]
    # Main allowed a code anywhere or a title followed by a suffix. Never give
    # such a match to one book when the folder names another book exactly.
    owners = {}
    for b in books:
        code = _norm(b["code"])
        for term in [b["title"], b["title"].split("(")[0], *b.get("aliases", [])]:
            name = _norm(term)
            for label in (code, name, f"{code} {name}", f"{name} {code}"):
                owners.setdefault(label, set()).add(b["code"])
    out = []
    for b in books:
        b = dict(b)
        if b.get("folder"):
            b["folder"] = str(s.p(b["folder"]))
        else:
            code = _norm(b["code"])
            names = [_norm(n) for n in [b["title"].split("(")[0], *b.get("aliases", [])] if _norm(n)]
            matches = set()
            for d in subdirs:
                name = _norm(d.name)
                if code in name.split() or any(name == n or name.startswith(n + " ") for n in names):
                    matches.add(d.resolve())
            if len(matches) == 1:
                folder = matches.pop()
                if not owners.get(_norm(folder.name), set()) - {b["code"]}:
                    b["folder"] = str(folder)
        out.append(b)
    return out


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {"files": {}}


def _review_overlap(s, books):
    review = s.review.resolve()
    return (any(review.is_relative_to(p.resolve()) for p in s.inbox)
            or any(review == (Path(b["folder"]) / s.subfolder).resolve()
                   for b in books if b.get("folder")))


REVIEW_COLS = ["source", "suggested_code", "confidence", "second_choice", "short_title",
               "reason", "evidence", "why_in_review", "approved_code", "done", "sha256"]
# sha256 (last, so the columns Jason works in stay where they were): which contents a row is about. A recording
# exported again under the same name is a different recording and gets its own row (PS-2, Round 5).


def read_review(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return [dict.fromkeys(REVIEW_COLS, "") | row for row in csv.DictReader(fh)]


def write_review(s: Settings, rows: list[dict], missing=()) -> None:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=REVIEW_COLS, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: csv_safe(v) for k, v in r.items()})
    atomic_write_text(s.review / "review_queue.csv", buf.getvalue())
    md = ["# Plaud recordings to check", "",
          "These were not filed automatically. To file one, type its book code in the "
          "approved_code column of review_queue.csv (or NONE to leave it), save, then run "
          "`python -m plaud_sorter --config config.toml --apply-review`.", ""]
    open_rows = [r for r in rows if not r.get("done")]
    for source in missing:
        md.append(f"- **Missing from the spreadsheet:** `{source}`. Check whether the row was deleted or lost during sync.")
    if not open_rows and not missing:
        md.append("Nothing waiting.")
    for r in open_rows:
        md.append(f"- **{r['short_title'] or Path(r['source']).name}**: suggested "
                  f"{r['suggested_code']} ({r['confidence']}); {r['why_in_review']}")
        md.append(f"  - File: `{r['source']}`")
        if r.get("reason"):
            md.append(f"  - {r['reason']}")
        if r.get("evidence"):
            md.append(f"  - Evidence: {r['evidence']}")
    atomic_write_text(s.review / "REVIEW-QUEUE.md", "\n".join(md) + "\n")


def _bind_legacy_rows(rows, state):
    """Only an already-listed, unique review can establish a legacy row's identity."""
    claimed = {r.get("sha256") for r in rows}
    for row in rows:
        # A filename alone can never transfer an old approval to new bytes.
        if row.get("done") or row.get("sha256") or row.get("approved_code"):
            continue
        matches = [digest for digest, entry in state["files"].items()
                   if entry["source"] == row["source"] and entry["status"] == "review"
                   and entry.get("listed") is not False]
        if len(matches) == 1 and matches[0] not in claimed:
            row["sha256"] = matches[0]
            claimed.add(matches[0])


def _holds(path, digest) -> bool:
    try:
        return sha256_file(Path(path)) == digest
    except OSError:
        return False


def _follow_moved(rows, state):
    """A recording moved or renamed since it was listed: its row says where it is now."""
    for r in rows:
        entry = state["files"].get(r.get("sha256") or "")
        if r.get("done") or not entry:
            continue
        others = entry.get("other_sources", [])
        if others and not _holds(entry["source"], r["sha256"]):
            now = next((p for p in others if _holds(p, r["sha256"])), None)
            if now:
                others[others.index(now)], entry["source"] = entry["source"], now
        r["source"] = entry["source"]


def _review_rows(s, state):
    sheet = s.review / "review_queue.csv"
    restore = not sheet.exists()
    rows = read_review(sheet)
    _bind_legacy_rows(rows, state)
    _follow_moved(rows, state)
    for r in list(rows):  # a retried recording: its old, still unanswered row gives way to what is known now
        entry = state["files"].get(r.get("sha256"), {})
        if not r.get("done") and not r.get("approved_code") and entry.get("source") == r["source"]:
            if entry.get("status") == "filed" or (entry.get("status") == "review" and entry.get("listed") is False):
                rows.remove(r)
    present = {(r["source"], r.get("sha256")) for r in rows}
    missing = []
    for digest, entry in state["files"].items():
        if (entry["status"] == "review" and not entry.get("approved_code")
                and (entry["source"], digest) not in present):
            # A deleted row and a stale synced sheet look the same. Warn without
            # undoing a deliberate deletion. Unverified legacy approvals need a fresh row.
            if restore or entry.get("listed") is False or (entry["source"], "") in present:
                rows.append({**{c: entry.get(c, "") for c in REVIEW_COLS}, "sha256": digest})
            else:
                missing.append(entry["source"])
                log.warning("Waiting recording missing from review_queue.csv: %s", entry["source"])
    return rows, missing


def queue_reviews(s: Settings, state: dict) -> None:
    """Put recordings Claude wasn't sure about on the review list. The list is read again each time, so codes typed
    into it during a run are kept. If it is open in Excel, the rows wait in the state file for the next save."""
    rows, missing = _review_rows(s, state)
    try:
        write_review(s, rows, missing)
    except PermissionError:
        log.warning("review_queue.csv is open in another program; will update it later")
        return
    for e in state["files"].values():
        e.pop("listed", None)


class Replaced(OSError):
    """Another recording took this name while its answer was on the way."""


def _check_writer(path):
    """Probe for an open writer, even if it has paused between writes."""
    if os.name == "nt":
        import _winapi
        handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 1, 0, _winapi.OPEN_EXISTING, 0, 0)
        _winapi.CloseHandle(handle)
    elif sys.platform == "linux":
        import fcntl
        import signal
        # A read lease is refused while a writer has the file open. Close immediately.
        with path.open("rb") as f:
            fcntl.fcntl(f, fcntl.F_SETSIG, signal.SIGURG)  # default SIGIO could terminate the sorter
            fcntl.fcntl(f, fcntl.F_SETLEASE, fcntl.F_RDLCK)


@contextmanager
def _staged_copy(dest_dir):
    # Remove only our file. A held directory must not invalidate a published copy.
    folder = Path(tempfile.mkdtemp(dir=dest_dir, prefix=".plaud-"))
    temp = folder / "copy.part"
    try:
        yield temp
    finally:
        try:
            temp.unlink(missing_ok=True)
            folder.rmdir()
        except OSError as exc:
            log.warning("Could not remove temporary copy folder %s: %s", folder, exc)


def safe_copy(src: Path, dest_dir: Path, digest: str) -> tuple[Path, str]:
    """Copy src into dest_dir without overwriting anything. Returns (path, what happened)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    # Stage on this volume, out of sight of readers looking for finished transcripts.
    with _staged_copy(dest_dir) as temp:
        shutil.copyfile(src, temp)
        _check_writer(src)
        if sha256_file(temp) != digest:
            raise Replaced("the recording changed while it was being sorted")
        shutil.copystat(src, temp)
        n = 1
        while True:
            target = dest_dir / (src.name if n == 1 else f"{src.stem} (copy {n}){src.suffix}")
            try:
                if os.name == "nt":
                    os.rename(temp, target)  # Windows refuses to replace an existing name
                else:
                    os.link(temp, target)  # unlike POSIX rename, never replaces
                return target, "copied"
            except FileExistsError:
                if not target.is_symlink() and target.is_file() and sha256_file(target) == digest:
                    return target, "already there"
                n += 1


def find_recordings(s: Settings) -> list[Path]:
    out = []
    for inbox in s.inbox:
        if not inbox.exists():
            log.warning("inbox not found: %s", inbox)
            continue
        def scan_error(exc):
            log.warning("could not scan inbox folder %s: %s", exc.filename or inbox, exc)

        for dirpath, dirnames, filenames in os.walk(inbox, onerror=scan_error):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for name in sorted(filenames):
                fp = Path(dirpath) / name
                if fp.suffix.lower() in s.extensions and not name.startswith(("~$", ".")):
                    out.append(fp)
    return out


# A paid answer is kept in the state folder before its cost is logged and before processed.json
# is saved. If that file can't be saved (open in a sync program, a full disk) or the run stops,
# the next run uses the kept answer instead of paying for the same recording again. It belongs to
# one recording's exact content and is removed once processed.json has the outcome.
def _answer_path(s: Settings, digest: str) -> Path:
    return s.state / "answers" / f"{digest}.json"


def _keep_answer(s: Settings, digest: str, key: str, res) -> Path | None:
    path = _answer_path(s, digest)
    data = {"sha256": digest, "source": key, "model": res.model,
            "stop_reason": res.stop_reason, "note": res.note, "data": res.data}
    try:
        atomic_write_json(path, data)
        return path
    except OSError as e:
        log.warning("using reserved answer space for %s: %s", key, e)
    guard = path.with_suffix(".unconfirmed")
    try:
        with guard.open("r+b") as f:
            f.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
            f.truncate()
            f.flush()
            os.fsync(f.fileno())
    except OSError as e:
        log.error("could not checkpoint %s; relying on processed.json: %s", key, e)
    return guard


def _kept_answer(path: Path, digest: str):
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    if path.suffix == ".unconfirmed" and not text.startswith("{"):
        return None  # only the pre-call marker, including older markers
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("sha256") != digest or "data" not in data:
        raise ValueError(f"invalid saved answer: {path}")
    return SimpleNamespace(model=data.get("model", ""), stop_reason=data.get("stop_reason", ""),
                           note=data.get("note", ""), data=data.get("data"), usage=None)


def _drop_answer(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        log.warning("could not remove the used answer %s: %s", path, e)


def run(s: Settings, books: list[dict], *, client=None, dry_run: bool = False,
        retry_failed: bool = False) -> dict:
    books = resolve_books(s, books)
    by_code = {b["code"]: b for b in books}
    codes = list(by_code)
    state_path = s.state / "processed.json"
    state = load_state(state_path)
    counts = {"seen": 0, "filed": 0, "to_review": 0, "unchanged": 0, "failed": 0,
              "would_sort": 0, "estimated_usd": 0.0, "spent_usd": 0.0, "stopped_by_cap": "", "recovered": 0}
    if _review_overlap(s, books):
        log.error("Choose a review folder outside the inbox and separate from book copies: %s", s.review)
        counts["failed"] = 1
        return counts
    budget = Budget(s.state / "usage.jsonl", s.monthly_cap, s.run_cap)
    try:
        for m in attempts(s.model, s.use_fallbacks):
            price_for(m)
    except PriceUnknown as e:
        raise RuntimeError(str(e)) from None
    if not dry_run and budget.assume_spent("an earlier run stopped during this call"):
        log.warning("an earlier run stopped in the middle of a call; the most it could have cost is counted")
        budget.run_spent = 0.0  # that was the earlier run's money
    system = SYSTEM.format(books="\n".join(
        f"- {b['code']}: {b['title']}"
        + (f" (also called: {', '.join(b['aliases'])})" if b.get("aliases") else "")
        + (f" - {b['notes']}" if b.get("notes") else "") for b in books))
    sch = schema(codes)
    done = 0
    unpriced = False

    for fp in find_recordings(s):
        counts["seen"] += 1
        key = str(fp)
        try:
            _check_writer(fp)
            digest = sha256_file(fp)
            recorded = datetime.fromtimestamp(fp.stat().st_mtime)
        except (OSError, ValueError, OverflowError) as e:  # still being exported, or moved since the folder was listed
            log.warning("skipped this time, could not be read: %s (%s)", fp, e)
            counts["failed"] += 1
            continue
        prev = state["files"].get(digest)
        if prev and prev["status"] != "skipped":
            # API errors are retried on later runs, up to MAX_ATTEMPTS.
            auto_retry = prev["status"] == "error" and prev.get("attempts", 1) < MAX_ATTEMPTS
            # A reply that may have been paid for is asked for again only on a person's own --retry-failed.
            again = prev["status"] in ("error", "declined") or (prev["status"] == "review" and prev.get("reply_lost"))
            if not (auto_retry or (retry_failed and again)):
                if key != prev["source"] and key not in prev.get("other_sources", []):
                    prev.setdefault("other_sources", []).append(key)
                counts["unchanged"] += 1
                continue
        try:
            # Parse the very bytes verified against the state key, not a reopened path.
            with io.BytesIO(fp.read_bytes()) as snapshot:
                snapshot.name = fp.name
                if hashlib.sha256(snapshot.getbuffer()).hexdigest() != digest:
                    log.warning("recording changed before extraction; will retry: %s", fp)
                    counts["failed"] += 1
                    continue
                text = extract_text(snapshot)
        except Exception as e:
            log.warning("could not read %s: %s", fp, e)
            state["files"][digest] = {"source": key, "status": "error", "note": f"could not read: {e}"}
            counts["failed"] += 1
            continue
        if not text.strip():
            entry = state["files"].setdefault(digest, {"source": key, "status": "skipped", "note": "empty file"})
            if key != entry["source"] and key not in entry.get("other_sources", []):
                entry.setdefault("other_sources", []).append(key)
            log.warning("empty transcript: %s", fp)
            continue
        answer_path = _answer_path(s, digest)
        guard = answer_path.with_suffix(".unconfirmed")
        try:
            kept = _kept_answer(answer_path, digest)
            if kept is None:
                kept = _kept_answer(guard, digest)
                if kept is not None:
                    answer_path = guard
        except (OSError, ValueError) as exc:
            log.error("Cannot read saved answer for %s; not calling again: %s", fp, exc)
            counts["failed"] += 1
            continue
        unconfirmed = guard.exists()
        if kept is None and (unconfirmed or len(text.strip()) < 20):
            why = ("a previous call may have been paid for but its answer was not saved; choose a book, or run again with --retry-failed"
                   if unconfirmed else "short transcript; please choose a book")
            state["files"][digest] = {"source": key, "status": "review", "why_in_review": why,
                                      "listed": False, "when": datetime.now().isoformat(timespec="seconds")}
            if unconfirmed:
                state["files"][digest]["reply_lost"] = True
            counts["to_review"] += 1
            log.warning("review: %s (%s)", fp, why)
            if unconfirmed and not dry_run:
                atomic_write_json(state_path, state)
                _drop_answer(guard)
            continue
        body, partial = fit_text(text, s.max_chars)
        prompt = (f"Recording file: {fp.name}\nRecorded or exported: {recorded:%Y-%m-%d}\n"
                  + ("(Long recording: only its start, middle and end are included.)\n" if partial else "")
                  + f"\n<recording>\n{body}\n</recording>")
        tries = prev.get("attempts", 1) if prev and prev["status"] == "error" else 0
        est = estimate_cost(s.model, system + prompt + json.dumps(sch), use_fallbacks=s.use_fallbacks)
        if kept is not None:
            # Paid for by an earlier run that could not finish recording it: use that answer, no new call.
            if dry_run:
                log.info("would sort %s from the answer already paid for (no new charge)", fp)
                continue
            res, cost, answer = kept, 0.0, answer_path
            counts["recovered"] += 1
            log.info("using the answer already paid for: %s (no new charge)", fp)
        else:
            if dry_run:
                counts["would_sort"] += 1
                counts["estimated_usd"] += est
                log.info("would sort %s (at most $%.3f)", fp, est)
                continue
            if s.max_files and done >= s.max_files:
                counts["stopped_by_cap"] = f"max_files_per_run ({s.max_files}) reached"
                break
            try:
                budget.begin(est, program=PROGRAM, item=key, model=s.model)
            except CapReached as e:
                counts["stopped_by_cap"] = str(e)
                log.info("deferring %s: %s", fp, e)
                continue  # a smaller recording may still fit both caps
            # Reserve a durable, content-specific warning before a paid call. Even
            # if no write succeeds afterwards, the next run can request review.
            try:
                atomic_write_text(guard, key + "\n" + " " * 131072)
            except OSError:
                budget.cancel()
                raise
            answer = None

            def checkpoint(result):
                nonlocal answer
                answer = guard  # a reply arrived; never treat a save error as a failed call
                answer = _keep_answer(s, digest, key, result)
                if answer != guard:
                    _drop_answer(guard)

            try:
                res = call_json(client, model=s.model, effort=s.effort, system=system, user_text=prompt,
                                schema=sch, use_fallbacks=s.use_fallbacks, on_answer=checkpoint)
            except BaseException as e:
                if answer is not None or not isinstance(e, Exception):
                    raise
                if cost_nothing(e):
                    budget.cancel()
                    _drop_answer(guard)
                else:
                    counts["spent_usd"] += budget.assume_spent(type(e).__name__)
                    why = "The reply was lost and the call may have been paid for. Please choose a book, or run again with --retry-failed."
                    state["files"][digest] = {"source": key, "status": "review", "listed": False,
                                              "why_in_review": why, "reply_lost": True, "note": type(e).__name__}
                    counts["failed"] += 1
                    counts["to_review"] += 1
                    log.warning("%s: %s", fp, why)
                    atomic_write_json(state_path, state)
                    _drop_answer(guard)
                    continue
                if is_fatal(e):
                    if done:
                        queue_reviews(s, state)
                        atomic_write_json(state_path, state)
                    raise
                log.error("API call failed for %s: %s", fp, e)
                state["files"][digest] = {"source": key, "status": "error",
                                          "attempts": tries if worth_waiting(e) else tries + 1,
                                          "note": f"{type(e).__name__}: {e}"}
                counts["failed"] += 1
                atomic_write_json(state_path, state)
                continue
            try:
                cost = cost_of_usage(res.model, res.usage)
                budget.record(program=PROGRAM, item=key, model=res.model, usage=res.usage, cost=cost, note=res.note)
            except PriceUnknown as e:
                unpriced = True
                cost = budget.assume_spent(f"answered by {res.model}, which has no listed price")
                log.error("%s", e)
                counts["stopped_by_cap"] = f"a call was answered by {res.model}, which has no listed price"
        counts["spent_usd"] += cost
        if kept is None:
            done += 1
        if res.data is None:
            status = "declined" if res.stop_reason == "refusal" else "error"
            state["files"][digest] = {"source": key, "status": status, "note": res.note}
            if status == "error":
                state["files"][digest]["attempts"] = tries + 1
            counts["failed"] += 1
            atomic_write_json(state_path, state)
            _drop_answer(answer)
            if unpriced:
                break
            continue

        d = res.data
        code = d.get("book_code", NONE)
        conf = _sureness(d.get("confidence"))
        info = {"suggested_code": code, "confidence": f"{conf:.2f}",
                "second_choice": d.get("second_choice", ""), "short_title": d.get("short_title", ""),
                "reason": d.get("reason", ""), "evidence": d.get("evidence", "")}
        book = by_code.get(code)
        other = d.get("second_choice", "")
        why = ""
        if code == NONE:
            why = "Claude found no matching book"
        elif other in by_code and other != code:
            why = f"uncertain: {code} and {other} both plausible"
        elif conf < s.threshold:
            why = f"confidence below {s.threshold:.2f}"
        elif not book or not book.get("folder"):
            why = f"no folder set for {code} in books.toml"
        elif not Path(book["folder"]).exists():
            why = f"book folder not found: {book['folder']}"
        else:
            try:
                dest, what = safe_copy(fp, Path(book["folder"]) / s.subfolder, digest)
            except Replaced:
                why = "another recording took this name while it was being sorted; the next run sorts the new one"
            except OSError as e:  # the answer is paid for, so keep it
                why = f"could not be copied to {code} ({type(e).__name__}); approve it to try again"

        if why:
            state["files"][digest] = {"source": key, "status": "review", **info, "why_in_review": why, "listed": False,
                                      "when": datetime.now().isoformat(timespec="seconds")}
            counts["to_review"] += 1
            log.info("review: %s (%s, %s)", fp.name, code, why)
        else:
            state["files"][digest] = {"source": key, "status": "filed", "dest": str(dest), **info,
                                      "when": datetime.now().isoformat(timespec="seconds")}
            counts["filed"] += 1
            log.info("filed %s -> %s (%s)", fp.name, dest, what)
        atomic_write_json(state_path, state)  # after every file, so a paid answer is never lost
        _drop_answer(answer)  # the record has it now
        if unpriced:
            break

    if not dry_run:
        queue_reviews(s, state)
        atomic_write_json(state_path, state)
        append_filing_log(s, state)
    counts["estimated_usd"] = round(counts["estimated_usd"], 2)
    counts["spent_usd"] = round(counts["spent_usd"], 4)
    counts["month_spent_usd"] = round(budget.month_spent(), 4)
    return counts


def append_filing_log(s: Settings, state: dict) -> None:
    rows = sorted(state["files"].values(), key=lambda r: r.get("when", ""))
    buf = io.StringIO()
    cols = ["when", "status", "source", "suggested_code", "confidence", "short_title", "dest", "note"]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: csv_safe(v) for k, v in r.items()})
        for source in r.get("other_sources", []):
            w.writerow({k: csv_safe(v) for k, v in {**r, "source": source}.items()})
    try:
        atomic_write_text(s.review / "filing_log.csv", buf.getvalue())
    except PermissionError:
        log.warning("filing_log.csv is open in another program; it will be brought up to date later")


def apply_review(s: Settings, books: list[dict]) -> dict:
    """File the review-queue rows where Jason typed a book code in approved_code."""
    books = resolve_books(s, books)
    if _review_overlap(s, books):
        return {"filed": 0, "left_alone": 0, "problems": ["Choose a separate review folder."]}
    by_code = {b["code"].upper(): b for b in books}
    state_path = s.state / "processed.json"
    state = load_state(state_path)
    rows, missing = _review_rows(s, state)
    counts = {"filed": 0, "left_alone": 0, "problems": []}
    for r in rows:
        code = (r.get("approved_code") or "").strip().upper()
        if r.get("done") or not code:
            continue
        src = Path(r["source"])
        if not r.get("sha256"):
            counts["problems"].append(f"{src.name}: cannot verify this old approval; review the current export")
            continue
        if code == NONE:
            r["done"] = "left alone " + datetime.now().strftime("%Y-%m-%d")
            counts["left_alone"] += 1
            if r.get("sha256") and r["sha256"] in state["files"]:  # PS-3: his "leave it" is remembered too
                state["files"][r["sha256"]]["approved_code"] = NONE
            continue
        book = by_code.get(code)
        if not book or not book.get("folder") or not os.path.exists(book["folder"]):  # os.path: a refusal is a no, not an error
            import difflib
            hint = difflib.get_close_matches(code, list(by_code), n=1)
            suffix = f" (did you mean {hint[0]}?)" if hint and hint[0] != code else ""
            counts["problems"].append(f"{src.name}: no folder found for {code}{suffix}")
            continue
        before = state["files"].get(r.get("sha256") or "", {})
        if before.get("status") == "filed" and before.get("approved_code") == code and os.path.exists(before.get("dest") or ""):
            dest = Path(before["dest"])
            try:
                if dest.is_symlink() or sha256_file(dest) != r["sha256"]:
                    counts["problems"].append(f"{dest}: filed copy changed; check it before closing this row")
                    continue
            except OSError as exc:
                counts["problems"].append(f"{dest}: cannot verify filed copy: {exc}")
                continue
            r["done"] = f"filed to {code} {before.get('when', '')[:10]}"  # the list was open when it was filed
            continue
        if not os.path.exists(src):
            counts["problems"].append(f"{src.name}: recording no longer in the inbox. If it was moved or "
                                      "renamed there, run the sorter once, then this again")
            continue
        try:
            digest = sha256_file(src)
        except OSError as e:
            counts["problems"].append(f"{src.name}: could not be read ({e}); run this again")
            continue
        if r.get("sha256") and r["sha256"] != digest:  # PS-2: never file other contents under this row's decision
            r["done"] = "not filed: a newer recording now has this name " + datetime.now().strftime("%Y-%m-%d")
            counts["problems"].append(f"{src.name}: a newer recording has replaced the one this row was about, so nothing "
                                      "was filed. The newer one has its own row.")
            continue
        try:
            dest, what = safe_copy(src, Path(book["folder"]) / s.subfolder, digest)
        except OSError as e:
            counts["problems"].append(f"{src.name}: could not be copied to {code} ({e}); run this again")
            continue
        r["done"] = f"filed to {code} " + datetime.now().strftime("%Y-%m-%d")
        st = state["files"].setdefault(digest, {"source": str(src)})
        st.update(status="filed", dest=str(dest), suggested_code=st.get("suggested_code", ""), approved_code=code,
                  note=f"approved as {code}", when=datetime.now().isoformat(timespec="seconds"))  # PS-3: his choice is kept
        counts["filed"] += 1
        log.info("approved %s -> %s (%s)", src.name, dest, what)
    atomic_write_json(state_path, state)  # first: the copies are made, whatever happens to the list
    try:
        write_review(s, rows, missing)
    except PermissionError:
        counts["problems"].append("review_queue.csv is open in another program. The filing is recorded; "
                                  "close it and run this again to bring the list up to date.")
    append_filing_log(s, state)
    return counts
