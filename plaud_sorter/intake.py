"""Optional offline review queue. No provider, background worker, or portal restart.

Files are only ever read from the export folder and copied to a project folder. Nothing is moved,
renamed, overwritten or deleted. Every copy is checked byte for byte before it counts as filed.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import unicodedata
from contextlib import closing
from pathlib import Path

from .extract import TEXT_EXTS, extract_text
from .util import sha256_file

MAX_LISTED = 5000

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


def pair_key(token):
    """What a recording and its transcript have in common. Windows treats "Walk" and "WALK" as one name, so they pair
    there. An accent can be stored in two ways, and both are the same name everywhere."""
    return unicodedata.normalize('NFC', os.path.normcase(unicodedata.normalize('NFC', str(Path(token).with_suffix('')))))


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
        try:
            os.link(temp, dest)
        except OSError:
            # Some drives (exFAT, some network shares) have no hard links. A Windows rename is also
            # all-or-nothing and refuses to replace an existing file; elsewhere the error stands.
            if os.name != 'nt' or dest.exists():
                raise
            os.rename(temp, dest)
    finally:
        temp.unlink(missing_ok=True)


def free_name(folder, name, digest):
    """The export's own name, or "name (copy 2).ext" when a different file already has it.
    An identical file that is already there is reused, so a retry never makes a second copy."""
    first = Path(name)
    n = 1
    while True:
        out = folder / (first.name if n == 1 else f'{first.stem} (copy {n}){first.suffix}')
        if not out.exists() and not out.is_symlink():
            return out
        if out.is_file() and not out.is_symlink() and sha256_file(out) == digest:
            return out
        n += 1


def plain(exc):
    """What went wrong, in words that say what to do next."""
    code = getattr(exc, 'errno', None)
    if code == errno.ENOSPC or 'disk full' in str(exc).lower():
        return 'The disk is full, so the copy was not finished. Free some space, then retry.'
    if isinstance(exc, PermissionError):
        return 'Windows would not allow this file or folder to be used. Close other programs that have it open, then retry.'
    if isinstance(exc, FileNotFoundError):
        return 'A file or folder is missing. Check that the export and the project folder are still there, then retry.'
    if isinstance(exc, RuntimeError):
        return 'Recording Command Center is using this library right now. Wait or close it, then retry.'
    if isinstance(exc, OSError):
        return f'The copy was interrupted ({exc.strerror or exc}). Nothing was lost. Retry.'
    return str(exc)



TWO_TRANSCRIPTS = 'RCC already has another transcript.'  # the one stop that keep_both() answers (PS-5)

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
        have = {r[1] for r in self.db.execute('PRAGMA table_info(jobs)')}
        if 'placed' not in have:  # queues made by the first version of this screen
            self.db.execute('ALTER TABLE jobs ADD COLUMN placed TEXT')
        self.db.execute('CREATE TABLE IF NOT EXISTS seen(token TEXT PRIMARY KEY, stamp TEXT, job TEXT)')
        self.db.commit()

    def choices(self):
        out = {}
        self.more = False  # PS-7: True when the folder holds more than MAX_LISTED; the page says so
        for i, root in enumerate(self.settings.inbox):
            if not root.is_dir():
                continue
            for at, folders, names in os.walk(root):
                folders[:] = sorted(d for d in folders if not d.startswith('.'))
                for name in sorted(names):
                    f = Path(at) / name
                    if (f.suffix.lower() in AUDIO | TEXT and not name.startswith(('.', '~$'))
                            and f.is_file() and not f.is_symlink()):
                        if len(out) >= MAX_LISTED:
                            self.more = True
                            return out
                        out[f'{i}/{f.relative_to(root).as_posix()}'] = f
        return out

    def import_all(self):
        """Put every new export in the queue. A recording and a transcript with the same name in the same
        folder travel together. Returns counts and, for each file that could not be read, why."""
        files = self.choices()
        groups = {}
        for token, f in files.items():
            groups.setdefault(pair_key(token), []).append(token)
        report = {'new': 0, 'known': 0, 'problems': []}
        for tokens in groups.values():
            audio = [t for t in tokens if files[t].suffix.lower() in AUDIO]
            text = [t for t in tokens if t not in audio]
            if len(audio) > 1 or len(text) > 1:
                report['problems'].append((files[tokens[0]].stem, 'Several files share this name. Pair them by hand below.'))
                continue
            chosen = audio + text
            try:
                stamp = '|'.join(f'{t}:{files[t].stat().st_size}:{files[t].stat().st_mtime_ns}' for t in chosen)
                was = self.db.execute('SELECT stamp, job FROM seen WHERE token=?', (chosen[0],)).fetchone()
                if was and was['stamp'] == stamp:
                    # A synced replacement can retain both the size and modification time.
                    previous = self.db.execute('SELECT items FROM jobs WHERE id=?', (was['job'],)).fetchone()
                    if previous:
                        expected = {item['source']: item['digest'] for item in json.loads(previous['items']).values()}
                        if set(expected) == set(chosen) and all(
                                sha256_file(files[t]) == expected[t] for t in chosen):
                            report['known'] += 1
                            continue
                job, fresh = self.stage(chosen)
                with self.db:
                    self.db.execute('INSERT OR REPLACE INTO seen VALUES(?,?,?)', (chosen[0], stamp, job))
                report['new' if fresh else 'known'] += 1
            except Exception as e:
                report['problems'].append((files[chosen[0]].name, plain(e)))
        return report

    def earlier(self, digest):
        """What the scheduled sorter already decided about this exact transcript. Costs nothing: it only
        reads that program's own record."""
        try:
            files = json.loads((self.settings.state / 'processed.json').read_text(encoding='utf-8-sig'))['files']
            r = files.get(digest) or {}
            # PS-3 (Round 5): what Jason approved on the review list wins over what the sorter first suggested.
            chosen = str(r.get('approved_code') or '').strip().upper()
            if chosen == 'NONE':
                return None
            if chosen:
                code = next((c for c in self.catalog if c.upper() == chosen), None)
                if code is None:
                    return None
                return {'code': code, 'confidence': 1.0, 'second': '', 'reason': f'Jason chose {code} on the review list.',
                        'dest': r.get('dest') if r.get('status') == 'filed' else None, 'approved': True}
            code = r.get('suggested_code')
            if code not in self.catalog:
                return None
            return {'code': code, 'confidence': float(r.get('confidence') or 0), 'second': r.get('second_choice') or '',
                    'reason': str(r.get('reason') or '')[:400], 'dest': r.get('dest') if r.get('status') == 'filed' else None}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def propose(self, words, digest):
        """One suggestion, how sure it is, and why. Two sources that disagree leave the choice to the reader."""
        info = suggest(words, self.catalog.values())
        past = self.earlier(digest) if digest else None
        info['earlier'] = past
        named = info['proposal']
        if past and past.get('approved'):  # PS-3: Jason's own choice is not second-guessed by keywords
            info['proposal'], info['clear'] = past['code'], True
        elif past:
            firm = past['confidence'] >= self.settings.threshold and past['second'] not in self.catalog
            if past['code'] in info['evidence'] and firm:
                info['proposal'] = past['code']
            elif not info['evidence']:
                info['proposal'] = past['code']
            elif named and named != past['code']:
                info['proposal'] = None
            info['clear'] = bool(info['proposal']) and firm and past['code'] == info['proposal']
        else:
            info['clear'] = bool(named)
        return info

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
                    raise ValueError('This transcript is blank or damaged. Export it again.')
            items[kind] = dict(source=token, name=src.name, digest=digest, ext=ext, size=size)
        if 'sha256' in metadata and ('audio' not in items or metadata['sha256'] != items['audio']['digest']):
            raise ValueError('Recording hash does not match its metadata.')
        identity = '|'.join(k + ':' + items[k]['digest'] for k in sorted(items))
        job = hashlib.sha256(identity.encode()).hexdigest()
        info = dict(title=title, **self.propose(' '.join([title, *[x['name'] for x in items.values()], text]),
                                                items.get('transcript', {}).get('digest')))
        with self.db:
            created = self.db.execute('INSERT OR IGNORE INTO jobs(id,items,info,state) VALUES(?,?,?,?)',
                                      (job, json.dumps(items), json.dumps(info), 'review')).rowcount
            if not created:  # the same export, moved or renamed since: file it from where it is now
                def there(x):
                    try:
                        return x['source'] in files and sha256_file(files[x['source']]) == x['digest']
                    except OSError:
                        return False
                old = self.db.execute('SELECT items, info FROM jobs WHERE id=?', (job,)).fetchone()
                if not all(map(there, json.loads(old['items']).values())):
                    was = json.loads(old['info'])  # the file name counts as evidence, so a new name is looked at again
                    was.update(self.propose(' '.join([was['title'], *[x['name'] for x in items.values()], text]),
                                            items.get('transcript', {}).get('digest')))
                    self.db.execute("UPDATE jobs SET items=?, info=? WHERE id=? AND state!='filed'",
                                    (json.dumps(items), json.dumps(was), job))
        return job, bool(created)

    def destination(self, code):
        if code not in self.catalog or not self.catalog[code].get('folder'):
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
        return dest

    def leave(self, job):
        """Not for any project. Nothing is copied; it can be brought back."""
        with self.db:
            return bool(self.db.execute("UPDATE jobs SET state='left',error=NULL WHERE id=? AND state IN ('review','retry') AND project IS NULL", (job,)).rowcount)

    def keep_both(self, job):
        """PS-5 (Round 5): a corrected transcript for a recording already in the library stopped at "RCC already has
        another transcript" and could never be finished, left or moved. This is the way out: both transcripts stay
        (the library keeps its first one; the corrected copy stays in the project folder) and the item is done.
        Nothing is deleted or overwritten. Only for an item that stopped for exactly that reason."""
        row = self.db.execute('SELECT * FROM jobs WHERE id=?', (job,)).fetchone()
        if not row or row['state'] != 'retry' or TWO_TRANSCRIPTS not in (row['error'] or ''):
            return False
        info = json.loads(row['info'])
        info['kept_both'] = True
        rid = None
        items = json.loads(row['items'])
        if 'audio' in items:
            from rcc.storage import Store
            with contextlib.suppress(Exception), closing(Store(self.database)) as store:
                found = store.find_by_sha(items['audio']['digest'])
                rid = found['id'] if found else None
        with self.db:
            return bool(self.db.execute("UPDATE jobs SET state='filed',recording=?,error=NULL,info=? WHERE id=? AND state='retry'",
                                        (rid, json.dumps(info), job)).rowcount)

    def reopen(self, job):
        with self.db:
            return bool(self.db.execute("UPDATE jobs SET state='review' WHERE id=? AND state='left'", (job,)).rowcount)

    def route_clear(self):
        """File every item whose suggestion is clear and whose folder is ready. Stops for nothing; reports each."""
        from .sorter import load_state
        decisions = load_state(self.settings.state / 'processed.json')['files']
        done, problems = 0, []
        for r in self.rows():
            info = json.loads(r['info'])
            if r['state'] != 'review' or not info.get('clear') or not self.catalog.get(info['proposal'], {}).get('folder'):
                continue
            try:
                digest = json.loads(r['items']).get('transcript', {}).get('digest')
                latest = decisions.get(digest, {})
                code = latest.get('approved_code') or latest.get('suggested_code')
                if code and code.upper() != info['proposal'].upper():
                    problems.append((info['proposal'], f'The sorter now says {code}. Check the project before filing.'))
                    continue
                self.route(r['id'], info['proposal'])
                done += 1
            except Exception as e:
                problems.append((next(iter(json.loads(r['items']).values()))['name'], plain(e)))
        return done, problems

    def route(self, job, code, refile=False):
        row = self.db.execute('SELECT * FROM jobs WHERE id=?', (job,)).fetchone()
        if not row or row['state'] == 'left':
            raise ValueError('This item is not waiting to be filed. Refresh the page.')
        dest = self.destination(code)
        moving = refile and row['state'] == 'filed' and row['project'] != code
        if row['project'] and not moving and (row['project'],row['folder'],row['dbpath']) != (code,str(dest),str(self.database)):
            raise ValueError('Some copies are already in ' + str(row['project']) + '. Finish there first, then change the project.')
        if row['state'] == 'filed' and not moving:
            return row['recording']
        if moving:
            return self._refile(row, code, dest)
        with self.db:
            changed = self.db.execute("""UPDATE jobs SET state='copying', project=?,folder=?,dbpath=?,error=NULL
                WHERE id=? AND (project IS NULL OR (project=? AND folder=? AND dbpath=?)) AND state!='filed'""",
                (code,str(dest),str(self.database),job,code,str(dest),str(self.database))).rowcount
            if not changed:
                raise ValueError('Queue changed. Refresh before continuing.')
        placed = json.loads(row['placed'] or '{}')
        try:
            items = json.loads(row['items'])
            paths = self._copy(items, dest, placed, lambda: self._remember(job, placed))
            rid = self.register(paths, items) if 'audio' in paths else None
            with self.db:
                self.db.execute("UPDATE jobs SET state='filed',recording=?,error=NULL WHERE id=?", (rid,job))
            return rid
        except Exception as e:
            with self.db:
                self.db.execute("UPDATE jobs SET state='retry',error=? WHERE id=?", (plain(e),job))
                if not placed:  # nothing was copied, so the project can still be changed freely
                    self.db.execute('UPDATE jobs SET project=NULL,folder=NULL,dbpath=NULL WHERE id=?', (job,))
            raise

    def _remember(self, job, placed):
        with self.db:
            self.db.execute('UPDATE jobs SET placed=? WHERE id=?', (json.dumps(placed), job))

    def _copy(self, items, dest, placed, note):
        dest.mkdir(exist_ok=True)
        paths = {}
        choices = self.choices()
        for kind, item in items.items():
            old = Path(placed[kind]) if kind in placed else None
            if old and old.parent == dest and old.is_file() and sha256_file(old) == item['digest']:
                paths[kind] = old
                continue
            src = choices.get(item['source'])
            out = free_name(dest, item['name'], item['digest'])
            if src is None and not out.exists():
                raise ValueError('Original is missing. Restore it before retrying.')
            publish_copy(src, out, item['digest'])
            paths[kind] = out
            placed[kind] = str(out)
            note()
        return paths

    def _refile(self, row, code, dest):
        """Filed to the wrong project: make checked copies in the right one. The first copies stay where
        they are (this program never deletes), and the recording library keeps working."""
        items = json.loads(row['items'])
        placed = {}
        old = json.loads(row['placed'] or '{}')
        for kind, item in items.items():
            src = self.choices().get(item['source'])
            if src is None or sha256_file(src) != item['digest']:
                src = Path(old.get(kind, ''))
            if not src.is_file():
                raise ValueError('Neither the original nor the filed copy can be found. Nothing was changed.')
            dest.mkdir(exist_ok=True)
            out = free_name(dest, item['name'], item['digest'])
            publish_copy(src, out, item['digest'])
            placed[kind] = str(out)
        info = json.loads(row['info'])
        info['also_in'] = [*info.get('also_in', []), row['folder']]
        with self.db:
            self.db.execute('UPDATE jobs SET project=?,folder=?,placed=?,info=? WHERE id=?',
                            (code, str(dest), json.dumps(placed), json.dumps(info), row['id']))
        return row['recording']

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
                        raise ValueError(TWO_TRANSCRIPTS + ' Both copies kept. Review before linking.')
                    if not prior:
                        # Single untimed import. Never estimate speech timings or overwrite labels.
                        store.replace_segments(rid, [dict(start=0, end=0, text=text)])
                    store.set_status(rid, 'transcribed')
                return rid
        finally:
            lock.release()
