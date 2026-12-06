"""Playback and store failures that used to be swallowed are now logged.

Regression tests for the media audit 2026-11-27, P3-9: bare ``except: pass``
hid failed pauses, seeks and store writes the operator would want to know
about.  The recovery is unchanged (the player carries on as before); only a
log line is added.  No process, device or window is opened: the backends get
fake handles.
"""
from __future__ import annotations

import importlib.util
import logging
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('media_controller_p3media',
                                               _ROOT / 'media_controller.py')
_mc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mc)


class _NoSignalProc:
    """A player process that cannot be signaled (as on Windows)."""

    def send_signal(self, _sig) -> None:
        raise OSError('signal not supported')


class _BrokenPlayer:
    def set_time(self, _ms) -> None:
        raise RuntimeError('libvlc refused the seek')


def test_failed_pause_and_resume_are_logged(caplog) -> None:
    b = _mc._SubprocessBackend('/usr/bin/mpv')
    b._proc = _NoSignalProc()
    with caplog.at_level(logging.WARNING, logger=_mc.log.name):
        b.pause()
        assert b._paused                 # the state it already intended
        b.resume()
    msgs = [r.getMessage() for r in caplog.records]
    assert any('pausing the player process failed' in m for m in msgs)
    assert any('resuming the player process failed' in m for m in msgs)


def test_failed_seek_is_logged(caplog) -> None:
    b = object.__new__(_mc._VlcBackend)
    b._players = [_BrokenPlayer()]
    b._active = 0
    with caplog.at_level(logging.WARNING, logger=_mc.log.name):
        b.seek_s(12.5)                   # must not raise
    assert any('seek failed' in r.getMessage() for r in caplog.records)
