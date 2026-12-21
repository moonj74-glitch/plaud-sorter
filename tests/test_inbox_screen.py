"""The recording inbox as a whole: bulk import, filing, changing your mind, and the page over real HTTP.
Every recording here is synthetic and every folder and database is disposable."""
import http.client
import json
import sqlite3
import threading
import wave
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode

import pytest

pytest.importorskip("rcc", reason="Needs the Recording Command Center source on PYTHONPATH")
from rcc.storage import Store

from plaud_sorter.intake import Intake, sha256_file
from plaud_sorter.review import page, serve
from plaud_sorter.sorter import Settings


def tone(path, level=1):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), 'wb') as f:
        f.setparams((1, 2, 8000, 0, 'NONE', ''))
        f.writeframes(bytes([level, 0]) * 800)


@pytest.fixture
def desk(tmp_path):
    for n in ['inbox', 'blue', 'oak']:
        (tmp_path / n).mkdir()
    books = [dict(code='BLUE', title='The Blue Garden', folder=str(tmp_path / 'blue')),
             dict(code='OAK', title='Oak Forest', folder=str(tmp_path / 'oak')),
             dict(code='NEW', title='New Lantern')]
    q = Intake(Settings({}, tmp_path), books, tmp_path / 'library.sqlite')
    yield q, tmp_path
    q.db.close()


def fill(root):
    tone(root / 'inbox' / 'walk one.wav', 1)
    (root / 'inbox' / 'walk one.txt').write_text('Notes for The Blue Garden, take one.')
    tone(root / 'inbox' / 'December' / 'walk one.wav', 2)
    (root / 'inbox' / 'December' / 'walk one.txt').write_text('Oak Forest, second walk.')
    (root / 'inbox' / 'loose.txt').write_text('Nothing in here names a project.')
    (root / 'inbox' / 'blank.txt').write_text('   ')
    (root / 'inbox' / '~$lock.docx').write_text('x')


def snap(root):
    return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob('*') if p.is_file()}


def by_title(q):
    return {next(iter(json.loads(r['items']).values()))['source']: r for r in q.rows()}


def test_import_everything_once_and_file_clear_matches(desk):
    q, root = desk
    fill(root)
    before = snap(root / 'inbox')
    got = q.import_all()
    assert got['new'] == 3 and [n for n, _ in got['problems']] == ['blank.txt']
    again = q.import_all()
    assert again['new'] == 0 and again['known'] == 3
    assert q.route_clear() == (2, [])
    # Filed under the export's own name, with the pair kept together.
    assert sorted(p.name for p in (root / 'blue' / 'Plaud Recordings').iterdir()) == ['walk one.txt', 'walk one.wav']
    assert sorted(p.name for p in (root / 'oak' / 'Plaud Recordings').iterdir()) == ['walk one.txt', 'walk one.wav']
    with closing(Store(q.database)) as db:
        assert len(db.list_recordings()) == 2 and db.search('second')
    assert q.route_clear() == (0, []) and len([r for r in q.rows() if r['state'] == 'review']) == 1
    assert snap(root / 'inbox') == before


def test_a_different_file_with_the_same_name_is_never_replaced(desk):
    q, root = desk
    fill(root)
    old = root / 'blue' / 'Plaud Recordings'
    old.mkdir()
    (old / 'walk one.txt').write_text('Something Jason wrote himself')
    q.import_all()
    q.route_clear()
    assert (old / 'walk one.txt').read_text() == 'Something Jason wrote himself'
    assert (old / 'walk one (copy 2).txt').read_text().startswith('Notes for')


def test_a_transcript_the_sorter_already_copied_is_not_copied_twice(desk):
    q, root = desk
    fill(root)
    src = root / 'inbox' / 'walk one.txt'
    old = root / 'blue' / 'Plaud Recordings'
    old.mkdir()
    (old / src.name).write_bytes(src.read_bytes())
    q.import_all()
    q.route_clear()
    assert sorted(p.name for p in old.iterdir()) == ['walk one.txt', 'walk one.wav']


@pytest.mark.parametrize('code,sure,second,text,proposal,clear', [
    ('OAK', 0.95, 'NONE', 'nothing named', 'OAK', True),
    ('OAK', 0.55, 'NONE', 'nothing named', 'OAK', False),
    ('OAK', 0.95, 'BLUE', 'nothing named', 'OAK', False),
    ('OAK', 0.95, 'NONE', 'all about The Blue Garden', None, False),
    ('BLUE', 0.95, 'NONE', 'The Blue Garden and Oak Forest', 'BLUE', True),
    ('NONE', 0.95, 'NONE', 'all about The Blue Garden', 'BLUE', True)])
def test_uses_the_sorters_earlier_answer_without_another_call(desk, code, sure, second, text, proposal, clear):
    q, root = desk
    f = root / 'inbox' / 'a.txt'
    f.write_text(text)
    q.settings.state.mkdir(parents=True, exist_ok=True)
    (q.settings.state / 'processed.json').write_text(json.dumps({'files': {sha256_file(f): dict(
        status='review', suggested_code=code, confidence=str(sure), second_choice=second, reason='It says so.')}}))
    q.import_all()
    info = json.loads(q.rows()[0]['info'])
    assert (info['proposal'], info['clear']) == (proposal, clear)


def test_leave_bring_back_and_refile(desk):
    q, root = desk
    fill(root)
    q.import_all()
    rows = by_title(q)
    loose, walk = rows['0/loose.txt']['id'], rows['0/walk one.wav']['id']
    assert q.leave(loose) and not q.leave(loose)
    with pytest.raises(ValueError):
        q.route(loose, 'OAK')
    assert q.reopen(loose)
    rid = q.route(walk, 'BLUE')
    assert not q.leave(walk)
    assert q.route(walk, 'OAK', refile=True) == rid
    # The first copies stay, so the library's own file keeps working.
    with closing(Store(q.database)) as db:
        assert len(db.list_recordings()) == 1 and Path(db.get(rid)['path']).is_file()
    assert (root / 'oak' / 'Plaud Recordings' / 'walk one.wav').is_file()
    assert (root / 'blue' / 'Plaud Recordings' / 'walk one.wav').is_file()
    assert 'Earlier copies are still in' in page(q)


def test_failure_before_any_copy_lets_you_choose_again(desk, monkeypatch):
    q, root = desk
    fill(root)
    q.import_all()
    walk = by_title(q)['0/walk one.wav']['id']
    import plaud_sorter.intake as m
    real = m.publish_copy
    monkeypatch.setattr(m, 'publish_copy', lambda *a: (_ for _ in ()).throw(PermissionError(13, 'denied')))
    with pytest.raises(PermissionError):
        q.route(walk, 'OAK')
    assert 'Windows would not allow' in page(q)
    monkeypatch.setattr(m, 'publish_copy', real)
    q.route(walk, 'BLUE')
    assert not list((root / 'oak').rglob('*.wav'))


def test_no_leftovers_after_a_failed_copy(desk, monkeypatch):
    import errno
    import os
    q, root = desk
    fill(root)
    q.import_all()
    walk = by_title(q)['0/walk one.wav']['id']
    monkeypatch.setattr(os, 'fsync', lambda fd: (_ for _ in ()).throw(OSError(errno.ENOSPC, 'No space left on device')))
    with pytest.raises(OSError):
        q.route(walk, 'BLUE')
    assert list((root / 'blue' / 'Plaud Recordings').iterdir()) == []


def test_opens_a_queue_made_by_the_first_version(tmp_path):
    state = tmp_path / 'review' / '_state' / 'intake-v1'
    state.mkdir(parents=True)
    with closing(sqlite3.connect(state / 'queue.db')) as db:
        db.execute('''CREATE TABLE jobs(id TEXT PRIMARY KEY, items TEXT, info TEXT, state TEXT,
          project TEXT, folder TEXT, error TEXT, recording INTEGER, dbpath TEXT)''')
        db.execute('INSERT INTO jobs(id,items,info,state) VALUES(?,?,?,?)', ('x', json.dumps({'transcript': dict(
            source='0/a.txt', name='a.txt', digest='0', ext='.txt', size=1)}), json.dumps(dict(title='', proposal=None, evidence={})), 'review'))
        db.commit()
    q = Intake(Settings({}, tmp_path), [], tmp_path / 'l.sqlite')
    assert 'Needs your choice' in page(q)
    q.db.close()


def test_the_page_over_http(desk):
    q, root = desk
    fill(root)
    settings, books = q.settings, list(q.catalog.values())
    ready, box = threading.Event(), {}

    def run():
        mine = Intake(settings, books, root / 'library.sqlite')
        with serve(mine) as server:
            box['server'] = server
            ready.set()
            server.serve_forever()
        mine.db.close()
    t = threading.Thread(target=run)
    t.start()
    ready.wait(5)
    port = box['server'].server_port
    host = f'127.0.0.1:{port}'

    def send(method='GET', data=None, **headers):
        c = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
        h = {'Origin': 'http://' + host, 'Content-Type': 'application/x-www-form-urlencoded'} if data else {}
        c.request(method, '/', urlencode(data) if data else None, {**h, **headers})
        r = c.getresponse()
        return r.status, r.read().decode()
    try:
        assert 'Bring in all new exports' in send()[1]
        assert send('POST', {'action': 'import'}, Origin='http://evil.example')[0] == 403
        assert send(Host='evil.example')[0] == 404
        body = send('POST', {'action': 'import'})[1]
        assert '3 new.' in body and 'blank.txt' in body
        assert 'File the 2 clear matches' in body
        assert '2 filed.' in send('POST', {'action': 'clear'})[1]
        assert 'Choose a project first.' in send('POST', {'action': 'file', 'id': 'nope'})[1]
        assert send('POST', {'action': 'erase'})[0] == 400
    finally:
        box['server'].shutdown()
        t.join(5)


def test_equal_length_replacement_with_preserved_modified_time(desk):
    """Sync clients can keep mtime even when the exported content changes."""
    import os
    q, tmp = desk
    source = tmp / 'inbox' / 'draft.txt'
    source.write_bytes(b'Blue Garden A')
    original = source.stat()
    assert q.import_all()['new'] == 1
    source.write_bytes(b'Blue Garden B')
    os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert source.stat().st_mtime_ns == original.st_mtime_ns
    assert q.import_all()['new'] == 1
    assert q.import_all()['known'] == 1
    assert len(q.rows()) == 2
    assert source.read_bytes() == b'Blue Garden B'


@pytest.mark.parametrize('windows', [True, False])
def test_pairs_names_the_way_this_computer_does(desk, monkeypatch, windows):
    """GPT's Windows run of 41054ce: "Café Song.WAV" and "CAFÉ SONG.TXT" became two items."""
    import plaud_sorter.intake as m
    monkeypatch.setattr(m.os.path, 'normcase', (lambda s: str(s).lower()) if windows else (lambda s: str(s)))
    q, root = desk
    tone(root / 'inbox' / 'Caf\u00e9 Song.WAV')
    (root / 'inbox' / 'CAFE\u0301 SONG.TXT').write_text('The Blue Garden')
    assert q.import_all()['new'] == (1 if windows else 2)
    tone(root / 'inbox' / 'one' / 'e\u0301.wav', 3)
    (root / 'inbox' / 'one' / '\u00e9.txt').write_text('Oak Forest')
    assert q.import_all()['new'] == 1


def test_two_recordings_that_differ_only_in_capitals_wait_for_a_person(desk, monkeypatch):
    import plaud_sorter.intake as m
    monkeypatch.setattr(m.os.path, 'normcase', lambda s: str(s).lower())
    q, root = desk
    tone(root / 'inbox' / 'Walk.wav', 1)
    tone(root / 'inbox' / 'walk.m4a.wav', 2)
    tone(root / 'inbox' / 'WALK.flac', 3)
    r = q.import_all()
    assert r['new'] == 1 and [n for n, _ in r['problems']] == ['WALK']


def without(q, code):
    """The same queue opened again after a project was taken out of books.toml."""
    return Intake(q.settings, [b for c, b in q.catalog.items() if c != code], q.database)


def test_a_project_removed_from_the_list_does_not_take_the_page_down(desk):
    q, root = desk
    fill(root)
    q.import_all()
    before, rows = snap(root / 'inbox'), q.rows()
    ready, box = threading.Event(), {}

    def run():
        mine = without(q, 'BLUE')
        with serve(mine) as server:
            box['server'] = server
            ready.set()
            server.serve_forever()
        mine.db.close()
    t = threading.Thread(target=run)
    t.start()
    ready.wait(5)
    try:
        at = f'127.0.0.1:{box["server"].server_port}'

        def ask(method, **form):
            c = http.client.HTTPConnection(at, timeout=5)
            c.request(method, '/', urlencode(form) or None,
                      {'Origin': 'http://' + at, 'Content-Type': 'application/x-www-form-urlencoded'} if form else {})
            r = c.getresponse()
            return r.status, r.read().decode()

        status, text = ask('GET')
        assert status == 200 and 'project suggested earlier (BLUE) is no longer in your project list' in text
        assert 'Oak Forest' in text, 'the other items are still there'
        assert text.count(' selected') == 1, 'nothing is chosen for him in place of the removed project'
        assert q.rows() == rows, 'looking changes nothing'
        job = by_title(q)['0/walk one.wav']['id']
        status, text = ask('POST', action='file', id=job, code='BLUE')
        assert status == 200 and 'Could not finish' in text and q.rows() == rows
        status, text = ask('POST', action='clear')
        assert status == 200 and '1 filed' in text and not list((root / 'blue').iterdir())
        assert by_title(q)['0/walk one.wav']['state'] == 'review'
        for form in (dict(action='leave', id=job), dict(action='reopen', id=job), dict(action='file', id=job, code='OAK')):
            assert ask('POST', **form)[0] == 200
    finally:
        box['server'].shutdown()
        t.join(5)
    assert by_title(q)['0/walk one.wav']['project'] == 'OAK'
    assert snap(root / 'inbox') == before


def test_a_half_finished_item_whose_project_was_removed_says_how_to_go_on(desk, monkeypatch):
    q, root = desk
    fill(root)
    q.import_all()
    job = by_title(q)['0/walk one.wav']['id']
    with monkeypatch.context() as m:
        m.setattr(q, 'register', lambda *a: (_ for _ in ()).throw(RuntimeError('busy')))
        with pytest.raises(RuntimeError):
            q.route(job, 'BLUE')
    kept = snap(root / 'blue')
    later = without(q, 'BLUE')
    with closing(later.db):
        text = page(later)
        assert 'BLUE is no longer in your project list' in text and 'Finish filing' not in text
    assert 'Finish filing' in page(q)  # put back in books.toml
    q.route(job, 'BLUE')
    assert snap(root / 'blue') == kept and by_title(q)['0/walk one.wav']['state'] == 'filed'
    later = without(q, 'BLUE')
    with closing(later.db):
        assert 'In BLUE' in page(later)
