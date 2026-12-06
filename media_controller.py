"""Local media player subsystem for unicorn-viz.

Scans a directory of audio files, reads ID3/Vorbis/FLAC tags via mutagen,
and plays them back via python-vlc (libvlc).  Exposes a snapshot() interface
identical to SpotifyController so the existing now-playing HUD band and
overlay banner require zero format changes.

Playback engine priority:
  1. python-vlc (libvlc) — cross-platform; works on Linux, Windows, macOS
  2. subprocess mpv — Linux/macOS fallback when VLC is not installed
  3. subprocess ffplay — last-resort fallback

Position tracking uses VLC's native get_position() / get_length() when
available; the mpv/ffplay paths estimate position via wall-clock elapsed time.

Crossfade: the VLC backend runs two MediaPlayer instances and overlaps them
with a volume ramp (``crossfade_to``); ``crossfade_ms`` sets the ramp length.
The mpv/ffplay backends cannot overlap and cut instead.
"""
from __future__ import annotations

__version__ = '0.31.7'

import hashlib
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

HELP_ENTRIES = [
    ('Local Media', 'Shift+L', 'Toggle the Media Deck window'),
    ('Local Media', 'Ctrl+Alt+M', 'Play / pause'),
    ('Local Media', 'Ctrl+Alt+N', 'Next track'),
    ('Local Media', 'Ctrl+Alt+B', 'Previous track / restart'),
    ('Local Media', 'Ctrl+Alt+Shift+M', 'Toggle shuffle'),
    ('Local Media', 'Esc Esc', 'Close the Media Deck window (press twice)'),
    ('Local Media', 'Ctrl+V', 'Paste into a Media Deck text field'),
]

# Audio file extensions to scan for
_AUDIO_EXTS: frozenset[str] = frozenset({
    '.mp3', '.flac', '.ogg', '.oga', '.opus',
    '.wav', '.aiff', '.aif', '.m4a', '.aac',
    '.wma', '.ape', '.mpc', '.wv',
})

# Fallback subprocess players tried in order when VLC is unavailable
_FALLBACK_PLAYERS: tuple[str, ...] = ('mpv', 'ffplay', 'aplay')
# The only files the last-resort ``aplay`` decodes; everything else is refused.
_APLAY_EXTS: frozenset[str] = frozenset({'.wav', '.wave'})

# Faceted-filter categories (the mixer's tag facets, minus the DJ-only
# BPM/stems ones).  'decade' is derived from the year tag: a listener thinks
# "90s", not "match 1990..1999", the same way a DJ thinks in BPM ranges.
_FACETS: tuple[str, ...] = ('artist', 'album', 'genre', 'decade')

# Sortable columns.  'length' and 'year' are numeric; missing values sort
# last so real answers surface first in either direction.
_SORT_KEYS: tuple[str, ...] = ('title', 'artist', 'album', 'year', 'length')


def _decade_of(year: str) -> str:
    """'1994' -> '1990s'; '' when the year is unknown."""
    y = str(year or '')
    return f'{y[:3]}0s' if len(y) == 4 and y.isdigit() else ''


def _year_of(date_tag: str) -> str:
    """The four-digit year at the front of a date tag ('' when unparseable).

    Date tags arrive as '1994', '1994-06-01', or free text; only the year is
    displayable or filterable, so only the year is kept.
    """
    s = str(date_tag or '').strip()
    return s[:4] if len(s) >= 4 and s[:4].isdigit() else ''


def _read_tags(path: Path) -> dict[str, Any]:
    """Return {'title', 'artist', 'album', 'genre', 'year', 'duration_s'}.

    Falls back gracefully when mutagen is unavailable or tags are absent.
    """
    title = path.stem
    artist = ''
    album = ''
    genre = ''
    year = ''
    duration_s = 0.0

    try:
        import mutagen  # noqa: PLC0415
        f = mutagen.File(str(path), easy=True)
        if f is None:
            return {'title': title, 'artist': artist, 'album': album,
                    'genre': genre, 'year': year, 'duration_s': duration_s}
        if f.info and hasattr(f.info, 'length'):
            duration_s = max(0.0, float(f.info.length or 0.0))
        tags = f.tags or {}
        def _tag(key: str) -> str:
            v = tags.get(key)
            if v is None:
                return ''
            if isinstance(v, list):
                return str(v[0]).strip() if v else ''
            return str(v).strip()
        t = _tag('title')
        if t:
            title = t
        a = _tag('artist') or _tag('albumartist')
        if a:
            artist = a
        al = _tag('album')
        if al:
            album = al
        genre = _tag('genre')
        year = _year_of(_tag('date') or _tag('year'))
    except Exception as exc:
        log.debug('media-01: mutagen error on %s: %s', path.name, exc)

    return {'title': title, 'artist': artist, 'album': album,
            'genre': genre, 'year': year, 'duration_s': duration_s}


# Background library-scan cache, keyed by resolved media-dir string.  Populated
# by MediaController.prescan_async() so the ~842-track walk+tag-read (the
# controller's biggest startup cost, ~0.6s) overlaps the app's splash screen
# instead of stalling boot after it.  Mirrors ImageShowcase's prefetch cache.
_LIBRARY_SCAN_CACHE: dict[str, list[dict[str, Any]]] = {}
_LIBRARY_SCAN_LOCK = threading.Lock()
# In-flight prescans, keyed like the cache.  rescan_library() WAITS on these
# rather than racing them: a non-blocking miss used to send the main thread
# off to walk the same 10.7k files the prescan thread was already walking,
# so the library was scanned twice at once and the two contended for disk
# (2026-09-02).  Waiting is strictly faster than duplicating the work.
_LIBRARY_SCAN_PENDING: dict[str, threading.Event] = {}


# -- auto-level (loudness match) ---------------------------------------------
#
# A deliberate copy of dj-mixer-01's deck auto-gain (the two drop-ins run in
# isolation, so each carries its own -- same policy as tags.py): K-weighted
# RMS (ITU-R BS.1770) over the loudest half of the track, normalized to the
# mixer's target and clamped so a pathological file can never slam the mix.
# Keep these three constants in step with dj-mixer-01/deck.py.
_AUTOGAIN_TARGET_RMS = 0.093
_AUTOGAIN_MIN, _AUTOGAIN_MAX = 0.4, 2.5


def _k_weight_coeffs(fs: float):
    """ITU-R BS.1770 K-weighting biquads (b, a) for samplerate *fs*.

    Two stages: a high-shelf "pre-filter" modeling the head's boost of the
    presence band, and an RLB high-pass de-weighting sub-bass.  Parametric
    rather than the tabulated 48 kHz constants, so it is exact at any rate.
    Unweighted RMS over-counts bass: a bass-heavy track measures louder than
    it sounds and gets pulled down too far against a bright one.
    """
    import numpy as np  # noqa: PLC0415
    f0, g, q = 1681.9744509555319, 3.99984385397, 0.7071752369554193
    k = np.tan(np.pi * f0 / fs)
    vh = 10.0 ** (g / 20.0)
    vb = vh ** 0.4996667741545416
    a0 = 1 + k / q + k * k
    b1 = np.array([(vh + vb * k / q + k * k) / a0, 2 * (k * k - vh) / a0,
                   (vh - vb * k / q + k * k) / a0])
    a1 = np.array([1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0])
    f0, q = 38.13547087613982, 0.5003270373253953
    k = np.tan(np.pi * f0 / fs)
    a0 = 1 + k / q + k * k
    b2 = np.array([1.0, -2.0, 1.0])
    a2 = np.array([1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0])
    return (b1, a1), (b2, a2)


def level_decoder_available() -> bool:
    """Whether anything on this machine can decode audio for measurement."""
    for mod in ('soundfile', 'av'):
        try:
            __import__(mod)
            return True
        except Exception:
            continue
    return False


# Frames per decode block for auto-level.  Memory is bounded by this, not by
# the track's length (audit 2026-11-27, P2-7: a one-hour mix needed ~3.5 GB).
_LEVEL_BLOCK_FRAMES = 65_536


def _level_stream(path: Path) -> tuple:
    """``(iterator of mono float64 chunks, samplerate)`` for *path*.

    soundfile first (block reads), PyAV second (frame by frame, resampled to
    48 kHz mono).  Returns ``(None, 0)`` when nothing can open it; measurement
    is then skipped and the track plays at unity, which is what it did before
    auto-level existed.  A decode error part-way through raises from the
    iterator; :func:`measure_gain` treats that as unmeasurable.
    """
    import numpy as np  # noqa: PLC0415
    try:
        import soundfile as sf  # noqa: PLC0415
        sr = int(sf.info(str(path)).samplerate)

        def _sf_chunks():
            for block in sf.blocks(str(path), blocksize=_LEVEL_BLOCK_FRAMES,
                                   dtype='float32', always_2d=True):
                yield block.mean(axis=1).astype(np.float64)
        return _sf_chunks(), sr
    except Exception as exc:
        log.debug('media-01: soundfile cannot open %s for auto-level: %s', path, exc)
    try:
        import av  # noqa: PLC0415
        with av.open(str(path)) as probe:
            if not probe.streams.audio:
                return None, 0
    except Exception as exc:
        log.debug('media-01: auto-level decode failed for %s: %s', path, exc)
        return None, 0

    def _av_chunks():
        with av.open(str(path)) as container:
            stream = container.streams.audio[0]
            resampler = av.AudioResampler(format='flt', layout='mono',
                                          rate=48_000)
            for frame in container.decode(stream):
                for out in resampler.resample(frame):
                    yield out.to_ndarray().reshape(-1).astype(np.float64)
            for out in resampler.resample(None):
                yield out.to_ndarray().reshape(-1).astype(np.float64)
    return _av_chunks(), 48_000


def measure_gain(path: Path) -> float | None:
    """Loudness-normalizing gain for *path* (K-weighted, loudest half).

    Per-second RMS blocks, top 50%, so long quiet intros/outros do not
    inflate a quiet track's gain.  None when the file cannot be measured.

    Streams the file in blocks of :data:`_LEVEL_BLOCK_FRAMES` with the
    K-weighting filters' state carried across blocks, so the answer matches
    a whole-file pass while memory stays flat whatever the track's length.
    """
    import numpy as np  # noqa: PLC0415
    chunks, sr = _level_stream(path)
    if chunks is None or sr <= 0:
        return None
    try:
        from scipy.signal import lfilter  # noqa: PLC0415
        (b1, a1), (b2, a2) = _k_weight_coeffs(float(sr))
        z1 = np.zeros(max(len(a1), len(b1)) - 1)
        z2 = np.zeros(max(len(a2), len(b2)) - 1)
    except Exception:
        lfilter = None                     # weighting optional, never fatal
    blocks: list[float] = []               # mean power per whole second
    carry = np.zeros(0)
    total = 0.0
    count = 0
    try:
        for mono in chunks:
            if lfilter is not None:
                y, z1 = lfilter(b1, a1, mono, zi=z1)
                mono, z2 = lfilter(b2, a2, y, zi=z2)
            power = np.square(mono)
            total += float(power.sum())
            count += power.shape[0]
            power = np.concatenate((carry, power)) if carry.size else power
            whole = power.shape[0] // sr
            if whole:
                blocks.extend(power[:whole * sr].reshape(whole, sr).mean(axis=1).tolist())
            carry = power[whole * sr:].copy()
    except Exception as exc:
        log.debug('media-01: auto-level decode failed for %s: %s', path, exc)
        return None
    if count < 4096:
        return None
    if len(blocks) >= 2:
        loud = np.sort(np.asarray(blocks))[len(blocks) // 2:]
        rms = float(np.sqrt(max(1e-12, loud.mean())))
    else:
        rms = float(np.sqrt(max(1e-12, total / count)))
    return float(np.clip(_AUTOGAIN_TARGET_RMS / rms,
                         _AUTOGAIN_MIN, _AUTOGAIN_MAX))


_CACHE_VERSION = 1
_TAG_WORKERS = 8
#: Override the cache directory (tests point it at a temp dir).
_CACHE_DIR_ENV = 'UNICORNVIZ_MEDIA_CACHE_DIR'


def _app_root() -> Path:
    """The app root, honoring core's ``UNICORNVIZ_APP_ROOT`` override."""
    root = os.environ.get('UNICORNVIZ_APP_ROOT', '').strip()
    return Path(root).expanduser() if root else Path(__file__).resolve().parents[2]


def _writable_path(rel: str, *, is_dir: bool = False) -> Path:
    """``_app_root() / rel`` -- exactly as before -- unless it is read-only.

    Tools audit A-P2-13: an rpm/deb prefix or an all-users Windows install
    cannot be written by a normal user.  Core's ``resolve_writable_path``
    (beta.209) then moves the path under its per-user state folder with the
    same relative layout.  A root core does not know (a test's
    ``UNICORNVIZ_APP_ROOT`` set after core was imported) or an older core
    without the helper keeps today's path.  Nothing is created or migrated.
    """
    preferred = _app_root() / rel
    try:
        from unicornviz.paths import resolve_path, resolve_writable_path  # noqa: PLC0415
    except ImportError:
        return preferred
    core_preferred = resolve_path(rel)
    if os.path.realpath(core_preferred) != os.path.realpath(preferred):
        return preferred
    chosen = resolve_writable_path(rel, is_dir=is_dir)
    return preferred if chosen == core_preferred else chosen


def _cache_dir() -> Path:
    override = os.environ.get(_CACHE_DIR_ENV, '').strip()
    if override:
        return Path(override).expanduser()
    return _writable_path('runtime', is_dir=True)


def _cache_path(root: Path | None = None) -> Path:
    """Where the tag cache for *root* lives (beside the playlists store).

    One file **per media root** (2026-09-05).  There used to be a single
    ``media_library_cache.json``, and every scan of any directory rewrote
    it -- including the test suite's scans of five-file temp libraries,
    which ran on every commit hook.  Nine of the owner's last ten sessions
    therefore started with "0 cached, 10843 read": a 7-14 s tag re-read on
    the main thread, for a cache that had been intact the night before.
    Keying the file by root makes that structurally impossible; the env
    override is belt and braces for tests.
    """
    base = _cache_dir()
    if root is None:
        return base / 'media_library_cache.json'          # legacy, read-only
    digest = hashlib.sha1(str(root).encode('utf-8', 'replace'),
                          usedforsecurity=False).hexdigest()[:12]
    return base / f'media_library_cache-{digest}.json'


def _load_tag_cache(root: Path) -> dict[str, dict[str, Any]]:
    """Read the persisted tag cache for *root*: {path: {size, mtime, **tags}}.

    A miss of any kind is not an error -- the scan simply re-reads tags.
    Falls back to the legacy single-file cache once, keeping only the
    entries that actually live under *root*.
    """
    for path in (_cache_path(root), _cache_path(None)):
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
        except Exception:
            continue
        if int(raw.get('version', 0)) != _CACHE_VERSION:
            continue
        entries = dict(raw.get('entries') or {})
        if path.name == 'media_library_cache.json':
            prefix = str(root).rstrip(os.sep) + os.sep
            entries = {k: v for k, v in entries.items() if k.startswith(prefix)}
            if not entries:
                continue
        return entries
    return {}


def _save_tag_cache(root: Path, entries: dict[str, dict[str, Any]]) -> None:
    """Persist *root*'s tag cache, atomically.  Best-effort: a failure here
    only costs the next start its speed, never correctness."""
    try:
        path = _cache_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps({'version': _CACHE_VERSION,
                                   'entries': entries}),
                       encoding='utf-8')
        tmp.replace(path)
    except Exception as exc:
        log.debug('media-01: tag cache not saved: %s', exc)


def _tag_workers_from_cfg(cfg: dict[str, Any] | None) -> int:
    """``[media] tag_workers`` (threads reading tags on a scan), clamped 1..32."""
    try:
        raw = int((cfg or {}).get('tag_workers', _TAG_WORKERS) or _TAG_WORKERS)
    except (TypeError, ValueError):
        raw = _TAG_WORKERS
    return max(1, min(32, raw))


def _scan_library(directory: Path, workers: int = _TAG_WORKERS) -> list[dict[str, Any]]:
    """Walk *directory* and return a list of track metadata dicts.

    Tag reads dominate this scan (a 10.7k-track library spent ~15s in
    mutagen), so results are cached on disk keyed by path + size + mtime.
    A warm start then costs one ``stat`` per file instead of one tag parse,
    and only genuinely new or edited files are re-read -- those in parallel,
    since the work is I/O-bound.  Correctness never depends on the cache:
    any miss, staleness or read failure just falls back to reading tags.
    """
    try:
        root = directory.resolve() if directory.exists() else directory
    except OSError:
        root = directory
    cache = _load_tag_cache(root)
    fresh: dict[str, dict[str, Any]] = {}
    found: list[tuple[Path, str, int, float]] = []
    try:
        for walk_dir, _dirs, files in os.walk(directory):
            for name in sorted(files):
                p = Path(walk_dir) / name
                if p.suffix.lower() not in _AUDIO_EXTS:
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                found.append((p, str(p), int(st.st_size), float(st.st_mtime)))
    except Exception as exc:
        log.warning('media-01: library scan error: %s', exc)
        return []

    stale: list[tuple[Path, str, int, float]] = []
    hits = 0
    for item in found:
        _p, key, size, mtime = item
        ent = cache.get(key)
        if (ent is not None and int(ent.get('size', -1)) == size
                and abs(float(ent.get('mtime', -1.0)) - mtime) < 1e-6):
            fresh[key] = ent
            hits += 1
        else:
            stale.append(item)

    if stale:
        def _one(item: tuple[Path, str, int, float]) -> tuple[str, dict[str, Any]]:
            p, key, size, mtime = item
            meta = dict(_read_tags(p))
            meta['size'] = size
            meta['mtime'] = mtime
            return key, meta

        try:
            with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
                for key, meta in pool.map(_one, stale):
                    fresh[key] = meta
        except Exception as exc:      # pool unavailable: plain sequential read
            log.debug('media-01: parallel tag read unavailable (%s)', exc)
            for item in stale:
                key, meta = _one(item)
                fresh[key] = meta

    tracks: list[dict[str, Any]] = []
    for p, key, _size, _mtime in found:
        meta = {k: v for k, v in fresh.get(key, {}).items()
                if k not in ('size', 'mtime')}
        tracks.append({'path': p, **meta})

    log.info('media-01: scan %d track(s) — %d cached, %d read',
             len(tracks), hits, len(stale))
    if stale or len(fresh) != len(cache):
        _save_tag_cache(root, fresh)
    return tracks


class _VlcBackend:
    """python-vlc playback backend."""

    def __init__(self, volume: int) -> None:
        import vlc  # noqa: PLC0415
        self._vlc = vlc
        # --aout=pulse: route through PulseAudio (pipewire-pulse on modern
        # Linux).  VLC's native PipeWire output module segfaults in
        # pw_thread_loop_lock when audio_set_volume races output creation
        # (observed crash 2026-07-16); the pulse module handles it safely.
        args = ['--no-video', '--quiet', '--aout=pulse']
        self._instance = vlc.Instance(args)
        # Two players so tracks can overlap for a true crossfade: the active
        # one carries the current track; the other fades the old one out.
        self._players = [self._instance.media_player_new(),
                         self._instance.media_player_new()]
        self._active = 0
        self._volume = max(0, min(200, volume))
        # Per-player auto-level gain (1.0 = unity).  Per player, not global:
        # during a crossfade the outgoing track keeps *its* measured gain
        # while the incoming one ramps up under its own.
        self._gains = [1.0, 1.0]
        self._fade: list | None = None    # [elapsed_s, fade_s, outgoing idx]
        self._pending_volume = False      # apply volume once playback clock runs
        # Never set volume on a player without a live audio output: libvlc
        # aout modules can crash (see --aout=pulse note above).  Volume is
        # deferred to tick() after the playback clock starts.

    @property
    def _player(self):
        return self._players[self._active]

    def _eff(self, idx: int, frac: float = 1.0) -> int:
        """Effective VLC volume for player *idx*: user volume x its
        auto-level gain x a fade fraction, clamped to VLC's 0-200."""
        return int(max(0.0, min(200.0,
                                self._volume * self._gains[idx] * frac)))

    def _output_is_live(self, idx: int) -> bool:
        """True when player *idx* actually has an audio output object.

        ``audio_set_volume()`` reaches straight into libvlc's aout.  Between
        ``play()`` and the first decoded frame that object does not exist, and
        the pulse/PipeWire module then walks a null thread loop and takes the
        whole process down with SIGSEGV -- not an exception, so the
        ``try/except`` wrappers around these calls never see it.

        ``get_time()`` only advances once output is running, which makes it
        the cheapest honest proxy for "safe to touch".  See the __init__ note:
        never set volume on a player without a live audio output.
        """
        try:
            return self._players[idx].get_time() > 0
        except Exception:
            return False

    def _set_volume(self, idx: int, volume: int) -> bool:
        """Set player *idx*'s volume if its output is live; skip if not.

        Skipping is safe by construction: a player with no audio output is
        also a player nobody can hear yet, so there is nothing to be loud.
        """
        if not self._output_is_live(idx):
            return False
        try:
            self._players[idx].audio_set_volume(int(volume))
            return True
        except Exception:
            return False

    def set_track_gain(self, gain: float) -> None:
        """Auto-level: set the ACTIVE player's loudness gain.

        Called by the controller when a track starts (cached measurement) or
        when a background measurement lands mid-track.  Applied through the
        same deferred path as volume, so it can never race the audio output
        into the pw_thread_loop_lock crash."""
        try:
            g = float(gain)
        except (TypeError, ValueError):
            g = 1.0
        self._gains[self._active] = max(0.1, min(4.0, g))
        if self._fade is not None:
            return                        # tick()'s ramp re-applies it
        try:
            if self._player.get_time() > 0:
                self._player.audio_set_volume(self._eff(self._active))
            else:
                self._pending_volume = True
        except Exception:
            self._pending_volume = True

    def play(self, path: Path) -> None:
        self._end_fade(hard=True)
        self._gains[self._active] = 1.0   # new track: unity until measured
        media = self._instance.media_new(str(path))
        self._player.set_media(media)
        self._player.play()
        # Volume applies in tick() once get_time() advances: play() is async
        # and the audio output does not exist yet at this point.
        self._pending_volume = True

    can_crossfade = True

    def crossfade_to(self, path: Path, fade_s: float = 3.0) -> bool:
        """Start *path* on the idle player at volume 0 and begin the ramp.

        The incoming player becomes active immediately (position/duration
        report the new track); :meth:`tick` drives the volume ramp and stops
        the outgoing player when it lands.
        """
        try:
            out_idx = self._active
            inc = self._players[1 - out_idx]
            inc.set_media(self._instance.media_new(str(path)))
            inc.play()
            # No audio_set_volume() here.  This line segfaulted on 2026-09-04:
            # play() is async, so the incoming player has no aout yet and the
            # call crashed inside the pulse module.  It is also unnecessary --
            # a player with no output cannot be heard, and tick()'s ramp sets
            # the real level on the first frame the output is live, which at
            # fade start is ~0 anyway.
            self._end_fade(hard=True)     # collapse any fade already running
            self._active = 1 - out_idx
            self._gains[self._active] = 1.0   # unity until measured
            self._fade = [0.0, max(0.2, float(fade_s)), out_idx]
            return True
        except Exception:
            return False

    def tick(self, dt: float) -> None:
        """Apply deferred volume + advance the crossfade ramp (every frame)."""
        if self._pending_volume:
            try:
                if self._player.get_time() > 0:   # audio output is live now
                    self._player.audio_set_volume(self._eff(self._active))
                    self._pending_volume = False
            except Exception:
                self._pending_volume = False
        if self._fade is None:
            return
        self._fade[0] += max(0.0, float(dt))
        t = min(1.0, self._fade[0] / self._fade[1])
        out_idx = self._fade[2]
        self._set_volume(self._active, self._eff(self._active, t))
        self._set_volume(out_idx, self._eff(out_idx, 1.0 - t))
        if t >= 1.0:
            self._end_fade()

    def _end_fade(self, hard: bool = False) -> None:
        if self._fade is None:
            return
        out_idx = self._fade[2]
        self._fade = None
        try:
            self._players[out_idx].stop()
        except Exception as exc:
            log.debug('media-01: stopping the outgoing crossfade player failed: %s',
                      exc)
        # Restore levels for the next use, but only where the output survived
        # the stop() above -- the same hazard as crossfade_to, mirrored.  A
        # player whose output is gone gets its volume set by play()'s deferred
        # path the next time it is used.
        self._set_volume(out_idx, self._eff(out_idx))
        if hard:
            self._set_volume(self._active, self._eff(self._active))

    def pause(self) -> None:
        self._player.pause()

    def resume(self) -> None:
        if self._player.is_playing():
            return
        self._player.play()

    def stop(self) -> None:
        self._end_fade(hard=True)
        self._player.stop()

    def is_playing(self) -> bool:
        return bool(self._player.is_playing())

    def is_ended(self) -> bool:
        state = self._player.get_state()
        return state in (self._vlc.State.Ended, self._vlc.State.Error, self._vlc.State.NothingSpecial)

    def position_s(self) -> float:
        ms = self._player.get_time()
        return max(0.0, ms / 1000.0) if ms >= 0 else 0.0

    def duration_s(self) -> float:
        ms = self._player.get_length()
        return max(0.0, ms / 1000.0) if ms > 0 else 0.0

    def set_volume(self, volume: int) -> None:
        self._volume = max(0, min(200, volume))
        # Mid-fade tick() re-applies the ramp.  Before the playback clock
        # starts the aout may not exist (crash risk) — defer to tick().
        if self._fade is not None:
            return
        try:
            if self._player.get_time() > 0:
                self._player.audio_set_volume(self._eff(self._active))
            else:
                self._pending_volume = True
        except Exception:
            self._pending_volume = True

    can_seek = True
    can_volume = True

    def seek_s(self, seconds: float) -> None:
        try:
            self._player.set_time(int(max(0.0, seconds) * 1000))
        except Exception as exc:
            log.warning('media-01: seek failed: %s', exc)

    def shutdown(self) -> None:
        try:
            for p in self._players:
                p.stop()
                p.release()
            self._instance.release()
        except Exception as exc:
            log.debug('media-01: VLC shutdown failed: %s', exc)


class _SubprocessBackend:
    """Subprocess fallback backend (mpv / ffplay; aplay for WAV only)."""

    def __init__(self, player_bin: str) -> None:
        self._bin = player_bin
        self._proc: subprocess.Popen | None = None
        self._started_at: float = 0.0
        self._duration: float = 0.0
        self._paused: bool = False
        self._paused_at: float = 0.0
        self._position_offset: float = 0.0

    def play(self, path: Path, duration_s: float = 0.0) -> None:
        self.stop()
        self._duration = duration_s
        self._position_offset = 0.0
        self._paused = False

        if 'mpv' in self._bin:
            cmd = [self._bin, '--no-video', '--really-quiet', str(path)]
        elif 'ffplay' in self._bin:
            cmd = [self._bin, '-nodisp', '-autoexit', '-loglevel', 'quiet', str(path)]
        elif (Path(self._bin).stem.lower() == 'aplay'
                and Path(path).suffix.lower() not in _APLAY_EXTS):
            # aplay reads anything it does not recognize as raw 8-bit PCM, so
            # an MP3 or FLAC plays as loud static (audit 2026-11-27, P2-11).
            # Refuse instead: the track reads as ended, and the player's
            # dud guard stops after a few in a row.
            log.warning('media-01: aplay cannot decode %s; install python-vlc, '
                        'mpv or ffplay to play it', Path(path).name)
            self._proc = None
            return
        else:
            cmd = [self._bin, str(path)]

        try:
            self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._started_at = time.monotonic()
        except Exception as exc:
            log.warning('media-01: subprocess backend error: %s', exc)
            self._proc = None

    def pause(self) -> None:
        if self._proc and not self._paused:
            try:
                self._proc.send_signal(__import__('signal').SIGSTOP)
            except Exception as exc:
                log.warning('media-01: pausing the player process failed: %s', exc)
            self._paused = True
            self._paused_at = time.monotonic()
            self._position_offset += self._paused_at - self._started_at

    def resume(self) -> None:
        if self._proc and self._paused:
            try:
                self._proc.send_signal(__import__('signal').SIGCONT)
            except Exception as exc:
                log.warning('media-01: resuming the player process failed: %s', exc)
            self._paused = False
            self._started_at = time.monotonic()

    def stop(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception as exc:
                    log.debug('media-01: killing the player process failed: %s', exc)
            self._proc = None

    def is_playing(self) -> bool:
        if self._paused:
            return False
        if self._proc is None:
            return False
        return self._proc.poll() is None

    def is_ended(self) -> bool:
        if self._proc is None:
            return True
        return self._proc.poll() is not None

    def position_s(self) -> float:
        if self._paused:
            return self._position_offset
        if self._proc is None:
            return 0.0
        return self._position_offset + max(0.0, time.monotonic() - self._started_at)

    def duration_s(self) -> float:
        return self._duration

    def set_volume(self, volume: int) -> None:
        pass  # subprocess backends don't support runtime volume changes

    can_seek = False
    can_volume = False
    can_crossfade = False

    def seek_s(self, seconds: float) -> None:
        pass  # subprocess backends can't seek

    def shutdown(self) -> None:
        self.stop()


def _make_backend(volume: int) -> _VlcBackend | _SubprocessBackend | None:
    """Return the best available playback backend."""
    try:
        return _VlcBackend(volume)
    except Exception as exc:
        log.info('media-01: python-vlc unavailable (%s), trying subprocess', exc)

    for name in _FALLBACK_PLAYERS:
        found = shutil.which(name)
        if found:
            log.info('media-01: using subprocess backend: %s', found)
            return _SubprocessBackend(found)

    log.warning('media-01: no playback backend found (install python-vlc or mpv)')
    return None


class MediaController:
    """Local media player subsystem for unicorn-viz.

    Implements the same snapshot() interface as SpotifyController so the
    existing now-playing HUD band and overlay banner require no format changes.

    Thread-safety: update() is called on the main thread only; the backend's
    play/pause/stop calls are also main-thread-only.  Background threads do
    the library prescan and rescans, tag reads and auto-level measurement;
    their results are installed on the main thread in update().
    """


    # -- Config editor (core `c`, Performance tab) ---------------------------
    # Class-level so a controller built without __init__ (tests, tools) scans
    # with the shipped default.
    _tag_workers: int = _TAG_WORKERS
    # Startup picks that arrive while the prescan is still walking (the
    # normal case) wait here for the library; see _apply_deferred_startup().
    _pending_last_track: str = ''
    _boot_pending: bool = False
    # A rescan asked for while a load was in flight; run once it lands.
    _rescan_after_load: bool = False
    # Auto-level worker state (see _apply_auto_level); guarded by _level_lock.
    _level_next: tuple | None = None
    _level_busy: bool = False
    # Bumped on every library install; part of the buckets() cache key.
    _library_gen: int = 0
    _buckets_cache: tuple | None = None
    # (key, value) caches for the per-frame deck queries; see _view_key().
    _names_cache: tuple | None = None
    _parts_cache: tuple | None = None
    _view_cache: tuple | None = None
    _vparts_cache: tuple | None = None
    _rows_cache: tuple | None = None
    _stats_cache: tuple | None = None
    # True while the sounding file has left the library (see _remap_indices).
    _index_orphaned: bool = False
    CONFIG_EDITOR_CATEGORY = 'Performance'
    CONFIG_EDITOR_KEY = 'media'
    CONFIG_EDITOR_TITLE = 'Media player'
    _WINDOW_FPS_CHOICES = (10, 15, 20, 30, 50)
    _TAG_WORKER_CHOICES = (2, 4, 8, 16)

    def config_editor_settings(self) -> list[dict[str, object]]:
        """Deck-window refresh (live) and tag-scan worker count (next launch)."""
        interval = float(self._cfg.get('render_interval', 0.05) or 0.05)
        fps = 1.0 / max(1e-6, interval)
        fps_idx = min(range(len(self._WINDOW_FPS_CHOICES)),
                      key=lambda i: abs(self._WINDOW_FPS_CHOICES[i] - fps))
        workers = int(self._cfg.get('tag_workers', self._tag_workers) or self._tag_workers)
        w_idx = min(range(len(self._TAG_WORKER_CHOICES)),
                    key=lambda i: abs(self._TAG_WORKER_CHOICES[i] - workers))
        return [
            {'name': 'render_fps', 'label': 'Window refresh', 'kind': 'choice',
             'choices': tuple(str(c) for c in self._WINDOW_FPS_CHOICES), 'value': fps_idx,
             'config': 'media.render_interval',
             'hint': 'How often the deck window re-rasters (fps)'},
            {'name': 'tag_workers', 'label': 'Tag scan workers', 'kind': 'choice',
             'choices': tuple(str(c) for c in self._TAG_WORKER_CHOICES), 'value': w_idx,
             'restart': 'media', 'config': 'media.tag_workers',
             'hint': 'Threads reading tags on a library scan'},
            {'name': 'media_dir', 'label': 'Media folder', 'kind': 'text',
             'value': str(self._cfg.get('media_dir', '') or ''), 'placeholder': '(bundled media)',
             'restart': 'media', 'config': 'media.media_dir',
             'tab': 'System', 'section': 'Folders',
             'hint': 'Folder the media library scans (a --media-dir flag still wins)'},
        ]

    def set_config_setting(self, name: str, value: float | str) -> dict[str, object] | None:
        """Apply a config-editor row (refresh live; workers and folder at the next launch)."""
        if name == 'media_dir':
            folder = str(value).strip()
            self._cfg['media_dir'] = folder
            return {'media_dir': folder}
        idx = int(round(float(value)))
        if name == 'render_fps':
            fps = self._WINDOW_FPS_CHOICES[max(0, min(len(self._WINDOW_FPS_CHOICES) - 1, idx))]
            self._cfg['render_interval'] = 1.0 / float(fps)
            window = getattr(self, '_window', None)
            if window is not None:
                window._interval = max(0.02, 1.0 / float(fps))  # noqa: SLF001 - owner of the window
            return None
        if name == 'tag_workers':
            workers = self._TAG_WORKER_CHOICES[max(0, min(len(self._TAG_WORKER_CHOICES) - 1, idx))]
            self._cfg['tag_workers'] = int(workers)
            return {'tag_workers': int(workers)}
        return None

    @staticmethod
    def _resolve_media_dir(cfg: dict[str, Any]) -> Path:
        """Resolve the media directory from config (or the bundled default)."""
        raw_dir = str((cfg or {}).get('media_dir', '') or '').strip()
        if raw_dir:
            return Path(raw_dir).expanduser()
        return Path(__file__).parent / 'media'

    @classmethod
    def prescan_async(cls, cfg: dict[str, Any]) -> None:
        """Walk + tag-read the media library on a background thread.

        Called from app startup *before* the splash screen so the scan (the
        controller's dominant construction cost) overlaps the splash instead
        of stalling boot after it.  No SDL/GL/VLC — pure disk I/O + tag
        reads, safe off the main thread.  ``rescan_library`` later finds the
        result already cached and skips the walk.  Mirrors
        ``ImageShowcase.prefetch_async``.
        """
        if not bool((cfg or {}).get('enabled', False)):
            return
        media_dir = cls._resolve_media_dir(cfg)
        key = str(media_dir.resolve()) if media_dir.exists() else str(media_dir)
        with _LIBRARY_SCAN_LOCK:
            if key in _LIBRARY_SCAN_CACHE or key in _LIBRARY_SCAN_PENDING:
                return
            done = threading.Event()
            _LIBRARY_SCAN_PENDING[key] = done

        def _scan() -> None:
            try:
                tracks = _scan_library(media_dir, _tag_workers_from_cfg(cfg))
                with _LIBRARY_SCAN_LOCK:
                    _LIBRARY_SCAN_CACHE.setdefault(key, tracks)
                log.info('media-01: prescanned %d track(s) from %s',
                         len(tracks), media_dir)
            finally:
                # Always signal, even on failure, so a waiting constructor
                # falls through to its own scan instead of hanging.
                done.set()

        threading.Thread(target=_scan, daemon=True, name='media-prescan').start()

    def __init__(self, app: Any, cfg: dict[str, Any] | None = None) -> None:
        self._app = app
        self._cfg = dict(cfg or {})
        self._tag_workers = _tag_workers_from_cfg(self._cfg)

        self.enabled: bool = bool(self._cfg.get('enabled', False))

        self._media_dir = self._resolve_media_dir(self._cfg)

        self._shuffle: bool = bool(self._cfg.get('shuffle', True))
        # 2026-08-07: boot-time auto-play for unattended/headless use (e.g.
        # training-daemon --media-source) -- see App._maybe_auto_play_media().
        # Set before the `enabled` early-return below so the attribute
        # always exists, matching self.enabled's always-set pattern.
        self.auto_play: bool = bool(self._cfg.get('auto_play', False))
        # 2026-08-14: boot-time named-playlist selection for unattended/
        # headless training runs (training-daemon --source media
        # --media-favorites, which passes boot_playlist='favorites' --
        # matching the actual named playlist in the playlists store, NOT
        # the separate hearted-tracks favorites set) -- see
        # _maybe_boot_playlist(), called at the end of __init__.
        self._boot_playlist: str = str(self._cfg.get('boot_playlist', '') or '').strip()
        self._volume: int = max(0, min(200, int(self._cfg.get('volume', 100) or 100)))
        self._now_playing_banner_enabled: bool = bool(
            self._cfg.get('now_playing_banner', True)
        )
        self._now_playing_banner_hold_s: float = max(
            1.0, float(self._cfg.get('now_playing_banner_hold_s', 10.0) or 10.0)
        )
        self._now_playing_banner_delay_s: float = max(
            0.0, float(self._cfg.get('now_playing_banner_delay_s', 2.0) or 2.0)
        )
        self._tag_bpm_path: str = ''          # v3 phase 4: authored-BPM publish cache
        self._tag_bpm: float = 0.0

        self._library: list[dict[str, Any]] = []
        self._index: int = 0
        self._track_id: str = ''
        self._title: str = ''
        self._artist: str = ''
        self._album: str = ''
        self._genre: str = ''
        self._year: str = ''
        # Faceted filters: facet -> selected value set (empty = no filter).
        self._filters: dict[str, set] = {}
        # Live audio levels for the Media Deck's reactive chrome: (bass, mid,
        # treble, beat) in [0, 1], plus a coarse 16-band spectrum.  Written on
        # the main thread in update(), read by the deck's render thread --
        # whole-tuple assignment, so a reader never sees a half-written frame.
        self.audio_levels: tuple[float, float, float, float] = (0.0,) * 4
        self.audio_spectrum: tuple[float, ...] = ()
        self._duration_s: float = 0.0
        self._position_s: float = 0.0
        self._is_playing: bool = False
        self._status: str = 'stopped'
        self._change_counter: int = 0
        self._banner_change_counter: int = 0
        self._banner_promote_at: float = 0.0
        self._previous_title: str = ''
        self._previous_artist: str = ''
        self._previous_album: str = ''

        self._backend: _VlcBackend | _SubprocessBackend | None = None

        try:
            vj = self._app.vj_api
            vj.register_midi_actions('Media', [
                ('media_play_pause', 'Play / pause media'),
                ('media_next',       'Next track'),
                ('media_prev',       'Previous track'),
            ])
            vj.register_midi_action_handler('media_play_pause', self.play_pause)
            vj.register_midi_action_handler('media_next',       self.next_track)
            vj.register_midi_action_handler('media_prev',       self.prev_track)
        except Exception as exc:
            import logging  # noqa: PLC0415
            logging.getLogger(__name__).debug('media-01: MIDI registration failed: %s', exc)

        if not self.enabled:
            return

        # Library load (2026-09-05).  The constructor used to block on the
        # splash-time prescan -- pending.wait(300) on the main thread -- so
        # a cold tag cache (see _cache_path) froze boot for 7-14 s.  Now: a
        # finished prescan is installed at once; one still running is
        # installed by update() the frame it lands; only when no prescan
        # ran at all (tools, tests) does this walk synchronously.
        self._library_loading = False
        self._library_pending: threading.Event | None = None
        self._library_pending_key = ''
        self._library_scan_attempts = 0
        self._library_shuffle_pending = False
        self._play_when_loaded = False
        self.rescan_library(wait=False, shuffle_after=True)

        self._backend = _make_backend(self._volume)

        log.info(
            'media-01: ready — %d tracks in library%s, backend=%s',
            len(self._library),
            ' (still scanning; the deck fills in when it lands)' if self._library_loading else '',
            type(self._backend).__name__ if self._backend else 'none',
        )

        # Announce through the core now-playing hub (banner + HUD pane) —
        # priority 20: outranks Spotify while actually playing, yields to the
        # DJ mixer.  Guarded so older cores without the hub still work.
        vj = getattr(app, 'vj_api', None)
        if vj is not None and hasattr(vj, 'register_now_playing'):
            try:
                vj.register_now_playing('media', self.snapshot, priority=20)
            except Exception as exc:
                log.debug('media-01: now-playing registration failed: %s', exc)
        # Control Room panel (docs/planning/control-room-drop-in-integration-
        # plan-2026-09-05.md, P3). Registered only past the ``if not
        # self.enabled: return`` above -- app.py discards a disabled instance
        # outright (self._media = None), so a panel registered before that
        # guard would be orphaned with no shutdown() ever called to
        # unregister it.
        register = getattr(vj, 'register_operator_panel', None)
        if callable(register):
            try:
                from unicornviz.operator_panels import OperatorPanel  # noqa: PLC0415
                register(OperatorPanel(
                    name='media',
                    title='Media Player',
                    page='sources',
                    priority=42,
                    size='medium',
                    content=self._operator_panel_content,
                    on_action=self._operator_panel_action,
                    tooltips={
                        'play_pause': 'Play or pause the current track',
                        'prev': 'Previous track (restarts it past 3s in)',
                        'next': 'Next track',
                        'shuffle': 'Toggle shuffle',
                        'repeat': 'Cycle repeat: ALL -> ONE -> OFF',
                        'crossfade': 'Toggle crossfade',
                        'deck': 'Open/close the Media Deck window',
                    },
                ))
            except Exception as exc:
                log.debug('media-01: operator panel registration failed: %s', exc)
        # Offer ourselves as a playlist destination, so another drop-in (the
        # DJ mixer) can hand us a set without either of us importing the
        # other.  Registered late in __init__ so _playlists exists by the time
        # anything can call in.
        self._vj_for_sink = vj

        self._window = None       # Media Deck window (Shift+L)
        # Playlists + library view state (accordion crates / sort / excludes).
        # Playback (next/prev/auto-advance) follows the ACTIVE VIEW: the open
        # playlist, else the open crate minus excluded crates.
        self._playlists = None
        try:
            import importlib.util as _ilu  # noqa: PLC0415

            _pp = Path(__file__).resolve().parent / 'playlists.py'
            _spec = _ilu.spec_from_file_location('media_playlists', _pp)
            _mod = _ilu.module_from_spec(_spec)
            _spec.loader.exec_module(_mod)
            store_path = self._cfg.get('playlists_path') or (
                _writable_path('runtime/media_playlists.json'))
            self._playlists = _mod.MediaPlaylists(store_path)
        except Exception as exc:
            log.warning('media-01: playlists store unavailable: %s', exc)
        # Now that the store exists, offer ourselves as a destination other
        # drop-ins can hand a playlist to (the DJ mixer's "send set to media
        # player").  Neither side imports the other; the core hub is the seam.
        sink = getattr(self._vj_for_sink, 'register_playlist_sink', None)
        if callable(sink) and self._playlists is not None:
            try:
                sink('media player', self.accept_playlist)
            except Exception as exc:
                log.debug('media-01: playlist sink registration failed: %s', exc)
        self.mode = 'library'              # 'library' | 'playlists'
        rep = str(self._cfg.get('repeat', 'all') or 'all').lower()
        # Default OFF as of 0.20.0, matching the DJ mixer's loop flip: a
        # list that never ends cannot be walked away from, and an
        # unattended run needs 'the set is over' to be reachable at all.
        # ALL and ONE remain one button-press away.
        self.repeat = rep if rep in ('all', 'one', 'off') else 'off'
        self._set_over = False     # latched; see _note_set_over()
        # Shuffle bag: library indices played since the last view change.
        # 'The set is over' means every track in the view has been PLAYED,
        # not that playback reached the view's last *row* -- those differ the
        # moment you start anywhere but row 0, which is the normal case under
        # shuffle (fixed 2026-09-02; the old check stopped a 10k library after
        # a handful of tracks).  See _view_exhausted() / _next_unplayed().
        self._played: set[int] = set()
        # Up-next queue: a literal FIFO of library indices, independent of
        # mode/shuffle/sort/crate.  Right-click "Add to queue" on any track
        # list appends here; the next forward advance (Next, a crossfade
        # trigger, or the track just ending) always drains this first, so
        # "up next" means the same thing wherever the track was queued from.
        # Not persisted -- a queue is a session thing, like a DJ's next-up.
        self._queue: list[int] = []
        # Crossfade between tracks (VLC backend: true overlapping fade).
        self.crossfade_enabled = bool(self._cfg.get('crossfade', True))
        self._crossfade_s = max(0.5, float(
            self._cfg.get('crossfade_ms', 3000) or 3000) / 1000.0)
        # Auto-level: loudness-match tracks the way the mixer's decks do
        # (K-weighted loudest-half RMS -> clamped gain).  Measured once per
        # track on a background thread, cached in the playlists store.
        self.auto_level_enabled = bool(self._cfg.get('auto_level', True))
        self._level_lock = threading.Lock()
        self._level_results: list[tuple[str, str, float]] = []
        # Sparkle intensity for the deck's decorative glints -- the platter's
        # orbiting sparkle, the flanking sparks, and the spectrum strip's
        # flecks.  A local slider, not a shared one: the mixer's own SPARKLE
        # knob (dj-mixer-01/ui.py) is private to that window too, and no
        # global equivalent exists anywhere in core to hook into.  0 = the
        # bars/rings/platter stay, only the twinkle layer goes dark.
        self._sparkle_gain = max(0.0, min(1.0,
            float(self._cfg.get('sparkle_gain', 1.0) or 0.0)))
        self._end_handled = False    # early-fade fired for the current track
        self._restore_prefs()        # remembered prefs override the defaults
        # The corner platter ('Now Spinning') is core now — the checkbox
        # drives vj_api.set/toggle_now_spinning (no-op on older cores).
        self.active_playlist: str | None = None
        self.bucket: str | None = (self._playlists.last_bucket
                                   if self._playlists else None)
        self._sort_key: str | None = None  # 'title' | 'artist' | None
        self._sort_asc = True
        # Closing the Media Deck leaves the music playing by default (the
        # window is a remote control, not the player).  The in-window checkbox
        # toggles this; config sets the startup default.
        self.keep_playing_on_close = bool(
            self._cfg.get('keep_playing_on_close', True))
        self._maybe_boot_playlist()

    def _maybe_boot_playlist(self) -> None:
        """Force a specific named playlist for an unattended training run.

        Gated by ``boot_playlist`` (a playlist name, empty = disabled) so
        normal interactive starts are unaffected. Runs last in __init__,
        after _restore_prefs(), so an explicit boot request always wins
        over whatever a previous interactive session left saved in prefs
        -- the point of an unattended run is deterministic, requested
        behavior, not resuming a human's last state (contrast dj-mixer-01's
        autoplay boot, which deliberately does *not* override a restored
        mode -- that one protects a real DJ's last live toggle; there is
        no such state to protect here). Falls back to the library view
        (logged) if the named playlist doesn't exist or is empty, rather
        than booting into an empty view that would silently never start
        playback.
        """
        if not self._boot_playlist or self._playlists is None:
            return
        if self._boot_playlist not in self._playlists.names():
            log.warning(
                'media-01: boot_playlist %r not found (have: %s); '
                'falling back to the library view',
                self._boot_playlist, self._playlists.names(),
            )
            return
        self.mode = 'playlists'
        self.active_playlist = self._boot_playlist
        if self.library_loading:
            # The prescan is still walking, so every playlist looks empty.
            # Judge and position it once the library lands (audit
            # 2026-11-27, P2-2): _poll_library_load() calls back in here.
            self._boot_pending = True
            return
        view = self.view_indices()
        if not view:
            log.warning(
                'media-01: boot_playlist %r is empty; falling back to '
                'the library view', self._boot_playlist,
            )
            self.mode = 'library'
            return
        self._index = view[0]

    # ------------------------------------------------------------------
    # Public control surface
    # ------------------------------------------------------------------

    def play_pause(self) -> str:
        """Toggle play/pause for the current track."""
        if not self.enabled or self._backend is None:
            return 'Media: no backend'
        if self._library_loading:
            # Boot auto-play (App._maybe_auto_play_media) arrives while the
            # prescan is still walking; remember it and play when it lands.
            self._play_when_loaded = True
            return 'Media: library still loading — will play when ready'
        if not self._library:
            return 'Media: library empty'
        if self._backend.is_playing():
            self._backend.pause()
            self._is_playing = False
            self._status = 'paused'
            return 'Media: paused'
        if self._status == 'paused':
            self._backend.resume()
            self._is_playing = True
            self._status = 'playing'
            return 'Media: resumed'
        self._start_track(self._index)
        return f'Media: playing {self._title or "track"}'

    def next_track(self) -> str:
        """Advance to the next track."""
        if not self.enabled or not self._library:
            return 'Media: library empty'
        self._advance(1)
        return f'Media: next → {self._title or "track"}'

    def prev_track(self) -> str:
        """Jump back to the previous track (or restart if past 3 s)."""
        if not self.enabled or not self._library:
            return 'Media: library empty'
        if self._backend is not None and self._backend.position_s() > 3.0:
            self._start_track(self._index)
            return f'Media: restart {self._title or "track"}'
        self._advance(-1)
        return f'Media: prev → {self._title or "track"}'

    def _restore_prefs(self) -> None:
        """Re-apply the remembered session prefs (playlists-store 'prefs')."""
        p = self._playlists.prefs if self._playlists else {}
        if not p:
            return
        if p.get('repeat') in ('all', 'one', 'off'):
            self.repeat = p['repeat']
        if 'shuffle' in p:
            self._shuffle = bool(p['shuffle'])
        if 'crossfade' in p:
            self.crossfade_enabled = bool(p['crossfade'])
        if 'auto_level' in p:
            self.auto_level_enabled = bool(p['auto_level'])
        if 'sparkle_gain' in p:
            self.set_sparkle_gain(p['sparkle_gain'])
        if 'volume' in p:
            self.set_volume(int(p['volume']))
        if p.get('mode') in ('library', 'playlists', 'favorites', 'recent'):
            self.mode = p['mode']
        if p.get('active_playlist'):
            self.active_playlist = str(p['active_playlist'])
        if p.get('last_track'):        # restore the selection, never autoplay
            if self.library_loading:   # nothing to find yet: apply on landing
                self._pending_last_track = str(p['last_track'])
            else:
                self._select_path(str(p['last_track']))
        log.info('media-01: session prefs restored')

    def _select_path(self, path: str) -> bool:
        """Point the selection at the library row for *path*, if present."""
        for i, t in enumerate(self._library):
            if str(t.get('path', '')) == path:
                self._index = i
                return True
        return False

    def _apply_deferred_startup(self) -> None:
        """Apply the last track and boot playlist held back during the prescan.

        Runs on the main thread the frame the library lands, before any
        deferred auto-play, in the same order as __init__: the remembered
        last track first, then the boot playlist, which wins.
        """
        if self._pending_last_track:
            path, self._pending_last_track = self._pending_last_track, ''
            self._select_path(path)
        if self._boot_pending:
            self._boot_pending = False
            self._maybe_boot_playlist()

    def _save_prefs(self) -> None:
        if self._playlists is None:
            return
        self._playlists.prefs = {
            'repeat': self.repeat,
            'shuffle': self._shuffle,
            'crossfade': self.crossfade_enabled,
            'auto_level': self.auto_level_enabled,
            'sparkle_gain': self._sparkle_gain,
            'volume': self._volume,
            'mode': self.mode,
            'active_playlist': self.active_playlist,
            # A quit before the library landed must not forget the last track.
            'last_track': (self.snapshot_path_at(self._index)
                           or self._pending_last_track or ''),
        }
        self._playlists.save()

    @property
    def can_crossfade(self) -> bool:
        return bool(getattr(self._backend, 'can_crossfade', False))

    def toggle_crossfade(self) -> str:
        self.crossfade_enabled = not self.crossfade_enabled
        return ('Media: crossfade on' if self.crossfade_enabled
                else 'Media: crossfade off')

    # -- sparkle intensity (deck chrome only; see the __init__ comment) --------

    @property
    def sparkle_gain(self) -> float:
        return self._sparkle_gain

    def set_sparkle_gain(self, value: float) -> None:
        try:
            self._sparkle_gain = max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            pass

    # -- auto-level ------------------------------------------------------------

    @property
    def can_auto_level(self) -> bool:
        """Auto-level needs a gain-capable backend and a decoder to measure."""
        return (hasattr(self._backend, 'set_track_gain')
                and level_decoder_available())

    def toggle_auto_level(self) -> str:
        self.auto_level_enabled = not self.auto_level_enabled
        setg = getattr(self._backend, 'set_track_gain', None)
        if callable(setg):
            if not self.auto_level_enabled:
                setg(1.0)                        # back to unity, audibly now
            else:
                self._apply_auto_level(self.snapshot_path_at(self._index))
        return ('Media: auto-level on' if self.auto_level_enabled
                else 'Media: auto-level off')

    def _apply_auto_level(self, path: str | None) -> None:
        """Level the track that just started: cached gain now, else measure.

        The measurement decodes the whole file, so it runs on one background
        worker; the result is applied only if that track is still the one
        playing (a skip mid-measure must not re-level the next tune), and is
        cached in the playlists store either way so each file is measured
        once, ever.

        At most one measurement runs at a time: a skip while one is running
        replaces the waiting request instead of starting another thread, and
        the result is stored and applied on the main thread in
        :meth:`update` (:meth:`_drain_level_results`), never from the worker
        (audit 2026-11-27, P2-7).
        """
        setg = getattr(self._backend, 'set_track_gain', None)
        if (not path or not callable(setg) or not self.auto_level_enabled
                or not level_decoder_available()):
            return
        store = self._playlists
        cached = store.gain_for(path) if store is not None \
            and hasattr(store, 'gain_for') else None
        if cached is not None:
            setg(cached)
            return
        token = self._track_id                   # who the result belongs to
        with self._level_lock:
            self._level_next = (path, token)
            if self._level_busy:
                return                           # the worker picks it up next
            self._level_busy = True
        threading.Thread(target=self._level_worker, daemon=True,
                         name='media-autolevel').start()

    def _level_worker(self) -> None:
        """Measure queued tracks one at a time; hand results to the main thread."""
        while True:
            with self._level_lock:
                job, self._level_next = self._level_next, None
                if job is None:
                    self._level_busy = False
                    return
            path, token = job
            try:
                gain = measure_gain(Path(path))
            except Exception as exc:             # pragma: no cover - defensive
                log.debug('media-01: auto-level failed for %s: %s', path, exc)
                gain = None
            if gain is not None:
                with self._level_lock:
                    self._level_results.append((path, token, gain))

    def _drain_level_results(self) -> None:
        """Main thread: cache finished measurements and level the live track."""
        with self._level_lock:
            if not self._level_results:
                return
            done, self._level_results = self._level_results, []
        store = self._playlists
        for path, token, gain in done:
            if store is not None and hasattr(store, 'remember_gain'):
                try:
                    store.remember_gain(path, gain)
                except Exception as exc:
                    log.warning('media-01: could not cache auto-level gain: %s', exc)
            if (self._track_id == token and self.auto_level_enabled
                    and callable(getattr(self._backend, 'set_track_gain',
                                         None))):
                self._backend.set_track_gain(gain)
                log.info('media-01: auto-level %.2fx for %s',
                         gain, Path(path).name)

    def cycle_repeat(self) -> str:
        """Loop button: cycle repeat ALL -> ONE -> OFF (playback wrap mode)."""
        order = ('all', 'one', 'off')
        self.repeat = order[(order.index(self.repeat) + 1) % 3]
        return f'Media: repeat {self.repeat.upper()}'

    def toggle_shuffle(self) -> str:
        """Toggle shuffle mode (takes effect on next track advance)."""
        self._shuffle = not self._shuffle
        self.bag_reset()   # 'played' means something different in each mode
        return f'Media: shuffle {"ON" if self._shuffle else "OFF"}'

    def set_volume(self, volume: int) -> None:
        """Set playback volume (0-200, 100 = 100%)."""
        self._volume = max(0, min(200, volume))
        if self._backend is not None:
            self._backend.set_volume(self._volume)

    @property
    def volume(self) -> int:
        return self._volume

    @property
    def can_seek(self) -> bool:
        return bool(getattr(self._backend, 'can_seek', False))

    @property
    def can_volume(self) -> bool:
        return bool(getattr(self._backend, 'can_volume', False))

    def seek_to(self, seconds: float) -> None:
        """Jump within the current track (VLC backend only)."""
        if self._backend is not None and self.can_seek:
            self._backend.seek_s(seconds)
            self._position_s = max(0.0, float(seconds))

    def play_index(self, index: int) -> str:
        """Play library row *index* (browser double-click / Enter)."""
        if not self.enabled or not self._library or self._backend is None:
            return 'Media: library empty'
        self._start_track(int(index) % len(self._library))
        return f'Media: playing {self._title or "track"}'

    @property
    def library_index(self) -> int:
        return self._index

    # -- up-next queue -----------------------------------------------------

    def queue_add(self, index: int) -> str:
        """Queue library row *index* to play next (FIFO, mode-independent).

        Just an append to the array: the next forward advance drains the
        front of :attr:`_queue` before it ever consults the active view's
        order, shuffle bag, or sort -- so this is the one control that means
        "play this next" the same way from the library, a playlist,
        favorites, or recent.
        """
        if not (0 <= index < len(self._library)):
            return 'Media: nothing to queue'
        self._queue.append(index)
        names = self.library_names()
        name = names[index] if index < len(names) else 'track'
        return f'Media: queued {name} (#{len(self._queue)} up next)'

    def dequeue(self, position: int) -> bool:
        """Remove the up-next entry at *position* (0 = playing next)."""
        if 0 <= position < len(self._queue):
            self._queue.pop(position)
            return True
        return False

    def clear_queue(self) -> None:
        self._queue = []

    @property
    def queue_len(self) -> int:
        return len(self._queue)

    def queue_preview(self, n: int = 3) -> list[str]:
        """Display names for the first *n* queued tracks, in play order."""
        names = self.library_names()
        return [names[i] if 0 <= i < len(names) else '(missing)'
                for i in self._queue[:max(0, n)]]

    def _library_key(self) -> tuple:
        """Identity of the installed library, for the query caches.

        Every install bumps ``_library_gen``; the list's id and length also
        catch a library assigned directly (tests, tools).
        """
        return (self._library_gen, id(self._library), len(self._library))

    def _view_key(self) -> tuple:
        """Everything :meth:`view_indices` reads, as a hashable snapshot.

        The deck asks for the view several times per frame and a rebuild walks
        the whole library (~50 ms at 10,000 tracks, audit 2026-11-27, P2-3),
        so the answer is cached under this key.  Mutable inputs (filters,
        excluded crates, favorites, the playlist's stored order, the recent
        list) are copied into the key, so changing any of them in place still
        invalidates it.  Read with defaults, like :attr:`library_loading`,
        so a partly built controller (tests, tools) still answers.
        """
        store = getattr(self, '_playlists', None)
        mode = getattr(self, 'mode', 'library')
        playlist = getattr(self, 'active_playlist', None)
        if mode == 'playlists' and store and playlist:
            src: tuple = ('pl', playlist, tuple(store.tracks(playlist)))
        elif mode == 'favorites':
            src = ('fav', frozenset(store.favorites) if store else frozenset())
        elif mode == 'recent':
            src = ('recent', tuple(store.recent) if store else ())
        else:
            src = ('lib', getattr(self, 'bucket', None),
                   frozenset(store.excluded) if store else frozenset())
        filters = tuple(sorted((f, frozenset(v))
                               for f, v in getattr(self, '_filters', {}).items() if v))
        return (self._library_key(), src, filters,
                getattr(self, '_sort_key', None), getattr(self, '_sort_asc', True))

    def library_names(self) -> list[str]:
        """Display names ('Artist - Title' or stem) for the browser list.

        Cached per installed library (see :meth:`_library_key`).
        """
        key = self._library_key()
        cached = self._names_cache
        if cached is not None and cached[0] == key:
            return list(cached[1])
        out = self._build_library_names()
        self._names_cache = (key, tuple(out))
        return out

    def _build_library_names(self) -> list[str]:
        """Walk the library for :meth:`library_names` (uncached)."""
        out: list[str] = []
        for t in self._library:
            title = str(t.get('title', '') or '') or Path(str(t.get('path', ''))).stem
            artist = str(t.get('artist', '') or '')
            out.append(f'{artist} - {title}' if artist else title)
        return out

    def library_parts(self) -> list[tuple[str, str, float]]:
        """``(artist, title, duration_s)`` per library row.

        The browser draws artist and title as separate columns, so it needs
        them apart rather than pre-joined -- a joined string cannot
        column-align, and on a long list the eye scans one field at a time.
        An untagged file reports an empty artist, which is the signal the UI
        uses to give the filename the whole width.  Cached per installed
        library (see :meth:`_library_key`).
        """
        key = self._library_key()
        cached = self._parts_cache
        if cached is not None and cached[0] == key:
            return list(cached[1])
        out = self._build_library_parts()
        self._parts_cache = (key, tuple(out))
        return out

    def _build_library_parts(self) -> list[tuple[str, str, float]]:
        """Walk the library for :meth:`library_parts` (uncached)."""
        out: list[tuple[str, str, float]] = []
        for t in self._library:
            title = str(t.get('title', '') or '') or Path(str(t.get('path', ''))).stem
            artist = str(t.get('artist', '') or '')
            try:
                dur = float(t.get('duration_s', 0.0) or 0.0)
            except (TypeError, ValueError):
                dur = 0.0
            out.append((artist, title, dur))
        return out

    def view_parts(self) -> list[tuple[int, str, str, float]]:
        """:meth:`library_parts` for the active view, with library indices.

        Cached under :meth:`_view_key`; callers get their own copy.
        """
        key = self._view_key()
        cached = self._vparts_cache
        if cached is not None and cached[0] == key:
            return list(cached[1])
        parts = self.library_parts()
        out = [(i, *parts[i]) for i in self.view_indices()
               if 0 <= i < len(parts)]
        self._vparts_cache = (key, tuple(out))
        return out

    def playlist_stats(self, name: str) -> dict:
        """Count, running time, unknown-length and dead-path counts for one
        playlist -- what the picker prints on the row, so choosing a list is
        an informed act rather than a gamble on a bare name."""
        store = self._playlists
        paths = store.tracks(name) if store is not None else []
        by_path = {str(t.get('path', '')): t for t in self._library}
        total = 0.0
        unknown = 0
        missing = 0
        for p in paths:
            t = by_path.get(p)
            if t is None:
                missing += 1
                continue
            try:
                dur = float(t.get('duration_s', 0.0) or 0.0)
            except (TypeError, ValueError):
                dur = 0.0
            if dur > 0.0:
                total += dur
            else:
                unknown += 1
        return {'count': len(paths), 'duration_s': total,
                'unknown': unknown, 'missing': missing}

    def view_stats(self) -> dict:
        """Count, running time and how much of it is unknown, for the header.

        A row count answers "how much have I got" only if you already know the
        tracks.  Files whose length never got read contribute zero and are
        counted separately, so the total reads as *at least* this long rather
        than silently short.  Cached under :meth:`_view_key`.
        """
        key = self._view_key()
        cached = self._stats_cache
        if cached is not None and cached[0] == key:
            return dict(cached[1])
        rows = self.view_parts()
        total = sum(d for _i, _a, _t, d in rows if d > 0.0)
        unknown = sum(1 for _i, _a, _t, d in rows if d <= 0.0)
        stats = {'count': len(rows), 'duration_s': total, 'unknown': unknown}
        self._stats_cache = (key, dict(stats))
        return stats

    # ------------------------------------------------------------------
    # Subsystem interface (called by app.py)
    # ------------------------------------------------------------------

    def update(self, dt: float, audio: Any) -> None:
        """Poll playback state; advance to next track when current one ends."""
        if not self.enabled or self._backend is None:
            return

        now = time.monotonic()
        if self._library_loading:
            self._poll_library_load()     # the prescan lands here, one frame late at most
        if getattr(self, '_level_results', None):
            self._drain_level_results()   # auto-level results, main thread only
        self._capture_audio_levels(audio)

        tick = getattr(self._backend, 'tick', None)
        if callable(tick):
            tick(dt)                      # advance any crossfade ramp

        if self._backend.is_playing():
            self._position_s = self._backend.position_s()
            # Prefer VLC's duration once it becomes available after playback starts.
            backend_dur = self._backend.duration_s()
            if backend_dur > 0.0:
                self._duration_s = backend_dur
            self._is_playing = True
            self._status = 'playing'
            # Crossfade begins *before* the outro ends so the tracks overlap.
            # Only for a track long enough to fade in and out without the two
            # overlapping: a jingle shorter than the crossfade met the test on
            # its first frame and was faded away unheard (audit 2026-11-27,
            # P2-6); it now plays to its end and advances like any track.
            if (self.crossfade_enabled and not self._end_handled
                    and getattr(self._backend, 'can_crossfade', False)
                    and self._duration_s > 2.0 * self._crossfade_s
                    and (self._duration_s - self._position_s)
                    <= self._crossfade_s):
                self._end_handled = True
                if self.repeat == 'one':
                    self._start_track(self._index)
                else:
                    view = self.view_indices()
                    if not (self.repeat == 'off' and self._pass_complete(view)):
                        self._advance(1)
        elif self._status == 'playing' and self._backend.is_ended():
            # Track finished — auto-advance within the active view, honoring
            # the repeat mode (ALL wraps, ONE restarts, OFF stops at the end).
            if self._ended_without_playing():
                pass                      # too many duds in a row: stopped
            elif self._library:
                if self.repeat == 'one':
                    self._start_track(self._index)
                else:
                    view = self.view_indices()
                    if self.repeat == 'off' and self._pass_complete(view):
                        self._is_playing = False
                        self._status = 'stopped'
                        self._note_set_over()
                    else:
                        self._advance(1)
        elif self._status == 'paused':
            pass
        else:
            self._is_playing = False

        # Promote the banner change counter once the announce delay has elapsed.
        if self._banner_promote_at > 0.0 and now >= self._banner_promote_at:
            self._banner_change_counter = self._change_counter
            self._banner_promote_at = 0.0

        win = self._window
        if win is not None and not win.is_open:
            self.close_window()          # window self-closed (Esc Esc)

        self._publish_track_path()
        self._publish_track_bpm()

    # 64 log-spaced bands, matching the core `Audio Spectrum` effect
    # (unicornviz/effects/audio_spectrum.py) exactly -- same band count,
    # same Hz range, same visual gain curve.  That effect hit this exact
    # "bass spike, flat everywhere else" problem once (raw magnitude spectra
    # roll off sharply with frequency) and its fix is the right one to copy
    # rather than reinvent: read `audio.bands`, the analyzer's own
    # already-log-spaced, already-normalized 64-band perceptual spectrum
    # (shared across every consumer, effects and Auto VJ alike) -- not the
    # raw linear `audio.fft` a naive fold or a bass/mid/treble rescale (the
    # controller's first two attempts, both superseded) can ever fix
    # properly, since log spacing is what actually balances the bands, not
    # any amount of rescaling a linearly-binned spectrum after the fact.
    _SPECTRUM_BANDS = 64
    _SPEC_F_MIN = 30.0      # Hz -- must match Analyzer._PERC_F_MIN
    _SPEC_F_MAX = 16_000.0  # Hz -- must match Analyzer._PERC_F_MAX
    # Bars below this magnitude are untouched; above it they ease toward 1.0
    # (soft knee) so loud bands leak over instead of hard-pegging flat at
    # the top.  Identical to audio_spectrum.py's own _BAR_KNEE -- see that
    # constant's comment for why 0.6 in particular.
    _SPEC_KNEE = 0.6
    _spec_band_gain: Any = None    # lazily built; see _capture_audio_levels

    def _capture_audio_levels(self, audio: Any) -> None:
        """Mirror the app's live audio analysis for the Media Deck's chrome.

        Only while the deck window is open -- the platter glow, beat flash,
        spectrum ring, and spectrum strip are the sole consumers, so with the
        window closed this is pure waste.  Whole-tuple assignment keeps the
        render thread's reads tear-free without a lock.
        """
        if self._window is None or audio is None:
            return
        try:
            self.audio_levels = (
                min(1.0, max(0.0, float(getattr(audio, 'bass', 0.0) or 0.0))),
                min(1.0, max(0.0, float(getattr(audio, 'mid', 0.0) or 0.0))),
                min(1.0, max(0.0, float(getattr(audio, 'treble', 0.0) or 0.0))),
                min(1.0, max(0.0, float(getattr(audio, 'beat', 0.0) or 0.0))),
            )
            bands = getattr(audio, 'bands', None)
            if bands is not None and len(bands) == self._SPECTRUM_BANDS:
                import numpy as np  # noqa: PLC0415
                if self._spec_band_gain is None:
                    # Visual pink-noise gain: boosts higher bands to offset
                    # music's natural rolloff, computed once from the same
                    # log-spaced Hz centers the analyzer itself buckets by
                    # -- no dependency on FFT bin layout.  Cached on the
                    # class (shared by every instance; there is only ever
                    # one real one) since it never changes at runtime.
                    n = self._SPECTRUM_BANDS
                    edges_hz = np.logspace(np.log10(self._SPEC_F_MIN),
                                           np.log10(self._SPEC_F_MAX), n + 1)
                    centers = np.sqrt(edges_hz[:-1] * edges_hz[1:])
                    MediaController._spec_band_gain = (
                        centers / self._SPEC_F_MIN) ** 0.35
                spec = np.asarray(bands, dtype=np.float64) * self._spec_band_gain
                over = spec > self._SPEC_KNEE
                span = 1.0 - self._SPEC_KNEE
                spec[over] = self._SPEC_KNEE + span * (
                    1.0 - np.exp(-(spec[over] - self._SPEC_KNEE) / span))
                np.clip(spec, 0.0, 1.0, out=spec)
                self.audio_spectrum = tuple(float(v) for v in spec)
        except Exception:                  # never let chrome break playback
            self.audio_levels = (0.0, 0.0, 0.0, 0.0)
            self.audio_spectrum = ()

    def _publish_track_path(self) -> None:
        """Publish the currently playing track's local file path.

        2026-08-14, round three: media-01 plays from the same kind of
        local files dj-mixer-01 does -- owner: "essentia should work on
        media player data as well, those are using the same local files
        as the mixer." Same vj_api.publish_track_path() bus dj-mixer-01's
        _exchange_bpm() uses, so training-kit-01's offline packaging step
        can run independent analysis (Essentia) against the actual file
        regardless of which drop-in was the audio source. No-op when not
        actually playing, or without a real path (e.g. index out of
        range). See docs/adr/vj-system.md.
        """
        if not self._is_playing or self._index_orphaned:
            return
        path = self.snapshot_path_at(self._index)
        if not path:
            return
        vj = getattr(self._app, 'vj_api', None)
        publish = getattr(vj, 'publish_track_path', None)
        if callable(publish):
            try:
                publish('media', path)
            except Exception as exc:       # pragma: no cover - defensive
                log.debug('media-01: track-path publish failed: %s', exc)

    def _tags_module(self) -> Any:
        """Lazily load the sibling tags.py by path (same pattern as the
        playlists store -- this drop-in is loaded by file, not as a package)."""
        mod = getattr(self, '_tags_mod', None)
        if mod is None:
            import importlib.util as _ilu
            _tp = Path(__file__).resolve().parent / 'tags.py'
            _spec = _ilu.spec_from_file_location('media_tags', _tp)
            assert _spec is not None and _spec.loader is not None
            mod = _ilu.module_from_spec(_spec)
            _spec.loader.exec_module(mod)
            self._tags_mod = mod
        return mod

    def _publish_track_bpm(self) -> None:
        """Publish the playing track's authored BPM tag on the vj_api BPM bus.

        2026-09-03 (v3 phase 4): auto-vj primes its tracker from this bus
        (source != 'auto_vj'), the way it already does from dj-mixer-01's
        analysis. A tagged local file settles the half-time-vs-double-time
        ambiguity that audio evidence cannot (three signals across two
        bands measured without leverage -- see docs/adr/vj-system.md).
        Untagged files publish nothing. The tag is read once per track
        (cached by path) and republished every frame while playing, since
        the bus hint expires after a few seconds.
        """
        if not self._is_playing or self._index_orphaned:
            return
        path = self.snapshot_path_at(self._index)
        if not path:
            return
        if path != self._tag_bpm_path:
            self._tag_bpm_path = path
            try:
                self._tag_bpm = float(self._tags_module().read_bpm(path))
            except Exception as exc:           # pragma: no cover - defensive
                log.debug('media-01: bpm tag read failed: %s', exc)
                self._tag_bpm = 0.0
        if self._tag_bpm <= 0.0:
            return
        vj = getattr(self._app, 'vj_api', None)
        publish = getattr(vj, 'publish_bpm', None)
        if callable(publish):
            try:
                publish('media', self._tag_bpm)
            except Exception as exc:       # pragma: no cover - defensive
                log.debug('media-01: bpm publish failed: %s', exc)

    def handle_key(self, sym: int, mod: int) -> str | None | bool:
        """Handle the media hotkeys listed in ``HELP_ENTRIES``."""
        try:
            import sdl2  # noqa: PLC0415
        except Exception:
            return False

        ctrl = bool(mod & sdl2.KMOD_CTRL)
        alt = bool(mod & sdl2.KMOD_ALT)
        shift = bool(mod & sdl2.KMOD_SHIFT)

        if ctrl and alt and not shift and sym == sdl2.SDLK_m:
            return self.play_pause()
        if ctrl and alt and not shift and sym == sdl2.SDLK_n:
            return self.next_track()
        if ctrl and alt and not shift and sym == sdl2.SDLK_b:
            return self.prev_track()
        if ctrl and alt and shift and sym == sdl2.SDLK_m:
            return self.toggle_shuffle()
        if shift and not ctrl and not alt and sym == sdl2.SDLK_l:
            self.toggle_window()
            return None

        return False

    # -- active view: crates / sort / playlists --------------------------------

    def buckets(self) -> list[tuple]:
        """Accordion crate tree rows: (key, label, count, excluded, depth).

        ALL first (depth 0), then top-level crates; the crates along the open
        path expand inline (their children indented one depth deeper), classic
        accordion — everything else stays folded.

        Cached: the deck asks every frame, and the walk costs ~200 ms at
        10,000 tracks (audit 2026-11-27, P2-3).  The answer only changes with
        the library, the open crate or the excluded set, which form the key.
        """
        exc = self._playlists.excluded if self._playlists else set()
        key = (self._library_gen, id(self._library), len(self._library),
               self.bucket, frozenset(exc))
        cached = self._buckets_cache
        if cached is not None and cached[0] == key:
            return list(cached[1])
        rows = self._build_buckets(exc)
        self._buckets_cache = (key, tuple(rows))
        return rows

    def _build_buckets(self, exc: set[str]) -> list[tuple]:
        """Walk the library for :meth:`buckets` (uncached)."""
        paths = [str(t.get('bucket', '') or '') for t in self._library]

        def count_under(prefix: str) -> int:
            return sum(1 for b in paths
                       if self._under(b, prefix) and not self._hidden(b))

        visible_total = sum(1 for b in paths if not self._hidden(b))
        rows: list[tuple] = [(None, 'ALL', visible_total, False, 0)]
        open_parts = self.bucket.split('/') if self.bucket else []

        def children(prefix_parts: list[str]) -> list[str]:
            depth = len(prefix_parts)
            prefix = '/'.join(prefix_parts)
            names = set()
            for b in paths:
                parts = b.split('/') if b else []
                if len(parts) > depth and (not prefix
                                           or self._under(b, prefix)):
                    names.add(parts[depth])
            return sorted(names)

        def emit(prefix_parts: list[str], depth: int) -> None:
            for name in children(prefix_parts):
                path = '/'.join([*prefix_parts, name])
                rows.append((path, name.upper(), count_under(path),
                             path in exc, depth))
                # Expand only along the open chain (one branch at a time).
                if open_parts[:depth] == [*prefix_parts, name][:depth]                         and len(open_parts) >= depth                         and open_parts[depth - 1] == name:
                    emit([*prefix_parts, name], depth + 1)

        emit([], 1)
        return rows

    def set_bucket(self, name: str | None) -> None:
        """Open a crate; clicking the already-open crate folds it up a level."""
        if name and name == self.bucket:
            name = name.rsplit('/', 1)[0] if '/' in name else None
        self.bucket = name or None
        if self._playlists:
            self._playlists.set_last_bucket(self.bucket)

    def toggle_exclude(self, bucket: str) -> bool:
        """Hide/show a crate everywhere (library, ALL, and playback)."""
        if not self._playlists or not bucket:
            return False
        state = self._playlists.toggle_excluded(bucket)
        if self.bucket == bucket and state:
            self.set_bucket(None)          # excluded the open crate -> ALL
        return state

    def set_sort(self, key: str | None, ascending: bool = True) -> None:
        self._sort_key = key if key in _SORT_KEYS else None
        self._sort_asc = bool(ascending)

    @property
    def sort(self) -> tuple:
        return self._sort_key, self._sort_asc

    # -- faceted filters (the mixer's tag facets, media-player flavor) --------

    def distinct(self, facet: str) -> list[str]:
        """Distinct values for *facet* across the whole library, sorted.

        Drawn from every track rather than the current view, so narrowing by
        one facet never hides the other facets' remaining choices.
        """
        if facet not in _FACETS:
            return []
        values: set[str] = set()
        for t in self._library:
            if facet == 'decade':
                v = _decade_of(str(t.get('year', '') or ''))
            else:
                v = str(t.get(facet, '') or '').strip()
            if v:
                values.add(v)
        return sorted(values)

    def toggle_filter(self, facet: str, value: str) -> None:
        """Add/remove *value* from *facet*'s selected set."""
        if facet not in _FACETS:
            return
        sel = self._filters.setdefault(facet, set())
        sel.discard(value) if value in sel else sel.add(value)
        self.bag_reset()          # different set of tracks == different pass

    def is_filtered(self, facet: str, value: str) -> bool:
        return value in self._filters.get(facet, set())

    def clear_filters(self) -> None:
        self._filters = {}
        self.bag_reset()

    @property
    def active_filter_count(self) -> int:
        return sum(len(v) for v in self._filters.values())

    def _passes_filters(self, track: dict) -> bool:
        """Whether *track* survives every selected facet (AND across facets,
        OR within one -- two genres ticked means either genre passes)."""
        for facet, values in self._filters.items():
            if not values:
                continue
            if facet == 'decade':
                v = _decade_of(str(track.get('year', '') or ''))
            else:
                v = str(track.get(facet, '') or '').strip()
            if v not in values:
                return False
        return True

    def set_mode(self, mode: str) -> None:
        if mode in ('library', 'playlists', 'favorites', 'recent'):
            changed = mode != self.mode
            self.mode = mode
            if (mode == 'playlists' and self._playlists
                    and self.active_playlist not in self._playlists.names()):
                names = self._playlists.names()
                self.active_playlist = names[0] if names else None
            if changed:
                self.bag_reset()

    def toggle_favorite(self, index: int) -> str:
        """Heart a library row: flips membership in the persisted favorites."""
        path = self.snapshot_path_at(index)
        if not path or self._playlists is None:
            return 'Media: nothing to favorite'
        fav = self._playlists.toggle_favorite(path)
        name = Path(path).stem
        return (f'Media: ♥ {name}' if fav else f'Media: unhearted {name}')

    def is_favorite(self, index: int) -> bool:
        path = self.snapshot_path_at(index)
        favs = self._playlists.favorites if self._playlists else set()
        return bool(path) and path in favs

    @property
    def playlists(self):
        return self._playlists

    def view_indices(self) -> list[int]:
        """Library indices in active-view order — the playback sequence.

        Facet filters apply in **every** mode, so FILTER means one thing
        wherever you are standing rather than "works here, silently ignored
        there".  Sort is a *view* operation only: a playlist's stored running
        order is never rewritten (that order is the owner's work), and the
        recent list keeps its newest-first order unless a column was
        explicitly asked for.

        Cached under :meth:`_view_key`; callers get their own copy.
        """
        key = self._view_key()
        cached = self._view_cache
        if cached is not None and cached[0] == key:
            return list(cached[1])
        idx = self._build_view_indices()
        self._view_cache = (key, tuple(idx))
        return idx

    def _build_view_indices(self) -> list[int]:
        """Walk the library for :meth:`view_indices` (uncached)."""
        if self.mode == 'playlists' and self._playlists and self.active_playlist:
            by_path = {str(t.get('path', '')): i
                       for i, t in enumerate(self._library)}
            idx = [by_path[p] for p in
                   self._playlists.tracks(self.active_playlist)
                   if p in by_path]
            idx = [i for i in idx if self._passes_filters(self._library[i])]
        elif self.mode == 'favorites':
            # Explicit picks: crate excludes don't apply, sort still does.
            favs = self._playlists.favorites if self._playlists else set()
            idx = [i for i, t in enumerate(self._library)
                   if str(t.get('path', '')) in favs
                   and self._passes_filters(t)]
        elif self.mode == 'recent':
            # Newest first by nature; crate excludes don't apply (you *did*
            # play it), facets still narrow it like everywhere else.
            by_path = {str(t.get('path', '')): i
                       for i, t in enumerate(self._library)}
            recent = self._playlists.recent if self._playlists else []
            idx = [by_path[p] for p in recent if p in by_path]
            idx = [i for i in idx if self._passes_filters(self._library[i])]
        else:
            idx = [i for i, t in enumerate(self._library)
                   if not self._hidden(str(t.get('bucket', '') or ''))
                   and (self.bucket is None
                        or self._under(str(t.get('bucket', '') or ''),
                                       self.bucket))
                   and self._passes_filters(t)]
        if self._sort_key:
            def _key(i: int):
                t = self._library[i]
                if self._sort_key == 'length':
                    try:
                        return float(t.get('duration_s', 0.0) or 0.0)
                    except (TypeError, ValueError):
                        return 0.0
                if self._sort_key == 'year':
                    y = str(t.get('year', '') or '')
                    return int(y) if y.isdigit() else 0
                v = str(t.get(self._sort_key, '') or '')
                return (v.lower() or '~', str(t.get('title', '')).lower())
            idx.sort(key=_key, reverse=not self._sort_asc)
        return idx

    def rescan_library(self, *, wait: bool = True, shuffle_after: bool = False) -> bool:
        """(Re)walk the media dir and tag each track's crate *path*.

        Crates nest: a track's bucket is its directory path relative to the
        media dir, '/'-joined, truncated to ``crate_depth`` (default 5).

        Prefers a background prescan result (kicked off during the splash).
        If the prescan is still running: ``wait=True`` blocks for it (for
        tools); ``wait=False`` returns False and leaves the install to
        ``update()``.  With no prescan at all, the walk runs here.  Returns
        True when the library is in place.

        A rescan asked for while this controller's own load is still in
        flight (a delete or tag save during the startup scan) never blocks:
        it returns False and runs once that load has landed and the deferred
        startup steps have been applied (audit 2026-11-27, P2-1 follow-up).
        Blocking here stalled the main thread for up to 300 s and consumed
        the load the frame loop was waiting for.
        """
        if self.library_loading:
            self._rescan_after_load = True
            return False
        key = str(self._media_dir.resolve()) if self._media_dir.exists() else str(self._media_dir)
        cached: list[dict[str, Any]] | None
        with _LIBRARY_SCAN_LOCK:
            cached = _LIBRARY_SCAN_CACHE.pop(key, None)
            pending = None if cached is not None else _LIBRARY_SCAN_PENDING.get(key)
        if pending is not None:
            if not wait:
                self._library_loading = True
                self._library_pending = pending
                self._library_pending_key = key
                self._library_shuffle_pending = shuffle_after
                return False
            # A prescan is already walking these files.  Wait for it rather
            # than starting a second concurrent walk of the same library.
            pending.wait(timeout=300.0)
            with _LIBRARY_SCAN_LOCK:
                cached = _LIBRARY_SCAN_CACHE.pop(key, None)
                _LIBRARY_SCAN_PENDING.pop(key, None)
        tracks = cached if cached is not None else _scan_library(self._media_dir, self._tag_workers)
        self._install_library(tracks, shuffle=shuffle_after)
        return True

    @property
    def library_loading(self) -> bool:
        """True while the startup scan is still running off-thread."""
        return bool(getattr(self, '_library_loading', False))

    def _poll_library_load(self) -> None:
        """Main thread, per frame: install the prescan once it has landed."""
        ev = self._library_pending
        if ev is None or not ev.is_set():
            return
        key = self._library_pending_key
        with _LIBRARY_SCAN_LOCK:
            tracks = _LIBRARY_SCAN_CACHE.pop(key, None)
            _LIBRARY_SCAN_PENDING.pop(key, None)
        self._library_loading = False
        self._library_pending = None
        if tracks is None:
            # The prescan died without a result.  Walk again -- still off the
            # main thread -- but not forever.
            self._library_scan_attempts += 1
            if self._library_scan_attempts <= 2:
                log.warning('media-01: library prescan produced nothing; rescanning')
                type(self).prescan_async(self._cfg)
                self.rescan_library(wait=False, shuffle_after=self._library_shuffle_pending)
                return
            tracks = []
        self._install_library(tracks, shuffle=self._library_shuffle_pending)
        log.info('media-01: library loaded — %d tracks', len(self._library))
        self._apply_deferred_startup()
        if self._play_when_loaded and self._library:
            self._play_when_loaded = False
            log.info('media-01: deferred auto-play: %s', self.play_pause())
        if self._rescan_after_load:
            # A delete or tag save landed while that scan was walking; it may
            # have read the file before the change, so walk again.
            self._rescan_after_load = False
            self.request_rescan()

    def request_rescan(self) -> bool:
        """Re-read the library on a background thread; install it in update().

        The tag editor's save uses this rather than :meth:`rescan_library`
        so the walk (about 200 ms warm at 10,800 files, seconds cold) never
        runs on the main thread.  Until the new scan lands the deck keeps
        showing the current library.  Returns True when a scan started now,
        False when it was queued behind the load already in flight.
        """
        if self.library_loading:
            self._rescan_after_load = True
            return False
        type(self).prescan_async(self._cfg)
        self.rescan_library(wait=False)
        return True

    def _install_library(self, tracks: list[dict[str, Any]], *, shuffle: bool) -> None:
        depth = max(1, int(self._cfg.get('crate_depth', 5) or 5))
        for t in tracks:
            try:
                rel = Path(t['path']).relative_to(self._media_dir)
                t['bucket'] = '/'.join(rel.parts[:-1][:depth])
            except Exception:
                t['bucket'] = ''
        if not tracks:
            log.warning(
                'media-01: no audio files found in %s; check media_dir in config',
                self._media_dir,
            )
        old = self._library
        if old:
            # A rescan (file deleted, tags saved): keep the running order so
            # rows, the deck selection and every stored index still name the
            # same files (audit 2026-11-27, P2-1).  New files go at the end.
            rank = {str(t.get('path', '')): i for i, t in enumerate(old)}
            tracks.sort(key=lambda t: rank.get(str(t.get('path', '')), len(old)))
        elif shuffle and tracks and self._shuffle:
            import numpy as np  # noqa: PLC0415
            rng = np.random.default_rng()
            rng.shuffle(tracks)  # type: ignore[arg-type]
        self._library = tracks
        self._library_gen += 1
        if old:
            self._remap_indices(old, tracks)

    def _remap_indices(self, old: list[dict[str, Any]], new: list[dict[str, Any]]) -> None:
        """Re-point the current index, up-next queue and shuffle bag by path.

        Indices are positions, so after a rescan each one is translated
        through its file's path.  A queued or played file that is gone is
        dropped; a current track that is gone hands over to the next
        surviving file after it in the old order (row 0 if none).
        """
        pos = {str(t.get('path', '')): i for i, t in enumerate(new)}

        def follow(i: int) -> int | None:
            if 0 <= i < len(old):
                return pos.get(str(old[i].get('path', '')))
            return None

        cur = follow(self._index)
        if cur is None:
            cur = next((j for k in range(self._index + 1, len(old))
                        if (j := follow(k)) is not None), 0)
            # Still sounding from an open handle (removed outside the app):
            # the new index names a different file, so publish nothing
            # until the next track starts.
            self._index_orphaned = bool(getattr(self, '_is_playing', False))
        self._index = cur
        self._queue = [j for j in map(follow, getattr(self, '_queue', []))
                       if j is not None]
        self._played = {j for j in map(follow, getattr(self, '_played', set()))
                        if j is not None}
        self._tag_bpm_path = ''            # a tag save may have changed the BPM

    @staticmethod
    def _under(bucket: str, prefix: str) -> bool:
        return bucket == prefix or bucket.startswith(prefix + '/')

    def _hidden(self, bucket: str) -> bool:
        exc = self._playlists.excluded if self._playlists else set()
        return any(self._under(bucket, e) for e in exc)

    def delete_track(self, index: int) -> str:
        """Delete library row *index*'s FILE from disk (context menu, after a
        SURE? confirm in the UI) and rescan.

        Deleting the track that is playing moves on as Next would (the up-next
        queue first, then the view); with nothing else to play, or when it
        was paused, playback stops and the selection moves to the following
        track.  Either way nothing keeps announcing a file that is gone.
        """
        path = self.snapshot_path_at(index)
        if not path:
            return 'Media: nothing to delete'
        try:
            Path(path).unlink(missing_ok=True)
            log.warning('media-01: deleted file %s', path)
        except Exception as exc:
            return f'Media: delete failed ({exc})'
        if path == self.snapshot_path_at(self._index) and self._status in ('playing', 'paused'):
            if self._status == 'playing':
                self._advance(1)
            if self.snapshot_path_at(self._index) == path and self._backend is not None:
                self._backend.stop()
                self._is_playing = False
                self._status = 'stopped'
        self.rescan_library()
        return f'Media: deleted {Path(path).name}'

    def track_info(self, index: int) -> dict:
        """Everything the UI can say about library row *index* (hover card)."""
        if not (0 <= index < len(self._library)):
            return {}
        t = self._library[index]
        try:
            dur = float(t.get('duration_s', 0.0) or 0.0)
        except (TypeError, ValueError):
            dur = 0.0
        return {'title': str(t.get('title', '') or ''),
                'artist': str(t.get('artist', '') or ''),
                'album': str(t.get('album', '') or ''),
                'genre': str(t.get('genre', '') or ''),
                'year': str(t.get('year', '') or ''),
                'duration_s': dur,
                'bucket': str(t.get('bucket', '') or ''),
                'path': str(t.get('path', '') or '')}

    def snapshot_path_at(self, index: int) -> str | None:
        """Absolute path of library row *index* (playlist membership)."""
        if 0 <= index < len(self._library):
            return str(self._library[index].get('path', '') or '') or None
        return None

    def view_rows(self) -> list[tuple[int, str]]:
        """(library index, display name) rows for the active view.

        Cached under :meth:`_view_key`; callers get their own copy.
        """
        key = self._view_key()
        cached = self._rows_cache
        if cached is not None and cached[0] == key:
            return list(cached[1])
        names = self.library_names()
        out = [(i, names[i]) for i in self.view_indices()]
        self._rows_cache = (key, tuple(out))
        return out

    def _note_set_over(self) -> None:
        """The playlist finished with REPEAT OFF: say so on the session bus.

        The stopping already worked -- REPEAT OFF has always halted at the end
        of the list.  What was missing was *announcing* it: the player simply
        went quiet, which is invisible to anything downstream, including an
        unattended run waiting to package a recording.

        Publishes the same ``phase: 'over'`` the DJ mixer publishes when its
        set clock runs out or its playlist is exhausted, so a consumer never
        has to know which source ended the session, or which app it came from.
        Announced once and re-armed by :meth:`_start_track`.
        """
        if self._set_over:
            return
        self._set_over = True
        log.info('media-01: set over — playlist finished with REPEAT OFF')
        vj = getattr(self._app, 'vj_api', None)
        publish = getattr(vj, 'publish_session', None)
        if callable(publish):
            try:
                publish('media', {'phase': 'over', 'source': 'list_exhausted',
                                  'seconds_left': 0.0, 'minutes_left': 0.0})
            except Exception as exc:       # pragma: no cover - defensive
                log.debug('media-01: set-over publish failed: %s', exc)

    def bag_reset(self) -> None:
        """Forget which tracks have played — a fresh pass over the view.

        Called whenever the playback set itself changes (mode, playlist,
        filters, shuffle) so 'every track played' is always measured against
        the view the listener is actually hearing.
        """
        self._played = {self._index} if self._is_playing else set()

    def _view_exhausted(self, view: list[int]) -> bool:
        """True when every track in *view* has been played this pass."""
        return bool(view) and all(i in self._played for i in view)

    def _pass_complete(self, view: list[int]) -> bool:
        """Has the current pass over *view* finished (repeat=='off' stops)?

        Sequential play ends at the last row.  Shuffle ends when every track
        has been played -- row position means nothing once the order is
        permuted and playback may have started anywhere.
        """
        if not view:
            return False
        if self._shuffle:
            return self._view_exhausted(view)
        return self._index == view[-1]

    def _next_unplayed(self, view: list[int]) -> int | None:
        """The next not-yet-played index, scanning forward from the current
        position and wrapping — so shuffle covers the whole view regardless of
        where playback started.  ``None`` when the view is exhausted."""
        if not view:
            return None
        try:
            start = view.index(self._index)
        except ValueError:
            start = -1
        for step in range(1, len(view) + 1):
            cand = view[(start + step) % len(view)]
            if cand not in self._played:
                return cand
        return None

    def _advance(self, delta: int) -> None:
        """Move within the active view (auto-advance / next / prev).

        The up-next queue always wins on a forward move: it is a promise
        made by right-clicking a specific track, and the view's own order
        (crate, sort, shuffle bag) is what plays once that promise is kept.
        Backward (prev) never touches the queue -- stepping back should not
        consume something waiting to play forward.
        """
        if delta > 0:
            while self._queue:
                nxt = self._queue.pop(0)
                if 0 <= nxt < len(self._library):
                    self._start_track(nxt)
                    return
                # A queued track that vanished from the library (deleted,
                # rescanned away): skip it silently and try the next one.
        view = self.view_indices()
        if not view:
            return
        # Under shuffle, forward motion follows the bag rather than row order,
        # so a pass ends only once every track has actually been heard.
        if self._shuffle and delta > 0:
            nxt = self._next_unplayed(view)
            if nxt is None:                # bag empty: start a fresh pass
                self._played = set()
                nxt = self._next_unplayed(view)
            if nxt is not None:
                self._start_track(nxt)
                return
        try:
            pos = (view.index(self._index) + delta) % len(view)
        except ValueError:
            pos = 0                        # current track fell out of the view
        self._start_track(view[pos])

    def toggle_ambience(self) -> str:
        """Checkbox: the core Now Spinning corner platter on the main output."""
        vj = getattr(self._app, 'vj_api', None)
        if vj is not None and hasattr(vj, 'toggle_now_spinning'):
            on = vj.toggle_now_spinning()
            return f'Media: now-spinning platter {"on" if on else "off"}'
        return 'Media: now-spinning unavailable on this core'

    @property
    def ambience_enabled(self) -> bool:
        vj = getattr(self._app, 'vj_api', None)
        return bool(getattr(vj, 'now_spinning_enabled', False))

    # -- Media Deck window (Shift+L) ------------------------------------------

    @property
    def is_window_open(self) -> bool:
        return self._window is not None and self._window.is_open

    @property
    def is_open(self) -> bool:
        """Subsystem cursor protocol: the app shows the mouse cursor while any
        subsystem window is open (SDL_ShowCursor is process-global)."""
        return self.is_window_open

    def open_window(self) -> None:
        if not self.enabled or self._window is not None:
            return
        try:
            import importlib.util  # noqa: PLC0415

            path = Path(__file__).resolve().parent / 'ui.py'
            spec = importlib.util.spec_from_file_location('media_deck_ui', path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self._window = mod.MediaDeckWindow(
                self, self._cfg, vj_api=getattr(self._app, 'vj_api', None))
            log.info('media-01: Media Deck window opened')
        except Exception as exc:
            self._window = None
            log.warning('media-01: Media Deck window failed to open: %s', exc)
        finally:
            vj = getattr(self._app, 'vj_api', None)
            if vj is not None:      # opening a 2nd SDL window can migrate GL
                try:
                    vj.rebind_main_gl_context()
                except Exception as exc:
                    log.warning('media-01: rebinding the main GL context failed: %s',
                                exc)

    def toggle_keep_playing(self) -> str:
        """Checkbox in the Media Deck: keep playing after the window closes."""
        self.keep_playing_on_close = not self.keep_playing_on_close
        return ('Media: keeps playing when closed'
                if self.keep_playing_on_close else 'Media: stops when closed')

    def close_window(self) -> None:
        if (not self.keep_playing_on_close and self._backend is not None
                and self._backend.is_playing()):
            try:
                self._backend.pause()
                self._is_playing = False
                self._status = 'paused'
                log.info('media-01: paused on window close')
            except Exception as exc:
                log.warning('media-01: pausing on window close failed: %s', exc)
        win = self._window
        self._window = None
        if win is not None:
            try:
                win.close_now()
            except Exception as exc:
                log.debug('media-01: closing the Media Deck window failed: %s', exc)
            vj = getattr(self._app, 'vj_api', None)
            if vj is not None:
                try:
                    vj.rebind_main_gl_context()
                except Exception as exc:
                    log.warning('media-01: rebinding the main GL context failed: %s',
                                exc)

    def toggle_window(self) -> None:
        if self.is_window_open:
            self.close_window()
        else:
            self.open_window()

    def _operator_panel_content(self) -> Any:
        """Control Room panel state -- CR render thread; property reads only.

        No title/artist here by design: media-01 already feeds the core
        now-playing hub and INFO shows the active source -- repeating it
        here would be a second, driftable source of truth (plan §2 notes).
        """
        from unicornviz.operator_panels import PanelButton, PanelContent, PanelRow  # noqa: PLC0415
        snap = self.snapshot()
        playing = bool(snap.get('is_playing', False))
        return PanelContent(
            status=str(snap.get('status', '') or '-'),
            rows=(
                PanelRow('Shuffle', 'ON' if self._shuffle else 'OFF'),
                PanelRow('Repeat', self.repeat.upper()),
                PanelRow('Crossfade', 'ON' if self.crossfade_enabled else 'OFF'),
                PanelRow('Auto-level', 'ON' if self.auto_level_enabled else 'OFF'),
            ),
            buttons=(
                PanelButton('play_pause', 'PAUSE' if playing else 'PLAY', active=playing),
                PanelButton('prev', 'PREV'),
                PanelButton('next', 'NEXT'),
                PanelButton('shuffle', 'SHUFFLE', active=self._shuffle),
                PanelButton('repeat', 'REPEAT', active=self.repeat != 'off'),
                PanelButton('crossfade', 'XFADE', active=self.crossfade_enabled),
                PanelButton('deck', 'DECK', active=self.is_window_open),
            ),
        )

    def _operator_panel_action(self, action: str, _payload: Any) -> str | None:
        """Control Room buttons -> the same verbs the hotkeys use."""
        if action == 'play_pause':
            return self.play_pause()
        if action == 'prev':
            return self.prev_track()
        if action == 'next':
            return self.next_track()
        if action == 'shuffle':
            return self.toggle_shuffle()
        if action == 'repeat':
            return self.cycle_repeat()
        if action == 'crossfade':
            return self.toggle_crossfade()
        if action == 'deck':
            self.toggle_window()
            return f'Media Deck {"open" if self.is_window_open else "closed"}'
        return None

    def present(self) -> None:
        """Blit the Media Deck window (called each frame by the app)."""
        win = self._window
        if win is not None:
            try:
                win.present()
            except Exception as exc:
                log.debug('media-01: present failed: %s', exc)

    def shutdown(self) -> None:
        """Stop playback and release resources."""
        vj = getattr(self._app, 'vj_api', None)
        if vj is not None and hasattr(vj, 'unregister_now_playing'):
            try:
                vj.unregister_now_playing('media')
            except Exception as exc:
                log.debug('media-01: unregistering now-playing failed: %s', exc)
        unregister = getattr(vj, 'unregister_operator_panel', None)
        if callable(unregister):
            try:
                unregister('media')
            except Exception as exc:
                log.debug('media-01: unregistering the operator panel failed: %s', exc)
        self.close_window()
        try:
            self._save_prefs()
        except Exception as exc:
            log.warning('media-01: saving session settings failed: %s', exc)
        if self._backend is not None:
            self._backend.shutdown()
            self._backend = None

    def accept_playlist(self, name: str, paths: list) -> int:
        """Take a playlist handed over by another drop-in.

        Keeps the sender's name, which is the point of the feature: a set
        called "Friday Peak" in the mixer should be "Friday Peak" here, not
        "Playlist 7".  An existing list of that name is **added to** rather
        than replaced -- the sender may be sending a second batch, and
        silently discarding what was already there is not recoverable.

        Returns how many tracks were actually taken (duplicates already in the
        list are skipped by the store), so the sender can report honestly
        rather than echoing back what it asked for.
        """
        store = self._playlists
        if store is None:
            raise RuntimeError('media-01 has no playlist store')
        rows = [str(p) for p in (paths or []) if p]
        if not rows:
            return 0
        title = str(name or '').strip() or 'Imported'
        if title not in store.names():
            store.create(title)
        took = int(store.add(title, rows))
        store.save()
        log.info('media-01: accepted %d/%d track(s) into playlist %r',
                 took, len(rows), title)
        return took

    def snapshot(self) -> dict[str, Any]:
        """Return current state in the same shape as SpotifyController.snapshot().

        All keys consumed by app.py and overlays.py are present so the HUD band
        and now-playing banner work without any format changes.
        """
        duration = max(0.0, float(self._duration_s))
        position = max(0.0, float(self._position_s))
        progress = min(1.0, position / duration) if duration > 0.0 else 0.0

        return {
            # Core playback state
            'available': bool(self.enabled and self._backend is not None and bool(self._library)),
            'library_loading': self.library_loading,
            'is_playing': self._is_playing,
            'status': self._status.upper(),
            # Current track
            'track_id': self._track_id,
            'raw_track_id': self._track_id,
            'title': self._title,
            'artist': self._artist,
            'album': self._album,
            'genre': self._genre,
            'year': self._year,
            # Previous track (for banner "Previous:" line)
            'previous_track_id': '',
            'previous_title': self._previous_title,
            'previous_artist': self._previous_artist,
            'previous_album': self._previous_album,
            # Timing
            'duration_s': duration,
            'position_s': position,
            'progress': progress,
            # Banner control
            'change_counter': self._change_counter,
            'banner_change_counter': self._banner_change_counter,
            'now_playing_banner_enabled': self._now_playing_banner_enabled,
            'now_playing_banner_hold_s': self._now_playing_banner_hold_s,
            'tags': [],
            'genres': [],
            'tag_confidence': 0.0,
            # Auth fields — not applicable to local media; stub values keep app.py happy
            'web_api_enabled': False,
            'auth_ready': False,
            'auth_status': 'n/a',
            'display_name': '',
            'needs_auth': False,
            'token_expires_in_s': 0.0,
            'last_error': '',
            'playback': None,
            'queue': [],
            'queue_len': max(0, len(self._library) - self._index - 1),
            # 2026-08-14, round three: was hardcoded None -- self.active_playlist
            # is real, already-tracked state (see _restore_prefs()/boot_playlist),
            # just never surfaced here. Same shape spotify-01 populates
            # (auto_vj.py reads .get('name') for playlist-name inference in
            # training-kit-01's packaging step -- previously Spotify-only,
            # forcing a manual prompt for every mixer/media session). None
            # when playing the full shuffled library (no named playlist is
            # actually active), matching Spotify's own "not in a playlist"
            # behavior. Owner: "our training packager is supposed to be
            # self-naming it's playlist when the data is available (and it
            # should be from the mixer & mediaplayer) but i'm having to type
            # it in every time." See docs/adr/vj-system.md.
            'playlist_context': (
                {'id': self.active_playlist, 'name': self.active_playlist,
                 'uri': '', 'total_tracks': 0, 'owner': ''}
                if self.active_playlist else None
            ),
            'poll_inflight': False,
            'source': 'media-01',
            # Extra: library size for HUD display
            'library_size': len(self._library),
            'library_index': self._index,
            'shuffle': self._shuffle,
            'repeat': self.repeat,
            'ambience': self.ambience_enabled,
            'crossfade': self.crossfade_enabled,
            'can_crossfade': self.can_crossfade,
            'auto_level': self.auto_level_enabled,
            'can_auto_level': self.can_auto_level,
            'sparkle_gain': self._sparkle_gain,
            'keep_playing_on_close': self.keep_playing_on_close,
        }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    #: A track that "ends" having played less than this never really played.
    _DUD_PLAYED_S = 1.0
    #: This many of those in a row stops playback instead of trying the next.
    _MAX_DUDS_IN_A_ROW = 3

    def _ended_without_playing(self) -> bool:
        """Count a track that ended without playing; True once playback is stopped.

        With the music drive unmounted (or files moved since the scan) every
        track "ends" the frame after it starts.  Advancing each time started a
        new track per frame, each with a log line, a store write and an
        auto-level thread, forever under repeat-all (audit 2026-11-27, P1-2).
        After ``_MAX_DUDS_IN_A_ROW`` such tracks the player stops and says so.
        """
        played = self._position_s >= self._DUD_PLAYED_S
        short = 0.0 < self._duration_s <= self._DUD_PLAYED_S * 2.0   # a real, tiny track
        if played or short:
            self._dud_streak = 0
            return False
        self._dud_streak = getattr(self, '_dud_streak', 0) + 1
        if self._dud_streak < self._MAX_DUDS_IN_A_ROW:
            return False
        self._dud_streak = 0
        self._is_playing = False
        self._status = 'stopped'
        log.warning(
            'media-01: playback stopped: %d tracks in a row could not be played '
            '(last: %s). Is the music drive mounted, and is the audio output '
            'available?', self._MAX_DUDS_IN_A_ROW, self._title or '?')
        return True

    def _start_track(self, index: int) -> None:
        # Playing again, so a later exhaustion is a new event to announce.
        self._set_over = False
        if not self._library or self._backend is None:
            return
        index = index % len(self._library)
        self._index = index
        self._index_orphaned = False
        self._played.add(index)
        track = self._library[index]
        path: Path = track['path']

        self._previous_title = self._title
        self._previous_artist = self._artist
        self._previous_album = self._album

        self._title = str(track.get('title', path.stem) or path.stem)
        self._artist = str(track.get('artist', '') or '')
        self._album = str(track.get('album', '') or '')
        self._genre = str(track.get('genre', '') or '')
        self._year = str(track.get('year', '') or '')
        self._duration_s = float(track.get('duration_s', 0.0) or 0.0)
        self._position_s = 0.0
        self._track_id = f'media:{path.name}'
        self._change_counter += 1
        self._banner_promote_at = time.monotonic() + self._now_playing_banner_delay_s

        faded = False
        # A known-short incoming track starts clean rather than fading in for
        # longer than it lasts (see the early-advance guard in update()).
        short = 0.0 < self._duration_s <= 2.0 * self._crossfade_s
        if (self.crossfade_enabled and self._is_playing and not short
                and getattr(self._backend, 'can_crossfade', False)):
            faded = bool(self._backend.crossfade_to(path, self._crossfade_s))
        if not faded:
            self._backend.play(path)
        self._end_handled = False
        self._is_playing = True
        self._status = 'playing'
        try:                               # loudness-match the fresh track
            self._apply_auto_level(str(path))
        except Exception as exc:           # pragma: no cover - defensive
            log.debug('media-01: auto-level skipped: %s', exc)

        if self._playlists is not None:
            try:                           # recently-played, newest first
                self._playlists.note_played(str(path))
            except Exception as exc:
                log.warning('media-01: recording the played track failed: %s', exc)

        log.info(
            'media-01: playing [%d/%d] %s — %s',
            index + 1,
            len(self._library),
            self._artist or 'Unknown artist',
            self._title,
        )
