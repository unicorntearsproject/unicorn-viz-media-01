"""The tag editor round-trips every value of a multi-value tag.

Regression tests for the media audit 2026-11-27, P2-5: ``read_tags()`` kept
only the first value of each field and the editor wrote all five fields back,
so editing only the title of a file tagged artist "Alice" + "Bob" left artist
"Alice".  Also pinned: a save with no edits does not rewrite the file, an
ID3v2.3 file stays v2.3, and a None field is not written as the text "None"
(P3-22).  Tiny synthetic files in pytest temp dirs only.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np
import pytest

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('media_tags_multivalue',
                                               _ROOT / 'tags.py')
_tags = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_tags)

sf = pytest.importorskip('soundfile')
mutagen = pytest.importorskip('mutagen')


def _make(path: Path) -> None:
    sf.write(str(path), np.zeros((4800, 2), dtype='float32'), 48_000)


def _multi(path: Path) -> None:
    _make(path)
    f = mutagen.File(str(path), easy=True)
    if f.tags is None:
        f.add_tags()
    f['artist'] = ['Alice', 'Bob']
    f['genre'] = ['House', 'Techno']
    f['title'] = ['T']
    f.save()


@pytest.mark.parametrize('ext', ['flac', 'ogg', 'mp3'])
def test_editing_one_field_keeps_multi_value_tags(tmp_path, ext) -> None:
    p = tmp_path / f'multi.{ext}'
    try:
        _multi(p)
    except Exception:
        pytest.skip(f'cannot author {ext} here')
    fields = _tags.read_tags(p)
    assert fields['artist'] == 'Alice; Bob'          # the editor shows both
    fields['title'] = 'T2'                           # what the deck's save sends
    ok, msg = _tags.write_tags(p, fields)
    assert ok, msg
    g = mutagen.File(str(p), easy=True)
    assert list(g['artist']) == ['Alice', 'Bob']
    assert list(g['genre']) == ['House', 'Techno']
    assert list(g['title']) == ['T2']


def test_editing_a_multi_value_field_keeps_it_multi_value(tmp_path) -> None:
    p = tmp_path / 'm.flac'
    _multi(p)
    fields = _tags.read_tags(p)
    fields['genre'] = 'House; Techno; Acid'
    assert _tags.write_tags(p, fields)[0]
    assert list(mutagen.File(str(p), easy=True)['genre']) == [
        'House', 'Techno', 'Acid']


def test_a_save_with_no_edits_does_not_rewrite_the_file(tmp_path) -> None:
    p = tmp_path / 'same.flac'
    _multi(p)
    before = p.read_bytes()
    ok, msg = _tags.write_tags(p, _tags.read_tags(p))
    assert ok and msg == 'no changes'
    assert p.read_bytes() == before


def test_id3_v23_file_stays_v23(tmp_path) -> None:
    from mutagen.id3 import ID3, TIT2, TPE1
    p = tmp_path / 'v23.mp3'
    _make(p)
    t = ID3()
    t.add(TIT2(encoding=3, text='T'))
    t.add(TPE1(encoding=3, text='A'))
    t.save(str(p), v2_version=3)
    fields = _tags.read_tags(p)
    fields['title'] = 'New'
    assert _tags.write_tags(p, fields)[0]
    assert ID3(str(p)).version[:2] == (2, 3)
    assert _tags.read_tags(p)['title'] == 'New'


def test_none_field_clears_instead_of_writing_the_word_none(tmp_path) -> None:
    p = tmp_path / 'n.flac'
    _multi(p)
    assert _tags.write_tags(p, {'title': None})[0]
    assert 'title' not in mutagen.File(str(p), easy=True)
