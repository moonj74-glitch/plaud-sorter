from plaud_sorter import sorter
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import BOOKS, ans, desk, say


def test_short_note_is_not_logged_as_empty(desk):
    say(desk, "idea.txt", "TEM: cut chapter 2.")
    sorter.run(desk, BOOKS, client=FakeClient(ans()))
    log = (desk.review / "filing_log.csv").read_text("utf-8")
    assert "empty file" not in log
