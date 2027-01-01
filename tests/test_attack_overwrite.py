from plaud_sorter import sorter
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import BOOKS, ans, desk, say


def test_sync_arrival_is_not_overwritten(desk, monkeypatch):
    src = say(desk, "walk.txt")
    target = desk.book_roots[0] / BOOKS[0]["title"] / desk.subfolder / src.name
    copy = sorter.shutil.copyfile

    def race(source, dest, **kwargs):
        # Sync delivers a different file after the name check, before copying.
        target.write_bytes(b"Other author's chapter")
        return copy(source, dest, **kwargs)

    monkeypatch.setattr(sorter.shutil, "copyfile", race)
    sorter.run(desk, BOOKS, client=FakeClient(ans()))
    assert target.read_bytes() == b"Other author's chapter"
