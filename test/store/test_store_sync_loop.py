# -*- coding: utf-8 -*-
# test/store/test_store_sync_loop.py
'''
The synchronous facade runs everything on ONE event loop for the store's whole life. A loop per call (what
`asyncio.run` per method did) breaks any backend whose resources are bound to a loop: an asyncpg pool is, so a
`connect('postgresql://...')` facade died on its second call.

    pytest -s test/store/test_store_sync_loop.py
'''

import asyncio
import os

import pytest

from onya.graph import graph
from onya.store.sync import SyncStore, connect as sync_connect
from store_helpers import DOCHEADER, parse

NAME = 'http://e.o/doc'


class LoopBound:
    '''A minimal store that, like an asyncpg pool, is bound to the loop of its first use.'''
    def __init__(self):
        self.home = None
        self.closed = False

    def _check(self):
        loop = asyncio.get_running_loop()
        self.home = self.home or loop
        if loop is not self.home:
            raise RuntimeError('attached to a different loop')

    async def put(self, name, g, *, merge=True):
        self._check()

    async def get(self, name):
        self._check()
        return graph()

    async def drop(self, name):
        self._check()

    async def __aenter__(self):
        self._check()
        return self

    async def __aexit__(self, *exc):
        self._check()
        self.closed = True


def test_every_call_runs_on_the_same_loop():
    with SyncStore(LoopBound()) as store:
        store.put(NAME, graph())
        store.get(NAME)  # raised RuntimeError: attached to a different loop
        store.drop(NAME)
        store.put(NAME, graph())


def test_a_runner_given_to_the_facade_is_not_closed_by_it():
    with asyncio.Runner() as runner:
        store = SyncStore(LoopBound(), runner)
        store.put(NAME, graph())
        store.close()  # the facade does not own this loop
        runner.run(asyncio.sleep(0))  # still usable


def test_connect_keeps_one_loop_from_open_to_close(tmp_path, monkeypatch):
    seen = LoopBound()

    async def fake_connect(url, **options):
        return seen

    monkeypatch.setattr('onya.store.sync._async_connect', fake_connect)
    with sync_connect('anything:') as store:
        store.put(NAME, graph())
        store.get(NAME)
    assert seen.closed  # __aexit__ ran on the loop that opened it, or it would have raised


def test_the_real_backends_still_round_trip(tmp_path):
    for url in (f'sqlite:{tmp_path}/app.db', f'file:{tmp_path}/graphs'):
        with sync_connect(url) as store:
            store.put(NAME, parse(DOCHEADER + '# a [T]\n* name: x\n'))
            store.put(NAME, parse(DOCHEADER + '# b [T]\n* name: y\n'))
            assert {str(n) for n in store.get(NAME).nodes} >= {'http://e.o/a', 'http://e.o/b'}


@pytest.mark.integration
@pytest.mark.skipif(not os.environ.get('ONYA_TEST_PG_DSN'), reason='ONYA_TEST_PG_DSN not set')
def test_the_postgres_facade_works_across_calls():
    with sync_connect(os.environ['ONYA_TEST_PG_DSN']) as store:
        store.put(NAME, parse(DOCHEADER + '# a [T]\n* name: Ada Lovelace\n'))
        assert 'http://e.o/a' in {str(n) for n in store.get(NAME).nodes}
        assert [str(h.node_id) for h in store.search(NAME, 'ada lovelac')] == ['http://e.o/a']
        store.drop(NAME)
