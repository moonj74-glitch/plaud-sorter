import csv
import json
import time
from pathlib import Path

import docx

from plaud_sorter.cli import main
from tests.fakes import FakeClient

BOOKS = """[[books]]
code = "TEM"
title = "The Excluded Middle"
[[books]]
code = "WPB"
title = "A Woman's Place Is in Battle"
aliases = ["Women Warriors"]
[[books]]
code = "HIM"
title = "Held in Motion"
"""


def ans(code, conf, title="Walk notes", second="NONE", evidence=""):
    return {"book_code": code, "confidence": conf, "second_choice": second,
            "reason": "Talks about it.", "evidence": evidence, "short_title": title}


def setup(tmp_path, threshold=0.8, per_run=10.0):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "2026-12-01 walk.txt").write_text("Today I want to talk about chapter three of the excluded middle. " * 10, encoding="utf-8")
    d = docx.Document()
    d.add_paragraph("Summary: notes about Joan of Arc and women who fought in battle. " * 5)
    d.save(inbox / "2026-12-02 summary.docx")
    (inbox / "2026-12-03 call.md").write_text("A phone call about the car insurance renewal. " * 10, encoding="utf-8")
    books_root = tmp_path / "Books"
    (books_root / "The Excluded Middle").mkdir(parents=True)
    (books_root / "Women Warriors").mkdir()
    (tmp_path / "books.toml").write_text(BOOKS, encoding="utf-8")
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""inbox = '{inbox}'
review_folder = '{tmp_path / "review"}'
books_file = 'books.toml'
book_roots = ['{books_root}']
confidence_threshold = {threshold}
[limits]
per_run_cap_usd = {per_run}
""", encoding="utf-8")
    return inbox, books_root, cfg


def snapshot(folder):
    return {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def review_rows(tmp_path):
    with open(tmp_path / "review" / "review_queue.csv", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_folders_found_by_title_and_alias(tmp_path, capsys):
    _, books_root, cfg = setup(tmp_path)
    main(["--config", str(cfg), "--show-books"])
    out = capsys.readouterr().out
    assert str(books_root / "The Excluded Middle") in out
    assert str(books_root / "Women Warriors") in out
    assert "HIM" in out and "no folder" in out


def test_sorts_copies_and_queues(tmp_path, capsys):
    inbox, books_root, cfg = setup(tmp_path)
    before = snapshot(inbox)
    # files are read in name order: walk.txt, summary.docx, call.md -> sorted: call.md first
    client = FakeClient(ans("NONE", 0.95, "Insurance call"), ans("WPB", 0.92), ans("TEM", 0.6))
    assert main(["--config", str(cfg)], client=client) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["filed"] == 1 and out["to_review"] == 2
    assert (books_root / "Women Warriors" / "Plaud Recordings" / "2026-12-02 summary.docx").exists()
    rows = review_rows(tmp_path)
    assert {r["suggested_code"] for r in rows} == {"NONE", "TEM"}
    assert "below" in [r for r in rows if r["suggested_code"] == "TEM"][0]["why_in_review"]
    assert (tmp_path / "review" / "REVIEW-QUEUE.md").exists()
    assert (tmp_path / "review" / "filing_log.csv").exists()
    assert snapshot(inbox) == before  # inbox untouched
    assert client.calls[0]["fallbacks"] == [{"model": "claude-opus-5", "max_tokens": 8000}]
    assert "WPB" in client.calls[0]["output_config"]["format"]["schema"]["properties"]["book_code"]["enum"]


def test_rerun_skips_done_files(tmp_path):
    _, _, cfg = setup(tmp_path)
    main(["--config", str(cfg)], client=FakeClient(ans("TEM", 0.95)))
    client = FakeClient(ans("TEM", 0.95))
    main(["--config", str(cfg)], client=client)
    assert client.calls == []


def test_never_overwrites_existing_file(tmp_path):
    inbox, books_root, cfg = setup(tmp_path)
    dest = books_root / "The Excluded Middle" / "Plaud Recordings"
    dest.mkdir()
    (dest / "2026-12-01 walk.txt").write_text("Jason's own different file", encoding="utf-8")
    main(["--config", str(cfg)], client=FakeClient(ans("TEM", 0.95)))
    assert (dest / "2026-12-01 walk.txt").read_text(encoding="utf-8") == "Jason's own different file"
    assert (dest / "2026-12-01 walk (copy 2).txt").exists()


def test_book_without_folder_goes_to_review(tmp_path):
    _, _, cfg = setup(tmp_path)
    main(["--config", str(cfg)], client=FakeClient(ans("HIM", 0.99)))
    rows = review_rows(tmp_path)
    assert len(rows) == 3 and all("no folder set for HIM" in r["why_in_review"] for r in rows)


def test_apply_review_files_approved_rows(tmp_path, capsys):
    _, books_root, cfg = setup(tmp_path)
    main(["--config", str(cfg)], client=FakeClient(ans("TEM", 0.5)))
    path = tmp_path / "review" / "review_queue.csv"
    rows = review_rows(tmp_path)
    rows[0]["approved_code"] = "tem"
    rows[1]["approved_code"] = "NONE"
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    capsys.readouterr()
    assert main(["--config", str(cfg), "--apply-review"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["filed"] == 1 and out["left_alone"] == 1
    filed = list((books_root / "The Excluded Middle" / "Plaud Recordings").iterdir())
    assert [f.name for f in filed] == [Path(rows[0]["source"]).name]
    after = review_rows(tmp_path)
    assert after[0]["done"].startswith("filed to TEM") and after[2]["done"] == ""
    # running again files nothing twice
    capsys.readouterr()
    main(["--config", str(cfg), "--apply-review"])
    assert json.loads(capsys.readouterr().out)["filed"] == 0


def test_dry_run_and_caps(tmp_path, capsys):
    _, _, cfg = setup(tmp_path, per_run=0.0001)
    main(["--config", str(cfg), "--dry-run"])
    out = json.loads(capsys.readouterr().out)
    assert out["would_sort"] == 3 and out["estimated_usd"] >= 0
    client = FakeClient(ans("TEM", 0.95))
    main(["--config", str(cfg)], client=client)
    out = json.loads(capsys.readouterr().out)
    assert client.calls == [] and out["stopped_by_cap"].startswith("per-run cap")


def test_refusal_and_errors_do_not_stop_the_run(tmp_path, capsys):
    _, _, cfg = setup(tmp_path)
    client = FakeClient("REFUSE", RuntimeError("timeout"), ans("TEM", 0.95))
    main(["--config", str(cfg)], client=client)
    out = json.loads(capsys.readouterr().out)
    assert out["failed"] == 2 and out["filed"] == 1
    usage = (tmp_path / "review" / "_state" / "usage.jsonl").read_text().splitlines()
    assert len(usage) == 3  # the refusal costs something, and so may a call that broke off
    client2 = FakeClient(ans("TEM", 0.95))
    main(["--config", str(cfg), "--retry-failed"], client=client2)
    assert len(client2.calls) == 2


def test_a_confidence_outside_0_to_1_is_not_trusted(tmp_path):
    _, books_root, cfg = setup(tmp_path)
    main(["--config", str(cfg)], client=FakeClient(ans("TEM", 7)))
    state = json.loads((tmp_path / "review" / "_state" / "processed.json").read_text())
    assert all(v["confidence"] == "0.00" and v["status"] == "review" for v in state["files"].values())


class AuthenticationError(Exception):
    pass


def test_bad_key_stops_run(tmp_path):
    _, _, cfg = setup(tmp_path)
    client = FakeClient(AuthenticationError("invalid x-api-key"))
    assert main(["--config", str(cfg)], client=client) == 3
    assert len(client.calls) == 1
    assert not (tmp_path / "review" / "_state" / "processed.json").exists()


def test_network_error_retried_next_run(tmp_path):
    _, _, cfg = setup(tmp_path)
    main(["--config", str(cfg)], client=FakeClient(RuntimeError("overloaded")))
    client = FakeClient(ans("TEM", 0.95))
    main(["--config", str(cfg)], client=client)
    assert len(client.calls) == 3


def test_csv_safe():
    from plaud_sorter.util import csv_safe
    assert csv_safe("=1+1") == "'=1+1"
    assert csv_safe("+x") == "'+x"
    assert csv_safe("-x") == "'-x"
    assert csv_safe("@x") == "'@x"
    assert csv_safe("normal text") == "normal text"
    assert csv_safe("") == ""
    assert csv_safe(None) == ""


def test_csv_outputs_neutralize_formula_injection(tmp_path, capsys):
    inbox, books_root, cfg = setup(tmp_path)
    fake = FakeClient(
        ans("NONE", 0.1, title="=HYPERLINK(\"http://evil\",\"x\")"),
        ans("NONE", 0.1, title="+1"),
        ans("NONE", 0.1, title="-cmd"),
    )
    assert main(["--config", str(cfg)], client=fake) == 0
    titles = [r["short_title"] for r in review_rows(tmp_path)]
    assert titles == ["'=HYPERLINK(\"http://evil\",\"x\")", "'+1", "'-cmd"]
    with open(tmp_path / "review" / "filing_log.csv", encoding="utf-8") as fh:
        log_rows = list(csv.DictReader(fh))
    for r in log_rows:
        for v in r.values():
            assert not (v or "").startswith(("=", "+", "@", "\t", "\r")) or v.startswith("'")


def test_show_books_json(tmp_path, capsys):
    inbox, books_root, cfg = setup(tmp_path)
    assert main(["--config", str(cfg), "--show-books", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    folders = {b["code"]: b["folder"] for b in payload["books"]}
    assert folders["TEM"].endswith("The Excluded Middle")
    assert folders["WPB"].endswith("Women Warriors")
    assert folders["HIM"] == ""


def test_usage_json_machine_readable(tmp_path, capsys):
    from plaud_sorter.budget import Budget
    _, _, cfg = setup(tmp_path)
    log = tmp_path / "review" / "_state" / "usage.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(json.dumps({"time": time.strftime("%Y-%m-01T10:00:00"), "program": "plaud-sorter", "cost_usd": 0.5, "input_tokens": 10, "output_tokens": 5}) + "\n", encoding="utf-8")
    assert main(["--config", str(cfg), "--usage", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["month"] and payload["calls"] == 1
    assert payload["total_usd"] == 0.5
    assert payload["by_program"]["plaud-sorter"]["input_tokens"] == 10


def test_uncertain_multiple_books_goes_to_review_with_evidence(tmp_path, capsys):
    inbox, books_root, cfg = setup(tmp_path)
    client = FakeClient(ans("TEM", 0.95, second="WPB", evidence="mentions both books"))
    main(["--config", str(cfg)], client=client)
    out = json.loads(capsys.readouterr().out)
    assert out["filed"] == 0 and out["to_review"] == 3
    rows = review_rows(tmp_path)
    assert all(r["why_in_review"].startswith("uncertain:") for r in rows)
    assert all(r["evidence"] == "mentions both books" for r in rows)
    md = (tmp_path / "review" / "REVIEW-QUEUE.md").read_text(encoding="utf-8")
    assert "Evidence: mentions both books" in md


def test_apply_review_suggests_close_code_on_typo(tmp_path, capsys):
    _, _, cfg = setup(tmp_path)
    main(["--config", str(cfg)], client=FakeClient(ans("TEM", 0.5)))
    path = tmp_path / "review" / "review_queue.csv"
    rows = review_rows(tmp_path)
    rows[0]["approved_code"] = "TME"  # typo for TEM
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    capsys.readouterr()
    assert main(["--config", str(cfg), "--apply-review"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["filed"] == 0
    assert any("did you mean TEM?" in p for p in out["problems"])
