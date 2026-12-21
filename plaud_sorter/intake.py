"""Optional offline review queue. No provider, background worker, or portal restart."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from .extract import TEXT_EXTS, extract_text
from .util import sha256_file

AUDIO = {'.wav', '.m4a', '.mp3', '.flac', '.webm', '.ogg'}
TEXT = TEXT_EXTS | {'.pdf', '.docx'}


def suggest(text, books):
    """Local evidence only. A tie or a weak signal is left for the reader."""
    words = re.findall(r'\w+', text.casefold())
    haystack = ' ' + ' '.join(words) + ' '
    hits = {}
    for book in books:
        code = book['code']
        evidence = []
        if re.search(r'(?<!\w)' + re.escape(code) + r'(?!\w)', text):
            evidence.append('project code ' + code)
        for term in [book['title'], *book.get('aliases', [])]:
            phrase = ' '.join(re.findall(r'\w+', term.casefold()))
            if len(phrase) >= 5 and ' ' + phrase + ' ' in haystack:
                evidence.append(term)
        if evidence:
            hits[code] = list(dict.fromkeys(evidence))
    return {'proposal': next(iter(hits)) if len(hits) == 1 else None, 'evidence': hits}


def publish_copy(src, dest, digest):
    """Copy into an exclusive temporary file on the destination volume.
    An existing target is reusable only if its complete bytes agree.
    """
    if dest.is_symlink():
        raise ValueError('Linked destination. Choose a regular folder.')
    if dest.exists():
        if dest.is_file() and sha256_file(dest) == digest:
            return
        raise ValueError('Destination differs. Keep both files and check the project folder.')
    if not src.is_file() or src.is_symlink():
        raise ValueError('Original missing or moved. Restore the selected file and retry.')
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            with src.open('rb') as inp:
                while block := inp.read(1024 * 1024):
                    f.write(block)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        if sha256_file(temp) != digest:
            raise ValueError('The source changed. Review the new export separately.')
        os.link(temp, dest)
    finally:
        temp.unlink(missing_ok=True)


class Intake:
    def __init__(self, settings, books, database):
        self.settings = settings
        self.catalog = {b['code']: b for b in books}
        if len(self.catalog) != len(books):
            raise ValueError('Duplicate project codes in catalog.')
        self.database = Path(database).resolve()
        self.root = settings.state / 'intake-v1'
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.root / 'queue.db')
        self.db.row_factory = sqlite3.Row
        self.db.execute('''CREATE TABLE IF NOT EXISTS jobs(
          id TEXT PRIMARY KEY, items TEXT, info TEXT, state TEXT,
          project TEXT, folder TEXT, error TEXT, recording INTEGER, dbpath TEXT)''')
        self.db.commit()

    def choices(self):
        return {f'{i}/{p.name}': p for i, root in enumerate(self.settings.inbox)
                if root.is_dir() for p in sorted(root.iterdir()) if p.is_file()
                and not p.is_symlink() and p.suffix.lower() in AUDIO | TEXT}

    def rows(self):
        return [dict(r) for r in self.db.execute('SELECT * FROM jobs ORDER BY rowid DESC')]

    def stage(self, selected, metadata=None):
        from rcc.audio_validation import validate_audio_upload
        metadata = {} if metadata is None else metadata
        if not isinstance(metadata, dict) or set(metadata) - {'title', 'sha256'}:
            raise ValueError('Expected a title and optional audio SHA-256.')
        title = metadata.get('title', '')
        if not isinstance(title, str) or len(title) > 200 or any(ord(c) < 32 for c in title):
            raise ValueError('Use a short, single-line title.')
        files = self.choices()
        if not selected or len(selected) > 2 or any(x not in files for x in selected):
            raise ValueError('Select an export from the current inbox.')
        items, text = {}, ''
        for token in selected:
            src = files[token]
            ext = src.suffix.lower()
            kind = 'audio' if ext in AUDIO else 'transcript'
            if kind in items:
                raise ValueError('Select one recording and one transcript at most.')
            size = src.stat().st_size
            if not 0 < size <= (256 if kind == 'audio' else 16) * 1024**2:
                raise ValueError('Empty or too large. Limit audio to 256 MB and documents to 16 MB.')
            digest = sha256_file(src)
            if kind == 'audio':
                validate_audio_upload(src.read_bytes(), ext, size)
            else:
                try:
                    text = extract_text(src)
                except Exception as e:
                    raise ValueError('Transcript could not be read. Re-export it and retry.') from e
                if not text.strip() or '\x00' in text or '\ufffd' in text:
                    raise ValueError('Missing or damaged transcript. Re-export as UTF-8.')
            items[kind] = dict(source=token, name=src.name, digest=digest, ext=ext, size=size)
        if 'sha256' in metadata and ('audio' not in items or metadata['sha256'] != items['audio']['digest']):
            raise ValueError('Recording hash does not match its metadata.')
        identity = '|'.join(k + ':' + items[k]['digest'] for k in sorted(items))
        job = hashlib.sha256(identity.encode()).hexdigest()
        info = dict(title=title, **suggest(' '.join([title, *[x['name'] for x in items.values()], text]), self.catalog.values()))
        with self.db:
            created = self.db.execute('INSERT OR IGNORE INTO jobs(id,items,info,state) VALUES(?,?,?,?)',
                                      (job, json.dumps(items), json.dumps(info), 'review')).rowcount
        return job, bool(created)

    def route(self, job, code):
        row = self.db.execute('SELECT * FROM jobs WHERE id=?', (job,)).fetchone()
        if not row or code not in self.catalog or not self.catalog[code].get('folder'):
            raise ValueError('Select a project with a configured folder.')
        folder = Path(self.catalog[code]['folder'])
        if not folder.is_dir() or folder.is_symlink():
            raise ValueError('Project folder unavailable. Check its location.')
        sub = self.settings.subfolder
        if not sub or Path(sub).name != sub or sub in {'.', '..'} or '/' in sub or '\\' in sub:
            raise ValueError('Use one local subfolder name.')
        dest = folder.resolve() / sub
        if dest.is_symlink() or dest.resolve().parent != folder.resolve():
            raise ValueError('Project subfolder is linked. Check the destination.')
        if row['project'] and (row['project'],row['folder'],row['dbpath']) != (code,str(dest),str(self.database)):
            raise ValueError('Retry must use the originally confirmed project and library.')
        if row['state'] == 'filed':
            return row['recording']
        with self.db:
            changed = self.db.execute("""UPDATE jobs SET state='copying', project=?,folder=?,dbpath=?,error=NULL
                WHERE id=? AND (project IS NULL OR (project=? AND folder=? AND dbpath=?)) AND state!='filed'""",
                (code,str(dest),str(self.database),job,code,str(dest),str(self.database))).rowcount
            if not changed:
                raise ValueError('Queue changed. Refresh before continuing.')
        try:
            dest.mkdir(exist_ok=True)
            paths = {}
            items = json.loads(row['items'])
            for kind, item in items.items():
                src = self.choices().get(item['source'])
                out = dest / (kind + '-' + item['digest'] + item['ext'])
                if src is None and not out.exists():
                    raise ValueError('Original is missing. Restore it before retrying.')
                publish_copy(src, out, item['digest'])
                paths[kind] = out
            rid = self.register(paths, items) if 'audio' in paths else None
            with self.db:
                self.db.execute("UPDATE jobs SET state='filed',recording=?,error=NULL WHERE id=?", (rid,job))
            return rid
        except Exception as e:
            with self.db:
                self.db.execute("UPDATE jobs SET state='retry',error=? WHERE id=?", (str(e),job))
            raise

    def register(self, paths, items):
        from rcc.storage import Store
        from rcc.database_lock import DatabaseLock
        lock = DatabaseLock(self.database).acquire()
        try:
            with closing(Store(self.database)) as store:
                audio = items['audio']
                row = store.find_by_sha(audio['digest'])
                if row is None:
                    row = store.add_recording(audio['name'], paths['audio'], audio['digest'])
                if row['status'] == 'changed' or sha256_file(Path(row['path'])) != audio['digest']:
                    raise ValueError('Existing RCC audio changed. Check the library before retrying.')
                rid = row['id']
                if 'transcript' in paths:
                    text = extract_text(paths['transcript'])
                    prior = store.segments(rid)
                    if prior and (len(prior) != 1 or prior[0]['text'] != text):
                        raise ValueError('RCC already has another transcript. Both copies kept. Review before linking.')
                    if not prior:
                        # Single untimed import. Never estimate speech timings or overwrite labels.
                        store.replace_segments(rid, [dict(start=0, end=0, text=text)])
                    store.set_status(rid, 'transcribed')
                return rid
        finally:
            lock.release()
