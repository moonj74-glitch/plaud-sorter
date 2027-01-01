import errno

import pytest

from plaud_sorter import sorter
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import BOOKS, ans, desk, say


def test_full_state_disk_after_answer_does_not_repeat_call(desk, monkeypatch):
    say(desk, "walk.txt")
    client = FakeClient(ans())

    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "state disk full")

    with monkeypatch.context() as m:
        m.setattr(sorter, "atomic_write_json", full)
        m.setattr(sorter.Budget, "record", full)
        with pytest.raises(OSError, match="state disk full"):
            sorter.run(desk, BOOKS, client=client)
    assert len(client.calls) == 1
    sorter.run(desk, BOOKS, client=client)
    assert len(client.calls) == 1
