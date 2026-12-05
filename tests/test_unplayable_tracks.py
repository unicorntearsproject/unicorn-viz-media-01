"""Unplayable tracks must stop the player, not start one track per frame.

Regression test for the media audit 2026-11-27, P1-2: with a backend that
reports every track as ended (music drive unmounted, files moved), 120 frames
produced 121 track starts, 121 store writes and 121 measurement threads, and
under repeat-all it never stopped.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('media_controller_duds',
                                               _ROOT / 'media_controller.py')
_mc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mc)


class _Backend:
    """Counts starts; ``plays`` decides whether a started track really plays."""
    can_seek = can_volume = can_crossfade = False

    def __init__(self, plays: bool) -> None:
        self.plays = plays
        self.starts = 0
        self._pos = 0.0

    def play(self, path, duration_s=0.0):
        self.starts += 1
        self._pos = 0.0

    def is_playing(self):
        if self.plays and self._pos < 30.0:
            self._pos += 10.0             # three frames of real playback
            return True
        return False

    def is_ended(self):
        return True

    def position_s(self):
        return self._pos

    def duration_s(self):
        return 0.0

    def set_volume(self, v):
        pass


def _controller(tmp_path, backend):
    class _App:
        vj_api = None

    ctl = _mc.MediaController(_App(), {
        'enabled': True, 'media_dir': str(tmp_path), 'shuffle': False,
        'auto_level': False, 'playlists_path': str(tmp_path / 'pl.json')})
    ctl._library = [
        {'path': Path(f'/gone/{i}.mp3'), 'title': f'T{i}', 'duration_s': 200.0,
         'bucket': ''} for i in range(8)]
    ctl._backend = backend
    ctl.repeat = 'all'
    return ctl


def test_unplayable_tracks_stop_playback_after_a_few_attempts(tmp_path, caplog) -> None:
    backend = _Backend(plays=False)
    ctl = _controller(tmp_path, backend)
    ctl._start_track(0)

    for _ in range(120):                  # two seconds of frames
        ctl.update(1 / 60, None)

    assert backend.starts == ctl._MAX_DUDS_IN_A_ROW
    assert ctl._status == 'stopped'
    assert any('could not be played' in r.getMessage() for r in caplog.records)


def test_tracks_that_really_play_keep_advancing(tmp_path) -> None:
    backend = _Backend(plays=True)
    ctl = _controller(tmp_path, backend)
    ctl._start_track(0)

    for _ in range(40):                   # ten tracks' worth of frames
        ctl.update(1 / 60, None)

    assert backend.starts >= 8
    assert ctl._status == 'playing'
