"""The last-resort ``aplay`` fallback never plays a compressed file as noise.

Regression test for the media audit 2026-11-27, P2-11: anything that was not
mpv or ffplay was launched as ``<player> <file>``, and aplay reads an MP3 or
FLAC as raw 8-bit PCM: loud static.  No process is started here: Popen is
replaced by a recorder.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('media_controller_aplay',
                                               _ROOT / 'media_controller.py')
_mc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mc)


class _FakeProc:
    def poll(self):
        return None


@pytest.fixture
def launched(monkeypatch):
    cmds: list[list[str]] = []

    def fake_popen(cmd, **_kw):
        cmds.append(list(cmd))
        return _FakeProc()
    monkeypatch.setattr(_mc.subprocess, 'Popen', fake_popen)
    return cmds


@pytest.mark.parametrize('name', ['song.mp3', 'song.flac', 'song.ogg', 'song.m4a'])
def test_aplay_refuses_compressed_files(launched, name) -> None:
    b = _mc._SubprocessBackend('/usr/bin/aplay')
    b.play(Path('/music') / name)
    assert launched == []
    assert b.is_ended() and not b.is_playing()   # reads as a dud, not as audio


def test_aplay_still_plays_wav(launched) -> None:
    b = _mc._SubprocessBackend('/usr/bin/aplay')
    b.play(Path('/music/take.WAV'))
    assert launched == [['/usr/bin/aplay', '/music/take.WAV']]


def test_mpv_and_ffplay_play_anything(launched) -> None:
    _mc._SubprocessBackend('/usr/bin/mpv').play(Path('/m/a.mp3'))
    _mc._SubprocessBackend('/usr/bin/ffplay').play(Path('/m/b.flac'))
    assert [c[-1] for c in launched] == ['/m/a.mp3', '/m/b.flac']
