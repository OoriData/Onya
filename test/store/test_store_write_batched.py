# -*- coding: utf-8 -*-
# test/store/test_store_write_batched.py
'''
PostgresStore plans a whole put in memory and writes it in a fixed number of round trips; SqliteStore still writes
one assertion at a time. Run the same puts through both and the stored graphs must agree after every step.
Gated on ``ONYA_TEST_PG_DSN``.

    ONYA_TEST_PG_DSN=postgresql://... pytest -s -m integration test/store/test_store_write_batched.py
'''

import os

import pytest

from onya.digest import digest
from onya.store import connect
from store_helpers import DOCHEADER, NAME, parse

pytestmark = pytest.mark.integration

PG_DSN = os.environ.get('ONYA_TEST_PG_DSN')

# Each step is put with merge=True onto what the steps before it stored
STEPS = [
    # nesting, edges, an edge to an identified assertion, the same skeleton twice with and without an interp, and
    # one skeleton on two identified edges and an anonymous one, each with its own child
    '''
# a [Person]
* name: Ada
  * note: first
    * source -> s1
* age: 36
* age: 36
  * @as: number
* knows -> b [=k1]
  * since: 2020
* knows -> b [=k2]
  * since: 2021
* knows -> b
  * since: 2022
* about -> k1

# b [Person]
* name: Bunmi
''',
    # a stored contract-free row adopts an interp; a merged row gains a child; an identified row adopts an interp
    '''
# a
* name: Ada
  * note: first
    * extra: y
* knows -> b [=k1]
  * since: 2020

# b
* name: Bunmi
  * @as: text
''',
    # a second contract on a stored skeleton...
    '''
# b
* name: Bunmi
  * @as: number
''',
    # ...then a contract-free occurrence among the two is dropped, with what is under it. (In separate puts: within
    # one put the store's result depends on which of the two it meets first, unlike graph.union's.)
    '''
# b
* name: Bunmi
  * dropped: under it
''',
    # a new node, types on an existing one, and an edge to a node no step describes
    '''
# a [Scientist]
* knows -> c

# c
* knows -> nowhere
''',
]


@pytest.mark.skipif(not PG_DSN, reason='set ONYA_TEST_PG_DSN to run PostgreSQL tests')
async def test_postgres_stores_what_sqlite_stores_after_every_step(tmp_path):
    async with await connect(PG_DSN) as pg, await connect(f'sqlite:{tmp_path}/ref.db') as ref:
        await pg._reset_for_tests()
        for n, body in enumerate(STEPS):
            for st in (pg, ref):
                await st.put(NAME, parse(DOCHEADER + body))
            got, want = await pg.get(NAME), await ref.get(NAME)
            assert digest(got) == digest(want), f'after step {n}'
        await pg._reset_for_tests()


@pytest.mark.skipif(not PG_DSN, reason='set ONYA_TEST_PG_DSN to run PostgreSQL tests')
async def test_add_goes_through_the_same_plan(tmp_path):
    async with await connect(PG_DSN) as pg, await connect(f'sqlite:{tmp_path}/ref.db') as ref:
        await pg._reset_for_tests()
        for st in (pg, ref):
            await st.put(NAME, parse(DOCHEADER + STEPS[0]))
            await st.add(NAME, 'http://e.o/a', 'https://schema.org/age', '36', kind='P', interp=None)
            await st.add(NAME, 'http://e.o/a', 'https://schema.org/knows', 'http://e.o/d', kind='E', id_='http://e.o/k9')
            await st.add(NAME, 'http://e.o/d', 'https://schema.org/name', 'Dee', kind='P')
        assert digest(await pg.get(NAME)) == digest(await ref.get(NAME))
        await pg._reset_for_tests()
