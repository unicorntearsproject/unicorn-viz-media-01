"""A delete or tag save during a library scan never blocks, and is not lost.

Regression tests for the media audit 2026-11-27, P2-1 follow-up: the tag
editor's save and ``delete_track()`` called ``rescan_library()``, which waited
up to 300 s for a scan still in flight (the startup scan, normally) on the
main thread, then consumed that scan's result itself, so the frame loop never
saw the load land.  The rescan is now queued behind the load and runs off the
main thread once it lands; the tag editor always rescans in the background.

Device-free: a fake backend, a gated fake scan, tiny dummy files.  Event waits
only, no sleeps; the join timeout is just a hang guard for the old code.
"""
from __future__ import annotations

import importlib.util
import json
import threading
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('media_controller_rescan_load',
                                               _ROOT / 'media_controller.py')
_mc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mc)


class _Backend:
    can_seek = can_volume = can_crossfade = False

    def __init__(self) -> None:
        self.playing = None

    def play(self, path, duration_s=0.0):
        self.playing = Path(path)

    def stop(self):
        self.playing = None

    def is_playing(self):
        return self.playing is not None

    def is_ended(self):
        return False

    def position_s(self):
        return 0.0

    def duration_s(self):
        return 0.0

    def set_volume(self, v):
        pass


class _App:
    vj_api = None


@pytest.fixture(autouse=True)
def _fake_backend(monkeypatch):
    monkeypatch.setattr(_mc, '_make_backend', lambda volume: _Backend())


def _clear(key: str) -> None:
    with _mc._LIBRARY_SCAN_LOCK:
        _mc._LIBRARY_SCAN_CACHE.pop(key, None)
        _mc._LIBRARY_SCAN_PENDING.pop(key, None)


def _setup(tmp_path: Path, n: int = 6):
    lib = tmp_path / 'lib'
    lib.mkdir()
    for i in range(n):
        (lib / f'track{i:02d}.mp3').write_bytes(b'\x00' * 16)
    store = tmp_path / 'pl.json'
    store.write_text(json.dumps({
        '_meta': {'schema': 'media-01.playlists', 'schema_version': 1},
        'playlists': {'Train': [str(lib / 'track01.mp3'),
                                str(lib / 'track04.mp3')]},
        'prefs': {'mode': 'library'}}))
    key = str(lib.resolve())
    _clear(key)
    return lib, store, key


def _returns_promptly(fn) -> object:
    """Run *fn* on a helper thread; fail (instead of hanging) if it blocks."""
    out: list = []
    t = threading.Thread(target=lambda: out.append(fn()), daemon=True)
    t.start()
    t.join(timeout=5.0)
    assert not t.is_alive(), 'blocked waiting for the in-flight scan'
    return out[0]


def _land(ctl, key: str, lib: Path, ev: threading.Event) -> None:
    with _mc._LIBRARY_SCAN_LOCK:
        _mc._LIBRARY_SCAN_CACHE[key] = [{'path': p} for p in sorted(lib.glob('*.mp3'))]
    ev.set()
    ctl.update(0.016, None)


def test_rescan_during_the_startup_scan_does_not_block_or_eat_the_load(
        tmp_path, monkeypatch) -> None:
    lib, store, key = _setup(tmp_path)
    ev = threading.Event()
    with _mc._LIBRARY_SCAN_LOCK:
        _mc._LIBRARY_SCAN_PENDING[key] = ev
    ctl = _mc.MediaController(_App(), {
        'enabled': True, 'media_dir': str(lib), 'auto_level': False,
        'boot_playlist': 'Train', 'playlists_path': str(store)})
    assert ctl.library_loading

    # What the deck's tag save / delete call while the scan is walking.
    assert _returns_promptly(ctl.rescan_library) is False
    assert ctl.library_loading

    # The follow-up scan is gated so the test controls when it lands.
    gate = threading.Event()
    real_scan = _mc._scan_library

    def gated(d, w):
        gate.wait(10.0)
        return real_scan(d, w)
    monkeypatch.setattr(_mc, '_scan_library', gated)

    _land(ctl, key, lib, ev)
    # The startup load landed and its deferred steps ran.
    assert ctl.mode == 'playlists' and ctl.active_playlist == 'Train'
    assert Path(str(ctl._library[ctl._index]['path'])).name == 'track01.mp3'
    # ...and the queued rescan is now walking off the main thread.
    assert ctl.library_loading
    (lib / 'track99.mp3').write_bytes(b'\x00' * 16)
    gate.set()
    assert ctl._library_pending.wait(10.0)
    ctl.update(0.016, None)
    assert not ctl.library_loading
    names = [Path(str(t['path'])).name for t in ctl._library]
    assert 'track99.mp3' in names and len(names) == 7
    assert ctl.mode == 'playlists'                    # startup picks kept
    _clear(key)


def test_delete_during_a_background_rescan_is_applied_when_it_lands(
        tmp_path, monkeypatch) -> None:
    lib, store, key = _setup(tmp_path)
    ctl = _mc.MediaController(_App(), {
        'enabled': True, 'media_dir': str(lib), 'auto_level': False,
        'shuffle': False, 'playlists_path': str(store)})
    assert len(ctl._library) == 6

    gate = threading.Event()
    real_scan = _mc._scan_library

    def gated(d, w):
        gate.wait(10.0)
        return real_scan(d, w)
    monkeypatch.setattr(_mc, '_scan_library', gated)

    assert ctl.request_rescan() is True               # e.g. a tag save
    assert ctl.library_loading
    victim = ctl.snapshot_path_at(2)
    msg = _returns_promptly(lambda: ctl.delete_track(2))
    assert msg.startswith('Media: deleted')
    assert not Path(victim).exists()

    gate.set()
    # The first scan lands, then the queued one runs.  A queued scan that
    # finishes before rescan_library() looks is installed on the spot.
    loads = 0
    while ctl.library_loading and loads < 3:
        assert ctl._library_pending.wait(10.0)
        ctl.update(0.016, None)
        loads += 1
    assert not ctl.library_loading
    assert not ctl._rescan_after_load
    assert all(str(t['path']) != victim for t in ctl._library)
    assert len(ctl._library) == 5
    _clear(key)


def test_request_rescan_installs_off_the_main_thread(tmp_path, monkeypatch) -> None:
    lib, store, key = _setup(tmp_path)
    ctl = _mc.MediaController(_App(), {
        'enabled': True, 'media_dir': str(lib), 'auto_level': False,
        'shuffle': False, 'playlists_path': str(store)})
    before = [str(t['path']) for t in ctl._library]
    walker: list[str] = []
    gate = threading.Event()
    real_scan = _mc._scan_library

    def recording(d, w):
        walker.append(threading.current_thread().name)
        gate.wait(10.0)
        return real_scan(d, w)
    monkeypatch.setattr(_mc, '_scan_library', recording)

    (lib / 'zz_new.mp3').write_bytes(b'\x00' * 16)
    assert ctl.request_rescan() is True
    assert ctl.library_loading
    gate.set()
    assert ctl._library_pending.wait(10.0)
    assert [str(t['path']) for t in ctl._library] == before   # not yet installed
    ctl.update(0.016, None)
    assert walker == ['media-prescan']
    after = [str(t['path']) for t in ctl._library]
    assert after[:6] == before and Path(after[6]).name == 'zz_new.mp3'
    _clear(key)


def test_tag_editor_save_rescans_in_the_background(monkeypatch) -> None:
    """The deck's save asks for a background rescan, never the blocking one."""
    spec = importlib.util.spec_from_file_location('media_ui_rescan_load',
                                                  _ROOT / 'ui.py')
    ui = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ui)

    class _Tags:
        @staticmethod
        def write_tags(path, fields):
            return True, 'ok'

    monkeypatch.setattr(ui, '_tags_mod', _Tags)

    class _Ctl:
        calls: list[str] = []

        def request_rescan(self):
            self.calls.append('background')
            return True

        def rescan_library(self, **_kw):
            self.calls.append('blocking')
            return True

    class _Win:
        _c = _Ctl()
        _tag_edit = {'path': 'x.mp3', 'fields': {}, 'focus': 0, 'msg': ''}

    win = _Win()
    ui.MediaDeckWindow._tag_edit_save(win)
    assert win._c.calls == ['background']
    assert win._tag_edit is None
