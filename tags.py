"""Track tag reading and writing for media-01.

The library has always *read* tags (see :mod:`library`); this module adds
writing so a wrong artist or a missing genre can be fixed in place instead of
in another application followed by a rescan.

**The one hard rule: never re-encode.**  Everything the mixer knows about a
track — hot cues, loops, the beat grid, extracted stems, saved stem configs —
is keyed by the *audio hash*.  A tag write that rewrote the audio stream would
change that hash and orphan the lot.  The write path here touches the metadata
container only, and ``test_tags.py`` pins the behaviour by hashing the decoded
audio before and after every supported format.

Supported containers are the ones with real, portable tag support — MP3, FLAC,
OGG, M4A and friends — via mutagen's ``easy=True`` mapping.

**WAV and AIFF are deliberately not supported.**  They *can* be made to carry
an ID3 chunk, but that is a de-facto extension rather than a standard: native
WAV metadata is the very limited LIST/INFO chunk, and support for ID3-in-WAV is
inconsistent across software, so tags written there may simply not travel.
Rather than write metadata that may never be read back, those formats are
refused with a clear reason.

Anything that cannot carry tags is refused with a reason rather than silently
doing nothing.
"""
from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger(__name__)

try:
    import mutagen
    _MUTAGEN_OK = True
except Exception:                              # pragma: no cover - optional dep
    mutagen = None
    _MUTAGEN_OK = False

# The editable set.  Deliberately small: these are the fields the browser
# filters and displays on, so editing them is what actually changes the DJ's
# view of their library.  BPM and key stay ours (analysis-owned) -- see the
# plan's open question about writing those back.
TAG_FIELDS: tuple[str, ...] = ('artist', 'title', 'album', 'genre', 'date')

FIELD_LABELS: dict[str, str] = {
    'artist': 'ARTIST', 'title': 'TITLE', 'album': 'ALBUM',
    'genre': 'GENRE', 'date': 'YEAR',
}

# Containers with no portable tagging story -- see the module docstring.
_UNTAGGABLE = {'.wav', '.wave', '.aif', '.aiff', '.aifc'}

# How a multi-value tag (artist "Alice" + "Bob") shows in the one-line editor.
# A field whose text comes back unchanged is not rewritten at all, so every
# stored value survives an edit of another field; an edited field that held
# several values is split on this separator again (audit 2026-11-27, P2-5).
MULTI_SEP = '; '


def _display(values) -> str:
    """All of a tag's values as one editor string (blank values dropped)."""
    return MULTI_SEP.join(s for s in (str(v).strip() for v in values or []) if s)


def available() -> bool:
    """Whether tag editing can work at all (mutagen present)."""
    return _MUTAGEN_OK


def can_edit(path: str | Path) -> bool:
    """Whether *path*'s container carries portable tags we can write."""
    return _MUTAGEN_OK and Path(path).suffix.lower() not in _UNTAGGABLE


def read_tags(path: str | Path) -> dict[str, str]:
    """Current values for :data:`TAG_FIELDS`; anything missing reads as ''.

    A field with several values reads as one string joined with
    :data:`MULTI_SEP`, so the editor shows every value.
    """
    out = {f: '' for f in TAG_FIELDS}
    if not _MUTAGEN_OK:
        return out
    p = Path(path)
    if p.suffix.lower() in _UNTAGGABLE:
        return out
    try:
        f = mutagen.File(str(p), easy=True)
        if f is None:
            return out
        for field in TAG_FIELDS:
            out[field] = _display(f.get(field))
    except Exception as exc:
        log.debug('media-01: tag read failed for %s: %s', p, exc)
    return out


def read_bpm(path: str | Path) -> float:
    """The file's authored BPM tag (ID3 TBPM / Vorbis 'bpm'), or 0.0.

    2026-09-03 (v3 phase 4): a tagged local file is ground truth the
    detector cannot recover from audio alone for half-time material
    (notated 82 vs sounding 164), so media-01 publishes it on the
    vj_api BPM bus and auto-vj primes the tracker with it -- the same
    one-way channel dj-mixer-01's own analysis already uses. Values
    outside 40..300 read as 0.0 (absent).
    """
    if not _MUTAGEN_OK:
        return 0.0
    p = Path(path)
    if p.suffix.lower() in _UNTAGGABLE:
        return 0.0
    try:
        f = mutagen.File(str(p), easy=True)
        if f is None:
            return 0.0
        val = f.get('bpm')
        if not val:
            return 0.0
        bpm = float(str(val[0]).strip())
    except Exception as exc:
        log.debug('media-01: bpm tag read failed for %s: %s', p, exc)
        return 0.0
    return bpm if 40.0 <= bpm <= 300.0 else 0.0


def write_tags(path: str | Path, fields: dict[str, str]) -> tuple[bool, str]:
    """Write *fields* into the file's metadata.  Returns ``(ok, message)``.

    Only keys in :data:`TAG_FIELDS` are honored.  An empty string (or None)
    clears that tag.  A field whose text matches what :func:`read_tags` reports
    is left exactly as stored, multiple values included; when nothing changed
    the file is not rewritten.  An edited field that held several values is
    split on :data:`MULTI_SEP`.  An ID3v2.3 file stays v2.3.  The audio stream
    is never touched, so the track's audio hash — and therefore its cues,
    loops and stems — survives.
    """
    if not _MUTAGEN_OK:
        return False, 'tag editing needs mutagen'
    p = Path(path)
    if not p.is_file():
        return False, 'file not found'
    if p.suffix.lower() in _UNTAGGABLE:
        return False, f'{p.suffix.upper().lstrip(".")} has no portable tag format'
    clean = {k: ('' if v is None else str(v)).strip()
             for k, v in fields.items() if k in TAG_FIELDS}
    if not clean:
        return False, 'nothing to write'
    try:
        return _write_easy(p, clean)
    except Exception as exc:
        log.warning('media-01: tag write failed for %s: %s', p, exc)
        return False, f'{type(exc).__name__}: {exc}'


def _write_easy(p: Path, clean: dict[str, str]) -> tuple[bool, str]:
    f = mutagen.File(str(p), easy=True)
    if f is None:
        return False, f'{p.suffix or "this format"} cannot carry tags'
    if f.tags is None:
        try:
            f.add_tags()
        except Exception:
            pass
    changed = False
    for field, value in clean.items():
        current = list(f.get(field) or [])
        if value == _display(current):
            continue                           # untouched: keep every value
        changed = True
        if value:
            f[field] = ([v.strip() for v in value.split(MULTI_SEP) if v.strip()]
                        if len(current) > 1 else [value])
        elif field in f:
            del f[field]
    if not changed:
        return True, 'no changes'
    f.save(**_save_kwargs(p, f))
    return True, 'saved'


def _save_kwargs(p: Path, f) -> dict:
    """Keep an ID3v2.3 file at v2.3 (mutagen saves v2.4 unless told)."""
    from mutagen.easyid3 import EasyID3  # noqa: PLC0415
    from mutagen.id3 import ID3  # noqa: PLC0415
    if not isinstance(f.tags, EasyID3):
        return {}
    try:
        if ID3(str(p)).version[:2] == (2, 3):
            return {'v2_version': 3}
    except Exception as exc:                   # no ID3 header yet: default
        log.debug('media-01: ID3 version probe failed for %s: %s', p, exc)
    return {}


def display_name(fields: dict[str, str], fallback: str = '') -> str:
    """'Artist - Title' from *fields*, else title, else *fallback*."""
    artist = (fields.get('artist') or '').strip()
    title = (fields.get('title') or '').strip()
    if artist and title:
        return f'{artist} - {title}'
    return title or fallback
