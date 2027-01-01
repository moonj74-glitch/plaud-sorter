from plaud_sorter import sorter
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import BOOKS, ans, desk, say


def test_answer_belongs_to_the_bytes_actually_read(desk, monkeypatch):
    src = say(desk, "walk.txt", "Sea Glass chapter three, a walk on the beach.")
    original = src.read_bytes()
    extract = sorter.extract_text

    def temporary_export(path):
        # A sync conflict briefly exposes another version during extraction.
        say(desk, src.name, "The Excluded Middle chapter two, a logic puzzle.")
        try:
            return extract(path)
        finally:
            src.write_bytes(original)

    monkeypatch.setattr(sorter, "extract_text", temporary_export)
    client = FakeClient(ans())
    sorter.run(desk, BOOKS, client=client)
    if client.calls and "logic puzzle" in str(client.calls[0]["messages"]):
        assert not list(desk.book_roots[0].rglob(src.name))
