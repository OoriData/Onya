# -*- coding: utf-8 -*-
# test/store/test_store_filesystem_write.py
'''The file store writes through an unpredictable, exclusively-created temp file, and leaves nothing behind.'''

import os
import sys

import pytest

from onya.store.filesystem import FileStore
from store_helpers import DOCHEADER, parse

NAME = 'http://e.o/doc'
TEXT = DOCHEADER + '# a [T]\n* name: x\n'


async def test_a_put_leaves_only_the_graph_file(tmp_path):
    async with FileStore(tmp_path) as store:
        await store.put(NAME, parse(TEXT))
        await store.put(NAME, parse(TEXT.replace('x', 'y')))
    assert sorted(p.suffix for p in tmp_path.iterdir()) == ['.onya']  # no `.tmp-*`, no `.lock`


@pytest.mark.skipif(sys.platform == 'win32', reason='needs symlinks')
async def test_a_symlink_planted_at_the_temp_name_is_not_written_through(tmp_path, monkeypatch):
    target = tmp_path / 'victim.txt'
    target.write_text('keep me')
    store_dir = tmp_path / 'graphs'
    store_dir.mkdir()
    # an attacker who can write to the store directory guesses the old, predictable name: `<file>.tmp-<pid>`
    async with FileStore(store_dir) as store:
        await store.put(NAME, parse(TEXT))
        graph_file = next(store_dir.glob('*.onya'))
        os.symlink(target, store_dir / f'{graph_file.name}.tmp-{os.getpid()}')
        await store.put(NAME, parse(TEXT.replace('x', 'y')))
    assert target.read_text() == 'keep me'  # the old name followed the link and overwrote the victim


async def test_a_failed_write_removes_its_temp_file(tmp_path, monkeypatch):
    async with FileStore(tmp_path) as store:
        await store.put(NAME, parse(TEXT))

        def boom(src, dst):
            raise OSError('disk full')

        monkeypatch.setattr('onya.store.filesystem.os.replace', boom)
        with pytest.raises(OSError, match='disk full'):
            await store.put(NAME, parse(TEXT.replace('x', 'y')))
    assert sorted(p.suffix for p in tmp_path.iterdir()) == ['.onya']
