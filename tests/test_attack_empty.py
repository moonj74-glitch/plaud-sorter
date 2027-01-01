from plaud_sorter import sorter
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import BOOKS, ans, desk, say


def test_distinct_empty_exports_are_each_accounted_for(desk):
    say(desk, "morning.txt", "")
    say(desk, "evening.txt", "")
    client = FakeClient(ans())
    sorter.run(desk, BOOKS, client=client)
    assert not client.calls
    log = (desk.review / "filing_log.csv").read_text("utf-8")
    assert "morning.txt" in log and "evening.txt" in log
