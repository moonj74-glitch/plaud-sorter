"""Claude Code PC seat (claude-opus-5-6), 2027-01-01. Made-up files only."""
import os

from plaud_sorter.sorter import safe_copy
from plaud_sorter.util import sha256_file


def test_a_finished_copy_counts_even_when_the_working_folder_is_held(tmp_path, monkeypatch):
    source = tmp_path / "walk.txt"
    source.write_text("a made-up recording")

    def held(*_, **__):  # as a sync program does for a moment
        raise PermissionError("in use")
    monkeypatch.setattr(os, "rmdir", held)
    target, what = safe_copy(source, tmp_path / "Book", sha256_file(source))
    assert what == "copied" and target.read_text() == "a made-up recording"
