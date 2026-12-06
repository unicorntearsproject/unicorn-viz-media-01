"""Auto-level measures in bounded memory, one track at a time, results on main.

Regression tests for the media audit 2026-11-27, P2-7: ``measure_gain()``
decoded the whole file into memory (about 59 MB per minute of audio, so
~3.5 GB for a one-hour mix), and every track start launched its own
measurement thread, which then wrote the playlist store and the backend from
off the main thread.

Device-free: synthetic WAV files in pytest temp dirs, a fake backend.
"""
from __future__ import annotations

import importlib.util
import threading
import tracemalloc
from pathlib import Path

import numpy as np
import pytest

sf = pytest.importorskip('soundfile')

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('media_controller_level_bounded',
                                               _ROOT / 'media_controller.py')
_mc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mc)


def _reference_gain(path: Path) -> float:
    """The original whole-file computation, for comparison."""
    from scipy.signal import lfilter
    data, sr = sf.read(str(path), dtype='float32', always_2d=True)
    mono = data.mean(axis=1).astype(np.float64)
    (b1, a1), (b2, a2) = _mc._k_weight_coeffs(float(sr))
    power = np.square(lfilter(b2, a2, lfilter(b1, a1, mono)))
    n = power.shape[0] // sr
    blocks = power[:n * sr].reshape(n, sr).mean(axis=1)
    rms = float(np.sqrt(max(1e-12, np.sort(blocks)[n // 2:].mean())))
    return float(np.clip(_mc._AUTOGAIN_TARGET_RMS / rms,
                         _mc._AUTOGAIN_MIN, _mc._AUTOGAIN_MAX))


def _write(path: Path, seconds: float, sr: int = 48_000, amp: float = 0.05,
           channels: int = 1) -> None:
    rng = np.random.default_rng(7)
    frames = int(seconds * sr)
    with sf.SoundFile(str(path), 'w', samplerate=sr, channels=channels,
                      subtype='PCM_16') as f:
        done = 0
        while done < frames:
            n = min(sr, frames - done)
            # A slow swell, so the loudest-half selection matters.
            env = 0.2 + 0.8 * ((done // sr) % 5) / 4.0
            f.write((rng.normal(0, amp * env, (n, channels))).astype('float32'))
            done += n


def test_streamed_gain_matches_the_whole_file_computation(tmp_path, monkeypatch) -> None:
    pytest.importorskip('scipy')
    p = tmp_path / 'odd.wav'
    _write(p, 7.37, sr=44_100, channels=2)
    # Small blocks so the filter state and per-second blocks cross many
    # chunk boundaries.
    monkeypatch.setattr(_mc, '_LEVEL_BLOCK_FRAMES', 1_000, raising=False)
    assert _mc.measure_gain(p) == pytest.approx(_reference_gain(p), rel=1e-9)


def test_measurement_memory_does_not_grow_with_track_length(tmp_path) -> None:
    pytest.importorskip('scipy')
    import scipy.signal  # noqa: F401  (import cost is not measurement cost)
    p = tmp_path / 'minute.wav'
    _write(p, 60.0)
    tracemalloc.start()
    try:
        gain = _mc.measure_gain(p)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert gain is not None
    # The old whole-file decode peaked near 59 MB per minute of audio.
    assert peak < 12 * 1024 * 1024, f'peak {peak / 1e6:.1f} MB'


class _GainBackend:
    can_seek = can_volume = True
    can_crossfade = False

    def __init__(self) -> None:
        self.gains: list[tuple[float, str]] = []

    def set_track_gain(self, g):
        self.gains.append((round(float(g), 3), threading.current_thread().name))

    def play(self, path, duration_s=0.0):
        pass

    def stop(self):
        pass

    def is_playing(self):
        return True

    def is_ended(self):
        return False

    def position_s(self):
        return 0.0

    def duration_s(self):
        return 0.0

    def set_volume(self, v):
        pass


def test_rapid_skipping_runs_one_measurement_at_a_time(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(_mc, '_make_backend', lambda volume: _GainBackend())
    monkeypatch.setattr(_mc, 'level_decoder_available', lambda: True)
    gate = threading.Event()
    first_started = threading.Event()
    lock = threading.Lock()
    running = 0
    peak = 0
    measured: list[str] = []

    def gated_measure(path):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        measured.append(Path(path).name)
        first_started.set()
        gate.wait(10.0)
        with lock:
            running -= 1
        return 1.5

    monkeypatch.setattr(_mc, 'measure_gain', gated_measure)
    ctl = _mc.MediaController(object(), {
        'enabled': True, 'media_dir': str(tmp_path), 'shuffle': False,
        'auto_level': True, 'crossfade': False,
        'playlists_path': str(tmp_path / 'pl.json')})
    ctl._library = [{'path': tmp_path / f't{i}.mp3', 'title': f't{i}',
                     'duration_s': 100.0} for i in range(10)]
    store_threads: list[str] = []
    real_remember = ctl.playlists.remember_gain

    def remember(path, gain):
        store_threads.append(threading.current_thread().name)
        real_remember(path, gain)
    monkeypatch.setattr(ctl.playlists, 'remember_gain', remember)

    ctl.play_index(0)
    assert first_started.wait(10.0)
    for i in range(1, 10):                   # skip, skip, skip ...
        ctl.play_index(i)
    workers = [t for t in threading.enumerate() if t.name == 'media-autolevel']
    assert len(workers) == 1
    gate.set()
    workers[0].join(10.0)
    assert not workers[0].is_alive()
    assert peak == 1
    assert measured == ['t0.mp3', 't9.mp3']  # the stale middle requests drop
    ctl.update(0.016, None)                  # results land on the main thread
    main = threading.current_thread().name
    assert ctl._backend.gains == [(1.5, main)]          # only t9 is live
    assert store_threads == [main, main]                # both cached, on main
    assert ctl.playlists.gain_for(str(tmp_path / 't0.mp3')) == 1.5
