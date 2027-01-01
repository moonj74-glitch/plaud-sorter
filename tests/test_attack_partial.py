import pytest

from plaud_sorter import sorter
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import BOOKS, ans, desk, say


def test_interruption_never_exposes_a_partial_final_name(desk, monkeypatch):
    src = say(desk, "walk.txt")

    def interrupt(source, dest, **kwargs):
        with open(dest, "xb") as out:
            out.write(src.read_bytes()[:8])
        raise KeyboardInterrupt

    monkeypatch.setattr(sorter.shutil, "copyfile", interrupt)
    with pytest.raises(KeyboardInterrupt):
        sorter.run(desk, BOOKS, client=FakeClient(ans()))
    for path in desk.book_roots[0].rglob(src.name):
        assert path.read_bytes() == src.read_bytes()
