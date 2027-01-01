from plaud_sorter import sorter
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import ans, desk, say


def test_accent_does_not_turn_one_title_into_another(desk):
    books = [{"code": "SEA", "title": "Café"}, {"code": "POND", "title": "Cafè"}]
    wrong = desk.book_roots[0] / books[1]["title"]
    wrong.mkdir()
    say(desk, "sea.txt", "Café, the chapter about coffee at sea.")
    result = sorter.run(desk, books, client=FakeClient(ans(code="SEA")))
    assert result["to_review"] == 1, list(wrong.rglob("*.txt"))
