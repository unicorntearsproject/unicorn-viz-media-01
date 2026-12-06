"""Playlists + library preferences for media-01.

Ordered ``name -> [track paths]`` playlists (same functionality as the DJ
mixer's *sets*, media-player naming), plus the library's persisted view
preferences: the set of **excluded crates** (top-level subfolders hidden from
the library and playback), the last open crate, hearted favorites, and the
**recently-played history** (newest first, capped).  One JSON file
(``runtime/media_playlists.json``), atomic fsynced writes, corrupt/missing files
load as empty — never an error.  An unusable file (corrupt, wrong shape,
foreign or newer schema) is first moved aside to
``<stem>.<reason>-YYYYMMDD-HHMMSS.json`` so no save can overwrite it.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path

log = logging.getLogger(__name__)

SCHEMA = 'media-01.playlists'
SCHEMA_VERSION = 1


class MediaPlaylists:
    """JSON-backed playlists + library view preferences."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._lists: dict[str, list[str]] = {}
        self.excluded: set[str] = set()      # crate paths hidden everywhere
        self.last_bucket: str | None = None  # last open crate (None = ALL)
        self.prefs: dict = {}                # repeat/shuffle/volume/mode/...
        self.favorites: set[str] = set()     # favorited track paths
        self.recent: list[str] = []          # recently-played paths, newest first
        # Measured loudness gains (auto-level), path -> float.  A cache, not
        # user data: losing it only means re-measuring on next play.
        self.gains: dict[str, float] = {}
        # Set when a bad store file could not be moved aside: saving would
        # overwrite it, so this session stays in memory only.
        self._save_blocked = False
        # Names this session deleted or renamed away.  save() merges in lists
        # another process added on disk; without this it also "merged" back
        # every list deleted here (audit 2026-11-27, P2-4).
        self._dropped: set[str] = set()
        self._load()

    # -- playlists -------------------------------------------------------------

    def names(self) -> list[str]:
        return list(self._lists.keys())

    def tracks(self, name: str) -> list[str]:
        return list(self._lists.get(name, []))

    def create(self, name: str | None = None) -> str:
        if not name:
            n = 1
            while f'Playlist {n}' in self._lists:
                n += 1
            name = f'Playlist {n}'
        self._lists.setdefault(name, [])
        self.save()
        return name

    def add(self, name: str, paths: list[str]) -> int:
        dest = self._lists.setdefault(name, [])
        have = set(dest)
        added = 0
        for p in paths:
            if p and p not in have:
                dest.append(p)
                have.add(p)
                added += 1
        self.save()
        return added

    def remove(self, name: str, index: int) -> None:
        tracks = self._lists.get(name)
        if tracks and 0 <= index < len(tracks):
            tracks.pop(index)
            self.save()

    def index_of(self, name: str, path: str) -> int:
        """Stored position of *path* in the playlist, or -1.  Paths are unique
        within a list (:meth:`add` dedupes), so this is unambiguous."""
        try:
            return (self._lists.get(name) or []).index(str(path))
        except ValueError:
            return -1

    def remove_path(self, name: str, path: str) -> bool:
        """Remove *path* from the playlist.  Returns whether it was there.

        The identity-based counterpart to :meth:`remove`.  Callers driven by a
        *displayed* row must use this one: the view can be sorted or filtered,
        so its row numbers are not the stored ones, and removing by row would
        delete a different track than the one right-clicked.
        """
        i = self.index_of(name, path)
        if i < 0:
            return False
        self.remove(name, i)
        return True

    def move_path(self, name: str, path: str, delta: int) -> int:
        """Move *path* by *delta* rows in the stored order; -1 if absent."""
        i = self.index_of(name, path)
        if i < 0:
            return -1
        return self.move(name, i, delta)

    def move(self, name: str, index: int, delta: int) -> int:
        tracks = self._lists.get(name)
        if not tracks or not (0 <= index < len(tracks)):
            return index
        new = max(0, min(len(tracks) - 1, index + int(delta)))
        if new != index:
            tracks.insert(new, tracks.pop(index))
            self.save()
        return new

    def delete(self, name: str) -> None:
        if self._lists.pop(name, None) is not None:
            self._dropped.add(name)
            self.save()

    def rename(self, old: str, new: str) -> bool:
        """Rename a playlist, keeping its position in the picker.

        Order matters -- the picker lists playlists in creation order, and a
        rename that sent one to the bottom would read as "it moved", so the
        dict is rebuilt in place rather than popped and re-added.  Refuses a
        blank name or one already taken; a silent overwrite would merge two
        playlists into one.
        """
        new = str(new or '').strip()
        if not new or old not in self._lists or new == old:
            return False
        if new in self._lists:
            return False
        self._lists = {(new if k == old else k): v
                       for k, v in self._lists.items()}
        self._dropped.add(old)
        self.save()
        return True

    def duplicate(self, name: str) -> str | None:
        """Copy a playlist under a free ``name (2)``-style name.

        Useful before a heavy edit: fork the list, cut it about, and the
        original is still there if the new shape does not work.
        """
        if name not in self._lists:
            return None
        n = 2
        while f'{name} ({n})' in self._lists:
            n += 1
        copy = f'{name} ({n})'
        self._lists[copy] = list(self._lists[name])
        self.save()
        return copy

    def missing(self, name: str) -> list[str]:
        """The paths in playlist *name* whose file no longer exists.

        A playlist holds paths, not tracks, so nothing notices when the file
        behind one is moved or deleted -- the row just stops loading.
        """
        out = []
        for p in self._lists.get(name, []):
            try:
                if not Path(p).is_file():
                    out.append(p)
            except OSError:
                out.append(p)
        return out

    def prune_missing(self, name: str) -> int:
        """Drop every dead path from playlist *name*; returns how many went.

        Only ever removes entries whose file is gone, so a playlist of real
        tracks is untouched.  Refuses (returns 0) when *every* entry is gone:
        that is an unmounted or sleeping music drive, and pruning would empty
        the list for good (audit 2026-11-27, P2-10).
        """
        tracks = self._lists.get(name)
        if not tracks:
            return 0
        dead = set(self.missing(name))
        if not dead:
            return 0
        if len(dead) >= len(set(tracks)):
            log.warning('media-01: not pruning %r: all %d entries are missing '
                        '(music drive offline?)', name, len(tracks))
            return 0
        self._lists[name] = [p for p in tracks if p not in dead]
        self.save()
        return len(dead)

    # -- auto-level gain cache ---------------------------------------------------

    def gain_for(self, path: str) -> float | None:
        """Cached loudness gain for *path*, or None when never measured."""
        v = self.gains.get(str(path))
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    def remember_gain(self, path: str, gain: float) -> None:
        """Cache a measured loudness gain (measurement costs a full decode)."""
        try:
            self.gains[str(path)] = round(float(gain), 4)
        except (TypeError, ValueError):
            return
        self.save()

    # -- recently played --------------------------------------------------------

    _RECENT_CAP = 50

    def note_played(self, path: str) -> None:
        """Record *path* as most recently played (deduped, capped)."""
        p = str(path)
        if not p:
            return
        if self.recent and self.recent[0] == p:
            return                          # already the freshest: no churn
        self.recent = [p] + [r for r in self.recent if r != p]
        del self.recent[self._RECENT_CAP:]
        self.save()

    # -- library preferences ----------------------------------------------------

    def toggle_excluded(self, bucket: str) -> bool:
        """Flip a crate's excluded state; returns the new state."""
        if bucket in self.excluded:
            self.excluded.discard(bucket)
        else:
            self.excluded.add(bucket)
        self.save()
        return bucket in self.excluded

    def set_last_bucket(self, bucket: str | None) -> None:
        if bucket != self.last_bucket:
            self.last_bucket = bucket
            self.save()

    def toggle_favorite(self, path: str) -> bool:
        """Flip a track's favorite state; returns the new state."""
        if path in self.favorites:
            self.favorites.discard(path)
        else:
            self.favorites.add(path)
        self.save()
        return path in self.favorites

    # -- persistence -------------------------------------------------------------

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                raise ValueError(f'top level is {type(data).__name__}, not an object')
            meta = data.get('_meta') or {}
            if meta.get('schema') not in (None, SCHEMA):
                log.warning('media playlists: ignoring foreign file %s', self._path)
                self._preserve_bad_file('foreign')
                return
            version = meta.get('schema_version')
            if isinstance(version, int) and version > SCHEMA_VERSION:
                # Written by a newer build: rewriting it as this version would
                # drop whatever that build added, so it is moved aside whole.
                log.warning('media playlists: %s is schema_version %d, newer '
                            'than %d', self._path, version, SCHEMA_VERSION)
                self._preserve_bad_file('newer')
                return
            raw = data.get('playlists') or {}
            self._lists = {str(k): [str(p) for p in v]
                           for k, v in raw.items() if isinstance(v, list)}
            self.excluded = {str(b) for b in (data.get('excluded') or [])}
            lb = data.get('last_bucket')
            self.last_bucket = str(lb) if lb else None
            self.prefs = dict(data.get('prefs') or {})
            self.favorites = {str(f) for f in (data.get('favorites') or [])}
            self.recent = [str(r) for r in (data.get('recent') or [])]
            raw_g = data.get('gains') or {}
            self.gains = {}
            for k, v in raw_g.items() if isinstance(raw_g, dict) else ():
                try:
                    self.gains[str(k)] = float(v)
                except (TypeError, ValueError):
                    continue
            log.info('media playlists: %d list(s), %d crate(s) excluded',
                     len(self._lists), len(self.excluded))
        except Exception as exc:
            log.warning('media playlists: load failed (%s): %s', self._path, exc)
            # A half-applied load is worse than none: start clean.
            self._lists, self.excluded, self.last_bucket = {}, set(), None
            self.prefs, self.favorites, self.recent, self.gains = {}, set(), [], {}
            self._preserve_bad_file('corrupt')

    def _preserve_bad_file(self, reason: str) -> None:
        """Move an unusable store file aside before anything can overwrite it.

        The file is renamed (bytes untouched) to
        ``<stem>.<reason>-YYYYMMDD-HHMMSS.json`` beside the original, local
        time.  Moving rather than copying makes it once per bad file: the
        next save finds no file and writes a fresh one.  If the rename fails,
        saving is disabled for the session so the file is never clobbered.
        """
        stem = f'{self._path.stem}.{reason}-{time.strftime("%Y%m%d-%H%M%S")}'
        dest = self._path.with_name(f'{stem}.json')
        n = 2
        while dest.exists():
            dest = self._path.with_name(f'{stem}-{n}.json')
            n += 1
        try:
            os.replace(self._path, dest)
        except OSError as exc:
            self._save_blocked = True
            log.warning('media playlists: could not move %s aside to %s (%s); '
                        'saving disabled this session', self._path, dest, exc)
            return
        log.warning('media playlists: unusable store %s (%s) moved aside to %s; '
                    'starting empty', self._path, reason, dest)

    def save(self) -> bool:
        # 2026-09-01: merge in any playlist an external process (a tuning
        # tool, another drop-in) added on disk since this instance's own
        # _load() -- otherwise a routine internal save unrelated to
        # playlists (note_played() fires on every track change) clobbers
        # them wholesale, since this object's in-memory _lists snapshot is
        # only ever as fresh as app startup. Own in-memory entries always
        # win for names both sides know about (this process's own
        # create/add/remove/delete/rename calls are authoritative for
        # those); only names foreign to this session are pulled in -- never
        # one this session deleted or renamed away (self._dropped), or a
        # delete/rename would undo itself on the next save.
        lists = dict(self._lists)
        try:
            if self._path.exists():
                on_disk_playlists = (
                    json.loads(self._path.read_text(encoding='utf-8')).get('playlists') or {}
                )
                for name, tracks in on_disk_playlists.items():
                    if (name not in lists and name not in self._dropped
                            and isinstance(tracks, list)):
                        lists[name] = [str(p) for p in tracks]
        except Exception as exc:
            log.debug('media playlists: pre-save merge skipped (%s): %s', self._path, exc)
            if self._path.exists():
                self._preserve_bad_file('corrupt')
        if self._save_blocked:
            log.debug('media playlists: save skipped, %s is preserved', self._path)
            return False
        payload = {'_meta': {'schema': SCHEMA, 'schema_version': SCHEMA_VERSION},
                   'playlists': lists,
                   'excluded': sorted(self.excluded),
                   'last_bucket': self.last_bucket,
                   'prefs': dict(self.prefs),
                   'favorites': sorted(self.favorites),
                   'recent': list(self.recent),
                   'gains': dict(self.gains)}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(self._path.parent),
                                       prefix='.media_pl_', suffix='.tmp')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                    json.dump(payload, fh, indent=1)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self._path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            return True
        except Exception as exc:
            log.warning('media playlists: save failed (%s): %s', self._path, exc)
            return False
