import json
import wave
from pathlib import Path
from contextlib import closing
import pytest
from plaud_sorter.intake import Intake
from plaud_sorter.review import page, intake_catalog
from plaud_sorter.sorter import Settings
pytest.importorskip("rcc", reason="Optional intake integration requires the RCC source on PYTHONPATH")
from rcc.storage import Store
from rcc.database_lock import DatabaseLock

@pytest.fixture
def inbox(tmp_path):
    cfg=Settings({},tmp_path)
    for name in ['inbox','blue','oak']:
        (tmp_path/name).mkdir()
    a=tmp_path/'inbox'/'chorus.wav'
    with wave.open(str(a),'wb') as f:
        f.setparams((1,2,8000,0,'NONE',''))
        f.writeframes(b'\x01\x00'*800)
    (a.with_suffix('.txt')).write_bytes(b'The Blue Garden\r\nUnedited demo.')
    books=[dict(code='BLUE',title='The Blue Garden',folder=str(tmp_path/'blue')),
           dict(code='OAK',title='Oak Forest',folder=str(tmp_path/'oak'))]
    q=Intake(cfg,books,tmp_path/'fixture.sqlite')
    yield q
    q.db.close()

pair=['0/chorus.wav','0/chorus.txt']
def test_end_to_end(inbox):
    original={k:p.read_bytes() for k,p in inbox.choices().items()}
    j,created=inbox.stage(pair)
    assert created and inbox.stage(pair[::-1])==(j,False)
    assert json.loads(inbox.rows()[0]['info'])['proposal']=='BLUE'
    assert not inbox.database.exists()
    rid=inbox.route(j,'BLUE')
    assert inbox.route(j,'BLUE')==rid
    with closing(Store(inbox.database)) as db:
        assert len(db.list_recordings())==1
        assert db.search('Unedited')
        assert db.segments(rid)[0]['text'].encode()==original[pair[1]]
        assert Path(db.get(rid)['path']).read_bytes()==original[pair[0]]
    assert original=={k:p.read_bytes() for k,p in inbox.choices().items()}
    assert 'Recording Command Center #1' in page(inbox)

def test_no_match_and_ambiguous(inbox):
    j,_=inbox.stage(pair[:1])
    assert json.loads(inbox.rows()[0]['info'])['proposal'] is None
    with pytest.raises(ValueError):inbox.route(j,'UNKNOWN')
    inbox.stage(pair,{'title':'Oak Forest'})
    info=json.loads(inbox.rows()[0]['info'])
    assert not info['proposal'] and len(info['evidence'])==2

def test_partial_and_reopen(inbox):
    j,_=inbox.stage(pair)
    lock=DatabaseLock(inbox.database).acquire()
    try:
        with pytest.raises(RuntimeError):inbox.route(j,'BLUE')
    finally:lock.release()
    assert inbox.rows()[0]['state']=='retry'
    again=Intake(inbox.settings,list(inbox.catalog.values()),inbox.database)
    try:
        with pytest.raises(ValueError):again.route(j,'OAK')
        assert again.route(j,'BLUE')==1
        assert len(list(Path(again.rows()[0]['folder']).iterdir()))==2
    finally:again.db.close()

@pytest.mark.parametrize('no_links',[False,True],ids=['this computer','Windows without hard links'])
def test_interrupted_copy(inbox,monkeypatch,no_links):
    """A copy gets its name by a hard link, or on Windows by a rename when links are refused. The disk fills either way."""
    import errno
    import os
    import plaud_sorter.intake as m
    j,_=inbox.stage(pair)
    before={k:p.read_bytes() for k,p in inbox.choices().items()}
    class Files:
        full=True
        name='nt' if no_links else os.name
        def __getattr__(self,key):return getattr(os,key)
        def give(self,how,a,b):
            if self.full and b.suffix=='.txt':raise OSError(errno.ENOSPC,'No space left on device')
            how(a,b)
        def link(self,a,b):
            if no_links:raise PermissionError(errno.EACCES,'Access is denied')
            self.give(os.link,a,b)
        def rename(self,a,b):self.give(os.rename,a,b)
    files=Files()
    monkeypatch.setattr(m,'os',files)
    with pytest.raises(OSError):inbox.route(j,'BLUE')
    assert 'The disk is full' in page(inbox) and not inbox.database.exists()
    files.full=False
    assert inbox.route(j,'BLUE')==1
    assert len(list(Path(inbox.rows()[0]['folder']).iterdir()))==2
    assert before=={k:p.read_bytes() for k,p in inbox.choices().items()}

def test_invalid_and_changed(inbox):
    with pytest.raises(ValueError):inbox.stage(pair,{'sha256':'incorrect'})
    with pytest.raises(ValueError):inbox.stage(pair,{'title':17})
    j,_=inbox.stage(pair)
    inbox.choices()[pair[0]].write_bytes(b'broken')
    with pytest.raises(ValueError):inbox.stage(pair)
    with pytest.raises(ValueError):inbox.route(j,'BLUE')
    assert not inbox.database.exists()

def test_transcript_only(inbox):
    j,_=inbox.stage(pair[1:],{'title':'<i>test</i>'})
    assert '<i>test' not in page(inbox)
    assert inbox.route(j,'OAK') is None
    assert not inbox.database.exists()
    assert next(Path(inbox.rows()[0]['folder']).glob('*.txt')).read_bytes()==inbox.choices()[pair[1]].read_bytes()

def test_protect_earlier_transcript(inbox):
    j,_=inbox.stage(pair)
    inbox.route(j,'BLUE')
    inbox.choices()[pair[1]].write_text('A different transcription')
    k,_=inbox.stage(pair)
    with pytest.raises(ValueError,match='another transcript'):inbox.route(k,'BLUE')
    with closing(Store(inbox.database)) as db:
        assert len(db.list_recordings())==1 and db.search('Unedited')

def test_reject_missing_or_blank(inbox):
    with pytest.raises(ValueError):inbox.stage(['0/elsewhere.wav'])
    inbox.choices()[pair[1]].write_text('   ')
    with pytest.raises(ValueError):inbox.stage(pair)

def test_ambiguous_destinations(tmp_path):
    from plaud_sorter.sorter import resolve_books
    settings=Settings({"book_roots":[str(tmp_path)]}, tmp_path)
    for key in ['BLUE first','BLUE second']:
        (tmp_path/key).mkdir()
    books=[dict(code='BLUE',title='Blue Garden')]
    assert not intake_catalog(settings,books)[0].get('folder')
    assert resolve_books(settings,books)[0].get('folder')


def test_ps3_jasons_choice_on_the_review_list_wins(inbox):
    """PS-3 (Round 5): the sorter suggested OAK, Jason approved BLUE. The intake must offer BLUE, not OAK."""
    from plaud_sorter.util import sha256_file
    t = inbox.choices()[pair[1]]
    t.write_text('Oak Forest walk notes. Oak Forest again.')
    d = sha256_file(t)
    state = inbox.settings.state
    state.mkdir(parents=True, exist_ok=True)
    (state / 'processed.json').write_text(json.dumps({'files': {d: {
        'source': str(t), 'status': 'filed', 'suggested_code': 'OAK', 'confidence': '0.95', 'second_choice': 'NONE',
        'approved_code': 'BLUE', 'dest': str(t)}}}))
    inbox.stage(pair)
    info = json.loads(inbox.rows()[0]['info'])
    assert info['proposal'] == 'BLUE' and info['clear'], info


def test_ps3_leave_it_is_not_turned_into_a_firm_suggestion(inbox):
    from plaud_sorter.util import sha256_file
    t = inbox.choices()[pair[1]]
    t.write_text('Walk notes with nothing about any book in them at all.')
    d = sha256_file(t)
    state = inbox.settings.state
    state.mkdir(parents=True, exist_ok=True)
    (state / 'processed.json').write_text(json.dumps({'files': {d: {
        'source': str(t), 'status': 'review', 'suggested_code': 'OAK', 'confidence': '0.95', 'second_choice': 'NONE',
        'approved_code': 'NONE'}}}))
    inbox.stage(pair)
    info = json.loads(inbox.rows()[0]['info'])
    assert info['proposal'] != 'OAK' or not info['clear'], info


def test_ps5_a_corrected_transcript_has_a_way_out(inbox):
    """PS-5 (Round 5): file a recording, then bring in a corrected transcript for it. It used to stay in
    "Did not finish" for good: finishing, leaving and changing project all failed."""
    j, _ = inbox.stage(pair)
    inbox.route(j, 'BLUE')
    inbox.choices()[pair[1]].write_text('The Blue Garden, corrected transcript.')
    k, _ = inbox.stage(pair)
    with pytest.raises(ValueError, match='another transcript'):
        inbox.route(k, 'BLUE')
    stuck = next(r for r in inbox.rows() if r['id'] == k)
    assert stuck['state'] == 'retry'
    assert 'Keep both and stop asking' in page(inbox)
    assert inbox.keep_both(k)
    done = next(r for r in inbox.rows() if r['id'] == k)
    assert done['state'] == 'filed' and done['recording'] == next(r for r in inbox.rows() if r['id'] == j)['recording']
    assert json.loads(done['info'])['kept_both']
    with closing(Store(inbox.database)) as db:  # the library keeps its first transcript; nothing overwritten
        assert db.search('Unedited') and len(db.list_recordings()) == 1
    assert 'Keep both and stop asking' not in page(inbox)
    assert not inbox.keep_both(k), 'only an item stopped for that reason, and only once'


def test_ps5_keep_both_is_refused_for_any_other_stop(inbox):
    j, _ = inbox.stage(pair)
    lock = DatabaseLock(inbox.database).acquire()
    try:
        with pytest.raises(RuntimeError):
            inbox.route(j, 'BLUE')
    finally:
        lock.release()
    assert not inbox.keep_both(j)


def test_ps7_more_than_the_limit_is_said_on_the_page(inbox, monkeypatch):
    import plaud_sorter.intake as m
    monkeypatch.setattr(m, 'MAX_LISTED', 1)
    assert len(inbox.choices()) == 1 and inbox.more
    assert 'Only the first' in page(inbox)


def test_ps8_an_idle_connection_does_not_freeze_the_page(inbox):
    """The page server runs in one thread (the queue's database belongs to it). An idle connection must not hold
    it: the next real request is answered within a few seconds. Before PS-8, it waited until the idle one closed."""
    import socket, threading, time, urllib.request
    from plaud_sorter.review import serve
    srv = serve(inbox)
    port = srv.server_address[1]
    idle = socket.create_connection(('127.0.0.1', port))  # opens and says nothing
    got = {}

    def client():
        start = time.time()
        req = urllib.request.Request(f'http://127.0.0.1:{port}/')
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        got['status'] = opener.open(req, timeout=30).status
        got['took'] = time.time() - start

    def watchdog():  # without the repair the idle connection would hold the server for good
        time.sleep(12)
        idle.close()
    c = threading.Thread(target=client, daemon=True)
    threading.Thread(target=watchdog, daemon=True).start()
    c.start()
    try:
        srv.handle_request()  # the idle connection
        srv.handle_request()  # the real request
        c.join(30)
    finally:
        srv.server_close()
    assert got.get('status') == 200 and got['took'] < 10, got
