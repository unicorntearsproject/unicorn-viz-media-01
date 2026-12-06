"""The deck's per-frame view queries are cached, and every input invalidates.

Regression tests for the media audit 2026-11-27, P2-3: ``view_indices()``,
``view_parts()``, ``view_rows()`` and ``view_stats()`` each walked the whole
library on every deck frame (about 50 ms together at 10,000 tracks).  They are
now cached under a key built from everything they read; these tests pin both
halves: no walk when nothing changed, and a fresh answer after any change.

Device-free: a fake backend, synthetic track dicts, no audio, no window.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('media_controller_view_cache',
                                               _ROOT / 'media_controller.py')
_mc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mc)


class _Backend:
    can_seek = can_volume = can_crossfade = False

    def play(self, path, duration_s=0.0):
        pass

    def stop(self):
        pass

    def is_playing(self):
        return False

    def is_ended(self):
        return False

    def position_s(self):
        return 0.0

    def duration_s(self):
        return 0.0

    def set_volume(self, v):
        pass


class _CountingList(list):
    """A library list that counts whole-library walks."""
    walks = 0

    def __iter__(self):
        type(self).walks += 1
        return super().__iter__()


@pytest.fixture(autouse=True)
def _fake_backend(monkeypatch):
    monkeypatch.setattr(_mc, '_make_backend', lambda volume: _Backend())


_ARTISTS = ('Alice', 'Bob', 'Cleo')
_GENRES = ('House', 'Techno')


def _controller(tmp_path: Path, n: int = 60):
    lib = tmp_path / 'lib'
    lib.mkdir()
    ctl = _mc.MediaController(object(), {
        'enabled': True, 'media_dir': str(lib), 'shuffle': False,
        'auto_level': False, 'crossfade': False,
        'playlists_path': str(tmp_path / 'pl.json')})
    tracks = []
    for i in range(n):
        crate = ('a', 'b', 'c')[i % 3]
        tracks.append({'path': str(lib / crate / f't{i:03d}.mp3'),
                       'title': f'Song {n - i:03d}',
                       'artist': _ARTISTS[i % 3], 'genre': _GENRES[i % 2],
                       'album': '', 'year': str(1990 + i % 20),
                       'duration_s': float(60 + i)})
    ctl._install_library(tracks, shuffle=False)
    ctl._library = _CountingList(ctl._library)
    return ctl


def _all_queries(ctl):
    return (ctl.view_indices(), ctl.view_parts(), ctl.view_rows(),
            ctl.view_stats())


def test_unchanged_view_does_not_walk_the_library(tmp_path) -> None:
    ctl = _controller(tmp_path)
    first = _all_queries(ctl)                 # warm
    _CountingList.walks = 0
    for _ in range(5):                        # five deck frames
        assert _all_queries(ctl) == first
    assert _CountingList.walks == 0


def test_returned_lists_are_copies(tmp_path) -> None:
    ctl = _controller(tmp_path)
    view = ctl.view_indices()
    view.clear()
    rows = ctl.view_rows()
    rows.clear()
    stats = ctl.view_stats()
    stats['count'] = -1
    assert len(ctl.view_indices()) == 60
    assert len(ctl.view_rows()) == 60
    assert ctl.view_stats()['count'] == 60


def _paths(ctl, view) -> set[str]:
    return {str(ctl._library[i]['path']) for i in view}


def test_every_input_invalidates_the_cache(tmp_path) -> None:
    ctl = _controller(tmp_path)
    store = ctl.playlists
    everything = ctl.view_indices()
    assert len(everything) == 60

    # Facet filter (mutated in place inside the controller).
    ctl.toggle_filter('artist', 'Alice')
    assert {ctl._library[i]['artist'] for i in ctl.view_indices()} == {'Alice'}
    assert ctl.view_stats()['count'] == 20
    ctl.toggle_filter('genre', 'House')
    assert ctl.view_stats()['count'] == 10
    ctl.clear_filters()
    assert ctl.view_indices() == everything

    # Sort key and direction.
    ctl.set_sort('title', True)
    titles = [ctl._library[i]['title'] for i in ctl.view_indices()]
    assert titles == sorted(titles)
    ctl.set_sort('title', False)
    assert [ctl._library[i]['title'] for i in ctl.view_indices()] == titles[::-1]
    ctl.set_sort(None)
    assert ctl.view_indices() == everything

    # Open crate, then excluded crate.
    ctl.set_bucket('a')
    assert {ctl._library[i]['bucket'] for i in ctl.view_indices()} == {'a'}
    ctl.set_bucket('a')                        # fold back to ALL
    ctl.toggle_exclude('b')
    assert 'b' not in {ctl._library[i]['bucket'] for i in ctl.view_indices()}
    assert ctl.view_stats()['count'] == 40
    ctl.toggle_exclude('b')
    assert ctl.view_indices() == everything

    # Playlist mode: switching lists and editing the stored order.
    p0, p1, p2 = (str(ctl._library[i]['path']) for i in (0, 1, 2))
    store.create('One')
    store.add('One', [p0, p1])
    store.create('Two')
    store.add('Two', [p2])
    ctl.active_playlist = 'One'
    ctl.set_mode('playlists')
    ctl.active_playlist = 'One'
    assert _paths(ctl, ctl.view_indices()) == {p0, p1}
    store.add('One', [p2])
    assert ctl.view_stats()['count'] == 3
    store.move_path('One', p2, -2)
    assert [r[0] for r in ctl.view_rows()][0] == ctl.view_indices()[0]
    assert str(ctl._library[ctl.view_indices()[0]]['path']) == p2
    ctl.active_playlist = 'Two'
    assert _paths(ctl, ctl.view_indices()) == {p2}

    # Favorites and recent.
    ctl.set_mode('favorites')
    assert ctl.view_indices() == []
    ctl.toggle_favorite(5)
    assert ctl.view_indices() == [5]
    store.note_played(p1)
    ctl.set_mode('recent')
    assert ctl.view_indices() == [1]
    store.note_played(p0)
    assert ctl.view_indices() == [0, 1]
    assert [i for i, *_ in ctl.view_parts()] == [0, 1]

    # A new library install (rescan) replaces the answer.
    ctl.set_mode('library')
    lib = Path(p0).parent.parent
    ctl._install_library([{'path': str(lib / 'z' / 'only.mp3'),
                           'title': 'Only', 'artist': 'Zed',
                           'duration_s': 0.0}], shuffle=False)
    assert ctl.view_rows() == [(0, 'Zed - Only')]
    assert ctl.view_stats() == {'count': 1, 'duration_s': 0.0, 'unknown': 1}


def test_ten_thousand_track_deck_frame_is_cheap_when_unchanged(tmp_path) -> None:
    """At the owner's library size the four queries cost one walk, not one
    walk per call per frame."""
    ctl = _controller(tmp_path, n=10_000)
    _all_queries(ctl)
    _CountingList.walks = 0
    for _ in range(10):
        _all_queries(ctl)
    assert _CountingList.walks == 0
