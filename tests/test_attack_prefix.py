from plaud_sorter import sorter
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import ans, desk, say


def test_short_title_cannot_claim_another_books_exact_folder(desk):
    books = [{"code": "BAY", "title": "Harbor"}, {"code": "LIT", "title": "Harbor Lights"}]
    wrong = desk.book_roots[0] / "Harbor Lights"
    wrong.mkdir()
    say(desk, "bay.txt", "Harbor chapter two, the abandoned pier.")
    result = sorter.run(desk, books, client=FakeClient(ans(code="BAY")))
    assert result["to_review"] == 1, list(wrong.rglob("*.txt"))
