from plaud_sorter import sorter
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import BOOKS, ans, desk, say


def test_legacy_approval_does_not_file_a_replacement(desk):
    say(desk, "walk.txt")
    books = BOOKS + [{"code": "SEA", "title": "Sea Glass"}]
    client = FakeClient(ans(0.4), ans(0.5, "SEA"))
    sorter.run(desk, books, client=client)
    rows = sorter.read_review(desk.review / "review_queue.csv")
    rows[0].update(sha256="", approved_code="TEM")  # pre-digest approval
    sorter.write_review(desk, rows)
    say(desk, "walk.txt", "Sea Glass, chapter two about the beach.")
    sorter.run(desk, books, client=client)
    assert sorter.apply_review(desk, books)["filed"] == 0
