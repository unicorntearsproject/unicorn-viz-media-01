"""Library changes keep track identity; startup picks survive the prescan.

Regression tests for the media audit 2026-11-27:

* P2-1: ``delete_track()`` and the tag editor's save rescan the library.  The
  rescan installed the tracks in a new order and nothing re-pointed
  ``_index``, ``_queue`` or ``_played``, so the queue played other files and
  the bus was told the wrong path and BPM for the track still sounding.
* P2-2: ``boot_playlist`` and the remembered last track were judged against
  the still-empty library when the startup prescan was running (the normal
  case) and silently dropped.
* P2-3: the deck asked ``buckets()`` every frame and each call walked the
  whole library.

Device-free: a fake backend, no audio, no window.
"""
from __future__ import annotations

import importlib.util
import threading
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('media_controller_identity',
                                               _ROOT / 'media_controller.py')
_mc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mc)


class _Backend:
    """Records what it was told to play; plays forever."""
    can_seek = can_volume = can_crossfade = False

    def __init__(self) -> None:
        self.playing: Path | None = None
        self.stopped = False

    def play(self, path, duration_s=0.0):
        self.playing = Path(path)
        self.stopped = False

    def stop(self):
        self.stopped = True
        self.playing = None

    def pause(self):
        self.paused_on = self.playing
        self.playing = None

    def resume(self):
        self.playing = self.paused_on

    def is_playing(self):
        return self.playing is not None

    def is_ended(self):
        return False

    def position_s(self):
        return 5.0

    def duration_s(self):
        return 0.0

    def set_volume(self, v):
        pass

    def tick(self, dt):
        pass


class _VJ:
    def __init__(self) -> None:
        self.paths: list[str] = []
        self.bpms: list[float] = []

    def publish_track_path(self, source, path):
        self.paths.append(path)

    def publish_bpm(self, source, bpm):
        self.bpms.append(bpm)


class _App:
    def __init__(self) -> None:
        self.vj_api = _VJ()


@pytest.fixture(autouse=True)
def _fake_backend(monkeypatch):
    monkeypatch.setattr(_mc, '_make_backend', lambda volume: _Backend())


def _lib(tmp_path: Path, n: int) -> Path:
    d = tmp_path / 'lib'
    d.mkdir()
    for i in range(n):
        (d / f'track{i:02d}.mp3').write_bytes(b'\x00' * 16)
    return d


def _clear(key: str) -> None:
    with _mc._LIBRARY_SCAN_LOCK:
        _mc._LIBRARY_SCAN_CACHE.pop(key, None)
        _mc._LIBRARY_SCAN_PENDING.pop(key, None)


def _controller(tmp_path: Path, n: int = 30, **cfg):
    lib = _lib(tmp_path, n)
    _clear(str(lib.resolve()))
    app = _App()
    ctl = _mc.MediaController(app, {
        'enabled': True, 'media_dir': str(lib), 'shuffle': True,
        'auto_level': False, 'crossfade': False,
        'playlists_path': str(tmp_path / 'pl.json'), **cfg})
    # The startup install is shuffled; a rescan used to come back in scan
    # order.  Make sure the order differs from scan order so that bites.
    ctl._library.sort(key=lambda t: str(t['path']), reverse=True)
    return ctl, app.vj_api, lib


def _path(ctl, i: int) -> str:
    return str(ctl._library[i]['path'])


def _bpm_reader(monkeypatch, ctl, bpms: dict[str, float]) -> None:
    class _Tags:
        @staticmethod
        def read_bpm(path):
            return bpms.get(Path(path).name, 0.0)
    monkeypatch.setattr(ctl, '_tags_module', lambda: _Tags)


# -- P2-1: identity across rescans ---------------------------------------------

def test_delete_keeps_current_queue_and_published_path_on_the_same_files(
        tmp_path, monkeypatch) -> None:
    ctl, vj, _lib_dir = _controller(tmp_path)
    _bpm_reader(monkeypatch, ctl, {})
    ctl.play_index(7)
    ctl.queue_add(12)
    ctl.queue_add(20)
    playing, queued = _path(ctl, 7), [_path(ctl, 12), _path(ctl, 20)]
    played = {_path(ctl, i) for i in ctl._played}
    victim = _path(ctl, 3)

    ctl.delete_track(3)

    assert not Path(victim).exists()
    assert len(ctl._library) == 29
    assert _path(ctl, ctl._index) == playing
    assert [_path(ctl, i) for i in ctl._queue] == queued
    assert {_path(ctl, i) for i in ctl._played} == played
    ctl.update(0.016, None)
    assert vj.paths[-1] == playing
    ctl.next_track()                       # the queue still plays what was queued
    assert str(ctl._backend.playing) == queued[0]


def test_tag_save_rescan_keeps_identity_and_republishes_the_new_bpm(
        tmp_path, monkeypatch) -> None:
    ctl, vj, _lib_dir = _controller(tmp_path)
    bpms: dict[str, float] = {}
    _bpm_reader(monkeypatch, ctl, bpms)
    ctl.play_index(5)
    ctl.queue_add(9)
    playing, queued = _path(ctl, 5), _path(ctl, 9)
    bpms[Path(playing).name] = 120.0
    ctl.update(0.016, None)
    assert vj.bpms[-1] == 120.0

    bpms[Path(playing).name] = 128.0       # the tag editor wrote a new BPM
    ctl.rescan_library()                   # what the deck's tag save calls

    assert _path(ctl, ctl._index) == playing
    assert [_path(ctl, i) for i in ctl._queue] == [queued]
    ctl.update(0.016, None)
    assert vj.paths[-1] == playing
    assert vj.bpms[-1] == 128.0


def test_rescan_keeps_the_running_order_and_appends_new_files(tmp_path) -> None:
    ctl, _vj, lib = _controller(tmp_path, n=6)
    before = [_path(ctl, i) for i in range(6)]
    (lib / 'zz_new.mp3').write_bytes(b'\x00' * 16)
    ctl.rescan_library()
    after = [_path(ctl, i) for i in range(len(ctl._library))]
    assert after[:6] == before
    assert Path(after[6]).name == 'zz_new.mp3'


def test_deleting_the_playing_track_moves_on_like_next(tmp_path, monkeypatch) -> None:
    ctl, vj, _lib_dir = _controller(tmp_path, shuffle=False)
    _bpm_reader(monkeypatch, ctl, {})
    ctl._shuffle = False
    ctl.play_index(4)
    ctl.queue_add(10)
    doomed, queued = _path(ctl, 4), _path(ctl, 10)

    ctl.delete_track(4)

    assert str(ctl._backend.playing) == queued        # the queue wins, as on Next
    assert _path(ctl, ctl._index) == queued
    assert all(_path(ctl, i) != doomed for i in range(len(ctl._library)))
    ctl.update(0.016, None)
    assert vj.paths[-1] == queued


def test_deleting_the_paused_track_stops_and_selects_the_following_one(tmp_path) -> None:
    ctl, _vj, _lib_dir = _controller(tmp_path, n=5)
    ctl.play_index(2)
    following = _path(ctl, 3)
    ctl.play_pause()                                  # pause
    assert ctl._status == 'paused'

    ctl.delete_track(2)

    assert ctl._status == 'stopped' and ctl._backend.stopped
    assert _path(ctl, ctl._index) == following


def test_a_file_removed_outside_the_app_is_not_published_as_another(tmp_path) -> None:
    ctl, vj, _lib_dir = _controller(tmp_path, n=5)
    ctl.play_index(1)
    Path(_path(ctl, 1)).unlink()                      # gone behind our back
    ctl.rescan_library()
    vj.paths.clear()
    ctl.update(0.016, None)
    assert vj.paths == []                             # the old file still sounds


# -- P2-2: startup picks wait for the prescan ----------------------------------

def _store(tmp_path: Path, lib: Path, *, last: str, lists: dict) -> Path:
    import json
    p = tmp_path / 'pl.json'
    p.write_text(json.dumps({
        '_meta': {'schema': 'media-01.playlists', 'schema_version': 1},
        'playlists': {k: [str(lib / f) for f in v] for k, v in lists.items()},
        'prefs': {'last_track': str(lib / last), 'mode': 'library'}}))
    return p


def _boot_with_running_prescan(tmp_path: Path, **cfg):
    lib = _lib(tmp_path, 30)
    key = str(lib.resolve())
    _clear(key)
    ev = threading.Event()
    with _mc._LIBRARY_SCAN_LOCK:
        _mc._LIBRARY_SCAN_PENDING[key] = ev
    store = _store(tmp_path, lib, last='track17.mp3',
                   lists={'Train': ['track03.mp3', 'track11.mp3']})
    ctl = _mc.MediaController(_App(), {
        'enabled': True, 'media_dir': str(lib), 'auto_level': False,
        'playlists_path': str(store), **cfg})
    assert ctl.library_loading
    with _mc._LIBRARY_SCAN_LOCK:
        _mc._LIBRARY_SCAN_CACHE[key] = [{'path': p} for p in sorted(lib.glob('*.mp3'))]
    ev.set()
    ctl.update(0.016, None)                            # the library lands
    assert not ctl.library_loading
    return ctl, lib


def test_boot_playlist_applies_once_the_prescan_lands(tmp_path) -> None:
    ctl, lib = _boot_with_running_prescan(tmp_path, boot_playlist='Train')
    assert ctl.mode == 'playlists' and ctl.active_playlist == 'Train'
    assert [Path(_path(ctl, i)).name for i in ctl.view_indices()] == [
        'track03.mp3', 'track11.mp3']
    assert Path(_path(ctl, ctl._index)).name == 'track03.mp3'


def test_last_track_is_restored_once_the_prescan_lands(tmp_path) -> None:
    ctl, lib = _boot_with_running_prescan(tmp_path)
    assert Path(_path(ctl, ctl._index)).name == 'track17.mp3'


def test_last_track_survives_a_quit_before_the_prescan_lands(tmp_path) -> None:
    lib = _lib(tmp_path, 3)
    key = str(lib.resolve())
    _clear(key)
    with _mc._LIBRARY_SCAN_LOCK:
        _mc._LIBRARY_SCAN_PENDING[key] = threading.Event()   # never lands
    store = _store(tmp_path, lib, last='track01.mp3', lists={})
    ctl = _mc.MediaController(_App(), {
        'enabled': True, 'media_dir': str(lib), 'auto_level': False,
        'playlists_path': str(store)})
    ctl._save_prefs()
    assert ctl._playlists.prefs['last_track'] == str(lib / 'track01.mp3')
    _clear(key)


# -- P2-3: the crate tree is not rebuilt every frame ---------------------------

def test_buckets_walks_the_library_once_until_something_changes(tmp_path, monkeypatch) -> None:
    ctl, _vj, lib = _controller(tmp_path, n=4)
    walks = 0
    real = ctl._build_buckets

    def counting(exc):
        nonlocal walks
        walks += 1
        return real(exc)
    monkeypatch.setattr(ctl, '_build_buckets', counting)
    first = ctl.buckets()
    for _ in range(10):                                # ten deck frames
        assert ctl.buckets() == first
    assert walks == 1
    ctl.set_bucket('x')                                # the open crate changed
    ctl.buckets()
    assert walks == 2
    ctl.rescan_library()                               # the library changed
    ctl.buckets()
    assert walks == 3
