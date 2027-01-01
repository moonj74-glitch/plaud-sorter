from plaud_sorter import sorter
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import BOOKS, ans, desk, say


def test_permanently_over_budget_file_does_not_starve_next_note(desk):
    desk.monthly_cap = 0.60
    say(desk, "a.txt")
    say(desk, "b.txt", "Chapter notes. " * 8000)
    say(desk, "c.txt", "Chapter three, another short note on the train.")
    client = FakeClient(ans())
    first = sorter.run(desk, BOOKS, client=client)
    assert "monthly" in first["stopped_by_cap"]
    sorter.run(desk, BOOKS, client=client)
    assert list(desk.book_roots[0].rglob("c.txt"))
