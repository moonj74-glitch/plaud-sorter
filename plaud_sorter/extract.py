"""Read text out of .docx, .pdf, .txt, .md and .srt files (read-only)."""
from __future__ import annotations

from io import BytesIO
from pathlib import Path

TEXT_EXTS = {".txt", ".md", ".markdown", ".srt", ".vtt"}


class Unsupported(Exception):
    pass


def decode_text(raw: bytes) -> str:
    """UTF-16 only when the file says so (a byte-order mark), or when it plainly is (every other byte zero in
    ordinary text). PS-4 (Round 5): any even-length Windows "ANSI" file used to decode as UTF-16 and come out as
    Chinese characters, which were then filed as good. Otherwise UTF-8, then Windows-1252."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    if len(raw) >= 4 and len(raw) % 2 == 0:
        sample = raw[:4000]
        odd, even = sample[1::2], sample[0::2]
        for zeros, kind in ((odd, "utf-16-le"), (even, "utf-16-be")):
            if zeros.count(0) >= 0.9 * len(zeros):
                try:
                    return raw.decode(kind)
                except UnicodeDecodeError:
                    break
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def as_it_reads(document) -> None:
    """Changes the opened document, in memory only, to what it says with its tracked changes accepted.

    python-docx passes over text that a tracked insertion, a content control, a smart tag or a simple field holds, and
    over text boxes, without a word: "The harbor was not safe" with "not" just inserted came out as "The harbor was safe"."""
    from docx.oxml.ns import qn

    body = document.element.body
    # Word's second copy of a text box, for old versions. (python-docx does not know this prefix.)
    fallback = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
    for gone in list(body.iter(qn("w:del"), qn("w:moveFrom"), fallback)):
        if gone.getparent() is not None:
            gone.getparent().remove(gone)
    settings = {qn(f"w:{name}") for name in ("sdtPr", "sdtEndPr", "smartTagPr", "customXmlPr")}
    for holder in list(body.iter(*(qn(f"w:{name}") for name in ("ins", "moveTo", "sdt", "sdtContent", "smartTag",
                                                                "customXml", "fldSimple")))):
        parent = holder.getparent()
        at = parent.index(holder)
        parent.remove(holder)
        for child in reversed([c for c in holder if c.tag not in settings]):
            parent.insert(at, child)
    for box in reversed(list(body.iter(qn("w:txbxContent")))):  # its paragraphs follow the one it is anchored in
        anchor = box.getparent()
        while anchor is not None and anchor.tag != qn("w:p"):
            anchor = anchor.getparent()
        for child in reversed(list(box)) if anchor is not None else ():
            anchor.addnext(child)


def extract_text(path: Path | BytesIO) -> str:
    """Read a path or a named in-memory snapshot of an export."""
    ext = Path(path.name).suffix.lower()
    source = str(path) if isinstance(path, Path) else path
    if ext in TEXT_EXTS:
        return decode_text(path.read_bytes() if isinstance(path, Path) else path.read())
    if ext == ".docx":
        import docx  # python-docx

        d = docx.Document(source)
        as_it_reads(d)
        parts = [p.text for p in d.paragraphs]
        for table in d.tables:
            for row in table.rows:
                parts.append(" | ".join(c.text for c in row.cells))
        return "\n".join(parts)
    if ext == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(source)
        pages = []
        for i, page in enumerate(reader.pages, 1):
            try:
                pages.append(page.extract_text() or "")
            except Exception:  # damaged page: keep going
                pages.append(f"[page {i} could not be read]")
        return "\n".join(pages)
    raise Unsupported(f"no text reader for {ext} files")


def fit_text(text: str, max_chars: int) -> tuple[str, bool]:
    """Return text that fits in max_chars. Long texts keep the start, a
    middle sample and the end, with a clear marker, and report partial=True."""
    if len(text) <= max_chars:
        return text, False
    third = max_chars // 3
    mid = len(text) // 2
    marker = "\n\n[... {} characters left out here; this file was too long to send whole ...]\n\n"
    head = text[:third]
    middle = text[mid - third // 2: mid + third // 2]
    tail = text[-third:]
    skipped1 = mid - third // 2 - third
    skipped2 = len(text) - third - (mid + third // 2)
    return head + marker.format(skipped1) + middle + marker.format(skipped2) + tail, True
