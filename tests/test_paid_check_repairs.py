"""The eight faults a full code check found on 2026-12-26. Made-up recordings and a fake client only."""
import json
import threading
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from plaud_sorter import sorter
from plaud_sorter.sorter import Settings, apply_review, resolve_books, run
from tests.fakes import FakeClient

BOOKS = [{"code": "TEM", "title": "The Excluded Middle"}]


def ans(conf=0.95, code="TEM"):
    return {"book_code": code, "confidence": conf, "second_choice": "NONE", "reason": "r", "evidence": "e", "short_title": "t"}


@pytest.fixture
def desk(tmp_path):
    for name in "inbox", "Books/The Excluded Middle":
        (tmp_path / name).mkdir(parents=True)
    return Settings({"book_roots": ["Books"]}, tmp_path)


def say(s, name, text="Chapter three of the excluded middle, spoken on a walk."):
    path = s.inbox[0] / name
    path.write_text(text, "utf-8")
    return path


def filed(s):
    return sorted(p.name for p in s.book_roots[0].rglob("*") if p.is_file())


def offline():
    e = RuntimeError("Connection error.")
    e.__cause__ = type("ConnectError", (Exception,), {})()
    return e


def busy():
    e = RuntimeError("overloaded")
    e.status_code = 529
    return e


@pytest.mark.parametrize("trouble", [offline, busy])
def test_nights_without_a_connection_do_not_use_up_a_recordings_tries(desk, trouble):
    say(desk, "a.txt")
    for _ in range(4):
        assert run(desk, BOOKS, client=FakeClient(trouble()))["failed"] == 1
    assert run(desk, BOOKS, client=FakeClient(ans()))["filed"] == 1


def test_a_call_the_api_calls_wrong_still_counts_as_a_try(desk):
    say(desk, "a.txt")
    wrong = RuntimeError("too long")
    wrong.status_code = 413
    for _ in range(3):
        run(desk, BOOKS, client=FakeClient(wrong))
    assert run(desk, BOOKS, client=FakeClient(ans()))["unchanged"] == 1


def approve_all(s):
    rows = sorter.read_review(s.review / "review_queue.csv")
    for r in rows:
        r["approved_code"] = "TEM"
    sorter.write_review(s, rows)


def test_one_copy_that_fails_does_not_stop_the_rest(desk, monkeypatch):
    for n in "123":
        say(desk, f"{n}.txt", f"Recording {n}. " * 5)
    run(desk, BOOKS, client=FakeClient(ans(0.5)))
    approve_all(desk)
    real = sorter.safe_copy

    def locked(src, *rest):
        if src.name == "2.txt":
            raise PermissionError("in use")
        return real(src, *rest)
    monkeypatch.setattr(sorter, "safe_copy", locked)
    got = apply_review(desk, BOOKS)
    assert got["filed"] == 2 and len(got["problems"]) == 1 and "2.txt" in got["problems"][0]
    monkeypatch.undo()
    assert apply_review(desk, BOOKS)["filed"] == 1 and filed(desk) == ["1.txt", "2.txt", "3.txt"]


def test_a_list_left_open_in_excel_does_not_lose_the_filing(desk, monkeypatch):
    say(desk, "a.txt")
    run(desk, BOOKS, client=FakeClient(ans(0.5)))
    approve_all(desk)

    def in_excel(*_):
        raise PermissionError("in use")
    monkeypatch.setattr(sorter, "write_review", in_excel)
    got = apply_review(desk, BOOKS)
    assert got["filed"] == 1 and "close it" in got["problems"][0]
    [entry] = json.loads((desk.state / "processed.json").read_text("utf-8"))["files"].values()
    assert entry["status"] == "filed"
    monkeypatch.undo()
    apply_review(desk, BOOKS)
    assert filed(desk) == ["a.txt"] and sorter.read_review(desk.review / "review_queue.csv")[0]["done"]


def test_two_folders_that_fit_are_not_guessed_between(tmp_path):
    for name in "one/Harbor Lights", "two/WH1 Harbor":
        (tmp_path / name).mkdir(parents=True)
    s = Settings({"book_roots": ["one", "two"]}, tmp_path)
    assert not resolve_books(s, [{"code": "WH1", "title": "Harbor"}])[0].get("folder")
    s.book_roots = s.book_roots[1:]
    assert resolve_books(s, [{"code": "WH1", "title": "Harbor"}])[0]["folder"].endswith("WH1 Harbor")


def test_a_recording_replaced_during_the_call_is_not_filed_by_the_old_answer(desk):
    path = say(desk, "Walk.txt")
    client = FakeClient(ans())
    ask = client.messages.create

    def slow(**kw):
        path.write_text("A phone call about something else entirely, nothing to do with a book.", "utf-8")
        return ask(**kw)
    client.messages.create = slow
    got = run(desk, BOOKS, client=client)
    assert got["filed"] == 0 and got["to_review"] == 1 and filed(desk) == []
    [entry] = json.loads((desk.state / "processed.json").read_text("utf-8"))["files"].values()
    assert "approve" not in entry["why_in_review"] and "next run" in entry["why_in_review"]


# The page on this computer. It needs the recording library beside it.

@pytest.fixture
def queue(tmp_path):
    pytest.importorskip("rcc")
    from plaud_sorter.intake import Intake
    for name in "inbox", "blue":
        (tmp_path / name).mkdir()
    q = Intake(Settings({}, tmp_path), [dict(code="BLUE", title="The Blue Garden", folder=str(tmp_path / "blue"))],
               tmp_path / "fixture.sqlite")
    yield q
    q.db.close()


def test_what_was_left_unfiled_can_always_be_brought_back(queue):
    from plaud_sorter.review import page
    items = json.dumps({"transcript": {"source": "0/x.txt", "name": "x.txt", "digest": "0", "ext": ".txt", "size": 1}})
    info = json.dumps({"title": "x", "proposal": None, "evidence": {}})
    with queue.db:
        for n in range(31):
            queue.db.execute("INSERT INTO jobs(id,items,info,state,project,folder) VALUES(?,?,?,?,?,?)",
                             (f"{n:064x}", items, info, "filed" if n else "left", "BLUE" if n else None, "blue" if n else None))
    html = page(queue)
    assert html.count('value="reopen"') == 1 and "Finished · 31" in html


@pytest.mark.parametrize("now", ["sub/a.txt", "renamed.txt"])
def test_an_export_that_moved_is_filed_from_its_new_place(queue, tmp_path, now):
    (tmp_path / "inbox/sub").mkdir()
    old = tmp_path / "inbox/a.txt"
    old.write_text("Notes for the garden.", "utf-8")
    queue.import_all()
    old.rename(tmp_path / "inbox" / now)
    assert queue.import_all() == {"new": 0, "known": 1, "problems": []}
    [job] = queue.rows()
    queue.route(job["id"], "BLUE")
    assert [p.name for p in (tmp_path / "blue").rglob("*.txt")] == [Path(now).name]


def test_an_export_that_moved_is_found_though_another_took_its_name(queue, tmp_path):
    (tmp_path / "inbox/sub").mkdir()
    old = tmp_path / "inbox/a.txt"
    old.write_text("Notes for the garden.", "utf-8")
    queue.import_all()
    [job] = queue.rows()
    old.rename(tmp_path / "inbox/sub/a.txt")
    old.write_text("A corrected export about the garden.", "utf-8")
    queue.import_all()
    queue.route(job["id"], "BLUE")
    assert [p.read_text("utf-8") for p in (tmp_path / "blue").rglob("*.txt")] == ["Notes for the garden."]


def test_a_failed_import_is_not_called_an_empty_folder(queue, tmp_path):
    from plaud_sorter.review import serve
    (tmp_path / "inbox/blank.txt").write_text("   ", "utf-8")
    server = serve(queue)
    port = server.server_port
    got = []

    def ask():
        req = urllib.request.Request(f"http://127.0.0.1:{port}/", urllib.parse.urlencode({"action": "import"}).encode(),
                                     {"Origin": f"http://127.0.0.1:{port}"})
        got.append(urllib.request.urlopen(req, timeout=10).read().decode())
    t = threading.Thread(target=ask)
    t.start()
    server.handle_request()  # here, because the queue's database belongs to this thread
    t.join()
    server.server_close()
    assert "Nothing was brought in" in got[0] and "blank.txt" in got[0] and "were found" not in got[0]


def test_a_filing_done_while_the_list_was_open_is_not_undone_by_a_newer_recording(desk, monkeypatch):
    path = say(desk, "a.txt")
    run(desk, BOOKS, client=FakeClient(ans(0.5)))
    approve_all(desk)
    monkeypatch.setattr(sorter, "write_review", lambda *_: (_ for _ in ()).throw(PermissionError("in use")))
    apply_review(desk, BOOKS)
    monkeypatch.undo()
    path.write_text("Another recording that took the same name.", "utf-8")
    got = apply_review(desk, BOOKS)
    [row] = sorter.read_review(desk.review / "review_queue.csv")
    assert row["done"].startswith("filed to TEM") and got["filed"] == 0 and got["problems"] == []


def test_a_read_only_replacement_does_not_stay_in_the_book(tmp_path):
    src, book = tmp_path / "a.txt", tmp_path / "book"
    src.write_text("other words", "utf-8")
    src.chmod(0o444)
    with pytest.raises(sorter.Replaced):
        sorter.safe_copy(src, book, "0" * 64)
    assert list(book.iterdir()) == []


def test_a_folder_that_refuses_a_look_does_not_stop_the_rest(desk, monkeypatch):
    for n in "12":
        say(desk, f"{n}.txt", f"Recording {n}. " * 5)
    run(desk, BOOKS, client=FakeClient(ans(0.5)))
    approve_all(desk)
    real = Path.exists

    def refused(self, **k):
        if self.name == "1.txt":
            raise PermissionError(13, "refused")
        return real(self, **k)
    monkeypatch.setattr(Path, "exists", refused)
    assert apply_review(desk, BOOKS)["filed"] >= 1


def test_the_same_root_listed_twice_is_one_place(tmp_path):
    (tmp_path / "Books/WH1 Harbor").mkdir(parents=True)
    s = Settings({"book_roots": ["Books", "./Books/../Books"]}, tmp_path)
    assert resolve_books(s, [{"code": "WH1", "title": "Harbor"}])[0].get("folder")


def test_a_new_file_name_is_looked_at_again(queue, tmp_path):
    (tmp_path / "red").mkdir()
    queue.catalog["RED"] = dict(code="RED", title="The Red House", folder=str(tmp_path / "red"))
    old = tmp_path / "inbox/BLUE.txt"
    old.write_text("Some words.", "utf-8")
    queue.import_all()
    [job] = queue.rows()
    assert json.loads(job["info"])["proposal"] == "BLUE"
    old.rename(tmp_path / "inbox/RED.txt")
    queue.import_all()
    [job] = queue.rows()
    assert json.loads(job["info"])["proposal"] == "RED"


def test_an_unreadable_file_at_the_old_name_does_not_stop_the_new_one(queue, tmp_path, monkeypatch):
    from plaud_sorter import intake
    (tmp_path / "inbox/sub").mkdir()
    old = tmp_path / "inbox/a.txt"
    old.write_text("Notes for the garden.", "utf-8")
    queue.import_all()
    old.rename(tmp_path / "inbox/sub/a.txt")
    old.write_text("held", "utf-8")
    real = intake.sha256_file

    def held(path):
        if Path(path) == old:
            raise PermissionError(13, "in use")
        return real(path)
    monkeypatch.setattr(intake, "sha256_file", held)
    queue.import_all()
    [job] = queue.rows()
    queue.route(job["id"], "BLUE")
    assert [p.read_text("utf-8") for p in (tmp_path / "blue").rglob("*.txt")] == ["Notes for the garden."]
