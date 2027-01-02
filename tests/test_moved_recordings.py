"""Claude (claude-opus-5-6), 2027-01-02. Three faults found by Vibe Computer Code in d1aef56. Made-up transcripts, no real calls."""
import pytest

from plaud_sorter import sorter
from plaud_sorter.sorter import Settings, apply_review, read_review, run, write_review
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import BOOKS, ans, desk, filed, say  # noqa: F401


def approve(desk, source, code="TEM"):
    rows = read_review(desk.review / "review_queue.csv")
    [row] = [r for r in rows if r["source"] == str(source)]
    row["approved_code"] = code
    write_review(desk, rows)


@pytest.mark.parametrize("when", ["before the code is typed", "after the code is typed"])
def test_a_renamed_recording_is_filed_from_where_it_is_now(desk, when):
    client, old = FakeClient(ans(0.5)), say(desk, "walk.txt")
    run(desk, BOOKS, client=client)
    if when.startswith("after"):
        approve(desk, old)
    now = old.rename(old.with_name("evening walk.txt"))
    assert "moved or renamed" in apply_review(desk, BOOKS)["problems"][0] if when.startswith("after") else True
    run(desk, BOOKS, client=client)
    page = (desk.review / "REVIEW-QUEUE.md").read_text("utf-8")
    assert str(now) in page and str(old) not in page and "Missing from the spreadsheet" not in page
    if when.startswith("before"):
        approve(desk, now)
    assert apply_review(desk, BOOKS) == {"filed": 1, "left_alone": 0, "problems": []}
    assert filed(desk) == ["evening walk.txt"] and len(client.calls) == 1 and now.exists()


def test_a_renamed_recording_is_found_though_another_took_its_name(desk):
    client, old = FakeClient(ans(0.5)), say(desk, "walk.txt", "The first recording, about the middle chapters.")
    run(desk, BOOKS, client=client)
    approve(desk, old)
    old.rename(old.with_name("a first walk.txt"))
    say(desk, "walk.txt", "A second recording, about something else altogether.")
    run(desk, BOOKS, client=client)
    assert apply_review(desk, BOOKS)["filed"] == 1
    [copy] = [p for p in desk.book_roots[0].rglob("*.txt")]
    assert copy.read_text("utf-8").startswith("The first recording")
    assert [r["source"] for r in read_review(desk.review / "review_queue.csv") if not r["done"]] == [str(old)]


def test_a_move_while_the_list_is_open_in_excel_is_caught_up_later(desk, monkeypatch):
    client, old = FakeClient(ans(0.5)), say(desk, "walk.txt")
    run(desk, BOOKS, client=client)
    now = old.rename(old.with_name("evening walk.txt"))
    with monkeypatch.context() as m:
        m.setattr(sorter, "write_review", lambda *a: (_ for _ in ()).throw(PermissionError()))
        run(desk, BOOKS, client=client)
    run(desk, BOOKS, client=client)
    assert [r["source"] for r in read_review(desk.review / "review_queue.csv")] == [str(now)]
    assert "Missing from" not in (desk.review / "REVIEW-QUEUE.md").read_text("utf-8")


def test_an_answer_of_true_is_not_sure(desk):
    say(desk, "walk.txt")
    got = run(desk, BOOKS, client=FakeClient(ans(True)))
    assert (got["filed"], got["to_review"]) == (0, 1) and filed(desk) == []


def test_a_kind_of_file_it_cannot_read_is_named_every_time(tmp_path, caplog):
    (tmp_path / "inbox").mkdir()
    s = Settings({"extensions": [".txt", ".doc"]}, tmp_path)
    (tmp_path / "inbox/notes.doc").write_bytes(b"\xd0\xcf\x11\xe0 old Word")
    client = FakeClient(ans())
    for _ in range(5):
        caplog.clear()
        assert run(s, BOOKS, client=client)["failed"] == 1
        assert "no text reader for .doc files" in caplog.text
    assert "notes.doc" in (s.review / "filing_log.csv").read_text("utf-8-sig") and not client.calls
