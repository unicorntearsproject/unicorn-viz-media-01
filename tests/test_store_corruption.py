"""Regression tests for audit 2026-11-27 media P1-1: a damaged store is wiped.

``MediaPlaylists`` used to start empty on any unreadable store file and then
write that empty state over it at the next ``save()`` -- which runs on every
track change -- so a truncated, zero-length, wrong-shape or newer-schema file
silently lost every playlist, favorite, pref and gain.  The bad file must now
be moved aside (``<stem>.<reason>-YYYYMMDD-HHMMSS.json``) exactly once before
anything is written, and the player must keep working on an empty state.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, alias: str):
    spec = importlib.util.spec_from_file_location(alias, _ROOT / f'{name}.py')
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[alias] = mod
    spec.loader.exec_module(mod)
    return mod


_pl = _load('playlists', 'media_playlists_store_corruption')

_HEALTHY = {
    '_meta': {'schema': 'media-01.playlists', 'schema_version': 1},
    'playlists': {'Gig': ['/music/a.flac', '/music/b.flac']},
    'excluded': ['/music/junk'],
    'last_bucket': '/music/house',
    'prefs': {'volume': 0.7},
    'favorites': ['/music/a.flac'],
    'recent': ['/music/b.flac'],
    'gains': {'/music/a.flac': 0.8},
}


def _healthy_bytes() -> bytes:
    return json.dumps(_HEALTHY, indent=1).encode('utf-8')


def _newer_bytes() -> bytes:
    data = dict(_HEALTHY)
    data['_meta'] = {'schema': 'media-01.playlists', 'schema_version': 99}
    data['future_key'] = {'keep': 'me'}
    return json.dumps(data, indent=1).encode('utf-8')


_BAD = {
    'truncated': lambda: _healthy_bytes()[: len(_healthy_bytes()) // 2],
    'zero_length': lambda: b'',
    'top_level_list': lambda: b'[1, 2, 3]',
    'top_level_string': lambda: b'"hello"',
    'newer_schema': _newer_bytes,
    'foreign_schema': lambda: b'{"_meta": {"schema": "other.app"}, "x": 1}',
    'playlists_not_a_dict': lambda: b'{"playlists": [1, 2], "favorites": 5}',
}


def _backups(path: Path) -> list[Path]:
    return sorted(p for p in path.parent.iterdir()
                  if p.name.startswith(f'{path.stem}.') and p != path
                  and not p.name.startswith('.'))


@pytest.mark.parametrize('kind', sorted(_BAD))
def test_bad_store_is_preserved_before_any_write(tmp_path, caplog, kind) -> None:
    path = tmp_path / 'pl.json'
    original = _BAD[kind]()
    path.write_bytes(original)

    with caplog.at_level(logging.WARNING):
        store = _pl.MediaPlaylists(path)
    # The player keeps working on an empty state.
    assert store.names() == []
    assert store.favorites == set()

    store.note_played('/music/new.flac')
    store.toggle_favorite('/music/new.flac')
    assert store.save() is True

    backups = _backups(path)
    assert len(backups) == 1, f'expected exactly one backup, got {backups}'
    assert backups[0].read_bytes() == original
    assert backups[0].suffix == '.json'
    # The warning names both paths.
    msgs = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(str(path) in m and str(backups[0]) in m for m in msgs), msgs
    # The live store is now a valid, current-version file with the new state.
    fresh = json.loads(path.read_text(encoding='utf-8'))
    assert fresh['_meta']['schema_version'] == _pl.SCHEMA_VERSION
    assert fresh['recent'] == ['/music/new.flac']


def test_backup_happens_once_per_bad_file(tmp_path) -> None:
    path = tmp_path / 'pl.json'
    path.write_bytes(b'{"playlists": ')
    store = _pl.MediaPlaylists(path)
    for i in range(3):
        store.note_played(f'/music/{i}.flac')
    _pl.MediaPlaylists(path)   # a relaunch reads the now-healthy store
    assert len(_backups(path)) == 1


def test_file_corrupted_mid_session_is_preserved_on_save(tmp_path) -> None:
    path = tmp_path / 'pl.json'
    store = _pl.MediaPlaylists(path)
    store.create('Mine')
    damaged = b'{"playlists": {"Other": ["/x'
    path.write_bytes(damaged)         # another process half-wrote it
    store.note_played('/music/a.flac')
    backups = _backups(path)
    assert len(backups) == 1 and backups[0].read_bytes() == damaged
    assert 'Mine' in json.loads(path.read_text(encoding='utf-8'))['playlists']


def test_healthy_store_round_trips_without_backup(tmp_path) -> None:
    path = tmp_path / 'pl.json'
    path.write_bytes(_healthy_bytes())
    store = _pl.MediaPlaylists(path)
    assert store.tracks('Gig') == ['/music/a.flac', '/music/b.flac']
    assert store.favorites == {'/music/a.flac'}
    assert store.gain_for('/music/a.flac') == pytest.approx(0.8)
    store.note_played('/music/c.flac')
    again = _pl.MediaPlaylists(path)
    assert again.tracks('Gig') == ['/music/a.flac', '/music/b.flac']
    assert again.excluded == {'/music/junk'}
    assert again.last_bucket == '/music/house'
    assert again.prefs == {'volume': 0.7}
    assert again.recent == ['/music/c.flac', '/music/b.flac']
    assert _backups(path) == []
