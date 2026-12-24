"""G1-03 synthetic intake cases: typo'd or stale project codes, the same recording exported twice,
and a changed file under the same name. All files are invented; nothing leaves this computer."""
import json
import socket
import wave
from contextlib import closing
from pathlib import Path

import pytest

from plaud_sorter.intake import Intake
from plaud_sorter.sorter import Settings

pytest.importorskip("rcc", reason="Optional intake integration requires the RCC source on PYTHONPATH")
from rcc.storage import Store


def write_wav(path, sample):
    with wave.open(str(path), 'wb') as f:
        f.setparams((1, 2, 8000, 0, 'NONE', ''))
        f.writeframes(sample * 800)


@pytest.fixture
def box(tmp_path, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError('the recording inbox must not open a network connection')
    monkeypatch.setattr(socket, 'create_connection', no_network)
    monkeypatch.setattr(socket.socket, 'connect', no_network)
    cfg = Settings({}, tmp_path)
    for name in ['inbox', 'blue', 'oak']:
        (tmp_path / name).mkdir()
    books = [dict(code='BLUE', title='The Blue Garden', folder=str(tmp_path / 'blue')),
             dict(code='OAK', title='Oak Forest', folder=str(tmp_path / 'oak'))]
    q = Intake(cfg, books, tmp_path / 'fixture.sqlite')
    yield q, tmp_path
    q.db.close()


def originals(q):
    return {k: p.read_bytes() for k, p in q.choices().items()}


def test_a_typo_in_the_project_code_is_held_not_guessed(box):
    q, root = box
    write_wav(root / 'inbox' / 'memo.wav', b'\x01\x00')
    (root / 'inbox' / 'memo.txt').write_text('Notes for BLEU, chapter two.')
    report = q.import_all()
    assert report['new'] == 1 and not report['problems']
    info = json.loads(q.rows()[0]['info'])
    assert info['proposal'] is None and info['clear'] is False and info['evidence'] == {}
    assert q.route_clear() == (0, [])
    assert q.rows()[0]['state'] == 'review'
    assert not list((root / 'blue').rglob('*')) and not q.database.exists()


def test_a_stale_code_from_the_scheduled_sorter_is_ignored(box):
    q, root = box
    write_wav(root / 'inbox' / 'memo.wav', b'\x01\x00')
    t = root / 'inbox' / 'memo.txt'
    t.write_text('Ideas for the next song.')
    from plaud_sorter.util import sha256_file
    (root / 'processed.json').write_text(json.dumps({'files': {sha256_file(t): {
        'suggested_code': 'BLUEX', 'confidence': 0.99, 'status': 'filed', 'dest': str(root / 'elsewhere')}}}))
    q.import_all()
    info = json.loads(q.rows()[0]['info'])
    assert info['earlier'] is None and info['proposal'] is None and info['clear'] is False
    assert q.route_clear() == (0, [])


def test_two_conflicting_project_names_are_held(box):
    q, root = box
    write_wav(root / 'inbox' / 'memo.wav', b'\x01\x00')
    (root / 'inbox' / 'memo.txt').write_text('The Blue Garden, then Oak Forest.')
    q.import_all()
    info = json.loads(q.rows()[0]['info'])
    assert info['proposal'] is None and set(info['evidence']) == {'BLUE', 'OAK'}
    assert q.route_clear() == (0, [])


def test_the_same_recording_exported_twice_is_one_job_and_one_library_entry(box):
    q, root = box
    write_wav(root / 'inbox' / 'Walk 1.wav', b'\x01\x00')
    (root / 'inbox' / 'Walk 1.txt').write_text('The Blue Garden walk.')
    (root / 'inbox' / 'copy').mkdir()
    write_wav(root / 'inbox' / 'copy' / 'Walk 1 export.wav', b'\x01\x00')
    (root / 'inbox' / 'copy' / 'Walk 1 export.txt').write_text('The Blue Garden walk.')
    before = originals(q)
    report = q.import_all()
    assert report == {'new': 1, 'known': 1, 'problems': []}
    assert len(q.rows()) == 1
    assert q.route_clear() == (1, [])
    assert q.import_all() == {'new': 0, 'known': 2, 'problems': []}, "importing again adds nothing"
    with closing(Store(q.database)) as db:
        assert len(db.list_recordings()) == 1
    filed = sorted(p.name for p in (root / 'blue').rglob('*') if p.is_file())
    assert filed == ['Walk 1.txt', 'Walk 1.wav']
    assert originals(q) == before


def test_a_changed_file_with_the_same_name_is_kept_separately(box):
    q, root = box
    audio = root / 'inbox' / 'Walk.wav'
    write_wav(audio, b'\x01\x00')
    (root / 'inbox' / 'Walk.txt').write_text('The Blue Garden walk.')
    q.import_all()
    assert q.route_clear() == (1, [])
    first = {p.name: p.read_bytes() for p in (root / 'blue').rglob('*') if p.is_file()}

    write_wav(audio, b'\x02\x00')  # a re-export with different sound, same name
    report = q.import_all()
    assert report['new'] == 1, "a different file is a new item, not the old one"
    assert len(q.rows()) == 2
    assert q.route_clear() == (1, [])
    files = {p.name: p.read_bytes() for p in (root / 'blue').rglob('*') if p.is_file()}
    assert {k: files[k] for k in first} == first, "the earlier copies are untouched"
    assert 'Walk (copy 2).wav' in files and files['Walk (copy 2).wav'] == audio.read_bytes()
    assert 'Walk (copy 2).txt' not in files, "the identical transcript is reused, not copied twice"
    with closing(Store(q.database)) as db:
        assert len(db.list_recordings()) == 2
