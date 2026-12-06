"""A track shorter than the crossfade plays to its end.

Regression test for the media audit 2026-11-27, P2-6: the early crossfade
fired when the time left was within the crossfade length, which a 2 s track
meets on its first frame with the default 3 s crossfade, so jingles and drops
were faded away unheard (30 track starts in 30 frames).

Device-free: a fake crossfading backend driven by a fake clock.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('media_controller_short_xfade',
                                               _ROOT / 'media_controller.py')
_mc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mc)


class _Backend:
    """Plays each track for its tagged length on a clock advanced by tick()."""
    can_seek = can_volume = False
    can_crossfade = True

    def __init__(self) -> None:
        self.starts: list[tuple[str, str]] = []
        self.lengths: dict[str, float] = {}
        self.pos = 0.0
        self.cur = ''

    def _begin(self, path, how):
        self.cur = Path(path).name
        self.pos = 0.0
        self.starts.append((how, self.cur))

    def play(self, path, duration_s=0.0):
        self._begin(path, 'play')

    def crossfade_to(self, path, fade_s=3.0):
        self._begin(path, 'fade')
        return True

    def tick(self, dt):
        self.pos += dt

    def stop(self):
        self.cur = ''

    def is_playing(self):
        return bool(self.cur) and self.pos < self.lengths.get(self.cur, 0.0)

    def is_ended(self):
        return bool(self.cur) and not self.is_playing()

    def position_s(self):
        return self.pos

    def duration_s(self):
        return self.lengths.get(self.cur, 0.0)

    def set_volume(self, v):
        pass


@pytest.fixture
def backend(monkeypatch):
    b = _Backend()
    monkeypatch.setattr(_mc, '_make_backend', lambda volume: b)
    return b


def _controller(tmp_path: Path, backend: _Backend, lengths: list[float]):
    lib = tmp_path / 'lib'
    lib.mkdir()
    ctl = _mc.MediaController(object(), {
        'enabled': True, 'media_dir': str(lib), 'shuffle': False,
        'auto_level': False, 'crossfade': True, 'crossfade_ms': 3000,
        'repeat': 'all', 'playlists_path': str(tmp_path / 'pl.json')})
    tracks = []
    for i, length in enumerate(lengths):
        name = f't{i}.mp3'
        backend.lengths[name] = length
        tracks.append({'path': lib / name, 'title': name, 'duration_s': length})
    ctl._install_library(tracks, shuffle=False)
    ctl._shuffle = False
    return ctl


def _run(ctl, seconds: float, dt: float = 0.1) -> None:
    for _ in range(round(seconds / dt)):
        ctl.update(dt, None)              # update() ticks the backend clock


def test_short_track_plays_to_its_end(tmp_path, backend) -> None:
    ctl = _controller(tmp_path, backend, [2.0, 2.0, 2.0])
    ctl.play_index(0)
    _run(ctl, 1.9)
    assert [n for _h, n in backend.starts] == ['t0.mp3']      # not skipped
    _run(ctl, 0.3)                                            # its end
    assert [n for _h, n in backend.starts] == ['t0.mp3', 't1.mp3']
    _run(ctl, 1.5)
    assert len(backend.starts) == 2                           # t1 plays on


def test_long_tracks_still_crossfade_and_short_ones_start_clean(
        tmp_path, backend) -> None:
    ctl = _controller(tmp_path, backend, [20.0, 2.0, 20.0])
    ctl.play_index(0)
    _run(ctl, 16.5)
    assert backend.starts == [('play', 't0.mp3')]
    _run(ctl, 1.0)                     # 3 s before t0's end: fade begins
    # The 2 s track is not faded in for longer than it lasts.
    assert backend.starts == [('play', 't0.mp3'), ('play', 't1.mp3')]
    _run(ctl, 2.2)                     # t1 played out in full
    assert [n for _h, n in backend.starts] == ['t0.mp3', 't1.mp3', 't2.mp3']
