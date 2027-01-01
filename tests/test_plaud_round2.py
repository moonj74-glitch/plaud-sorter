"""Independent filing/recovery checks. Only synthetic exports and FakeClient."""
from pathlib import Path

import pytest

from plaud_sorter import sorter as ps
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import BOOKS, ans, desk, say


def test_review_overwrites_export(desk):
    desk.review = desk.inbox[0]
    original = say(desk, "REVIEW-QUEUE.md")
    before = original.read_bytes()
    ps.run(desk, BOOKS, client=FakeClient(ans()))
    assert original.read_bytes() == before


def test_distinct_titles_collapse(desk):
    books = [{"code": "DIM", "title": "Maße"}, {"code": "BULK", "title": "Masse"}]
    wrong = desk.book_roots[0] / "Masse"
    wrong.mkdir()
    say(desk, "walk.txt", "Maße chapter on dimensions and units.")
    ps.run(desk, books, client=FakeClient(ans(code="DIM")))
    assert not list(wrong.rglob("walk.txt"))


def test_orphan_approval(desk):
    # A restored pre-hash queue, without its matching state. The name is reused.
    src = say(desk, "walk.txt", "Sea Glass chapter about the harbor.")
    ps.write_review(desk, [dict.fromkeys(ps.REVIEW_COLS, "") |
                           dict(source=str(src), approved_code="TEM", short_title="Old walk")])
    ps.run(desk, BOOKS, client=FakeClient(ans(0.3)))
    assert ps.apply_review(desk, BOOKS)["filed"] == 0


def test_code_is_an_ordinary_word(desk):
    books = [{"code": "HIM", "title": "Held in Motion"},
             {"code": "LET", "title": "Letters to Him"}]
    wrong = desk.book_roots[0] / "Letters to Him"
    wrong.mkdir()
    say(desk, "walk.txt", "Held in Motion chapter six, notes on the train.")
    ps.run(desk, books, client=FakeClient(ans(code="HIM")))
    assert not list(wrong.rglob("walk.txt"))


def test_open_export(desk):
    src = say(desk, "walk.txt")
    with src.open("a", encoding="utf-8") as writer:
        ps.run(desk, BOOKS, client=FakeClient(ans()))
        writer.write(" The second half of this recording.")
    for copy in desk.book_roots[0].rglob(src.name):
        assert copy.read_bytes() == src.read_bytes()


def test_interrupted_reply(desk, monkeypatch):
    say(desk, "walk.txt")
    client = FakeClient(ans())
    real = ps.call_json

    def interrupted(*args, **kwargs):
        real(*args, **kwargs)  # helper completed, caller interrupted at return
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(ps, "call_json", interrupted)
        with pytest.raises(KeyboardInterrupt):
            ps.run(desk, BOOKS, client=client)
    ps.run(desk, BOOKS, client=client)
    assert len(client.calls) == 1


def test_locked_paid_answer(desk, monkeypatch):
    src = say(desk, "walk.txt")
    client = FakeClient(ans())
    def full(*args, **kwargs):
        raise OSError("log full")

    with monkeypatch.context() as m:
        m.setattr(ps.Budget, "record", full)
        with pytest.raises(OSError, match="log full"):
            ps.run(desk, BOOKS, client=client)
    saved = ps._answer_path(desk, ps.sha256_file(src))
    assert saved.is_file()
    read = Path.read_text

    def locked(path, *args, **kwargs):
        if path == saved:
            raise PermissionError("sync busy")
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", locked)
    ps.run(desk, BOOKS, client=client)
    assert len(client.calls) == 1


def test_identical_short_notes(desk):
    say(desk, "one.txt", "Keep this idea.")
    say(desk, "two.txt", "Keep this idea.")
    ps.run(desk, BOOKS, client=FakeClient(ans()))
    log = (desk.review / "filing_log.csv").read_text(encoding="utf-8")
    assert "one.txt" in log and "two.txt" in log


def test_stale_done_row(desk, monkeypatch):
    say(desk, "walk.txt")
    ps.run(desk, BOOKS, client=FakeClient(ans(0.2)))
    rows = ps.read_review(desk.review / "review_queue.csv")
    rows[0]["approved_code"] = "TEM"
    ps.write_review(desk, rows)
    with monkeypatch.context() as m:
        def busy(*args):
            raise PermissionError("Excel busy")
        m.setattr(ps, "write_review", busy)
        assert ps.apply_review(desk, BOOKS)["filed"] == 1
    next(desk.book_roots[0].rglob("walk.txt")).write_bytes(b"other recording")
    retry = ps.apply_review(desk, BOOKS)
    assert retry["problems"] or retry["filed"]


def test_old_state_with_bom(desk):
    desk.state.mkdir(parents=True)
    (desk.state / "processed.json").write_text('{"files": {}}', encoding="utf-8-sig")
    say(desk, "walk.txt")
    assert ps.run(desk, BOOKS, client=FakeClient(ans()))["filed"] == 1
