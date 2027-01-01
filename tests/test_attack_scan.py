from plaud_sorter import sorter
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import BOOKS, ans, desk, say


def test_lost_subfolder_is_reported(desk, monkeypatch, caplog):
    folder = desk.inbox[0] / "Tuesday"
    folder.mkdir()
    say(desk, "Tuesday/walk.txt")
    scan = sorter.os.scandir

    def vanished(path):
        if str(path) == str(folder):
            raise FileNotFoundError(2, "folder disappeared", str(folder))
        return scan(path)

    monkeypatch.setattr(sorter.os, "scandir", vanished)
    result = sorter.run(desk, BOOKS, client=FakeClient(ans()))
    assert result["failed"] or "Tuesday" in caplog.text, result
