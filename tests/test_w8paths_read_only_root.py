"""Read-only install prefix: media-01's tag cache and playlists store (A-P2-13).

An rpm/deb prefix or an all-users Windows install is not writable by a normal
user.  The default ``runtime/`` tag cache folder and
``runtime/media_playlists.json`` now follow core's ``resolve_writable_path``:
exactly today's path on a writable root, core's per-user state folder
otherwise.  The fake prefix is a 0555 directory under pytest's basetemp and
the per-user folder is pointed there through ``XDG_STATE_HOME``.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

from unicornviz import paths as core_paths

_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, alias: str):
    spec = importlib.util.spec_from_file_location(alias, _ROOT / f'{name}.py')
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[alias] = mod
    spec.loader.exec_module(mod)
    return mod


_mc = _load('media_controller', 'media_controller_under_test_w8paths')
_pl = _load('playlists', 'media_playlists_under_test_w8paths')

_STORE = 'runtime/media_playlists.json'


@pytest.fixture
def state_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / 'state'
    monkeypatch.setenv('XDG_STATE_HOME', str(state))
    monkeypatch.setattr(sys, 'platform', 'linux')
    monkeypatch.delenv('UNICORNVIZ_MEDIA_CACHE_DIR', raising=False)
    return state / 'unicorn-viz'


def _point_roots(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    monkeypatch.setenv('UNICORNVIZ_APP_ROOT', str(root))
    monkeypatch.setattr(core_paths, 'APP_ROOT', root)


@pytest.fixture
def writable_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_home: Path):
    root = tmp_path / 'checkout'
    root.mkdir()
    _point_roots(monkeypatch, root)
    return root, state_home


@pytest.fixture
def read_only_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_home: Path):
    if os.name != 'posix' or os.geteuid() == 0:
        pytest.skip('needs POSIX permissions and a non-root user')
    prefix = tmp_path / 'opt-unicorn-viz'
    prefix.mkdir()
    prefix.chmod(0o555)
    _point_roots(monkeypatch, prefix)
    yield prefix, state_home
    prefix.chmod(0o755)


def test_writable_root_resolves_exactly_as_before(writable_root) -> None:
    root, state = writable_root
    assert _mc._cache_dir() == root / 'runtime'
    assert str(_mc._writable_path(_STORE)) == str(root / 'runtime' / 'media_playlists.json')
    assert not (root / 'runtime').exists()     # resolving creates nothing
    assert not state.exists()


def test_test_root_unknown_to_core_is_never_redirected(tmp_path, monkeypatch,
                                                       state_home) -> None:
    root = tmp_path / 'elsewhere'
    root.mkdir()
    monkeypatch.setenv('UNICORNVIZ_APP_ROOT', str(root))
    assert _mc._cache_dir() == root / 'runtime'
    assert _mc._writable_path(_STORE) == root / 'runtime' / 'media_playlists.json'


def test_cache_dir_env_override_still_wins(read_only_root, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv('UNICORNVIZ_MEDIA_CACHE_DIR', str(tmp_path / 'cache'))
    assert _mc._cache_dir() == tmp_path / 'cache'


def test_read_only_root_falls_back_to_user_dir(read_only_root) -> None:
    prefix, state = read_only_root
    assert _mc._cache_dir() == state / 'runtime'
    store_path = _mc._writable_path(_STORE)
    assert store_path == state / 'runtime' / 'media_playlists.json'
    assert not state.exists()                  # nothing created early
    store = _pl.MediaPlaylists(store_path)
    store.save()
    assert store_path.is_file()
    assert not (prefix / 'runtime').exists()


def test_older_core_without_helper_keeps_todays_path(read_only_root,
                                                     monkeypatch) -> None:
    prefix, _state = read_only_root
    monkeypatch.delattr(core_paths, 'resolve_writable_path')
    assert _mc._cache_dir() == prefix / 'runtime'
    assert _mc._writable_path(_STORE) == prefix / 'runtime' / 'media_playlists.json'
