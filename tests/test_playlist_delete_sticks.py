"""Deleted and renamed playlists stay gone across saves and restarts.

Regression test for the media audit 2026-11-27, P2-4: ``save()`` merges in
playlists another process added on disk, and that merge also re-added every
playlist this session had just deleted or renamed away.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('media_playlists_delete_sticks',
                                               _ROOT / 'playlists.py')
_pl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_pl)


def _seed(path: Path) -> None:
    s = _pl.MediaPlaylists(path)
    for name in ('Keep', 'Gone'):
        s.create(name)
        s.add(name, [f'/music/{name}.flac'])


def test_delete_survives_a_restart(tmp_path) -> None:
    store = tmp_path / 'pl.json'
    _seed(store)
    s = _pl.MediaPlaylists(store)
    s.delete('Gone')
    s.note_played('/music/x.flac')        # any later save
    assert _pl.MediaPlaylists(store).names() == ['Keep']


def test_rename_survives_a_restart(tmp_path) -> None:
    store = tmp_path / 'pl.json'
    _seed(store)
    s = _pl.MediaPlaylists(store)
    assert s.rename('Keep', 'Kept')
    s.delete('Gone')
    assert _pl.MediaPlaylists(store).names() == ['Kept']
    assert _pl.MediaPlaylists(store).tracks('Kept') == ['/music/Keep.flac']


def test_a_list_added_by_another_process_is_still_merged(tmp_path) -> None:
    store = tmp_path / 'pl.json'
    _seed(store)
    s = _pl.MediaPlaylists(store)
    s.delete('Gone')
    data = json.loads(store.read_text())
    data['playlists']['External'] = ['/music/e.flac']
    store.write_text(json.dumps(data))
    s.note_played('/music/x.flac')
    assert _pl.MediaPlaylists(store).names() == ['Keep', 'External']


def test_a_deleted_name_can_be_created_again(tmp_path) -> None:
    store = tmp_path / 'pl.json'
    _seed(store)
    s = _pl.MediaPlaylists(store)
    s.delete('Gone')
    s.create('Gone')
    assert _pl.MediaPlaylists(store).names() == ['Keep', 'Gone']
    s.delete('Gone')
    assert _pl.MediaPlaylists(store).names() == ['Keep']
