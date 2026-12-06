"""Media Deck text entry, selection and click routing.

Regression tests for the media audit 2026-11-27:

* P2-8: the tag editor and rename prompt mapped keysyms by hand: no shifted
  symbols, no Caps Lock, Ctrl+V typed a "v", nothing outside ASCII.  Text now
  arrives as SDL_TEXTINPUT (layout, Shift, Caps Lock and IME resolved by
  SDL), with Ctrl+V pasting the clipboard.
* P2-9: the focused search box swallowed Ctrl+Alt+M; a sort (or any view
  reorder) kept the row number, so Enter played another track; a click on
  an open flyout's padding hit the track row beneath; a sideways-only wheel
  scrolled the list down.
* P2-10: "Prune N missing" ran on one click and emptied a playlist whose
  drive was unmounted.

Device-free: SDL on the dummy video driver, a fake GL window, stub
controllers, synthetic SDL events.  No real window, no audio.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

sdl2 = pytest.importorskip('sdl2')
pytest.importorskip('PIL')

_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, alias: str):
    spec = importlib.util.spec_from_file_location(alias, _ROOT / f'{name}.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_ui = _load('ui', 'media_ui_deck_input')
_pl = _load('playlists', 'media_playlists_deck_input')


class _FakeGLWindow:
    def __init__(self, title, x, y, width, height, *, extra_flags=0) -> None:  # noqa: ARG002
        self.window = object()
        self.window_id = 77
        self.width = width
        self.height = height

    def create(self) -> None:
        pass

    def present(self, raw, w, h) -> bool:  # noqa: ARG002
        return True

    def destroy(self) -> None:
        self.window = None


class _Vj:
    def __init__(self) -> None:
        self.forwarded: list = []

    def claim_window_events(self, wid, fn):
        return True

    def release_window_events(self, wid):
        pass

    def dispatch_subwindow_keydown(self, sym, mod, repeat):
        self.forwarded.append((sym, mod))


class _Ctl:
    """A reorderable view: (library index, name) rows."""

    def __init__(self, n: int = 40) -> None:
        self.names = [f'Artist {i:02d} - Track {i:02d}' for i in range(n)]
        self.order = list(range(n))
        self.calls: list = []
        self.can_seek = self.can_volume = False
        self.mode = 'library'
        self.sort_calls: list = []

    def snapshot(self) -> dict:
        return {'is_playing': False, 'status': 'paused', 'title': '',
                'artist': '', 'album': '', 'previous_title': '',
                'previous_artist': '', 'position_s': 0.0, 'duration_s': 0.0,
                'shuffle': False}

    def library_names(self):
        return list(self.names)

    def view_rows(self):
        return [(i, self.names[i]) for i in self.order]

    def play_index(self, i: int):
        self.calls.append(('play_index', i))

    def play_pause(self):
        self.calls.append('play_pause')

    def set_sort(self, key, asc=True):
        self.sort_calls.append((key, asc))
        self.order.reverse()

    def distinct(self, facet):
        return ['House', 'Techno'] if facet == 'genre' else []

    def toggle_filter(self, facet, value):
        pass

    def is_filtered(self, facet, value):
        return False

    def clear_filters(self):
        pass

    @property
    def active_filter_count(self):
        return 0


@pytest.fixture(autouse=True)
def _sdl_dummy(monkeypatch):
    os.environ.setdefault('SDL_VIDEODRIVER', 'dummy')
    assert sdl2.SDL_Init(sdl2.SDL_INIT_VIDEO) == 0
    monkeypatch.setattr(_ui, 'SecondaryGLWindow', _FakeGLWindow)
    yield
    sdl2.SDL_Quit()


def _window(ctl=None, vj=None):
    win = _ui.MediaDeckWindow(ctl or _Ctl(), {'render_interval': 999.0},
                              vj_api=vj)
    win._stop_thread()
    win._render_ui()
    return win


def _text_event(text: str):
    ev = sdl2.SDL_Event()
    ev.type = sdl2.SDL_TEXTINPUT
    ev.text.text = text.encode('utf-8')
    return ev


def _key_event(sym: int, mod: int = 0):
    ev = sdl2.SDL_Event()
    ev.type = sdl2.SDL_KEYDOWN
    ev.key.keysym.sym = sym
    ev.key.keysym.mod = mod
    return ev


def _wheel_event(x: int, y: int):
    ev = sdl2.SDL_Event()
    ev.type = sdl2.SDL_MOUSEWHEEL
    ev.wheel.x = x
    ev.wheel.y = y
    return ev


def _type(win, text: str) -> None:
    """What SDL delivers while text input is on: one TEXTINPUT per char."""
    for ch in text:
        win.on_sdl_event(_text_event(ch))


# -- P2-8: text entry ------------------------------------------------------------

def test_prompt_takes_symbols_capitals_and_non_ascii_from_textinput() -> None:
    win = _window()
    win._prompt = {'title': 'RENAME', 'label': 'x', 'value': '',
                   'action': lambda t: (True, ''), 'msg': ''}
    win.on_sdl_event(_key_event(sdl2.SDLK_LSHIFT))     # any event syncs input
    assert win._text_input_on
    _type(win, 'Track (Extended Mix) & _:"?! Ñu')
    assert win._prompt['value'] == 'Track (Extended Mix) & _:"?! Ñu'
    # Printable keydowns no longer type a second copy.
    win.on_sdl_event(_key_event(ord('a')))
    assert win._prompt['value'].endswith('Ñu')
    win.on_sdl_event(_key_event(sdl2.SDLK_ESCAPE))
    assert win._prompt is None and not win._text_input_on
    win.close_now()


def test_ctrl_v_pastes_and_never_types_a_v(monkeypatch) -> None:
    win = _window()
    monkeypatch.setattr(_ui.sdl2, 'SDL_HasClipboardText', lambda: True)
    monkeypatch.setattr(_ui.sdl2, 'SDL_GetClipboardText',
                        lambda: 'Café\nDel Mar'.encode('utf-8'))
    fields = ('artist', 'title', 'album', 'genre', 'date')
    win._tag_edit = {'path': 'x.mp3', 'fields': {k: '' for k in fields},
                     'focus': 1, 'msg': ''}
    win.on_sdl_event(_key_event(sdl2.SDLK_v, sdl2.KMOD_LCTRL))
    assert win._tag_edit['fields']['title'] == 'Café Del Mar'
    win.close_now()


def test_caps_lock_applies_on_the_keysym_fallback() -> None:
    """Without SDL text input (it could not start) keys still type, and Caps
    Lock now counts."""
    win = _window()
    win._prompt = {'title': 'R', 'label': 'x', 'value': '',
                   'action': lambda t: (True, ''), 'msg': ''}
    assert not win._text_input_on
    win._prompt_key(ord('a'), sdl2.KMOD_CAPS)
    win._prompt_key(ord('b'), sdl2.KMOD_CAPS | sdl2.KMOD_LSHIFT)
    win._prompt_key(ord('v'), sdl2.KMOD_LCTRL | sdl2.KMOD_LALT)
    assert win._prompt['value'] == 'Ab'
    win.close_now()


# -- P2-9: search box, selection, flyouts, wheel ---------------------------------

def test_global_hotkeys_pass_through_the_focused_search_box() -> None:
    vj = _Vj()
    win = _window(vj=vj)
    win._search_focused = True
    mod = sdl2.KMOD_LCTRL | sdl2.KMOD_LALT
    win.on_sdl_event(_key_event(sdl2.SDLK_m, mod))
    assert win._query == ''
    assert (sdl2.SDLK_m, mod) in vj.forwarded
    _type(win, 'Tr')
    assert win._query == 'Tr'
    win.close_now()


def test_selection_stays_on_the_same_track_after_a_sort() -> None:
    ctl = _Ctl()
    win = _window(ctl)
    win._sel = 3
    win._render_ui()
    picked = win._view()[3][0]
    ctl.set_sort('title', False)            # the view reverses
    win._render_ui()
    win._on_key(sdl2.SDLK_RETURN, 0, False)
    assert ctl.calls[-1] == ('play_index', picked)
    win.close_now()


def test_selection_follows_the_track_through_a_search() -> None:
    ctl = _Ctl()
    win = _window(ctl)
    win._sel = 12
    win._render_ui()
    picked = win._view()[12][0]
    win._query = 'Track 1'                 # Track 10-19 left; 12 is the 3rd row
    win._render_ui()
    win._on_key(sdl2.SDLK_RETURN, 0, False)
    assert ctl.calls[-1] == ('play_index', picked)
    win.close_now()


def test_a_click_on_an_open_flyout_never_reaches_the_row_beneath() -> None:
    ctl = _Ctl()
    win = _window(ctl)
    hit = next(r for r in win._regions if r[4] == 'toggle_filter_flyout')
    win._click((hit[0] + hit[2]) // 2, (hit[1] + hit[3]) // 2, 1)
    win._render_ui()
    fly = win._flyout_hit
    assert fly is not None
    spot = None
    for y in range(fly[1], fly[3] + 1, 2):
        for x in range(fly[0], fly[2] + 1, 2):
            in_region = any(r[0] <= x <= r[2] and r[1] <= y <= r[3]
                            for r in win._regions)
            in_row = any(r[0] <= x <= r[2] and r[1] <= y <= r[3]
                         for r in win._rows)
            if in_row and not in_region:
                spot = (x, y)
                break
        if spot:
            break
    assert spot is not None, 'no bare flyout area over a row to test'
    win._click(*spot, 2)                     # a double-click on its padding
    assert not any(c[0] == 'play_index' for c in ctl.calls if isinstance(c, tuple))
    win.close_now()


def test_sideways_wheel_does_not_scroll_the_list() -> None:
    win = _window()
    win._scroll = 4
    win.on_sdl_event(_wheel_event(3, 0))
    assert win._scroll == 4
    win.on_sdl_event(_wheel_event(0, -1))   # a real notch still scrolls
    assert win._scroll > 4
    win.close_now()


# -- P2-10: prune needs a confirm and refuses an all-missing list ---------------

def test_store_refuses_to_prune_a_playlist_whose_every_entry_is_missing(
        tmp_path) -> None:
    s = _pl.MediaPlaylists(tmp_path / 'pl.json')
    s.add('Gig', [str(tmp_path / 'gone1.mp3'), str(tmp_path / 'gone2.mp3')])
    assert s.prune_missing('Gig') == 0
    assert len(s.tracks('Gig')) == 2
    real = tmp_path / 'here.mp3'
    real.write_bytes(b'\x00')
    s.add('Gig', [str(real)])
    assert s.prune_missing('Gig') == 2       # some survive: a real prune
    assert s.tracks('Gig') == [str(real)]


class _PlStore:
    def __init__(self, missing: int) -> None:
        self.lists = {'Gig': ['/a.mp3', '/b.mp3', '/c.mp3']}
        self._missing = missing
        self.calls: list = []

    def names(self):
        return list(self.lists)

    def tracks(self, name):
        return list(self.lists.get(name, []))

    def missing(self, name):
        return self.lists[name][:self._missing]

    def prune_missing(self, name):
        self.calls.append(('prune', name))
        return self._missing


class _PlCtl(_Ctl):
    def __init__(self, missing: int) -> None:
        super().__init__(4)
        self.mode = 'playlists'
        self.active_playlist = 'Gig'
        self._store = _PlStore(missing)

    @property
    def playlists(self):
        return self._store

    def playlist_stats(self, name):  # noqa: ARG002
        return {'count': 3, 'duration_s': 0.0, 'unknown': 3, 'missing': 0}


def _pl_menu(win):
    hit = next(r for r in win._regions if r[4] == 'pl_flyout')
    win._click((hit[0] + hit[2]) // 2, (hit[1] + hit[3]) // 2, 1)
    win._render_ui()
    r = win._pl_rects[0]
    win._right_click((r[0] + r[2]) // 2, (r[1] + r[3]) // 2)
    win._render_ui()


def test_prune_is_armed_before_it_fires() -> None:
    ctl = _PlCtl(missing=1)
    win = _window(ctl)
    _pl_menu(win)
    arm = next(m for m in win._menu_rects if 'Prune' in str(m[5]) or m[4] == 'pl_prune_arm')
    win._click_menu((arm[0] + arm[2]) // 2, (arm[1] + arm[3]) // 2)
    assert ctl._store.calls == []                         # armed, not fired
    win._render_ui()
    go = next(m for m in win._menu_rects if m[4] == 'pl_prune')
    win._click_menu((go[0] + go[2]) // 2, (go[1] + go[3]) // 2)
    assert ctl._store.calls == [('prune', 'Gig')]
    win.close_now()


def test_no_prune_is_offered_when_every_entry_is_missing() -> None:
    ctl = _PlCtl(missing=3)
    win = _window(ctl)
    _pl_menu(win)
    actions = [i[1] for i in win._menu['items']]
    assert 'pl_prune' not in actions and 'pl_prune_arm' not in actions
    assert any('offline' in i[0] for i in win._menu['items'])
    win.close_now()
