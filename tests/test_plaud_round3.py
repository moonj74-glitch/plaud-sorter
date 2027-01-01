"""Synthetic transcripts and local fake replies only."""
import sys
from types import SimpleNamespace

from plaud_sorter import sorter
from plaud_sorter.intake import Intake
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import BOOKS, ans, desk, say


def test_restored_old_approval_cannot_take_new_walk(desk):
    # Dropbox restores a pre-hash spreadsheet AFTER the replacement was listed.
    src = say(desk, "walk.txt", "Sea Glass chapter four, the harbor at night.")
    books = BOOKS + [dict(code="SEA", title="Sea Glass")]
    sorter.run(desk, books, client=FakeClient(ans(.4, "SEA")))
    (desk.review / "review_queue.csv").write_text(
        f'source,short_title,approved_code,done\n"{src}",Old TEM walk,TEM,\n', encoding="utf-8")
    sorter.apply_review(desk, books)
    assert not list((desk.book_roots[0] / BOOKS[0]["title"]).rglob(src.name))


def test_clear_matches_respects_later_manual_choice(desk, monkeypatch):
    # Transcript-only import never calls the optional RCC audio validator.
    monkeypatch.setitem(sys.modules, "rcc.audio_validation", SimpleNamespace(validate_audio_upload=None))
    books = BOOKS + [dict(code="SEA", title="Sea Glass")]
    (desk.book_roots[0] / "Sea Glass").mkdir()
    src = say(desk, "walk.txt", "Compare The Excluded Middle in my new harbor chapter.")
    q = Intake(desk, sorter.resolve_books(desk, books), desk.state / "unused.sqlite")
    try:
        assert q.import_all()["new"] == 1
        sorter.run(desk, books, client=FakeClient(ans(.4, "SEA")))
        rows = sorter.read_review(desk.review / "review_queue.csv")
        rows[0]["approved_code"] = "SEA"
        sorter.write_review(desk, rows)
        assert sorter.apply_review(desk, books)["filed"] == 1
        q.route_clear()
        assert not list((desk.book_roots[0] / BOOKS[0]["title"]).rglob(src.name))
    finally:
        q.db.close()


def test_lost_reply_after_billing_does_not_rebuy(desk, monkeypatch):
    say(desk, "walk.txt")
    client = FakeClient(ans())
    complete = client.messages.create

    def lost_reply(**kwargs):
        complete(**kwargs)  # Fake helper finished and counted the request.
        raise TimeoutError("connection lost reading the completed reply")

    with monkeypatch.context() as m:
        m.setattr(client.messages, "create", lost_reply)
        sorter.run(desk, BOOKS, client=client)
    sorter.run(desk, BOOKS, client=client)
    assert len(client.calls) == 1


def test_synced_older_sheet_cannot_hide_waiting_walk(desk, caplog):
    client = FakeClient(ans(.3))
    say(desk, "monday.txt")
    sorter.run(desk, BOOKS, client=client)
    sheet = desk.review / "review_queue.csv"
    monday = sheet.read_bytes()
    say(desk, "tuesday.txt", "New chapter notes about the second morning in town.")
    sorter.run(desk, BOOKS, client=client)
    assert len(sorter.read_review(sheet)) == 2
    sheet.write_bytes(monday)  # A stale Excel save arrives via sync.
    caplog.clear()
    result = sorter.run(desk, BOOKS, client=client)
    checklist = (desk.review / "REVIEW-QUEUE.md").read_text(encoding="utf-8")
    assert result["failed"] or "tuesday.txt" in checklist + caplog.text


def test_unique_title_with_trailing_book_code_still_found(desk):
    # Both the full title and permanent code agree; no competing directory.
    folder = desk.book_roots[0] / BOOKS[0]["title"]
    named = folder.rename(folder.with_name("The Excluded Middle (TEM)"))
    assert sorter.resolve_books(desk, BOOKS)[0].get("folder") == str(named.resolve())


def test_a_person_may_ask_again_after_a_lost_reply_and_the_list_follows(desk):
    say(desk, "walk.txt")
    client = FakeClient(TimeoutError("lost"), ans(.3), TimeoutError("unused"))
    sorter.run(desk, BOOKS, client=client)
    sheet = desk.review / "review_queue.csv"
    assert "retry-failed" in sheet.read_text(encoding="utf-8-sig")
    sorter.run(desk, BOOKS, client=client, retry_failed=True)
    rows = [r for r in sorter.read_review(sheet) if not r["done"]]
    assert len(client.calls) == 2 and len(rows) == 1 and rows[0]["suggested_code"] == "TEM"
    sorter.run(desk, BOOKS, client=client, retry_failed=True)
    assert len(client.calls) == 2  # answered now: an unsure answer is not asked for twice


def test_a_retry_that_files_the_recording_leaves_no_open_row(desk):
    say(desk, "walk.txt")
    client = FakeClient(TimeoutError("lost"), ans(.95))
    sorter.run(desk, BOOKS, client=client)
    assert sorter.run(desk, BOOKS, client=client, retry_failed=True)["filed"] == 1
    assert [r for r in sorter.read_review(desk.review / "review_queue.csv") if not r["done"]] == []
