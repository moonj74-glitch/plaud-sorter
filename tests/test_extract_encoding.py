"""PS-4 (Round 5): a Windows "ANSI" text file with one accented letter was read as Chinese characters when its
length was even, and filed as good. Made-up text only."""
import pytest

from plaud_sorter.extract import extract_text


@pytest.mark.parametrize("text", ["Notes from the café about chapter three.", "Notes from the café about chapter three!!"])
def test_ansi_text_reads_as_written_at_even_and_odd_lengths(tmp_path, text):
    p = tmp_path / "walk.txt"
    p.write_bytes(text.encode("cp1252"))
    assert extract_text(p) == text


@pytest.mark.parametrize("enc", ["utf-16", "utf-16-le", "utf-16-be", "utf-8", "utf-8-sig"])
def test_unicode_files_still_read(tmp_path, enc):
    text = "Notes from the caf\u00e9 about chapter three."
    p = tmp_path / "walk.txt"
    p.write_bytes(text.encode(enc))
    assert extract_text(p) == text
